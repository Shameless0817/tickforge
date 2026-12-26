"""Loopback-only Binance protocol double, including matching, authenticated I/O and faults."""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal, localcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode

from websockets.sync.server import serve

from . import binance as api
from .risk import Instrument, units


@dataclass
class Fault:
    status: int = 200          # 418/429 reject before matching; 5xx follows acceptance
    retry_after: int = 1
    delay: float = 0          # after applying the request
    drop: bool = False
    duplicate: bool = False
    reorder: bool = False     # split and reverse the trade reports
    partial: int | None = None
    reject: bool = False
    disconnect: bool = False
    redirect: str | None = None
    hold: threading.Event | None = None
    commission_asset: str | None = None
    commission: str | None = None
    balance_first: bool = False
    hold_balance: bool = False       # coalesce to the last absolute snapshot
    hold_execution: bool = False


class MockExchange:
    """One price level, spot sell locks and optional per-fill fees. No margin model."""

    def __init__(self, venue: str = "spot", instrument: Instrument | None = None, *,
                 bid: int | None = None, ask: int | None = None, skew_ms: int = 0,
                 base_lots: int = 0, quote: Decimal = Decimal(0),
                 spot_fee_rate: Decimal = Decimal(0), clock=time,
                 weight_limit: int = 1200, order_limit: int = 100, order_seconds: int = 10) -> None:
        api.origins(venue)
        self.venue, self.inst = venue, instrument or api.default_instrument(venue)
        mid = int(Decimal(100_000) / self.inst.tick)
        self.bid = mid - 1 if bid is None else bid
        self.ask = mid + 1 if ask is None else ask
        self.skew_ms = skew_ms
        self.clock = clock
        self.weight_limit, self.order_limit, self.order_seconds = weight_limit, order_limit, order_seconds
        self.weights, self.order_counts, self.throttles = Counter(), Counter(), Counter()
        self.banned_until = self._last_balance_ms = 0
        self._pending_balance = None
        self._pending_executions = []
        self.position, self.wallet = base_lots, Decimal(quote)
        # Gross integer lots are not the custody balance. Book base movements
        # independently of the gateway and retain the exact fractional remainder.
        self.base_balance = base_lots * self.inst.lot
        self.extra_base_lock = Decimal(0)
        self.spot_fee_rate = Decimal(str(spot_fee_rate))
        if not self.spot_fee_rate.is_finite() or not 0 <= self.spot_fee_rate < 1:
            raise ValueError("invalid mock commission rate")
        self.orders: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.next_trade_id = 1
        self.trade_cursors: list[int] = []
        self.income: list[dict] = []
        self.calls = Counter()
        self.clients = set()
        self.lock = threading.RLock()
        self.accepted = threading.Event()
        self.faults = defaultdict(deque)
        self.ports: tuple[int, int] = (0, 0)
        self.routes = {api.route(venue, op)[:2]: op for op in (
            "time", "info", "new", "query", "cancel", "cancel_all",
            "open", "trades", "account", "listen", "renew",
        )}
        if venue == "futures":
            self.routes[api.route(venue, "income")[:2]] = "income"

    def fund(self, transaction_id: int, amount: str, *, time_ms: int | None = None, duplicate: bool = False) -> None:
        """Book signed funding once; old timestamps and duplicate REST rows are intentional."""
        if self.venue != "futures":
            raise ValueError("funding is futures-only")
        with self.lock:
            existing = next((row for row in self.income if row["tranId"] == transaction_id), None)
            if existing is None:
                self.wallet += Decimal(amount)
            elif time_ms is None:
                time_ms = existing["time"]
            row = {"symbol": self.inst.symbol, "asset": "USDT", "incomeType": "FUNDING_FEE",
                   "time": self._now() if time_ms is None else time_ms,
                   "tranId": transaction_id, "income": str(amount)}
            self.income.append(row)
            if duplicate:
                self.income.append(row.copy())
            self.emit_balance(reason="FUNDING_FEE")

    def inject(self, op: str = "new", **kwargs) -> None:
        with self.lock:
            self.faults[op].append(Fault(**kwargs))
            self.accepted.clear()

    def _now(self) -> int:
        return self.clock.time_ns() // 1_000_000 + self.skew_ms

    def _consume(self, op: str, fault: Fault) -> tuple[int, int, int]:
        # Independent server counters and costs; don't use the client's budget calculator.
        now = self._now()
        minute, period = now // 60_000, now // (self.order_seconds * 1000)
        costs = ({"info": 20, "open": 6, "query": 4, "account": 20, "trades": 20}
                 if self.venue == "spot" else {"account": 5, "trades": 5, "income": 30})
        weight = costs.get(op, 1)
        status = 0
        if now < self.banned_until:
            status, fault.retry_after = 418, 120
        elif self.weights[minute] + weight > self.weight_limit:
            status, fault.retry_after = 429, 60 - now // 1000 % 60
        elif op == "new" and self.order_counts[period] >= self.order_limit:
            status, fault.retry_after = 429, self.order_seconds - now // 1000 % self.order_seconds
        else:
            self.weights[minute] += weight
            self.order_counts[period] += int(op == "new")
            if fault.status in (418, 429):
                status = fault.status
        if status:
            self.throttles[status] += 1
            self.banned_until = now + 1000 * fault.retry_after
        return status, self.weights[minute], self.order_counts[period]

    @staticmethod
    def _valid(key: str, text: str, signature: str) -> bool:
        secret = os.getenv("TICKFORGE_TESTNET_API_SECRET", "")
        return bool(secret and key and key == os.getenv("TICKFORGE_TESTNET_API_KEY") and
                    hmac.compare_digest(hmac.digest(secret.encode(), text.encode(), "sha256").hex(), signature))

    def _stream(self, ws) -> None:
        try:
            if ws.request.path != api.stream_path(self.venue, "mock-only"):
                return
            if self.venue == "spot":
                msg = json.loads(ws.recv(timeout=2))
                values = msg["params"]
                signature = values.pop("signature")
                if (msg["method"] != "userDataStream.subscribe.signature"
                        or not self._valid(values["apiKey"], urlencode(sorted(values.items())), signature)):
                    return
                ws.send(json.dumps({"id": msg["id"], "status": 200, "result": {"subscriptionId": 0}}))
            with self.lock:
                self.clients.add(ws)
                self.calls["connections"] += 1
            for _ in ws:
                pass
        except Exception:
            pass
        finally:
            with self.lock:
                self.clients.discard(ws)

    def disconnect(self) -> None:
        with self.lock:
            clients, self.clients = self.clients, set()
            self._pending_executions.clear()
            self._pending_balance = None
        for ws in clients:
            ws.close()

    def _send(self, event: dict) -> None:
        frame = {"subscriptionId": 0, "event": event} if self.venue == "spot" else event
        for ws in list(self.clients):
            try:
                ws.send(json.dumps(frame))
            except Exception:
                self.clients.discard(ws)

    def _balances(self) -> list[dict]:
        with localcontext(prec=80):
            locked = sum((Decimal(o["origQty"]) - Decimal(o["executedQty"])) * Decimal(o["price"])
                         for o in self.opened() if o["side"] == "BUY")
            return [
                {"asset": self.inst.symbol[:-4], "free": str(self.free_base), "locked": str(self.locked_base)},
                {"asset": "USDT", "free": str(self.wallet - locked), "locked": str(locked)},
            ]

    def emit_balance(self, *, reason: str = "ORDER", hold: bool = False) -> None:
        with self.lock:
            stamp = self._last_balance_ms = max(self._now(), self._last_balance_ms + 1)
            if self.venue == "spot":
                event = {"e": "outboundAccountPosition", "E": stamp, "u": stamp,
                         "B": [{"a": b["asset"], "f": b["free"], "l": b["locked"]} for b in self._balances()]}
            else:
                event = {"e": "ACCOUNT_UPDATE", "T": stamp, "E": stamp,
                         "a": {"m": reason, "B": [{"a": "USDT", "wb": str(self.wallet)}],
                               "P": [{"s": self.inst.symbol, "pa": str(self.position * self.inst.lot), "ps": "BOTH"}]}}
            if hold:
                self._pending_balance = event
            else:
                self._send(event)

    def flush_events(self, *, reverse: bool = False) -> None:
        with self.lock:
            events, self._pending_executions = self._pending_executions, []
            if self._pending_balance is not None:
                events.append(self._pending_balance)
                self._pending_balance = None
            for event in reversed(events) if reverse else events:
                self._send(event)

    def _publish(self, events: list[dict], fault: Fault) -> None:
        if fault.disconnect:
            self.disconnect()
        if fault.balance_first:
            self.emit_balance(hold=fault.hold_balance)
        if fault.reorder:
            events.reverse()
        for event in events:
            frame = ({"e": "executionReport", **event}
                     if self.venue == "spot" else {"e": "ORDER_TRADE_UPDATE", "o": event})
            for _ in range(2 if fault.duplicate else 1):
                if fault.hold_execution:
                    self._pending_executions.append(frame)
                else:
                    self._send(frame)
        if not fault.balance_first:
            self.emit_balance(hold=fault.hold_balance)

    def _event(self, order: dict, trade: dict | None = None) -> dict:
        event = {
            "c": order["clientOrderId"], "s": self.inst.symbol, "i": order["orderId"],
            "S": order["side"], "X": order["status"], "x": order["status"],
            "q": order["origQty"], "p": order["price"], "z": order["executedQty"],
            "o": order["type"], "f": order["timeInForce"],
        }
        if trade:
            event.update(x="TRADE", t=trade["id"], T=trade["time"], l=trade["qty"], L=trade["price"],
                         n=trade["commission"], N=trade["commissionAsset"], rp=trade["realizedPnl"])
        return event

    def _match(self, order: dict, qty: int, price: int, fault: Fault) -> None:
        events = []
        if not 0 < qty <= self.remaining(order):
            raise ValueError("invalid mock quantity")
        for lots in ([1, qty - 1] if fault.reorder and qty > 1 else [qty]):
            buy = order["side"] == "BUY"
            signed = lots if buy else -lots
            self.position += signed
            base = self.inst.symbol[:-4]
            asset = fault.commission_asset or (base if self.venue == "spot" and buy else "USDT")
            with localcontext(prec=80):
                amount = lots * self.inst.lot
                value = amount * price * self.inst.tick
                fee = Decimal(fault.commission or "0")
                if self.venue == "spot":
                    if fault.commission is None:
                        fee = self.spot_fee_rate * (amount if asset == base else value)
                    self.base_balance += amount if buy else -amount
                    self.wallet += -value if buy else value
                    if asset == base:
                        self.base_balance -= fee
                if asset == "USDT":
                    self.wallet -= fee
            trade = {
                "symbol": self.inst.symbol, "orderId": order["orderId"], "id": self.next_trade_id,
                "time": self._now(), "price": str(price * self.inst.tick), "qty": str(lots * self.inst.lot),
                "isBuyer": buy, "side": order["side"], "commission": str(fee), "commissionAsset": asset,
                "realizedPnl": "0",
            }
            self.trades.append(trade)
            self.next_trade_id += 1
            order["executedQty"] = str(Decimal(order["executedQty"]) + lots * self.inst.lot)
            order["status"] = "PARTIALLY_FILLED" if self.remaining(order) else "FILLED"
            events.append(self._event(order, trade))
        self._publish(events, fault)

    def remaining(self, order: dict) -> int:
        return units(Decimal(order["origQty"]) - Decimal(order["executedQty"]), self.inst.lot)

    def opened(self) -> list[dict]:
        return [o for o in self.orders.values() if o["status"] in ("NEW", "PARTIALLY_FILLED")]

    @property
    def locked_base(self) -> Decimal:
        with localcontext(prec=80):
            return self.extra_base_lock + sum(
                Decimal(o["origQty"]) - Decimal(o["executedQty"]) for o in self.opened() if o["side"] == "SELL"
            )

    @property
    def free_base(self) -> Decimal:
        with localcontext(prec=80):
            return self.base_balance - self.locked_base

    def fill(self, cid: str, qty: int, price: int | None = None, **faults) -> None:
        with self.lock:
            order = self.orders[cid]
            if order not in self.opened():
                raise ValueError("order is not resting")
            px = units(Decimal(order["price"]), self.inst.tick) if price is None else price
            self._match(order, qty, px, Fault(**faults))

    def move_book(self, bid: int, ask: int) -> None:
        with self.lock:
            self.bid, self.ask = bid, ask
            for order in self.opened():
                limit = units(Decimal(order["price"]), self.inst.tick)
                if (limit >= ask if order["side"] == "BUY" else limit <= bid):
                    self.fill(order["clientOrderId"], self.remaining(order), limit)

    def _new(self, fields: dict, fault: Fault) -> tuple[int, dict]:
        cid = fields["newClientOrderId"]
        buy = fields["side"] == "BUY"
        px = units(Decimal(fields.get("price", 0)), self.inst.tick)
        crosses = fields["type"] == "MARKET" or (px >= self.ask if buy else px <= self.bid)
        maker = fields["type"] == "LIMIT_MAKER" or fields.get("timeInForce") == "GTX"
        if (cid in self.orders or (crosses and maker) or fault.reject
                or (self.venue == "spot" and not buy and Decimal(fields["quantity"]) > self.free_base)):
            return 400, {"code": -2010}
        order = {
            "clientOrderId": cid, "orderId": len(self.orders) + 1, "symbol": fields["symbol"],
            "type": fields["type"], "timeInForce": fields.get("timeInForce", "GTC"),
            "price": fields.get("price", "0"), "origQty": fields["quantity"], "executedQty": "0",
            "status": "NEW", "side": fields["side"],
        }
        self.orders[cid] = order
        if crosses:
            qty = self.remaining(order)
            if fault.partial is not None:
                qty = min(qty, fault.partial)
            if qty:
                self._match(order, qty, self.ask if buy else self.bid, fault)
        if self.remaining(order) and (fields["type"] == "MARKET" or order["timeInForce"] == "IOC"):
            order["status"] = "EXPIRED"
        if order["status"] in {"NEW", "EXPIRED"}:
            self._publish([self._event(order)], fault)
        self.accepted.set()
        return 200, order

    def _dispatch(self, op: str, args: dict, fault: Fault):
        if op == "time":
            return 200, {"serverTime": self._now()}
        if op == "info":
            return 200, {"rateLimits": [
                {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1,
                 "limit": self.weight_limit},
                {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": self.order_seconds,
                 "limit": self.order_limit},
            ], "symbols": [{
                "symbol": self.inst.symbol, "status": "TRADING", "baseAsset": self.inst.symbol[:-4],
                "quoteAsset": "USDT", "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": str(self.inst.tick), "minPrice": "0", "maxPrice": "0"},
                    {"filterType": "LOT_SIZE", "stepSize": str(self.inst.lot), "minQty": str(self.inst.lot), "maxQty": "0"},
                    {"filterType": "MIN_NOTIONAL",
                     "minNotional" if self.venue == "spot" else "notional": "5" if self.venue == "spot" else "50"},
                ],
            }]}
        if op in {"listen", "renew"}:
            return 200, {"listenKey": "mock-only"}
        if op == "new":
            return self._new(args, fault)
        if op == "open":
            return 200, self.opened()
        if op in {"query", "cancel", "cancel_all"}:
            if op == "cancel_all":
                found = self.opened()
            else:
                order = self.orders.get(args["origClientOrderId"])
                if not order:
                    return 400, {"code": -2013}
                found = [order]
            if op != "query":
                for item in found:
                    if item in self.opened():
                        item["status"] = "CANCELED"
                        self._publish([self._event(item)], fault)
            return 200, found if op == "cancel_all" else found[0]
        if op == "trades":
            cursor = int(args["fromId"])
            self.trade_cursors.append(cursor)
            trades = sorted((t for t in self.trades if t["id"] >= cursor), key=lambda t: t["id"])
            return 200, trades[:int(args["limit"])]
        if op == "income":
            if args["incomeType"] != "FUNDING_FEE" or args["symbol"] != self.inst.symbol:
                return 400, {"code": -1102}
            limit = int(args["limit"])
            start = (int(args["page"]) - 1) * limit
            return 200, sorted(self.income, key=lambda item: item["time"])[start:start + limit]
        if op == "account":
            if self.venue == "spot":
                return 200, {"balances": self._balances()}
            pos = str(self.position * self.inst.lot)
            return 200, {"positions": [{"symbol": self.inst.symbol, "positionSide": "BOTH", "positionAmt": pos}],
                         "assets": [{"asset": "USDT", "walletBalance": str(self.wallet)}]}
        return 404, {}

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        path, _, query = handler.path.partition("?")
        op = self.routes[handler.command, path]
        fields = dict(parse_qsl(query))
        key = handler.headers.get(api.API_KEY_HEADER, "")
        with self.lock:
            self.calls[op] += 1
            fault = self.faults[op].popleft() if self.faults[op] else Fault()
            blocked, used, orders = self._consume(op, fault)
            if blocked:
                status, data = blocked, {"code": -1003}
            elif op not in api.PUBLIC and (not key or key != os.getenv("TICKFORGE_TESTNET_API_KEY")):
                status, data = 401, {"code": -2015}
            elif op not in api.PUBLIC | api.KEY_ONLY and not self._valid(
                key, query.partition("&signature=")[0], fields.pop("signature", "")
            ):
                status, data = 400, {"code": -1022}
            elif op not in api.PUBLIC | api.KEY_ONLY and abs(self._now() - int(fields["timestamp"])) > int(fields["recvWindow"]):
                status, data = 400, {"code": -1021}
            elif fault.redirect:
                status, data = 307, {}
            else:
                status, data = self._dispatch(op, fields, fault)
                if fault.status >= 500:
                    status, data = fault.status, {"code": -1007}
            body = json.dumps(data).encode()
        if fault.hold:
            fault.hold.wait(5)
        if fault.delay:
            time.sleep(fault.delay)
        if fault.drop:
            handler.close_connection = True
            return
        handler.send_response(status)
        if fault.redirect:
            handler.send_header("Location", fault.redirect)
        handler.send_header("Retry-After", str(fault.retry_after))
        handler.send_header("X-MBX-USED-WEIGHT-1M", str(used))
        handler.send_header(f"X-MBX-ORDER-COUNT-{self.order_seconds}S", str(orders))
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def start(self) -> MockExchange:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                try:
                    outer._handle(self)
                except Exception:
                    self.close_connection = True

            do_GET = do_POST = do_DELETE = do_PUT = handle_request

            def log_message(self, *args):
                pass  # Never log a signed request target.

        logger = logging.Logger("tickforge.mock-stream")
        logger.disabled = True
        self.http = ThreadingHTTPServer(("127.0.0.1", self.ports[0]), Handler)
        self.ws = serve(self._stream, "127.0.0.1", self.ports[1], logger=logger, close_timeout=0.5)
        self.ports = self.http.server_port, self.ws.socket.getsockname()[1]
        self.threads = [
            threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True),
            threading.Thread(target=self.ws.serve_forever, daemon=True),
        ]
        for thread in self.threads:
            thread.start()
        return self

    def close(self) -> None:
        self.disconnect()
        self.ws.shutdown()
        self.http.shutdown()
        self.http.server_close()
        for thread in self.threads:
            thread.join()

    def restart(self) -> None:
        """Restart both servers on their original ports, keeping the matching engine."""
        self.close()
        self.start()

    def __enter__(self) -> MockExchange:
        return self.start()

    def __exit__(self, *args) -> None:
        self.close()
