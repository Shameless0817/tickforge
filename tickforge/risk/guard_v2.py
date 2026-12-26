"""Cycle and wire-accurate model of hardware/frozen_v2/hard_risk_guard_v2.sv."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, fields, replace
from pathlib import Path

import yaml

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
    ACT_NO_ACTION,
    ACT_QUOTE_BOTH,
    MSG_BOOK_DELTA,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    MSG_ORDER_DONE,
    MSG_TRADE,
    RISK_FEED_FAULT,
    RISK_KILL_SWITCH,
    RISK_LOSS_LIMIT,
    RISK_MAX_POS,
    RISK_MAX_QTY,
    RISK_PRICE_COLLAR,
    RISK_RATE_LIMIT,
    RISK_SELF_CROSS,
    SIDE_ASK,
    SIDE_BID,
    OrderMsg,
    TickMsg,
)
from tickforge.risk.guard import FrozenContractError, _sha256_file

_U32 = (1 << 32) - 1
_U64 = (1 << 64) - 1
_ACTIVE = (ACT_NEW_BID, ACT_NEW_ASK, ACT_QUOTE_BOTH)
PNL_LAG = 5  # snoop at E -> accumulator E+5 -> threshold latch E+6
_Column = int | tuple[int, ...] | list[int]


@dataclass(frozen=True, slots=True, init=False)
class RiskLimitsV2:
    """Immutable columns in ascending symbol order. Constructor scalars broadcast."""

    num_instruments: int
    max_order_qty: tuple[int, ...]
    max_net_pos: tuple[int, ...]
    price_collar_ticks: tuple[int, ...]
    max_orders_per_window: tuple[int, ...]
    rate_window_ns: tuple[int, ...]
    loss_limit_ticks: tuple[int, ...]
    stale_ns: tuple[int, ...]

    def __init__(
        self,
        num_instruments: int = 4,
        max_order_qty: _Column = 20,
        max_net_pos: _Column = 100,
        price_collar_ticks: _Column = 50,
        max_orders_per_window: _Column = 64,
        rate_window_ns: _Column = 1000,
        loss_limit_ticks: _Column = 1000,
        stale_ns: _Column = 1_000_000,
    ) -> None:
        if type(num_instruments) is not int or not 1 <= num_instruments <= 65535:
            raise ValueError("num_instruments must be an integer in [1, 65535]")
        object.__setattr__(self, "num_instruments", num_instruments)

        def column(name: str, values: _Column, high: int, low: int = 1) -> None:
            if type(values) is int:
                values = (values,) * num_instruments
            if not isinstance(values, (tuple, list)) or len(values) != num_instruments:
                raise ValueError(f"{name} must have {num_instruments} entries")
            for i, value in enumerate(values):
                if type(value) is not int or not low <= value <= high:
                    raise ValueError(f"{name}[{i}] must be an integer in [{low}, {high}]")
            object.__setattr__(self, name, tuple(values))

        column("max_order_qty", max_order_qty, _U32)
        column("max_net_pos", max_net_pos, _U32 >> 1)
        column("price_collar_ticks", price_collar_ticks, _U32, low=0)
        column("max_orders_per_window", max_orders_per_window, _U32)
        column("rate_window_ns", rate_window_ns, _U64)
        column("loss_limit_ticks", loss_limit_ticks, _U64 >> 1)
        column("stale_ns", stale_ns, _U64)

    @classmethod
    def from_yaml(cls, path: Path) -> RiskLimitsV2:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.pop("schema_version", None) != 2:
            raise ValueError("expected risk limits schema_version 2")
        if raw.keys() != {f.name for f in fields(cls)}:
            raise ValueError("unknown or missing v2 risk limit")
        for name, values in raw.items():
            if name != "num_instruments" and not isinstance(values, list):
                raise ValueError(f"{name} requires an explicit YAML list in symbol order")
        return cls(**raw)

    def rtl_parameters(self) -> dict[str, str]:
        """Sized SV literals for both tops. Rightmost (least significant) lane is symbol 1."""
        params = {"NUM_INSTRUMENTS": str(self.num_instruments)}
        for field in fields(self):
            if field.name == "num_instruments":
                continue
            bits = 64 if field.name in ("rate_window_ns", "loss_limit_ticks", "stale_ns") else 32
            values = getattr(self, field.name)
            packed = "".join(f"{v:0{bits // 4}x}" for v in reversed(values))
            params[field.name.upper()] = f"{bits * self.num_instruments}'h{packed}"
        return params

    def verilator_overrides(self) -> list[str]:
        return [f"-G{name}={value}" for name, value in self.rtl_parameters().items()]


@dataclass(slots=True)
class InstrumentState:
    net_pos: int = 0
    open_buy: int = 0
    open_sell: int = 0
    ref_mid: int = 0
    bid: int = 0
    ask: int = 0
    last_md_seq: int | None = None
    last_md_ns: int = 0
    last_exec_seq: int | None = None
    gap: bool = False
    fatal: bool = False
    pnl: int = 0
    marked: bool = False
    loss_latched: bool = False
    win_start_ts: int | None = None
    win_orders: int = 0
    pending_cancels: int = 0
    prev_loss: bool = False
    prev_alarm: bool = False

    def stale(self, now_ns: int, stale_ns: int) -> bool:
        return self.ref_mid == 0 or not 0 <= now_ns - self.last_md_ns < stale_ns

    def feed_fault(self, now_ns: int, stale_ns: int) -> bool:
        return self.gap or self.fatal or self.stale(now_ns, stale_ns)

    def expired(self, now_ns: int, window_ns: int) -> bool:
        return self.win_start_ts is None or now_ns >= self.win_start_ts + window_ns

    def saturate(self, value: int, bits: int) -> int:
        limit = 1 << (bits - 1)
        clamped = max(-limit, min(limit - 1, value))
        self.fatal |= clamped != value
        return clamped


@dataclass(frozen=True, slots=True)
class GuardCycle:
    """Input ready sampled at this edge; registered output and qualifier *after* it."""

    ready: bool
    output: OrderMsg | None
    automatic: bool


def _advances(seq: int, last: int | None) -> bool:
    return last is None or 0 < ((seq - last) & _U32) < (1 << 31)


def _valid_report(s: InstrumentState, t: TickMsg) -> bool:
    return (
        t.msg_type in (MSG_FILL_REPORT, MSG_ORDER_DONE)
        and t.side in (SIDE_BID, SIDE_ASK)
        and t.bid_qty != 0
        and _advances(t.seq_num, s.last_exec_seq)
    )


# Tag, signed unbounded delta, and whether this event established a mark.
_PnlEvent = tuple[InstrumentState, int, bool]


def _snoop(s: InstrumentState, t: TickMsg, now_ns: int) -> _PnlEvent | None:
    if _valid_report(s, t):
        s.last_exec_seq = t.seq_num
        if t.side == SIDE_BID:
            s.open_buy = max(0, s.open_buy - t.bid_qty)
            qty = t.bid_qty
        else:
            s.open_sell = max(0, s.open_sell - t.bid_qty)
            qty = -t.bid_qty
        if t.msg_type == MSG_FILL_REPORT:
            s.net_pos = s.saturate(s.net_pos + qty, 32)
            return s, qty * (s.ref_mid - t.bid_px) - t.fill_fee_ticks, False
        return None

    if t.msg_type not in (MSG_BOOK_SNAPSHOT_L1, MSG_BOOK_DELTA, MSG_TRADE):
        return None
    if not _advances(t.seq_num, s.last_md_seq):
        return None
    prev = s.last_md_seq
    s.last_md_seq = t.seq_num
    snapshot = t.msg_type == MSG_BOOK_SNAPSHOT_L1
    top_delta = t.msg_type == MSG_BOOK_DELTA and t.level_idx == 0
    bid, ask = s.bid, s.ask
    if snapshot:
        bid, ask = t.bid_px, t.ask_px
    elif top_delta and t.side == SIDE_BID:
        bid = t.bid_px
    elif top_delta:
        ask = t.bid_px  # both sides of a delta use the first price field
    if (
        (prev is not None and t.seq_num != (prev + 1) & _U32)
        or not s.last_md_ns <= t.ts_ns <= now_ns
        or t.bid_px == 0
        or (not snapshot and t.side not in (SIDE_BID, SIDE_ASK))
        or (t.msg_type == MSG_TRADE and t.bid_qty == 0)
        or ((snapshot or (top_delta and s.ref_mid != 0)) and ask <= bid)
    ):
        s.gap = True
        return None
    if snapshot:
        s.gap = False
    elif not s.ref_mid or s.gap:
        return None
    s.last_md_ns = t.ts_ns
    if snapshot or top_delta:
        old_mid = s.ref_mid
        s.bid, s.ask = bid, ask
        s.ref_mid = (bid + ask) // 2
        return s, s.net_pos * (s.ref_mid - old_mid), True
    return None


class HardRiskGuardV2:
    """Call step once per clock, including stalls, idle clocks and synchronous reset."""

    def __init__(self, limits: RiskLimitsV2 | None = None) -> None:
        self.limits = limits or RiskLimitsV2()
        self.reset()

    def reset(self) -> None:
        self.instruments = [InstrumentState() for _ in range(self.limits.num_instruments)]
        self.reject_count = 0
        self.output: OrderMsg | None = None
        self.automatic = False
        self._round_robin = 0
        self._killed = False
        self._time_high = 0
        self._pnl: deque[_PnlEvent | None] = deque([None] * PNL_LAG)

    def _flags(self, o: OrderMsg, t: TickMsg | None, now_ns: int, kill: bool) -> int:
        if o.action == ACT_CANCEL_ALL:
            return 0
        lim = self.limits
        if not 1 <= o.symbol_id <= lim.num_instruments:
            return RISK_FEED_FAULT
        if o.action not in _ACTIVE:
            return 0 if o.action == ACT_NO_ACTION else RISK_FEED_FAULT

        i = o.symbol_id - 1
        s = self.instruments[i]
        flags = RISK_KILL_SWITCH if kill else 0
        if s.feed_fault(now_ns, lim.stale_ns[i]):
            flags |= RISK_FEED_FAULT
        if s.loss_latched:
            flags |= RISK_LOSS_LIMIT
        if now_ns < self._time_high or (
            not s.expired(now_ns, lim.rate_window_ns[i]) and s.win_orders >= lim.max_orders_per_window[i]
        ):
            flags |= RISK_RATE_LIMIT
        if o.action == ACT_QUOTE_BOTH and o.bid_px >= o.ask_px:
            flags |= RISK_SELF_CROSS

        for side, action, qty, px, resting, pos in (
            (SIDE_BID, ACT_NEW_BID, o.bid_qty, o.bid_px, s.open_buy, s.net_pos),
            (SIDE_ASK, ACT_NEW_ASK, o.ask_qty, o.ask_px, s.open_sell, -s.net_pos),
        ):
            if o.action not in (action, ACT_QUOTE_BOTH):
                continue
            if not 1 <= qty <= lim.max_order_qty[i]:
                flags |= RISK_MAX_QTY
            if px == 0 or (s.ref_mid and abs(px - s.ref_mid) > lim.price_collar_ticks[i]):
                flags |= RISK_PRICE_COLLAR
            overfill = (
                t is not None and t.symbol_id == o.symbol_id and t.msg_type == MSG_FILL_REPORT
                and t.side == side and t.bid_qty > resting and _valid_report(s, t)
            )
            if pos + resting + qty > lim.max_net_pos[i] or overfill:
                flags |= RISK_MAX_POS
        return flags

    def _reserve(self, o: OrderMsg, now_ns: int) -> None:
        i = o.symbol_id - 1
        s = self.instruments[i]
        if o.action in (ACT_NEW_BID, ACT_QUOTE_BOTH):
            s.open_buy += o.bid_qty
        if o.action in (ACT_NEW_ASK, ACT_QUOTE_BOTH):
            s.open_sell += o.ask_qty
        if s.expired(now_ns, self.limits.rate_window_ns[i]):
            s.win_start_ts = now_ns
            s.win_orders = 0
        s.win_orders += 1

    def _grant(self, order: OrderMsg | None) -> int | None:
        if self.automatic and order is not None and order.action == ACT_CANCEL_ALL:
            return None
        n = self.limits.num_instruments
        for offset in range(n):
            i = (self._round_robin + offset) % n
            if self.instruments[i].pending_cancels:
                return i
        return None

    def step(
        self,
        now_ns: int,
        *,
        tick: TickMsg | None = None,
        order: OrderMsg | None = None,
        out_ready: bool = True,
        kill_switch: bool = False,
        clear_loss: int = 0,
        rst_n: bool = True,
    ) -> GuardCycle:
        """Tick means snoop_fire, order means valid. Hold order until ready.

        out_ready consumes the *previous* output. clear_loss is a lane bit mask.
        Normalize inputs to the wire widths, including values supplied by hand.
        """
        if not rst_n:
            self.reset()
            return GuardCycle(False, None, False)
        now_ns &= _U64
        if tick is not None:
            tick = TickMsg.unpack(tick.pack())
        if order is not None:
            order = OrderMsg.unpack(order.pack())

        free = self.output is None or out_ready
        grant = self._grant(order) if free else None
        ready = free and grant is None
        reserve = None
        if free:
            self.automatic = grant is not None
            if grant is not None:
                self.output = OrderMsg(now_ns, 0, grant + 1, ACT_CANCEL_ALL)
                self.instruments[grant].pending_cancels -= 1
                self._round_robin = (grant + 1) % self.limits.num_instruments
            elif order is None:
                self.output = None
            else:
                flags = self._flags(order, tick, now_ns, kill_switch)
                if flags:
                    self.output = replace(order, action=ACT_NO_ACTION, risk_flags=flags, bid_qty=0, ask_qty=0)
                    self.reject_count = min(_U32, self.reject_count + 1)
                else:
                    self.output = replace(order, risk_flags=0)
                    if order.action in _ACTIVE:
                        reserve = order

        # Detect rising edges on the pre-clock state. Simultaneous reasons
        # for a symbol request a single cancel. A breach dominates clear.
        for i, s in enumerate(self.instruments):
            alarm = s.gap or s.fatal or (s.ref_mid != 0 and s.stale(now_ns, self.limits.stale_ns[i]))
            if (
                (kill_switch and not self._killed)
                or (alarm and not s.prev_alarm)
                or (s.loss_latched and not s.prev_loss)
            ):
                if s.pending_cancels == _U32:
                    s.fatal = True
                else:
                    s.pending_cancels += 1
            s.prev_alarm, s.prev_loss = alarm, s.loss_latched
            if s.marked and s.pnl <= -self.limits.loss_limit_ticks[i]:
                s.loss_latched = True
            elif clear_loss & (1 << i):
                s.loss_latched = False
        self._killed = kill_switch
        self._time_high = max(now_ns, self._time_high)

        event = None
        if tick is not None and 1 <= tick.symbol_id <= self.limits.num_instruments:
            event = _snoop(self.instruments[tick.symbol_id - 1], tick, now_ns)
        if reserve is not None:
            self._reserve(reserve, now_ns)  # oversized retirements cannot consume this edge's order
        mature = self._pnl.popleft()
        self._pnl.append(event)
        if mature is not None:
            s, change, mark = mature
            s.pnl = s.saturate(s.pnl + change, 64)
            s.marked |= mark
        return GuardCycle(ready, self.output, self.automatic)


FROZEN_REQUIRED_FILES_V2 = ("tickforge_wire_pkg.sv", "hard_risk_guard_v2.sv", "t2t_shell_wrap_v2.sv")


def _digests(frozen_dir: Path) -> dict[str, str]:
    digests = {}
    for name in FROZEN_REQUIRED_FILES_V2:
        path = frozen_dir / name
        if not path.is_file():
            raise FrozenContractError(f"missing required frozen file: {path}")
        digests[name] = _sha256_file(path)
    return digests


def generate_frozen_manifest_v2(frozen_dir: Path) -> dict[str, object]:
    """Explicit re-lock only; verification never rewrites the manifest."""
    manifest = {"schema_version": 2, "files": _digests(frozen_dir)}
    (frozen_dir / "frozen_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def verify_frozen_contract_v2(frozen_dir: Path) -> dict[str, str]:
    """Require exactly the v2 file set, never paths chosen by the manifest."""
    try:
        manifest = json.loads((frozen_dir / "frozen_manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FrozenContractError(f"missing or invalid v2 frozen_manifest.json: {exc}") from exc
    actual = _digests(frozen_dir)
    if manifest != {"schema_version": 2, "files": actual}:
        raise FrozenContractError("FROZEN CONTRACT TAMPERED: v2 manifest or hardware mismatch")
    return actual
