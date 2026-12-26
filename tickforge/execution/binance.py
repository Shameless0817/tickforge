"""Binance testnet contract. Authenticated paths, fields and weights are UNVERIFIED.

Check docs/EXECUTION_GATEWAY.md before enabling testnet. No arbitrary URL or path input.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, localcontext
from urllib.parse import urlencode

from tickforge.exchange.fees import MAX_COMMISSION_BPS

from .budget import Window
from .model import (
    BalanceUpdate, CommissionError, Discrepancy, Fill, Funding, Kind, Order, SpotBalance, State,
    UnsupportedCommissionAsset, Update,
)
from .risk import Filters, Instrument, decimal, units

PAGE = 1000
API_KEY_HEADER = "X-MBX-APIKEY"
WEIGHT_HEADER = "X-MBX-USED-WEIGHT-1M"
PUBLIC = {"time", "info"}
KEY_ONLY = {"listen", "renew"}
REJECT_CODES = {-1013, -1021, -1100, -1111, -2010, -2015, -2019, -5022}


def quotas(info: dict) -> list[Window]:
    """Every advertised weight and order interval applies, not just the first."""
    windows = []
    seconds = {"SECOND": 1, "MINUTE": 60, "HOUR": 3600, "DAY": 86400}
    for rule in info["rateLimits"]:
        if rule["rateLimitType"] not in ("ORDERS", "REQUEST_WEIGHT"):
            continue
        orders = rule["rateLimitType"] == "ORDERS"
        unit, count, limit = rule["interval"], _integer(rule["intervalNum"]), _integer(rule["limit"])
        if not count or not limit:
            raise Discrepancy("invalid trading quota")
        prefix = "X-MBX-ORDER-COUNT" if orders else "X-MBX-USED-WEIGHT"
        windows.append(Window(limit, count * seconds[unit], orders, f"{prefix}-{count}{unit[0]}"))
    if {window.orders for window in windows} != {True, False}:
        raise Discrepancy("missing trading quota")
    return windows


def btc_filters(venue: str) -> Filters:
    """BTCUSDT public testnet observations, 2026-12-22. Refresh on testnet startup."""
    if venue == "spot":
        return Filters(Decimal("0.01"), Decimal("0.00001"), Decimal(5))
    if venue == "futures":
        return Filters(Decimal("0.10"), Decimal("0.0001"), Decimal(50))
    raise ValueError("unsupported testnet")


def default_instrument(venue: str) -> Instrument:
    filters = btc_filters(venue)
    return Instrument(tick=filters.tick, lot=filters.step)


def origins(venue: str, local_ports: tuple[int, int] | None = None) -> tuple[str, str]:
    if type(venue) is not str or venue not in ("spot", "futures"):
        raise ValueError("unsupported testnet")
    if local_ports is not None:
        if (type(local_ports) is not tuple or len(local_ports) != 2
                or any(type(p) is not int or not 1 <= p <= 65535 for p in local_ports)):
            raise ValueError("invalid mock ports")
        return f"http://127.0.0.1:{local_ports[0]}", f"ws://127.0.0.1:{local_ports[1]}"
    if venue == "spot":
        return "https://testnet.binance.vision", "wss://ws-api.testnet.binance.vision"
    return "https://testnet.binancefuture.com", "wss://stream.binancefuture.com"


def address(venue: str, origin: str, *, websocket: bool = False) -> tuple[str, int, bool]:
    """Strict whole-string match at the socket boundary. Never resolve 'localhost' via DNS."""
    if type(origin) is not str or type(websocket) is not bool:
        raise ValueError("invalid origin")
    allowed = origins(venue)[websocket]
    if origin == allowed:
        return allowed.split("://")[1], 443, True
    scheme = "ws" if websocket else "http"
    match = re.fullmatch(scheme + r"://(?:127\.0\.0\.1|localhost):([1-9][0-9]{0,4})", origin)
    if match and int(match[1]) <= 65535:
        return "127.0.0.1", int(match[1]), False
    raise ValueError("origin not permitted")


def route(venue: str, op: str) -> tuple[str, str, int]:
    spot = venue == "spot"
    if spot and op == "income":
        raise ValueError("funding is futures-only")
    prefix = "/api/v3/" if spot else "/fapi/v1/"
    return {
        "time": ("GET", prefix + "time", 1),
        "info": ("GET", prefix + "exchangeInfo", 20 if spot else 1),
        "new": ("POST", prefix + "order", 1),
        "query": ("GET", prefix + "order", 4 if spot else 1),
        "cancel": ("DELETE", prefix + "order", 1),
        "cancel_all": ("DELETE", prefix + ("openOrders" if spot else "allOpenOrders"), 1),
        "open": ("GET", prefix + "openOrders", 6 if spot else 1),
        "account": ("GET", prefix + "account" if spot else "/fapi/v2/account", 20 if spot else 5),
        "trades": ("GET", prefix + ("myTrades" if spot else "userTrades"), 20 if spot else 5),
        "income": ("GET", "/fapi/v1/income", 30),
        "listen": ("POST", "/fapi/v1/listenKey", 1),
        "renew": ("PUT", "/fapi/v1/listenKey", 1),
    }[op]


def params(op: str, venue: str, inst: Instrument, arg=None) -> dict:
    if op in {"time", "account", "listen", "renew"} or (op == "info" and venue == "futures"):
        return {}
    fields = {"symbol": inst.symbol}
    if op == "trades":
        fields.update(fromId=arg, limit=PAGE)
    elif op == "income":
        fields.update(incomeType="FUNDING_FEE", page=arg, limit=PAGE)
    elif op in {"query", "cancel"}:
        fields["origClientOrderId"] = arg
    elif op == "new":
        order: Order = arg
        fields.update(newClientOrderId=order.client_id, newOrderRespType="RESULT",
                      side="BUY" if order.buy else "SELL", quantity=format(order.qty * inst.lot, "f"))
        if order.kind == Kind.MARKET:
            fields["type"] = "MARKET"
        else:
            fields["price"] = format(order.price * inst.tick, "f")
            if order.kind == Kind.POST_ONLY and venue == "spot":
                fields["type"] = "LIMIT_MAKER"
            else:
                fields.update(type="LIMIT", timeInForce={
                    Kind.LIMIT: "GTC", Kind.IOC: "IOC", Kind.POST_ONLY: "GTX",
                }[order.kind])
    return fields


def signed(fields: dict, timestamp: int, window: int, sign) -> str:
    query = urlencode({**fields, "timestamp": timestamp, "recvWindow": window})
    return query + "&signature=" + sign(query)


def subscribe(key: str, timestamp: int, window: int, sign) -> dict:
    fields = {"apiKey": key, "recvWindow": window, "timestamp": timestamp}
    return {"id": "tf", "method": "userDataStream.subscribe.signature",
            "params": {**fields, "signature": sign(urlencode(sorted(fields.items())))}}


def subscribed(reply: dict) -> bool:
    return reply["id"] == "tf" and reply["status"] == 200 and "subscriptionId" in reply["result"]


def stream_path(venue: str, listen_key: str) -> str:
    if venue == "spot":
        return "/ws-api/v3"
    if not re.fullmatch("[A-Za-z0-9_-]{1,256}", listen_key):
        raise ValueError("invalid listen key")
    return "/ws/" + listen_key


def error_code(reply: dict) -> int:
    return int(reply["code"])


def _integer(value) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise Discrepancy("invalid numeric id")
    return value


def _side(value: str) -> bool:
    return {"BUY": True, "SELL": False}[value]


def _update(raw: dict, inst: Instrument, *, stream: bool = False) -> Update:
    def get(rest_key, stream_key):
        return raw[stream_key if stream else rest_key]

    if get("symbol", "s") != inst.symbol:
        raise Discrepancy("foreign order")
    cid = (raw.get("C") or raw["c"]) if stream else raw.get("origClientOrderId") or raw["clientOrderId"]
    kind = {"MARKET": Kind.MARKET, "LIMIT_MAKER": Kind.POST_ONLY, "LIMIT": Kind.LIMIT}[get("type", "o")]
    if kind == Kind.LIMIT:
        kind = {"GTX": Kind.POST_ONLY, "IOC": Kind.IOC, "GTC": Kind.LIMIT}[get("timeInForce", "f")]
    state = {
        "NEW": State.LIVE, "PARTIALLY_FILLED": State.PARTIAL, "FILLED": State.FILLED,
        "REJECTED": State.REJECTED, "CANCELED": State.CANCELLED,
        "EXPIRED": State.EXPIRED, "EXPIRED_IN_MATCH": State.EXPIRED,
    }[get("status", "X")]
    return Update(cid, _integer(get("orderId", "i")), state,
                  units(decimal(get("executedQty", "z")), inst.lot), _side(get("side", "S")),
                  units(decimal(get("price", "p")), inst.tick), units(decimal(get("origQty", "q")), inst.lot), kind)


def _fill(raw: dict, inst: Instrument, spot: bool, *, stream: bool = False) -> Fill:
    def get(rest_key, stream_key):
        return raw[stream_key if stream else rest_key]

    buy = raw["isBuyer"] if spot and not stream else _side(get("side", "S"))
    if get("symbol", "s") != inst.symbol or type(buy) is not bool:
        raise Discrepancy("unsupported trade")
    price, quantity = decimal(get("price", "L")), decimal(get("qty", "l"))
    try:
        fee = decimal(get("commission", "n"), places=18 if spot else 12)
    except (InvalidOperation, KeyError, ValueError):
        raise CommissionError("invalid commission") from None
    # Per trade, never infer the currency from side, previous fills or account settings.
    # A zero charge has no asset; REST and WS can label it differently.
    asset = raw.get("N" if stream else "commissionAsset") if fee else "USDT"
    in_base = spot and asset == inst.symbol[:-4]
    if asset != "USDT" and not in_base:
        raise UnsupportedCommissionAsset("unsupported commission asset")
    realized = Decimal(0) if spot else decimal(get("realizedPnl", "rp"))
    with localcontext(prec=80):
        if spot:
            basis = quantity if in_base else quantity * price
            if fee < 0 or fee * 10_000 > basis * MAX_COMMISSION_BPS:
                raise CommissionError("implausible spot commission")
        return Fill(_integer(get("id", "t")), _integer(get("orderId", "i")), buy,
                    units(price, inst.tick), units(quantity, inst.lot), _integer(get("time", "T")),
                    str(fee.normalize()) if fee and not in_base else "0", str(realized.normalize()),
                    fee if in_base else Decimal(0))


def _funding(raw: dict, inst: Instrument) -> Funding:
    if raw["symbol"] != inst.symbol or raw["asset"] != "USDT" or raw["incomeType"] != "FUNDING_FEE":
        raise Discrepancy("unsupported income")
    return Funding(_integer(raw["tranId"]), _integer(raw["time"]), str(decimal(raw["income"]).normalize()))


def stream_event(frame: dict, inst: Instrument, spot: bool) -> tuple[Update, Fill | None] | BalanceUpdate | None:
    event = frame["event"] if spot else frame
    if spot and event["e"] == "outboundAccountPosition":
        fields = {}
        with localcontext(prec=80):
            for row in event["B"]:
                name = {inst.symbol[:-4]: "base", "USDT": "quote"}.get(row["a"])
                if name:
                    free, locked = decimal(row["f"], places=18), decimal(row["l"], places=18)
                    if name in fields or locked < 0 or (name == "base" and free < 0):
                        raise Discrepancy("invalid streamed balance")
                    fields[name], fields["free_" + name] = free + locked, free
        return BalanceUpdate(_integer(event["u"]), **fields)
    if not spot and event["e"] == "ACCOUNT_UPDATE":
        change = event["a"]
        fields = {}
        for balance in change.get("B", []):
            if balance["a"] == "USDT":
                fields["quote"] = decimal(balance["wb"])
        for position in change.get("P", []):
            if position["s"] == inst.symbol:
                if position["ps"] != "BOTH":
                    raise Discrepancy("hedge mode unsupported")
                fields["base"] = decimal(position["pa"])
        return BalanceUpdate(_integer(event["T"]), **fields)
    if spot and event["e"] == "balanceUpdate":
        return None
    if event["e"] != ("executionReport" if spot else "ORDER_TRADE_UPDATE"):
        raise Discrepancy("unknown stream event or stream expired")
    raw = event if spot else event["o"]
    return _update(raw, inst, stream=True), (_fill(raw, inst, spot, stream=True) if raw["x"] == "TRADE" else None)


def decode(op: str, raw, inst: Instrument, spot: bool):
    if op == "time":
        return _integer(raw["serverTime"])
    if op == "listen":
        return raw["listenKey"]
    if op == "info":
        symbol, = [s for s in raw["symbols"] if s["symbol"] == inst.symbol]
        if (symbol["status"] != "TRADING" or symbol["baseAsset"] != inst.symbol[:-4]
                or symbol["quoteAsset"] != "USDT"):
            raise Discrepancy("instrument mismatch")
        filters = {f["filterType"]: f for f in symbol["filters"]}
        price, size = filters["PRICE_FILTER"], filters["LOT_SIZE"]
        market = filters.get("MARKET_LOT_SIZE", {})
        notional = filters.get("NOTIONAL") or filters["MIN_NOTIONAL"]
        return Filters(price["tickSize"], size["stepSize"], notional.get("minNotional", notional.get("notional")),
                       size["minQty"], size["maxQty"], price["minPrice"], price["maxPrice"],
                       market.get("stepSize", 0), market.get("minQty", 0), market.get("maxQty", 0))
    if op in {"new", "query", "cancel"}:
        return _update(raw, inst)
    if op in {"open", "trades", "income"}:
        if not isinstance(raw, list):
            raise Discrepancy("expected list")
        if op == "income":
            return [_funding(r, inst) for r in raw]
        return [_update(r, inst) if op == "open" else _fill(r, inst, spot) for r in raw]
    if op == "account":
        if spot:
            base, = [row for row in raw["balances"] if row["asset"] == inst.symbol[:-4]]
            quote, = [row for row in raw["balances"] if row["asset"] == "USDT"]
            free, locked = decimal(base["free"], places=18), decimal(base["locked"], places=18)
            cash, frozen = decimal(quote["free"], places=18), decimal(quote["locked"], places=18)
            if free < 0 or locked < 0 or frozen < 0:
                raise Discrepancy("invalid spot balance")
            with localcontext(prec=80):
                return SpotBalance(free + locked, cash + frozen, free, cash)
        position, = [p for p in raw["positions"] if p["symbol"] == inst.symbol]
        wallet, = [a for a in raw["assets"] if a["asset"] == "USDT"]
        if position["positionSide"] != "BOTH":
            raise Discrepancy("hedge mode unsupported")
        return decimal(position["positionAmt"]), decimal(wallet["walletBalance"])
    if op not in {"renew", "cancel_all"}:
        raise ValueError("unsupported operation")
    # DELETE-all acknowledgement is not evidence of cancellation. Always query.
