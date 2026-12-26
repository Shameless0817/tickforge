"""Venue-independent order state. Quantities and prices here are *wire* lots and ticks."""

from __future__ import annotations

from bisect import bisect_left, insort
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, localcontext
from enum import StrEnum

from tickforge.protocol.wire import MSG_FILL_REPORT, SIDE_ASK, SIDE_BID, VENUE_BINANCE, TickMsg


class Discrepancy(Exception):
    """An observation cannot be explained by a journalled order."""


class CommissionError(Discrepancy):
    """Non-retryable, with no venue-provided text or identifiers."""


class UnsupportedCommissionAsset(CommissionError):
    """The commission cannot be accounted for in this instrument."""


@dataclass(frozen=True)
class SpotBalance:
    base: Decimal  # free + locked
    quote: Decimal
    free_base: Decimal
    free_quote: Decimal


@dataclass(frozen=True)
class BalanceUpdate:
    """Absolute stream update. Missing assets are unchanged, never zero."""

    time_ms: int
    base: Decimal | None = None
    quote: Decimal | None = None
    free_base: Decimal | None = None
    free_quote: Decimal | None = None


class State(StrEnum):
    PENDING_NEW = "pending-new"
    LIVE = "live"
    PARTIAL = "partially-filled"
    PENDING_CANCEL = "pending-cancel"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


TERMINAL = {State.FILLED, State.CANCELLED, State.REJECTED, State.EXPIRED}


class Kind(StrEnum):
    LIMIT = "limit"
    POST_ONLY = "post-only"
    IOC = "ioc"
    MARKET = "market"


@dataclass(frozen=True)
class Funding:
    transaction_id: int
    time_ms: int
    amount: str  # Signed USDT; never a position-changing fill.


@dataclass(frozen=True)
class Fill:
    trade_id: int
    exchange_id: int
    buy: bool
    price: int
    qty: int
    time_ms: int
    fee: str = "0"  # Exact decimal strings in quote currency; no float in the WAL.
    realized: str = "0"
    base_fee: Decimal = Decimal(0)

    def record(self) -> dict:
        return {**asdict(self), "base_fee": str(self.base_fee)}

    @classmethod
    def from_record(cls, data: dict) -> Fill:
        # Legacy v1 fills could only contain a USDT fee. Do not reinterpret it.
        return cls(**{**data, "base_fee": Decimal(data.get("base_fee", "0"))})

    def tick(self, symbol_id: int, number: int) -> TickMsg:
        # Both sides use bid_px/bid_qty, just like StreamingPaperBroker and the RTL.
        return TickMsg(
            ts_ns=self.time_ms * 1_000_000, seq_num=2_000_000_000 + number,
            symbol_id=symbol_id, msg_type=MSG_FILL_REPORT, venue_id=VENUE_BINANCE,
            side=SIDE_BID if self.buy else SIDE_ASK, bid_px=self.price, bid_qty=self.qty,
        )


@dataclass(frozen=True)
class Update:
    client_id: str
    exchange_id: int
    state: State
    executed: int
    buy: bool
    price: int
    qty: int
    kind: Kind


