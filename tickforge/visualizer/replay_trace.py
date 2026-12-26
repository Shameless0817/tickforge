"""Instrumented replay of recorded Binance ticks for the interactive portal.

Runs every strategy through the same StreamingPaperBroker + ExchangeSimConfig used by
``tickforge.live.head_to_head`` and records what the hardware models actually did. Nothing is
synthesised: final PnL must match ``data/head_to_head/real_binance_comparison.json`` or the
build fails.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tickforge.autopilot.runner import load_strategy_golden
from tickforge.exchange.simulator import ExchangeSimConfig
from tickforge.live.paper_trader import StreamingPaperBroker
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NO_ACTION,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    MSG_TRADE,
    SIDE_BID,
    OrderMsg,
    TickMsg,
    read_ticks_bin,
)
from tickforge.risk.guard import RiskLimits

THERMOMETER_ID = "autopilot_crypto_v3"
NEURAL_ID = "lob_nn_v1"
SEED_ID = "ofi_mm_v0"

# Same physics as tickforge.live.head_to_head
SIM_CFG = ExchangeSimConfig(
    compute_latency_ns=6.5,
    link_oneway_ns=15_000.0,
    queue_competitor_latency_ns=60_000.0,
)

# Full recordings are too large for git, so the derived trace is committed and used without them.
REPLAY_CACHE = Path("data/head_to_head/replay.json")

SESSION_DIRS = {"BTCUSDT": "binance_btcusdt", "ETHUSDT": "binance_ethusdt", "SOLUSDT": "binance_solusdt"}


class ReplayMismatchError(ValueError):
    """Raised when the instrumented replay disagrees with the published head-to-head numbers."""


def _i32(val: int) -> int:
    val &= 0xFFFFFFFF
    return val - 0x100000000 if val & 0x80000000 else val


def _clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def neural_features(golden: Any, tick: TickMsg) -> list[int] | None:
    """Recompute lob_nn_v1 stage-1 features from golden pre-tick state (snapshots and trades only)."""
    ofi = trade = 0
    bpx, apx, bqty, aqty = golden.bid_px, golden.ask_px, golden.bid_qty, golden.ask_qty
    if tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and 0 < tick.bid_px < tick.ask_px:
        if golden.book_valid:
            if tick.bid_px == bpx:
                d_bid = tick.bid_qty - bqty
            else:
                d_bid = tick.bid_qty if tick.bid_px > bpx else -bqty
            if tick.ask_px == apx:
                d_ask = tick.ask_qty - aqty
            else:
                d_ask = tick.ask_qty if tick.ask_px < apx else -aqty
            ofi = _i32(d_bid - d_ask)
        bpx, apx, bqty, aqty = tick.bid_px, tick.ask_px, tick.bid_qty, tick.ask_qty
    elif tick.msg_type == MSG_TRADE:
        if not (golden.book_valid and 0 < bpx < apx):
            return None
        trade = tick.bid_qty if tick.side == SIDE_BID else -tick.bid_qty
        ofi = trade
    else:
        return None
    mid = (bpx + apx) >> 1
    mom = _i32(mid - golden.prev_mid) if golden.book_valid and golden.prev_mid > 0 else 0
    return [
        _clamp(_i32(bqty - aqty) >> 2, -64, 63),
        _clamp(ofi >> 2, -64, 63),
        _clamp(mom << 3, -64, 63),
        _clamp(max(0, apx - bpx) << 2, 0, 63),
        _clamp(trade >> 1, -64, 63),
        _clamp(golden.inventory << 1, -64, 63),
    ]


def neural_hidden(f: list[int]) -> list[int]:
    """lob_nn_v1 layer 1: eight shift-add ReLU neurons."""
    f0, f1, f2, f3, f4, f5 = f
    raw = [
        2 * f0 + 2 * f1 + f4 - 16,
        -2 * f0 - 2 * f1 - f4 - 16,
        2 * f0 + f2 + f4 - 8,
        -2 * f0 - f2 - f4 - 8,
        2 * f5 + f1 - 4,
        -2 * f5 - f1 - 4,
        f3 - abs(f1) + 12,
        2 * abs(f0) + 2 * abs(f1) + abs(f2) - 48,
    ]
    return [max(0, v) for v in raw]


class _Probe:
    """Transparent strategy wrapper that exposes the decision made on the latest market tick."""

    def __init__(self, strategy_id: str, golden: Any) -> None:
        self.sid = strategy_id
        self.golden = golden
        self.armed = False
        self.last: dict[str, Any] = {}

    def reset(self) -> None:
        self.golden.reset()

    def on_tick(self, tick: TickMsg) -> OrderMsg | None:
        if tick.msg_type == MSG_FILL_REPORT or not self.armed:
            return self.golden.on_tick(tick)
        rec: dict[str, Any] = {"inv": self.golden.inventory}
        features = None
        if self.sid == THERMOMETER_ID:
            rec["before"] = self.golden.score
        elif self.sid == NEURAL_ID:
            features = neural_features(self.golden, tick)
        order = self.golden.on_tick(tick)
        rec["raw"] = order
        if self.sid == THERMOMETER_ID:
            rec["after"] = self.golden.score
            rec["active"] = int(self.golden.active)
            rec["pending"] = int(self.golden.pending)
        if features is not None:
            fires = neural_hidden(features)[7] >= self.golden.p.toxic_neuron_thresh
            if order is None or (order.action == ACT_CANCEL_ALL) != fires:
                raise ReplayMismatchError("neural probe disagrees with lob_nn_v1 golden model")
            rec["f"] = features
        self.last = rec
        return order


def _thermometer(score: int) -> int:
    """Golden stores a 0..3 count; the RTL register stores it as that many low-order ones."""
    return (1 << score) - 1


def replay_session(
    *,
    repo_root: Path,
    symbol: str,
    published: dict[str, Any],
    window_s: tuple[float, float] | None = None,
    curve_points: int = 400,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Replay one recorded session; return (full-session curves, optional per-tick window trace)."""
    path = repo_root / "data" / "live_sessions" / SESSION_DIRS[symbol] / "ticks_full.tfbin"
    ticks = read_ticks_bin(path)[: int(published["ticks_replayed"])]
    t0 = ticks[0].ts_ns
    tick_size, lot_size = float(published["tick_size"]), float(published["lot_size"])
    usd = tick_size * lot_size
    limits = RiskLimits.from_yaml(repo_root / "configs" / "risk_limits.yaml")

    lo = hi = -1
    if window_s is not None:
        inside = [i for i, t in enumerate(ticks) if window_s[0] <= (t.ts_ns - t0) / 1e9 <= window_s[1]]
        lo, hi = inside[0], inside[-1]

    curves: dict[str, Any] = {"symbol": symbol, "ticks": len(ticks), "dt_s": [], "mid_usd": [], "strategies": []}
    curves["duration_s"] = round((ticks[-1].ts_ns - t0) / 1e9, 1)
    window: dict[str, Any] | None = None
    if window_s is not None:
        window = {
            "symbol": symbol,
            "tick_size": tick_size,
            "lot_size": lot_size,
            "t0_ns": str(t0),
            "start_s": window_s[0],
            "end_s": window_s[1],
            "packets": [ticks[i].pack().hex() for i in range(lo, hi + 1)],
            "strategies": {},
        }

    for row in published["strategies"]:
        sid, golden = load_strategy_golden(repo_root / "hardware" / "strategies" / row["strategy_id"])
        probe = _Probe(sid, golden)
        broker = StreamingPaperBroker(
            probe, sim_cfg=SIM_CFG, risk_limits=limits, tick_size=tick_size, lot_size=lot_size
        )
        checked: list[OrderMsg] = []
        guard_check = broker.guard.check_order

        def check(order: OrderMsg, _inner: Any = guard_check, _out: list[OrderMsg] = checked) -> OrderMsg:
            result = _inner(order)
            _out.append(result)
            return result

        broker.guard.check_order = check  # type: ignore[method-assign]
        trace: dict[str, list[Any]] = {"pnl": [], "inv": [], "act": [], "flags": []}
        detail: dict[str, list[Any]] = {k: [] for k in ("before", "after", "active", "pending", "seen", "f")}

        gross: list[float] = []
        traded: list[float] = []
        fills_seen, notional = 0, 0.0

        for i, tick in enumerate(ticks):
            probe.armed = lo <= i <= hi
            checked.clear()
            broker.on_market_tick(tick)
            for fill in broker.fills[fills_seen:]:
                notional += fill.price_usd * fill.qty_base
            fills_seen = len(broker.fills)
            if len(broker.equity_trace) > len(gross):
                gross.append(round((broker.net_pnl_ticks - broker.fee_rebate_ticks) * usd, 2))
                traded.append(round(notional, 1))
            if not probe.armed:
                continue
            out = checked[-1] if checked else None
            # Before fees, so the trace shows market behaviour; fees are applied on the full session.
            trace["pnl"].append(round((broker.net_pnl_ticks - broker.fee_rebate_ticks) * usd, 2))
            trace["inv"].append(broker.inventory)
            trace["act"].append(out.action if out else ACT_NO_ACTION)
            trace["flags"].append(out.risk_flags if out else 0)
            rec = probe.last
            if sid == THERMOMETER_ID:
                detail["before"].append(_thermometer(rec["before"]))
                detail["after"].append(_thermometer(rec["after"]))
                detail["active"].append(rec["active"])
                detail["pending"].append(rec["pending"])
                detail["seen"].append(rec["inv"])
            elif sid == NEURAL_ID:
                detail["f"].append(rec.get("f"))
                rec.pop("f", None)

        if abs(broker.net_pnl_usd - float(row["net_pnl_usd"])) > 0.01:
            raise ReplayMismatchError(
                f"{symbol}/{sid}: replay {broker.net_pnl_usd:.4f} != published {row['net_pnl_usd']}"
            )

        full = broker.equity_trace
        step = max(1, len(full) // curve_points)
        picks = list(range(0, len(full), step))
        if picks[-1] != len(full) - 1:
            picks.append(len(full) - 1)
        sampled = [full[k] for k in picks]
        if not curves["dt_s"]:
            curves["dt_s"] = [p["dt_s"] for p in sampled]
            curves["mid_usd"] = [round(p["mid_usd"], 3) for p in sampled]
        taker_notional = sum(f.price_usd * f.qty_base for f in broker.fills if not f.is_maker)
        curves["strategies"].append(
            {
                "id": sid,
                "gross": [gross[k] for k in picks],
                "traded": [traded[k] for k in picks],
                "net_pnl_usd": round(broker.net_pnl_usd, 2),
                "before_fees_usd": round(broker.net_pnl_usd - broker.fee_rebate_ticks * usd, 2),
                "max_drawdown_usd": round(broker.max_drawdown_usd, 2),
                "notional_usd": round(notional, 2),
                "taker_notional_usd": round(taker_notional, 2),
                "maker_fills": broker.maker_fills,
                "taker_fills": broker.taker_fills,
                "risk_rejections": broker.guard.reject_count,
            }
        )
        if window is not None:
            entry: dict[str, Any] = dict(trace)
            if sid == THERMOMETER_ID:
                entry.update({k: detail[k] for k in ("before", "after", "active", "pending", "seen")})
            elif sid == NEURAL_ID:
                entry["f"] = detail["f"]
            window["strategies"][sid] = entry

    return curves, window


def build_replay(repo_root: Path) -> dict[str, Any] | None:
    """Collect fee-aware full-session curves plus the per-tick BTC sell-off window.

    Rebuilt from the recordings when they are present, otherwise read from the committed copy.
    """
    published_path = repo_root / "data" / "head_to_head" / "real_binance_comparison.json"
    if not published_path.is_file():
        return None
    recordings = [repo_root / "data" / "live_sessions" / d / "ticks_full.tfbin" for d in SESSION_DIRS.values()]
    if not all(p.is_file() for p in recordings):
        cache = repo_root / REPLAY_CACHE
        return json.loads(cache.read_text(encoding="utf-8")) if cache.is_file() else None
    sessions = json.loads(published_path.read_text(encoding="utf-8"))["sessions"]
    curves: list[dict[str, Any]] = []
    window: dict[str, Any] | None = None
    for published in sessions:
        symbol = next((s for s in SESSION_DIRS if s in published["session_label"]), None)
        if symbol is None:
            continue
        clip = (207.0, 208.0) if symbol == "BTCUSDT" else None
        curve, win = replay_session(repo_root=repo_root, symbol=symbol, published=published, window_s=clip)
        curves.append(curve)
        window = win or window
    return {
        "sim": {
            "compute_latency_ns": SIM_CFG.compute_latency_ns,
            "link_oneway_ns": SIM_CFG.link_oneway_ns,
            "fees": SIM_CFG.fees.name,
            "maker_bps": SIM_CFG.fees.maker_bps,
            "taker_bps": SIM_CFG.fees.taker_bps,
        },
        "sessions": curves,
        "window": window,
    }
