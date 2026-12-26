"""Exact unit conversion and last-mile checks, independent of strategy and hardware."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

from tickforge.exchange.fees import MAX_COMMISSION_BPS
from tickforge.protocol.wire import (
    ACT_NEW_ASK, ACT_NEW_BID, ACT_QUOTE_BOTH, MSG_BOOK_DELTA, MSG_BOOK_SNAPSHOT_L1,
    SIDE_ASK, SIDE_BID, OrderMsg, TickMsg,
)
from tickforge.risk.guard import RiskLimits

from .model import Discrepancy, Kind, Ledger, Order

DAY_NS = 86_400_000_000_000


class RiskRejected(Exception):
    pass


def decimal(value, *, places: int = 12) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or not -places <= result.as_tuple().exponent <= 12 or result.copy_abs() >= 10**15:
        raise ValueError("invalid decimal")
    return result


def units(value: Decimal, unit: Decimal) -> int:
    n = value / unit
    if n != int(n) or not 0 <= n <= 0xFFFFFFFF:
        raise Discrepancy("not exactly representable on the wire")
    return int(n)


@dataclass(frozen=True)
class Instrument:
    symbol: str = "BTCUSDT"
    symbol_id: int = 1
    tick: Decimal = Decimal("0.1")
    lot: Decimal = Decimal("0.001")

    def __post_init__(self) -> None:
        if (type(self.symbol) is not str or not re.fullmatch("[A-Z0-9]{1,12}USDT", self.symbol)
                or type(self.symbol_id) is not int or not 0 <= self.symbol_id <= 65535):
            raise ValueError("invalid USDT instrument")
        for name in ("tick", "lot"):
            value = decimal(getattr(self, name))
            if value <= 0:
                raise ValueError("invalid wire unit")
            object.__setattr__(self, name, value)

    @property
    def scale(self) -> Decimal:
        return self.tick * self.lot


@dataclass(frozen=True)
class Filters:
    tick: Decimal
    step: Decimal
    min_notional: Decimal
    min_qty: Decimal = Decimal(0)
    max_qty: Decimal = Decimal(0)
    min_price: Decimal = Decimal(0)
    max_price: Decimal = Decimal(0)
    market_step: Decimal = Decimal(0)
    market_min: Decimal = Decimal(0)
    market_max: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            value = decimal(value)
            if value < 0 or (not value and name in {"tick", "step"}):
                raise ValueError("invalid venue filter")
            object.__setattr__(self, name, value)

    def normalize(self, instrument: Instrument, cid: str, buy: bool, price: int, qty: int,
                  kind: Kind, now: int) -> Order:
        # Do not cross further, enlarge, or round up to satisfy a minimum.
        px = Decimal(price) * instrument.tick
        size = Decimal(qty) * instrument.lot
        px = (px / self.tick).to_integral_value(rounding=ROUND_FLOOR if buy else ROUND_CEILING) * self.tick
        size = (size / self.step).to_integral_value(rounding=ROUND_FLOOR) * self.step
        if kind == Kind.MARKET and self.market_step:
            size = (size / self.market_step).to_integral_value(rounding=ROUND_FLOOR) * self.market_step
        if (not px or not size or size % self.step or size < self.min_qty or px < self.min_price
                or (self.max_qty and size > self.max_qty) or (self.max_price and px > self.max_price)
                or (kind == Kind.MARKET and (size < self.market_min
                                             or (self.market_max and size > self.market_max)))
                or px * size < self.min_notional):
            raise RiskRejected("venue_filters")
        try:
            return Order(cid, buy, units(px, instrument.tick), units(size, instrument.lot), kind, now)
        except Discrepancy:
            raise RiskRejected("incompatible_grids") from None


@dataclass(frozen=True)
class Limits:
    max_order_lots: int = 20
    max_position_lots: int = 100
    max_notional: Decimal = Decimal(10_000)
    daily_loss: Decimal = Decimal(100)
    collar_ticks: int = 50
    max_orders: int = 10
    window_ns: int = 1_000_000_000
    stale_ns: int = 2_000_000_000

    def __post_init__(self) -> None:
        hard = RiskLimits()
        for name, value in vars(self).items():
            if name in {"max_notional", "daily_loss"}:
                value = decimal(value)
                object.__setattr__(self, name, value)
            elif type(value) is not int:
                raise ValueError("limits require integers")
            if value <= 0:
                raise ValueError("limits must be positive")
        if (self.max_order_lots > hard.max_order_qty or self.max_position_lots > hard.max_net_pos
                or self.collar_ticks > hard.price_collar_ticks):
            raise ValueError("cannot loosen hard risk limits")


class Risk:
    def __init__(self, instrument: Instrument, limits: Limits, ledger: Ledger):
        self.instrument, self.limits, self.ledger = instrument, limits, ledger
        self.bid = self.ask = self.bid_ns = self.ask_ns = 0

    def observe(self, tick: TickMsg, now: int) -> None:
        if tick.symbol_id != self.instrument.symbol_id or tick.ts_ns > now or tick.side not in (SIDE_BID, SIDE_ASK):
            raise RiskRejected("market_identity_or_time")
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1:
            if tick.ts_ns < max(self.bid_ns, self.ask_ns):
                raise RiskRejected("market_regression")
            self.bid, self.ask = tick.bid_px, tick.ask_px
            self.bid_ns = self.ask_ns = tick.ts_ns
        elif tick.msg_type == MSG_BOOK_DELTA and tick.level_idx == 0:
            if tick.side == SIDE_BID and tick.ts_ns >= self.bid_ns:
                self.bid, self.bid_ns = tick.bid_px, tick.ts_ns
            elif tick.side != SIDE_BID and tick.ts_ns >= self.ask_ns:
                self.ask, self.ask_ns = tick.bid_px, tick.ts_ns

    def fresh(self, now: int) -> bool:
        return (0 < self.bid < self.ask and max(self.bid_ns, self.ask_ns) <= now
                and now - min(self.bid_ns, self.ask_ns) <= self.limits.stale_ns)

    @property
    def mid(self) -> int:
        return (self.bid + self.ask) // 2

    def equity(self) -> Decimal:
        ledger = self.ledger
        with localcontext(prec=80):
            mark = Decimal(self.bid + self.ask) * self.instrument.tick / 2
            cash = ledger.cash_ticks * self.instrument.scale
            return cash + ledger.traded_base(self.instrument.lot) * mark - ledger.fees + ledger.funding_total

    def day_loss(self) -> Decimal:
        with localcontext(prec=80):
            return self.ledger.day_equity - self.equity()

    def loss_breached(self) -> bool:
        return (self.ledger.day >= 0 and self.bid > 0 and self.ask > self.bid
                and self.day_loss() >= self.limits.daily_loss)

    def crosses(self, buy: bool, price: int) -> bool:
        return price >= self.ask if buy else price <= self.bid

    def translate(self, message: OrderMsg, command: str, kind: Kind | None,
                  filters: Filters, now: int) -> dict[bool, Order]:
        if not self.fresh(now):
            raise RiskRejected("stale_market")
        both = message.action == ACT_QUOTE_BOTH
        if both and (message.bid_px >= message.ask_px or kind not in (Kind.POST_ONLY, None)):
            raise RiskRejected("invalid_quote")
        out = {}
        for buy, px, qty, action in (
            (True, message.bid_px, message.bid_qty, ACT_NEW_BID),
            (False, message.ask_px, message.ask_qty, ACT_NEW_ASK),
        ):
            if not both and message.action != action:
                continue
            if not 0 < qty <= self.limits.max_order_lots or not px:
                raise RiskRejected("order_size_or_price")
            # A marketable single-side paper order takes immediately and never rests.
            style = kind or (Kind.POST_ONLY if both else Kind.IOC if self.crosses(buy, px) else Kind.LIMIT)
            if style == Kind.MARKET:
                px = self.ask if buy else self.bid
            out[buy] = filters.normalize(self.instrument, command + ("B" if buy else "S"),
                                         buy, px, qty, style, now)
            if self.ledger.spot and not buy and out[buy].qty != qty:
                raise RiskRejected("sell_grid_reduction")
        return out

    def _at_risk_base(self, order: Order) -> Decimal:
        # Stress prospective spot sells at the accepted fee ceiling, not a
        # predicted account rate. A fee on a buy can only decrease its long risk.
        amount = order.remaining * self.instrument.lot
        if self.ledger.spot and not order.buy:
            amount += amount * MAX_COMMISSION_BPS / 10_000
        return amount

    def position_ok(self, exposure: list[Order]) -> bool:
        with localcontext(prec=80):
            lot = self.instrument.lot
            wire = self.ledger.position * lot
            net = self.ledger.traded_base(lot)
            long = max(wire, net) + sum(self._at_risk_base(item) for item in exposure if item.buy)
            short = min(wire, net) - sum(self._at_risk_base(item) for item in exposure if not item.buy)
            return max(abs(long), abs(short)) <= self.limits.max_position_lots * lot

    def _check_exposure(self, order: Order, active: list[Order], free_base: Decimal | None) -> None:
        lot, ledger = self.instrument.lot, self.ledger
        with localcontext(prec=80):
            if ledger.spot and not order.buy:
                # Existing sell locks reduce both values; take the smaller cap,
                # don't subtract them twice. Unexecuted buys never finance a sell.
                reserved = sum(item.remaining for item in active if not item.buy) * lot
                available = ledger.base_holdings(lot) - reserved
                if free_base is not None:
                    available = min(available, free_base)
                if order.qty * lot > available:
                    raise RiskRejected("insufficient_free_base")
            exposure = [*active, order]
            if not self.position_ok(exposure):
                raise RiskRejected("worst_position")
            gross = max(abs(ledger.position * lot), abs(ledger.traded_base(lot))) * self.ask
            for item in exposure:
                worst = self.mid + self.limits.collar_ticks if item.kind == Kind.MARKET else item.price
                gross += self._at_risk_base(item) * max(self.ask, worst)
            if gross * self.instrument.tick > self.limits.max_notional:
                raise RiskRejected("gross_notional")

    def check(self, order: Order, now: int, *, killed: bool, free_base: Decimal | None = None) -> None:
        """Run after every blocking operation, for *each* leg, immediately before dispatch."""
        lim, ledger = self.limits, self.ledger
        if killed:
            raise RiskRejected("kill_switch")
        if not self.fresh(now) or ledger.day != now // DAY_NS:
            raise RiskRejected("stale_market")
        if self.loss_breached():
            raise RiskRejected("daily_loss")
        if not 0 < order.qty <= lim.max_order_lots:
            raise RiskRejected("order_size")
        if abs(order.price - self.mid) > lim.collar_ticks:
            raise RiskRejected("price_collar")
        if order.kind == Kind.MARKET and abs((self.ask if order.buy else self.bid) - self.mid) > lim.collar_ticks:
            raise RiskRejected("market_collar")
        if order.kind == Kind.POST_ONLY and self.crosses(order.buy, order.price):
            raise RiskRejected("post_only_cross")
        # The current pending-new may already be durable. Count it exactly once.
        active = [item for item in ledger.active() if item.client_id != order.client_id]
        if any(item.unresolved for item in active):
            raise RiskRejected("unresolved_order")
        if any(item.buy != order.buy and (order.price >= item.price if order.buy else order.price <= item.price)
               for item in active):
            raise RiskRejected("self_cross")
        self._check_exposure(order, active, free_base)
        if ledger.recent_orders(now - lim.window_ns, order.client_id) >= lim.max_orders:
            raise RiskRejected("order_rate")