@dataclass(frozen=True)
class Order:
    client_id: str
    buy: bool
    price: int  # Market orders store a risk reference, never sent as a limit.
    qty: int
    kind: Kind
    sent_ns: int
    state: State = State.PENDING_NEW
    exchange_id: int = 0
    filled: int = 0
    reported: int = 0
    needs_query: bool = False
    cancel_requested: bool = False

    @property
    def remaining(self) -> int:
        return self.qty - self.filled

    @property
    def unresolved(self) -> bool:
        return (self.needs_query or self.reported > self.filled
                or self.state in {State.UNKNOWN, State.PENDING_NEW, State.PENDING_CANCEL})

    @property
    def active(self) -> bool:
        return self.state not in TERMINAL or self.unresolved

    def cancelling(self) -> Order:
        if self.state in TERMINAL:
            return self
        return replace(self, state=State.PENDING_CANCEL, cancel_requested=True)

    def unknown(self) -> Order:
        # Only an explicit REST query can clear this bit, even if a WS fill follows.
        return replace(self, state=State.UNKNOWN, needs_query=True)

    def update(self, event: Update, *, queried: bool = False) -> Order:
        if (event.client_id != self.client_id or event.exchange_id <= 0
                or self.exchange_id not in (0, event.exchange_id)
                or (event.buy, event.qty, event.kind) != (self.buy, self.qty, self.kind)
                or (self.kind != Kind.MARKET and self.price != event.price)
                or not 0 <= event.executed <= self.qty):
            raise Discrepancy("order identity or terms")
        if ((event.state == State.FILLED) != (event.executed == self.qty)
                or (event.state == State.LIVE and event.executed)
                or (event.state == State.PARTIAL and not event.executed)):
            raise Discrepancy("status and cumulative execution disagree")
        if queried and event.executed < max(self.reported, self.filled):
            raise Discrepancy("exchange execution regressed")
        if queried and self.cancel_requested and event.state not in TERMINAL:
            raise Discrepancy("interrupted cancellation")
        state = event.state
        if self.state in TERMINAL:
            if queried and state != self.state:
                raise Discrepancy("terminal order changed")
            state = self.state
        elif not queried and self.state in {State.PENDING_CANCEL, State.UNKNOWN} and state not in TERMINAL:
            state = self.state
        elif (self.filled or self.reported) and state == State.LIVE:
            state = State.PARTIAL
        if state == State.REJECTED and (event.executed or self.filled):
            raise Discrepancy("rejected order traded")
        return replace(self, state=state, exchange_id=event.exchange_id,
                       reported=max(self.reported, event.executed),
                       needs_query=self.needs_query and not queried)

    def trade(self, fill: Fill) -> Order:
        if (self.exchange_id not in (0, fill.exchange_id) or fill.exchange_id <= 0
                or self.buy != fill.buy or not 0 < fill.qty <= self.remaining
                or fill.price <= 0 or self.state == State.REJECTED):
            raise Discrepancy("invalid fill")
        if self.kind != Kind.MARKET and (fill.price > self.price if self.buy else fill.price < self.price):
            raise Discrepancy("fill through limit")
        state = self.state
        if self.remaining == fill.qty:
            state = State.FILLED
        elif state in {State.PENDING_NEW, State.LIVE}:
            state = State.PARTIAL
        return replace(self, exchange_id=fill.exchange_id, state=state, filled=self.filled + fill.qty)


