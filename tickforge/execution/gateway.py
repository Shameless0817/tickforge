"""Single-symbol execution coordinator. One writer and one in-flight REST operation."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

from tickforge.exchange.simulator import StrategyProtocol
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL, ACT_NEW_ASK, ACT_NEW_BID, ACT_NO_ACTION, ACT_QUOTE_BOTH,
    MSG_BOOK_DELTA, MSG_BOOK_SNAPSHOT_L1, MSG_TRADE, OrderMsg, TickMsg,
)
from tickforge.risk.guard import HardRiskGuard

from .balances import Balances
from .binance import btc_filters, default_instrument, origins
from .journal import Journal, request_kill
from .model import BalanceUpdate, CommissionError, Discrepancy, Fill, Kind, Order, State, UnsupportedCommissionAsset, Update
from .risk import DAY_NS, Filters, Instrument, Limits, Risk, RiskRejected, decimal
from .telemetry import Telemetry
from .transport import BinanceTestnet, Rejected, RequestBudget, VenueError

TRADE_OVERLAP = 32  # Numeric symbol trade IDs, not necessarily 32 account trades.


class Gateway:
    def __init_subclass__(cls, **kwargs):
        raise TypeError("compose a strategy with Gateway; do not subclass the dispatch boundary")

    def __init__(
        self, state_dir: Path, *, venue: str = "spot", instrument: Instrument | None = None,
        testnet: bool = False, local_ports: tuple[int, int] | None = None,
        initial_quote: Decimal = Decimal(0), initial_base_lots: int = 0,
        capture_baseline: bool = False,
        limits: Limits = Limits(), dry_filters: Filters | None = None,
        strategy: StrategyProtocol | None = None, on_alert: Callable[[str], None] | None = None,
        timeout: float = 3, recv_window: int = 5000, weight_limit: int = 600,
        reconcile_seconds: float = 30, keepalive_seconds: float = 20 * 60,
        settle_seconds: float = 0.5, max_reconcile_delay: float = 65, clock=time,
    ) -> None:
        origins(venue, local_ports)
        if instrument is None:
            instrument = default_instrument(venue)
        if (type(testnet) is not bool or type(instrument) is not Instrument or type(limits) is not Limits
                or not 0 < reconcile_seconds <= 300 or not 0 < keepalive_seconds <= 1800
                or not 0 < settle_seconds <= 10 or not 0 < max_reconcile_delay <= 300
                or type(initial_base_lots) is not int or initial_base_lots < 0 or type(capture_baseline) is not bool
                or (venue == "futures" and initial_base_lots) or (testnet and dry_filters is not None)):
            raise ValueError("invalid gateway settings")
        initial_quote = decimal(initial_quote)
        if initial_quote < 0:
            raise ValueError("invalid starting wallet")
        if capture_baseline and (not testnet or venue != "spot" or initial_base_lots or initial_quote):
            raise ValueError("baseline capture requires spot testnet and no manual balances")
        self._capture_baseline = capture_baseline
        self.clock = clock
        self.instrument, self.strategy = instrument, strategy
        self.client = (BinanceTestnet(venue, instrument, testnet=testnet, local_ports=local_ports,
                                       timeout=timeout, recv_window=recv_window, weight_limit=weight_limit, clock=clock)
                       if testnet else None)
        defaults = btc_filters(venue)
        self.filters = dry_filters or (defaults if instrument.symbol == "BTCUSDT"
                                       else Filters(instrument.tick, instrument.lot, defaults.min_notional))
        scope = {
            "mode": "testnet" if testnet else "dry-run", "mock": local_ports is not None,
            "venue": venue, "symbol": instrument.symbol, "symbol_id": instrument.symbol_id,
            "tick": str(instrument.tick), "lot": str(instrument.lot),
            "base_lots": initial_base_lots, "quote": str(initial_quote),
        }
        self._identity = json.dumps(scope, sort_keys=True).encode()
        self.telemetry = Telemetry(on_alert)
        self._lock = threading.RLock()
        self._kill = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = self._started = False
        self._reconcile_seconds, self._keepalive_seconds = reconcile_seconds, keepalive_seconds
        self._settle_seconds, self._max_delay = settle_seconds, max_reconcile_delay
        self._deferred_since: float | None = None
        self._urgent = self._reconnect = self._budget_warned = False
        self._verified_here = False
        self._last_check = self._last_ping = self._last_sync = 0.0
        self.journal = Journal(Path(state_dir), scope)
        self.ledger = self.journal.ledger
        self.balances = Balances(self.ledger, instrument)
        self.risk = Risk(instrument, limits, self.ledger)
        self.guard = HardRiskGuard(kill_switch=self.killed)
        try:
            self._protect()
            if strategy is not None:
                strategy.reset()
            for number, fill in enumerate(self.ledger.trades.values(), 1):
                self._deliver(fill, number)
        except BaseException:
            self.journal.close()
            raise

    @property
    def killed(self) -> bool:
        if self._kill.is_set() or self.ledger.halt is not None or self.journal.failed:
            return True
        try:
            (self.journal.directory / "KILL").lstat()
        except FileNotFoundError:
            return False
        except OSError:
            pass  # An unreadable switch is not permission to trade.
        return True

    def _deliver(self, fill: Fill, number: int) -> None:
        tick = fill.tick(self.instrument.symbol_id, number)
        self.guard.snoop_tick(tick)
        if self.strategy is not None:
            self.strategy.on_tick(tick)  # As in paper mode, ignore orders returned on fills.

    def _fill(self, cid: str, fill: Fill) -> None:
        if self.ledger.check_fill(cid, fill):
            self.journal.append("fill", id=cid, fill=fill.record())
            self._deliver(fill, len(self.ledger.trades))
            self.telemetry.count("fills_total")
            self.telemetry.event("fill", client_id=cid, trade_id=fill.trade_id,
                                 qty=fill.qty, price=fill.price, buy=fill.buy,
                                 base_fee=str(fill.base_fee), quote_fee=fill.fee)

    def _save(self, order: Order) -> None:
        self.ledger.check_id(order.client_id, order.exchange_id)
        if order != self.ledger.orders.get(order.client_id):
            self.journal.append("order", order=asdict(order))
            self.telemetry.event("order", **asdict(order), dry_run=self.client is None)

    def _update(self, event: Update, *, queried: bool = False) -> None:
        order = self.ledger.orders.get(event.client_id)
        if order is None:
            raise Discrepancy("foreign order")
        if event.state == State.CANCELLED and not order.cancel_requested:
            raise Discrepancy("unrequested cancellation")
        self._save(order.update(event, queried=queried))

    def _protect(self, planned: tuple[Order, ...] = ()) -> int:
        """Reserve a complete stop, including the next page before a fill can create it."""
        live = self.ledger.active()
        maximum = len(self.ledger.trades) + sum(order.remaining for order in (*live, *planned))
        if self.client:
            self.client.protect(maximum, len(live))
        return maximum

    def _sync(self, priority: str = "ordinary") -> None:
        if self.client and (not self.client.time_synced or self.clock.monotonic() - self._last_sync >= 60):
            self.client.sync_time(priority=priority)
            self._last_sync = self.clock.monotonic()

    def _compare_account(self, *, opening: bool, priority: str) -> None:
        client, ledger = self.client, self.ledger
        stamp = client.server_ms()
        account = client.request("account", priority=priority)
        if client.venue == "spot":
            position, wallet = account.base, account.quote
            # Called only AFTER checking open orders and the entire trade history
            # on first start. A repeated capture flag never replaces a committed offset.
            if opening and self.journal.count == 1:
                if self._capture_baseline:
                    if (position < 0 or wallet < 0 or client.request("open") or any(client.trades())
                            or client.request("account") != account):
                        raise Discrepancy("unstable or non-empty opening account")
                elif (position, wallet) != (ledger.baseline_base, ledger.baseline_quote):
                    raise Discrepancy("opening balances not confirmed")
                self.journal.append("baseline", base=str(position), quote=str(wallet),
                                    source="operator-confirmed" if self._capture_baseline else "configured")
                self.telemetry.event("spot_baseline", base=str(position), quote=str(wallet))
        else:
            position, wallet = account
            for item in client.funding(priority=priority):
                if ledger.check_funding(item):
                    self.journal.append("funding", item=asdict(item))
                    self.telemetry.event("funding", transaction_id=item.transaction_id, amount=item.amount)
        expected_base = ledger.base_holdings(self.instrument.lot)
        if position != expected_base or wallet != ledger.wallet(self.instrument.scale):
            raise Discrepancy("position or wallet differs")
        self.balances.seed(account, stamp)

    def _compare(self, *, require_empty: bool = False, full: bool = False, opening: bool = False,
                 priority: str = "ordinary") -> None:
        """Only import exact trades linked to a previously committed client order."""
        client, ledger = self.client, self.ledger
        next_id = ledger.trade_cursor
        if client:
            maximum = self._protect()
            if priority != "stop":
                cost = client.comparison_weight(maximum, len(ledger.active()))
                if not client.time_synced or self.clock.monotonic() - self._last_sync >= 60:
                    cost += client.cost("time")
                if require_empty:
                    cost += client.cost("open")
                client.require(cost, priority=priority)
            self._sync(priority)
            opened = client.request("open", priority=priority)
            remote = {item.client_id: item for item in opened}
            if len(remote) != len(opened) or remote.keys() - ledger.orders.keys():
                raise Discrepancy("duplicate or foreign open order")
            for order in ledger.active():
                cid = order.client_id
                # Recovery from a crash immediately before/after send is ambiguous too.
                if order.state == State.PENDING_NEW:
                    # We also lost the precise dispatch time; reserve a full rate window.
                    self._save(replace(order.unknown(), sent_ns=self.clock.time_ns()))
                elif order.state == State.PENDING_CANCEL:
                    self._save(order.unknown())
                if order.unresolved or cid not in remote:
                    self._update(client.request("query", cid, priority=priority), queried=True)
                else:
                    self._update(remote[cid], queried=True)
            start = 0 if full else max(0, ledger.trade_cursor - TRADE_OVERLAP)
            seen = set()
            for fill in client.trades(start, priority=priority):
                cid = ledger.by_exchange.get(fill.exchange_id)
                if cid is None:
                    raise Discrepancy("foreign trade")
                self._fill(cid, fill)
                seen.add(fill.trade_id)
                next_id = max(next_id, fill.trade_id + 1)
            if seen != ledger.trade_ids_from(start):
                raise Discrepancy("incomplete trade history")
            if remote.keys() != {o.client_id for o in ledger.active()}:
                raise Discrepancy("open orders differ")
            for item in opened:
                order = ledger.orders[item.client_id]
                if order.update(item, queried=True) != order or item.executed != order.filled:
                    raise Discrepancy("open terms differ")
            if any(o.unresolved or o.reported != o.filled for o in ledger.orders.values()):
                raise Discrepancy("unresolved executions")
            self._compare_account(opening=opening, priority=priority)
            if require_empty and client.request("open", priority=priority):
                raise Discrepancy("order appeared during cancellation")
        else:
            for order in ledger.active():
                if order.state == State.PENDING_CANCEL:
                    self._save(replace(order, state=State.CANCELLED))
        if require_empty and ledger.active():
            raise Discrepancy("cancel not confirmed")
        if self.guard.net_pos != ledger.position or not self.risk.position_ok([]):
            raise Discrepancy("position limit or guard mismatch")
        if next_id > ledger.trade_cursor:
            # Advance only after all pages, order terms, balances and risk agree.
            self.journal.append("trade-cursor", next_id=next_id)
        self._last_check = self.clock.monotonic()
        if self._deferred_since is not None:
            self._budget_warned = False
        self._deferred_since = None
        self._urgent = self._reconnect
        self._protect()
        self.telemetry.count("reconciliations_total")
        self.telemetry.event("reconciled", position=ledger.position, active=len(ledger.active()), full=full)

    def _budget_notice(self) -> None:
        if not self._budget_warned:
            self._budget_warned = True
            self.telemetry.alert("request_budget")

    def _defer(self, due: float) -> None:
        if self._deferred_since is None:
            self._deferred_since = due
            self.telemetry.count("reconciliations_deferred_total")
        self._budget_notice()
        self._overdue()

    def _overdue(self) -> bool:
        if self._deferred_since is None or self.clock.monotonic() - self._deferred_since < self._max_delay:
            return False
        self._halt("reconciliation_overdue")
        return True

    def _recover(self, *, priority: str = "ordinary") -> None:
        """Coalesce outstanding gap/unknown/imbalance checks; freeze dispatch until resolved."""
        self._urgent = True
        try:
            if self._reconnect:
                self._connect()
                self._reconnect = False
            self._compare(full=True, priority=priority)
        except RequestBudget:
            self._defer(self.clock.monotonic())

    def reconcile(self, *, full: bool = False) -> bool:
        with self._lock:
            try:
                self._compare(require_empty=self.killed,
                              full=full or self._urgent or self._deferred_since is not None)
                self._check_loss()
                return True
            except RequestBudget:
                self._defer(self.clock.monotonic())
                return False
            except RiskRejected:
                return False
            except CommissionError as exc:
                self._commission_error(exc)
                return False
            except Exception:
                self._halt("reconciliation_failed")
                return False
            finally:
                self._heartbeat()

    def _commission_error(self, exc: CommissionError, *, latched: bool = False) -> None:
        # A failed cancel verification must not enter another cancel loop.
        alert = self.telemetry.alert if latched else self._halt
        if isinstance(exc, UnsupportedCommissionAsset):
            alert("unsupported_commission_asset")
        else:
            alert("invalid_commission")

    def _cancel_all(self) -> None:
        client = self.client
        stopping = self.killed
        priority = "stop" if stopping else "cancel"
        if client and not stopping:
            # Keep the final stop floor untouched even under repeated strategy cancels.
            client.require(client.cost("time") + client.cost("cancel_all") + client.cost("open")
                           + client.cost("query") * len(self.ledger.active()), priority=priority)
        for order in self.ledger.active():
            self._save(order.cancelling() if client else replace(order, state=State.CANCELLED))
        if client:
            self._sync(priority)
            uncertain = False
            try:
                client.request("cancel_all", priority=priority)
            except VenueError:
                # Even a failed DELETE can have taken effect. Never trust its response.
                uncertain = True
                for order in self.ledger.active():
                    self._save(order.unknown())
            if not stopping:
                if client.request("open", priority=priority):
                    raise Discrepancy("cancel not confirmed")
                for order in self.ledger.active():
                    self._update(client.request("query", order.client_id, priority=priority), queried=True)
                self._pump(wait=True)
                if uncertain or self.ledger.active():
                    self._recover(priority=priority)
                return
        self._compare(require_empty=True, full=stopping, priority=priority)

    def request_kill(self) -> None:
        # No gateway lock: a blocked POST cannot prevent a concurrent kill request.
        self._kill.set()
        try:
            request_kill(self.journal.directory)
        except OSError:
            # Still attempt the independent journal latch and emergency cancellation.
            self.telemetry.alert("kill_file_unavailable")

    def _halt(self, reason: str) -> bool:
        self._ready = False
        self.guard.kill_switch = True
        self.request_kill()
        self._verified_here = False
        try:
            self.journal.append("halt", reason=self.ledger.halt or reason)
            self._cancel_all()
            self.journal.append("zero-open")
            self._verified_here = True
        except Exception as exc:
            if isinstance(exc, CommissionError) and reason not in {"unsupported_commission_asset", "invalid_commission"}:
                self._commission_error(exc, latched=True)
            if self.journal.failed and self.client:
                # A failed disk must not disable best-effort emergency cancellation.
                try:
                    self._sync("stop")
                    self.client.request("cancel_all", priority="stop")
                    self.client.request("open", priority="stop")
                except Exception:
                    pass
            self.telemetry.alert("cancellation_unverified")
            self.telemetry.alert(reason)
            return False
        self.telemetry.alert(reason)
        return True

    def kill(self) -> bool:
        concurrent = not self._verified_here
        self.request_kill()
        with self._lock:
            if concurrent and self._verified_here and self.ledger.verified:
                return True  # Coalesce concurrent signal/API/in-flight shutdown.
            return self._halt("kill_switch")

    @property
    def zero_open_verified(self) -> bool:
        """This process stopped and the venue then confirmed no open order."""
        return self._verified_here

    def clear_kill(self) -> bool:
        """Only an explicit, offline operator action after an empty, exact comparison."""
        with self._lock:
            if self._started:
                raise ValueError("stop the gateway before clearing")
            if not self.killed:
                return True
            try:
                self._compare(require_empty=True, full=True)
            except Exception as exc:
                if isinstance(exc, CommissionError):
                    self._commission_error(exc, latched=True)
                self.telemetry.alert("clear_refused")
                return False
            self.journal.clear_latch()
            self._kill.clear()
            self._verified_here = False
            self.guard.kill_switch = False
            self.telemetry.event("kill_cleared")
            return True

    def _check_loss(self) -> None:
        if not self.killed and self.risk.loss_breached():
            self._halt("daily_loss")
            self._heartbeat()
            raise RiskRejected("daily_loss")

    def _connect(self) -> None:
        self._sync()
        self.client.connect_stream()
        self._last_ping = self.clock.monotonic()

    def start(self, *, background: bool = True) -> bool:
        with self._lock:
            if self._started:
                raise ValueError("already started")
            self._started = True
            if self.killed:
                self._halt("kill_switch")
                return False
            try:
                if self.client:
                    self._sync()
                    self.filters = self.client.request("info")
                    self._connect()  # Subscribe first; queued duplicates are harmless.
                self._compare(full=True, opening=True)
            except CommissionError as exc:
                self._commission_error(exc)
                return False
            except Exception:
                self._halt("startup_failed")
                return False
            self._ready = True
            if self.client and self.ledger.spot and self.ledger.baseline_base == 0:
                # exchangeInfo does not establish whether this account pays base fees.
                self.telemetry.alert("spot_base_buffer")
            self._heartbeat()
            if background:
                self._thread = threading.Thread(target=self._service, daemon=True, name="tickforge-gateway")
                self._thread.start()
            return True

    def _events(self, *, wait: bool) -> None:
        # Briefly collect frames racing a synchronous RESULT. A missing frame
        # starts a settlement timer; it is NOT a reason for an immediate REST read.
        deadline = time.monotonic() + min(0.025, self._settle_seconds) if wait else 0
        for _ in range(256):
            item = self.client.receive()
            if item is False:
                left = deadline - time.monotonic()
                if left <= 0 or not self.balances.unsettled(self.clock.monotonic()):
                    break
                item = self.client.receive(timeout=left)
                if item is False:
                    break
            if item is None or isinstance(item, BalanceUpdate):
                self.balances.observe(item)
            else:
                event, fill = item
                self._update(event)
                if fill is not None:
                    self._fill(event.client_id, fill)
            # A matched prefix clears its own timer even when another fill is queued.
            self.balances.unsettled(self.clock.monotonic())

    def _pump(self, *, wait: bool = False) -> None:
        now = self.clock.monotonic()
        if self._overdue():
            return
        if self.client and not self._reconnect:
            try:
                self._events(wait=wait)
                if now - self._last_ping >= self._keepalive_seconds:
                    self.client.keepalive()
                    self._last_ping = now
            except RequestBudget:
                self._defer(now)
            except VenueError:
                self.telemetry.alert("stream_gap")
                self._reconnect = self._urgent = True
        if self.killed:
            return
        due = self._last_check + self._reconcile_seconds
        if self.client and self.balances.unsettled(now) and not self._urgent:
            if now < min(self.balances.pending_since + self._settle_seconds, due + self._max_delay):
                return
            self._urgent = True
        if self._urgent:
            self._recover()
        elif self._deferred_since is not None or now >= due or (self.client and not self.client.time_synced):
            try:
                self._compare(full=True)
            except RequestBudget:
                self._defer(min(now, due))

    def _service(self) -> None:
        while not self._stop.wait(0.05):
            self.poll()

    def _heartbeat(self) -> None:
        ledger, risk = self.ledger, self.risk
        gauges = {"daily_loss_limit_usdt": risk.limits.daily_loss, **ledger.spot_gauges()}
        if self.client:
            gauges.update(request_weight_used=self.client.used, request_weight_limit=self.client.weight_limit,
                          emergency_reserve=self.client.budget.reserve,
                          balance_pending=int(self.balances.pending_since is not None),
                          reconciliation_deferred=int(self._deferred_since is not None))
        if min(risk.bid_ns, risk.ask_ns) > 0:
            gauges["market_age_seconds"] = (self.clock.time_ns() - min(risk.bid_ns, risk.ask_ns)) / 1e9
            if ledger.day >= 0:
                # Positive is a loss since the day's first mark, fees and funding included.
                gauges["day_loss_usdt"] = risk.day_loss()
        self.telemetry.heartbeat(ledger.position, len(ledger.active()), self.killed, gauges)

    def poll(self) -> None:
        with self._lock:
            now = self.clock.monotonic()
            try:
                if self.killed:
                    if not self.ledger.halt or (not self._verified_here and now - self._last_check >= self._reconcile_seconds):
                        self._last_check = now
                        self._halt("kill_switch")
                    return
                if not self._ready:
                    return
                self._pump()
                self._check_loss()
                if not self.killed and self.ledger.active() and not self.risk.fresh(self.clock.time_ns()):
                    self._halt("stale_market")
            except RiskRejected:
                pass  # Already latched by _check_loss.
            except CommissionError as exc:
                self._commission_error(exc)
            except Exception:
                self._halt("maintenance_failed")
            finally:
                self._heartbeat()

    def on_market_tick(self, tick: TickMsg) -> tuple[Order, ...]:
        with self._lock:
            now = self.clock.time_ns()
            if (tick.msg_type not in (MSG_BOOK_SNAPSHOT_L1, MSG_BOOK_DELTA, MSG_TRADE)
                    or tick != TickMsg.unpack(tick.pack())):
                raise RiskRejected("invalid_market_message")
            self.risk.observe(tick, now)
            self.guard.snoop_tick(tick)
            self._check_loss()
            if self.risk.fresh(now) and self.ledger.day < now // DAY_NS:
                try:
                    self.journal.append("day", day=now // DAY_NS, equity=str(self.risk.equity()))
                except OSError:
                    self._halt("journal_unavailable")
                    raise RiskRejected("journal_unavailable") from None
            if self.strategy is not None:
                order = self.strategy.on_tick(tick)
                if order is not None:
                    return self.submit(order)
            return ()

    def _cancel_one(self, order: Order) -> None:
        if not self.client:
            self._save(replace(order, state=State.CANCELLED))
            return
        self.client.require(self.client.cost("cancel"), priority="cancel")
        order = order.cancelling()
        self._save(order)
        try:
            self._update(self.client.request("cancel", order.client_id, priority="cancel"))
        except VenueError:
            self._save(order.unknown())
            self._recover(priority="cancel")
        else:
            self._pump(wait=True)
        if self._urgent:
            raise RequestBudget("request_budget")
        if self.ledger.orders[order.client_id].unresolved:
            raise RiskRejected("awaiting_execution")
        if self.ledger.orders[order.client_id].active:
            raise Discrepancy("replacement cancellation failed")

    def _place(self, order: Order, decision_ns: int) -> None:
        if self._urgent:
            raise RequestBudget("request_budget")
        free_base = None
        if self.client and self.ledger.spot and not order.buy and not self.killed:
            if not self.balances.matches() or self.balances.free_base is None:
                raise RiskRejected("balance_pending")
            free_base = self.balances.free_base
        order = replace(order, sent_ns=self.clock.time_ns())
        try:
            self.risk.check(order, order.sent_ns, killed=self.killed, free_base=free_base)
        except RiskRejected as exc:
            if str(exc) == "insufficient_free_base":
                # Retain the exact refused size and deterministic ID. No POST,
                # no downsize, no automatic retry if funds arrive later.
                self._save(replace(order, sent_ns=0, state=State.REJECTED))
            raise
        if not self.client:
            # Virtual resting exposure for subsequent risk checks; never invent a fill.
            state = State.EXPIRED if order.kind in (Kind.MARKET, Kind.IOC) else State.LIVE
            self._save(replace(order, state=state))
            self.telemetry.count("orders_total")
            return
        # A cancellation or recovery may have refreshed the reserve since the
        # command was planned. Reprice the remaining stop path for this leg.
        self._protect((order,))
        self.client.require(self.client.cost("new"), 1)
        self._save(order)  # Durable reservation BEFORE opening the order connection.
        sent = order_latency = 0

        def final_check() -> None:
            nonlocal order, sent, order_latency
            now = self.clock.time_ns()
            self.risk.check(order, now, killed=self.killed, free_base=free_base)
            # The reservation predates connect/TLS. Rate-limit from actual dispatch.
            order = replace(order, sent_ns=now)
            sent = time.monotonic_ns()
            order_latency = max(0, now - decision_ns)
            self.telemetry.latency("order", order_latency / 1e9)
            self.telemetry.count("orders_total")

        try:
            ack = self.client.request("new", order, before_send=final_check)
        except RequestBudget:
            self._save(replace(order, sent_ns=0, state=State.REJECTED))
            raise
        except RiskRejected:
            self._save(replace(order, state=State.REJECTED))
            raise
        except Rejected:
            self._save(replace(order, state=State.REJECTED))
            self.telemetry.alert("venue_rejected")
            return
        except VenueError:
            self._save(order.unknown())
            self.telemetry.alert("unknown_order")
            self._urgent = True
            self._pump()  # Include any concurrent gap in the mandatory query, never re-POST.
            return
        ack_latency = time.monotonic_ns() - sent
        self.telemetry.latency("ack", ack_latency / 1e9)
        self.telemetry.event("ack", client_id=order.client_id, order_latency_ns=order_latency,
                             ack_latency_ns=ack_latency)
        self._save(order.update(ack))
        self._pump(wait=True)
        if self._deferred_since is None:
            self._budget_warned = False

    def _execute(self, message: OrderMsg, kind: Kind | None) -> tuple[Order, ...]:
        if (message.symbol_id != self.instrument.symbol_id or message != OrderMsg.unpack(message.pack())
                or message.action not in {ACT_NO_ACTION, ACT_CANCEL_ALL, ACT_NEW_ASK, ACT_NEW_BID, ACT_QUOTE_BOTH}):
            raise RiskRejected("invalid_order_message")
        if message.action == ACT_NO_ACTION:
            return ()
        if message.action == ACT_CANCEL_ALL:
            self._cancel_all()  # Cancellation is never gated by strategy or risk.
            return ()
        if kind is not None and type(kind) is not Kind:
            raise RiskRejected("invalid_order_kind")
        key = hashlib.sha256(self._identity + message.pack()[:14]).hexdigest()[:28]
        command = "tf" + key
        digest = hashlib.sha256(message.pack() + (kind or "").encode()).hexdigest()[:32]

        def result():
            return tuple(self.ledger.orders[c] for c in (command + "B", command + "S") if c in self.ledger.orders)

        if command in self.ledger.commands:
            if self.ledger.commands[command] != digest:
                raise RiskRejected("conflicting_retry")
            return result()
        if not self._ready or self.killed:
            raise RiskRejected("not_ready")
        self.poll()
        if self.killed or message.risk_flags or self.guard.check_order(message).action == ACT_NO_ACTION:
            raise RiskRejected("hard_guard")
        if self._urgent:
            raise RequestBudget("request_budget")
        if any(o.unresolved for o in self.ledger.active()):
            raise RiskRejected("awaiting_execution")
        targets = self.risk.translate(message, command, kind, self.filters, self.clock.time_ns())
        # An unchanged quote keeps queue priority. A crossed QUOTE_BOTH leg leaves
        # its previous resting side alone. A single-sided order removes the opposite.
        skipped = {buy for buy, order in targets.items()
                   if message.action == ACT_QUOTE_BOTH and self.risk.crosses(buy, order.price)}
        cancellations = []
        for resting in self.ledger.active():
            desired = targets.get(resting.buy)
            if resting.buy in skipped:
                continue
            if (desired and desired.kind not in (Kind.MARKET, Kind.IOC)
                    and (desired.price, desired.qty) == (resting.price, resting.remaining)):
                skipped.add(resting.buy)
            else:
                cancellations.append(resting)
        planned = tuple(o for side, o in targets.items() if side not in skipped)
        if self.client and planned:
            # Refuse the whole decision before cancelling the old quotes or
            # journalling a POST. The transport rechecks each leg at admission.
            self._protect(planned)
            cost = len(planned) * self.client.cost("new") + len(cancellations) * self.client.cost("cancel")
            self.client.require(cost, len(planned))
        self.journal.append("command", id=command, digest=digest)
        for resting in cancellations:
            self._cancel_one(resting)
            self._check_loss()
        for buy, order in targets.items():
            if buy not in skipped:
                self._place(order, message.ts_ns)
                self._check_loss()
        return result()

    def submit(self, message: OrderMsg, *, kind: Kind | None = None) -> tuple[Order, ...]:
        with self._lock:
            try:
                return self._execute(message, kind)
            except RequestBudget:
                self._protect()
                self._budget_notice()
                self.telemetry.count("request_budget_rejections_total")
                self.telemetry.count("risk_rejections_total")
                self.telemetry.event("risk_rejection", reason="request_budget")
                raise RiskRejected("request_budget") from None
            except RiskRejected as exc:
                self.telemetry.count("risk_rejections_total")
                self.telemetry.event("risk_rejection", reason=str(exc))
                raise
            except CommissionError as exc:
                self._commission_error(exc)
                raise RiskRejected("execution_halted") from None
            except Exception:
                self._halt("execution_failed")
                raise RiskRejected("execution_halted") from None
            finally:
                if self.killed and not self.ledger.halt:
                    self._halt("kill_switch")
                self._heartbeat()

    def close(self) -> None:
        """Release local resources. Call kill() or CANCEL_ALL first for an orderly shutdown."""
        self._stop.set()
        if self._thread and self._thread != threading.current_thread():
            self._thread.join()
        with self._lock:
            self._ready = False
            if self.client:
                self.client.close_stream()
            self.telemetry.close()
            self.journal.close()

    def __enter__(self) -> Gateway:
        return self

    def __exit__(self, *args) -> None:
        self.close()
