"""Apples-to-apples head-to-head replay of all hardware strategies on real recorded Binance tick streams."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from tickforge.autopilot.runner import load_strategy_golden
from tickforge.exchange.fees import CRYPTO_SPOT_BASE, FeeSchedule
from tickforge.exchange.simulator import ExchangeSimConfig
from tickforge.live.paper_trader import StreamingPaperBroker
from tickforge.protocol.wire import read_ticks_bin
from tickforge.risk.guard import RiskLimits


def run_head_to_head_real_binance(
    *,
    repo_root: Path,
    sessions: list[tuple[str, Path, float, float]],
    out_json: Path,
    max_ticks_per_session: int = 80_000,
    fees: FeeSchedule = CRYPTO_SPOT_BASE,
) -> dict[str, Any]:
    """Replay every strategy in hardware/strategies/ on identical recorded real Binance sessions."""
    root = repo_root.resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    risk_limits = RiskLimits.from_yaml(root / "configs" / "risk_limits.yaml")
    strat_dirs = sorted(
        p for p in (root / "hardware" / "strategies").iterdir() if p.is_dir() and (p / "strategy.yaml").is_file()
    )

    results_by_session: list[dict[str, Any]] = []
    for session_label, ticks_path, tick_size, lot_size in sessions:
        if not ticks_path.is_file():
            continue
        all_ticks = read_ticks_bin(ticks_path)
        ticks = all_ticks[:max_ticks_per_session]
        if not ticks:
            continue

        t0 = ticks[0].ts_ns
        dur_s = (ticks[-1].ts_ns - t0) / 1e9 if len(ticks) > 1 else 0.0
        strat_rows: list[dict[str, Any]] = []

        for sdir in strat_dirs:
            sid, golden = load_strategy_golden(sdir)
            # Use realistic cloud co-lo crypto latency (15 us link + strategy T2T)
            sim_cfg = ExchangeSimConfig(
                fees=fees,
                compute_latency_ns=6.5,
                link_oneway_ns=15_000.0,
                queue_competitor_latency_ns=60_000.0,
            )
            broker = StreamingPaperBroker(
                golden,
                sim_cfg=sim_cfg,
                risk_limits=risk_limits,
                tick_size=tick_size,
                lot_size=lot_size,
            )
            for tick in ticks:
                broker.on_market_tick(tick)

            trace = broker.equity_trace
            if len(trace) > 100:
                step = max(1, len(trace) // 100)
                sampled = trace[::step]
                if sampled[-1] != trace[-1]:
                    sampled.append(trace[-1])
            else:
                sampled = trace

            strat_rows.append(
                {
                    "strategy_id": sid,
                    "ticks_replayed": len(ticks),
                    "orders_submitted": broker.orders_submitted,
                    "maker_fills": broker.maker_fills,
                    "taker_fills": broker.taker_fills,
                    "risk_rejections": broker.guard.reject_count,
                    "volume_base": round(broker.total_volume_lots * lot_size, 4),
                    "final_inventory_lots": broker.inventory,
                    "max_abs_inventory": broker.max_abs_inv,
                    "net_pnl_usd": round(broker.net_pnl_usd, 4),
                    "max_drawdown_usd": round(broker.max_drawdown_usd, 4),
                    "equity_trace": sampled,
                }
            )

        results_by_session.append(
            {
                "session_label": session_label,
                "ticks_replayed": len(ticks),
                "duration_seconds": round(dur_s, 1),
                "tick_size": tick_size,
                "lot_size": lot_size,
                "fees": {"name": fees.name, "maker_bps": fees.maker_bps, "taker_bps": fees.taker_bps},
                "strategies": sorted(strat_rows, key=lambda r: r["net_pnl_usd"], reverse=True),
            }
        )

    payload = {"schema_version": 2, "sessions": results_by_session}
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def refresh_recorded_comparison(repo_root: Path) -> dict[str, Any]:
    """Replay the three committed-by-reference recordings and rewrite both derived data files."""
    from tickforge.visualizer.replay_trace import REPLAY_CACHE, build_replay

    base = repo_root / "data" / "live_sessions"
    sessions = [
        ("Binance BTCUSDT (Real Live Stream)", base / "binance_btcusdt" / "ticks_full.tfbin", 0.1, 0.05),
        ("Binance ETHUSDT (Real Live Stream)", base / "binance_ethusdt" / "ticks_full.tfbin", 0.01, 0.1),
        ("Binance SOLUSDT (Real Live Stream)", base / "binance_solusdt" / "ticks_full.tfbin", 0.01, 1.0),
    ]
    missing = [str(p) for _, p, _, _ in sessions if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"full recordings are required: {missing}")
    payload = run_head_to_head_real_binance(
        repo_root=repo_root,
        sessions=sessions,
        out_json=repo_root / "data" / "head_to_head" / "real_binance_comparison.json",
        max_ticks_per_session=120_000,
    )
    replay = build_replay(repo_root)
    (repo_root / REPLAY_CACHE).write_text(json.dumps(replay, separators=(",", ":")) + "\n", encoding="utf-8")
    return payload