class Ledger:
    """Pure event reducer used for live commits, crash recovery and read-only status."""

    def __init__(self) -> None:
        self.scope: dict | None = None
        self.commands: dict[str, str] = {}
        self.orders: dict[str, Order] = {}
        self._active: dict[str, Order] = {}
        self._send_times: list[int] = []
        self.by_exchange: dict[int, str] = {}
        self.trades: dict[int, Fill] = {}
        self._trade_ids: list[int] = []
        self.trade_cursor = 0  # Exclusive high water from a successful REST comparison, not WS.
        self.baseline_base = self.baseline_quote = Decimal(0)
        self.baseline_captured = False
        self.funding: dict[int, Funding] = {}
        self.funding_total = Decimal(0)
        self.position = self.cash_ticks = 0
        self.fees = self.realized = Decimal(0)
        self.base_fees = Decimal(0)
        self.day = -1
        self.day_equity = Decimal(0)
        self.halt: str | None = None
        self.verified = False

    def active(self) -> list[Order]:
        return list(self._active.values())

    def _index_order(self, order: Order) -> None:
        cid = order.client_id
        previous = self.orders.get(cid)
        if previous is None or previous.sent_ns != order.sent_ns:
            if previous and previous.sent_ns:
                self._send_times.pop(bisect_left(self._send_times, previous.sent_ns))
            if order.sent_ns:
                insort(self._send_times, order.sent_ns)
        self.orders[cid] = order
        if order.active:
            self._active[cid] = order
        else:
            self._active.pop(cid, None)
        if order.exchange_id:
            self.by_exchange[order.exchange_id] = cid

    def recent_orders(self, since: int, exclude: str) -> int:
        count = len(self._send_times) - bisect_left(self._send_times, since + 1)
        current = self.orders.get(exclude)
        return count - int(bool(current and current.sent_ns and current.sent_ns > since))

    @property
    def spot(self) -> bool:
        return self.scope is not None and self.scope["venue"] == "spot"

    def traded_base(self, lot: Decimal) -> Decimal:
        """Economic exposure excluding opening funds; the wire position stays integral."""
        with localcontext(prec=80):
            return self.position * lot - self.base_fees

    def base_holdings(self, lot: Decimal) -> Decimal:
        with localcontext(prec=80):
            return self.baseline_base + self.traded_base(lot)

    def wallet(self, scale: Decimal) -> Decimal:
        with localcontext(prec=80):
            pnl = self.cash_ticks * scale if self.spot else self.realized + self.funding_total
            return self.baseline_quote + pnl - self.fees

    def spot_gauges(self) -> dict[str, Decimal]:
        if not self.spot:
            return {}
        lot = Decimal(self.scope["lot"])
        with localcontext(prec=80):
            held = self.base_holdings(lot)
            return {
                "base_balance": held, "base_fees": self.base_fees,
                "base_dust": held % lot, "traded_base": self.traded_base(lot),
            }

    def trade_ids_from(self, start: int) -> set[int]:
        # WS and backfilled trades can be out of order; index the suffix without
        # walking the entire in-memory history on every routine reconciliation.
        return set(self._trade_ids[bisect_left(self._trade_ids, start):])

    def check_id(self, cid: str, exchange_id: int) -> None:
        if exchange_id and self.by_exchange.get(exchange_id, cid) != cid:
            raise Discrepancy("exchange id reused")

    def check_fill(self, cid: str, fill: Fill) -> bool:
        self.check_id(cid, fill.exchange_id)
        if cid not in self.orders:
            raise Discrepancy("unknown order")
        if fill.trade_id in self.trades:
            if self.trades[fill.trade_id] != fill:
                old = self.trades[fill.trade_id]
                if (old.fee, old.base_fee) != (fill.fee, fill.base_fee):
                    raise CommissionError("commission changed for existing trade")
                raise Discrepancy("conflicting duplicate trade")
            return False
        if not fill.base_fee.is_finite() or fill.base_fee < 0 or (fill.base_fee and (not self.spot or Decimal(fill.fee))):
            raise CommissionError("invalid base commission")
        self.orders[cid].trade(fill)  # Validate before committing the fill record.
        return True

    def check_funding(self, item: Funding) -> bool:
        previous = self.funding.get(item.transaction_id)
        if previous is not None and item != previous:
            raise Discrepancy("conflicting funding transaction")
        return previous is None

    def apply(self, record: dict) -> None:
        match record["event"]:
            case "scope":
                if self.scope is not None:
                    raise Discrepancy("second scope")
                self.scope = record["scope"]
                # Only fills affect traded position and mark-to-market risk. The
                # operator's opening balances are reconciliation offsets, not trades.
                self.baseline_base = Decimal(self.scope["lot"]) * self.scope["base_lots"]
                self.baseline_quote = Decimal(self.scope["quote"])
            case "baseline":
                if (self.baseline_captured or self.scope["venue"] != "spot" or self.orders
                        or self.commands or self.trades or self.halt or self.day >= 0):
                    raise Discrepancy("cannot rebaseline an active ledger")
                self.baseline_base = Decimal(record["base"])
                self.baseline_quote = Decimal(record["quote"])
                self.baseline_captured = True
            case "command":
                self.commands[record["id"]] = record["digest"]
            case "order":
                data = record["order"]
                order = Order(**{**data, "state": State(data["state"]), "kind": Kind(data["kind"])})
                self.check_id(order.client_id, order.exchange_id)
                self._index_order(order)
            case "fill":
                cid, fill = record["id"], Fill.from_record(record["fill"])
                if not self.check_fill(cid, fill):
                    return
                self._index_order(self.orders[cid].trade(fill))
                self.trades[fill.trade_id] = fill
                insort(self._trade_ids, fill.trade_id)
                signed = fill.qty if fill.buy else -fill.qty
                self.position += signed
                self.cash_ticks -= signed * fill.price
                with localcontext(prec=80):
                    self.fees += Decimal(fill.fee)
                    self.base_fees += fill.base_fee
                self.realized += Decimal(fill.realized)
            case "trade-cursor":
                cursor = record["next_id"]
                if cursor <= self.trade_cursor or cursor - 1 not in self.trades:
                    raise Discrepancy("invalid trade cursor")
                self.trade_cursor = cursor
            case "funding":
                item = Funding(**record["item"])
                if self.scope["venue"] != "futures":
                    raise Discrepancy("spot cannot receive funding")
                if self.check_funding(item):
                    self.funding[item.transaction_id] = item
                    self.funding_total += Decimal(item.amount)
            case "day":
                self.day, self.day_equity = record["day"], Decimal(record["equity"])
            case "halt":
                self.halt, self.verified = record["reason"], False
            case "zero-open":
                self.verified = True
            case "clear":
                self.halt, self.verified = None, False
            case _:
                raise Discrepancy("unsupported record")

    def status(self) -> dict:
        return {
            "scope": self.scope, "halt": self.halt, "zero_open_verified": self.verified,
            "position_lots": self.position, "trades": len(self.trades),
            "trade_cursor": self.trade_cursor, "funding_usdt": str(self.funding_total),
            "baseline_base": str(self.baseline_base), "baseline_quote": str(self.baseline_quote),
            "baseline_captured": self.baseline_captured,
            **{name: str(value) for name, value in self.spot_gauges().items()},
            "active": {order.client_id: order.state for order in self.active()},
        }
