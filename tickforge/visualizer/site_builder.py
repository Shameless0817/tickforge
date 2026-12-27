"""Collects 100% real measured Verilator, Latency-Aware Exchange, Live Crypto, and Frozen Contract data for site/."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from tickforge.autopilot.runner import evaluate_strategy_once
from tickforge.exchange.fees import for_market
from tickforge.hardware.eda_bridge import load_board_profile
from tickforge.protocol.wire import MSG_BOOK_SNAPSHOT_L1, MSG_TRADE, read_ticks_bin
from tickforge.risk.guard import RiskLimits, verify_frozen_contract
from tickforge.risk.guard_v2 import verify_frozen_contract_v2
from tickforge.visualizer.portal_template import render_tickforge_portal_html
from tickforge.visualizer.replay_trace import build_replay
from tickforge.visualizer.u50_theater import build_u50_theater


def _collect_rtl_snippets(repo_root: Path) -> dict[str, str]:
    """Verbatim decision logic shown next to the interactive models."""
    spans = {
        "autopilot_crypto_v3": "hardware/strategies/autopilot_crypto_v3/rtl/strategy_core.sv",
        "hard_risk_guard": "hardware/frozen/hard_risk_guard.sv",
    }
    out: dict[str, str] = {}
    for key, rel in spans.items():
        lines = (repo_root / rel).read_text(encoding="utf-8").splitlines()
        first = next(i for i, line in enumerate(lines) if "always_comb begin" in line)
        last = next(i for i, line in enumerate(lines) if i > first and "always_ff" in line)
        out[key] = "\n".join(lines[first:last]).rstrip()
    return out


def _sample_live_price_series(ticks_bin: Path, tick_size: float, max_points: int = 120) -> dict[str, Any]:
    """Downsample real recorded binary ticks into a compact price/spread/trade trajectory for SVG plotting."""
    if not ticks_bin.is_file():
        return {"points": [], "l1_count": 0, "trade_count": 0, "min_usd": 0.0, "max_usd": 0.0}
    ticks = read_ticks_bin(ticks_bin)
    l1 = [t for t in ticks if t.msg_type == MSG_BOOK_SNAPSHOT_L1 and t.bid_px > 0 and t.ask_px > t.bid_px]
    trades = [t for t in ticks if t.msg_type == MSG_TRADE]
    if not l1:
        return {"points": [], "l1_count": 0, "trade_count": len(trades), "min_usd": 0.0, "max_usd": 0.0}

    t0 = l1[0].ts_ns
    step = max(1, len(l1) // max_points)
    sampled = l1[::step]
    if sampled[-1] != l1[-1]:
        sampled.append(l1[-1])

    pts = []
    mids = []
    for t in sampled:
        mid_usd = 0.5 * (t.bid_px + t.ask_px) * tick_size
        mids.append(mid_usd)
        pts.append(
            {
                "dt_s": round((t.ts_ns - t0) / 1e9, 3),
                "mid_usd": round(mid_usd, 4),
                "bid_usd": round(t.bid_px * tick_size, 4),
                "ask_usd": round(t.ask_px * tick_size, 4),
                "spread_ticks": int(t.ask_px - t.bid_px),
                "bid_qty": int(t.bid_qty),
                "ask_qty": int(t.ask_qty),
            }
        )
    return {
        "points": pts,
        "l1_count": len(l1),
        "trade_count": len(trades),
        "min_usd": round(min(mids), 4),
        "max_usd": round(max(mids), 4),
        "duration_s": round((l1[-1].ts_ns - t0) / 1e9, 3) if len(l1) > 1 else 0.0,
    }


def _collect_live_sessions(repo_root: Path) -> list[dict[str, Any]]:
    sessions_root = repo_root / "data" / "live_sessions"
    if not sessions_root.is_dir():
        return []
    sessions: list[dict[str, Any]] = []
    for sub in sorted(sessions_root.iterdir()):
        summary_p = sub / "paper_summary.json"
        if not summary_p.is_file():
            continue
        summary = json.loads(summary_p.read_text(encoding="utf-8"))
        # Sanitize local host absolute paths to repo-relative paths before publishing
        for pk in ("ticks_bin_path", "trades_jsonl_path", "summary_json_path"):
            raw_p = summary.get(pk)
            if isinstance(raw_p, str) and raw_p:
                try:
                    summary[pk] = Path(raw_p).resolve().relative_to(repo_root.resolve()).as_posix()
                except ValueError:
                    summary[pk] = Path(raw_p).name
        sym = str(summary.get("symbol", ""))
        tick_size = float(summary.get("tick_size") or (0.01 if "ETH" in sym.upper() or "SOL" in sym.upper() else 0.1))
        trades_p = sub / "paper_trades.jsonl"
        fills: list[dict[str, Any]] = []
        if trades_p.is_file():
            fills = [
                json.loads(line)
                for line in trades_p.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        # Sessions were recorded with a near-zero fee; restate PnL at real fees from the fills.
        fees = for_market(str(summary.get("venue", "")), sym)
        lot = float(summary.get("lot_size") or 0.0)
        old_fee = sum((-0.08 if f["is_maker"] else 0.30) * f["qty_lots"] for f in fills) * tick_size * lot
        new_fee = sum(fees.cost_ticks(f["price_ticks"], f["qty_lots"], is_maker=f["is_maker"]) for f in fills)
        if fills and not summary.get("fees"):
            summary["net_pnl_usd"] = round(float(summary["net_pnl_usd"]) + old_fee - new_fee * tick_size * lot, 4)
            summary["fees"] = fees.name
        # Prefer full-session equity_trace recorded across entire 15-30m run when available
        eq_trace = summary.get("equity_trace") or []
        if eq_trace:
            mids = [float(p["mid_usd"]) for p in eq_trace if p.get("mid_usd")]
            series = {
                "points": eq_trace,
                "l1_count": int(summary.get("ticks_processed", 0)),
                "trade_count": len(fills),
                "min_usd": round(min(mids), 4) if mids else 0.0,
                "max_usd": round(max(mids), 4) if mids else 0.0,
                "duration_s": round(float(eq_trace[-1].get("dt_s", summary.get("elapsed_seconds", 0.0))), 2),
                "has_equity_trace": True,
            }
        else:
            series = _sample_live_price_series(sub / "ticks.tfbin", tick_size=tick_size)
            series["has_equity_trace"] = False

        # Compute relative dt_s for fills so markers align cleanly on the SVG price chart
        t0_fill_ns = fills[0]["ts_ns"] if fills else 0
        if fills and summary.get("elapsed_seconds"):
            t_min = min(f["ts_ns"] for f in fills)
            t_max = max(f["ts_ns"] for f in fills)
            span_s = max(1e-3, (t_max - t_min) / 1e9)
            dur_s = max(span_s, float(series.get("duration_s") or summary.get("elapsed_seconds") or 1.0))
            offset_s = max(0.0, dur_s - span_s) * 0.5 if span_s < dur_s * 0.5 else 0.0
            for f in fills:
                f["dt_s"] = round(offset_s + (f["ts_ns"] - t_min) / 1e9, 2)
        elif fills:
            for f in fills:
                f["dt_s"] = round((f["ts_ns"] - t0_fill_ns) / 1e9, 2)

        sessions.append(
            {
                "session_id": sub.name,
                "summary": summary,
                "fills": fills,
                "series": series,
            }
        )
    return sessions


def _collect_autopilot_campaigns(repo_root: Path) -> list[dict[str, Any]]:
    camp_root = repo_root / "data" / "autopilot_campaigns"
    if not camp_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for sub in sorted(camp_root.iterdir()):
        traj_p = sub / "trajectory.json"
        if traj_p.is_file():
            out.append(json.loads(traj_p.read_text(encoding="utf-8")))
    return out


def _collect_vivado_receipts(repo_root: Path) -> list[dict[str, Any]]:
    rec_root = repo_root / "data" / "vivado_receipts"
    if not rec_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for sub in sorted(rec_root.iterdir()):
        rp = sub / "receipt.json"
        if rp.is_file():
            out.append(json.loads(rp.read_text(encoding="utf-8")))
    return out


def _collect_head_to_head(repo_root: Path) -> dict[str, Any] | None:
    p = repo_root / "data" / "head_to_head" / "real_binance_comparison.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def build_site_payload(
    *,
    repo_root: Path,
    work_dir: Path | None = None,
    dataset_seed: int = 20261221,
) -> dict[str, Any]:
    """Run live Verilator + Latency-Aware Exchange evaluations across all strategies & boards to build site/data.json."""
    root = repo_root.resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    frozen_dir = root / "hardware" / "frozen"
    frozen_hashes = verify_frozen_contract(frozen_dir)
    frozen_v2_dir = root / "hardware" / "frozen_v2"
    frozen_v2_hashes = verify_frozen_contract_v2(frozen_v2_dir) if frozen_v2_dir.is_dir() else {}
    risk_yaml = root / "configs" / "risk_limits.yaml"
    risk_limits = RiskLimits.from_yaml(risk_yaml)

    boards_dir = root / "configs" / "boards"
    board_files = sorted(boards_dir.glob("*.yaml"))
    boards_meta: list[dict[str, Any]] = []
    for bf in board_files:
        bp = load_board_profile(bf)
        raw_b = yaml.safe_load(bf.read_text(encoding="utf-8")) or {}
        boards_meta.append(
            {
                "board_id": bp.board_id,
                "board_name": bp.board_name,
                "fpga_part": bp.fpga_part,
                "process_node": str(raw_b.get("process_node", "TSMC 16nm FinFET+")),
                "target_clock_mhz": bp.target_clock_mhz,
                "clock_min_mhz": bp.clock_min_mhz,
                "clock_max_mhz": bp.clock_max_mhz,
                "estimated_mac_phy_oneway_ns": bp.estimated_mac_phy_oneway_ns,
                "interface": str((raw_b.get("network_phy") or {}).get("interface", "")),
                "notes": str(raw_b.get("notes", "")),
                "yaml_path": bf,
            }
        )

    strat_root = root / "hardware" / "strategies"
    strategy_dirs = sorted(p for p in strat_root.iterdir() if p.is_dir() and (p / "strategy.yaml").is_file())

    eval_work = (work_dir or (root / ".tickforge_build" / "site_eval")).resolve()
    evaluations: list[dict[str, Any]] = []
    strategies_meta: list[dict[str, Any]] = []

    for sdir in strategy_dirs:
        smeta = yaml.safe_load((sdir / "strategy.yaml").read_text(encoding="utf-8")) or {}
        sid = str(smeta.get("strategy_id") or sdir.name)
        rtl_file = sdir / "rtl" / "strategy_core.sv"
        rtl_loc = len(rtl_file.read_text(encoding="utf-8").splitlines()) if rtl_file.is_file() else 0
        strategies_meta.append(
            {
                "strategy_id": sid,
                "name": str(smeta.get("name") or sid),
                "description": str(smeta.get("description") or "").strip(),
                "params": smeta.get("params") or {},
                "rtl_lines": rtl_loc,
            }
        )
        for bm in boards_meta:
            _, card, eda = evaluate_strategy_once(
                repo_root=root,
                strategy_dir=sdir,
                board_yaml=bm["yaml_path"],
                risk_yaml=risk_yaml,
                work_dir=eval_work / f"{sid}_{bm['board_id']}",
                run_vivado=False,
                include_heldout=True,
                dataset_seed=dataset_seed,
            )
            evaluations.append(
                {
                    "strategy_id": sid,
                    "strategy_name": str(smeta.get("name") or sid),
                    "board_id": bm["board_id"],
                    "board_name": bm["board_name"],
                    "fpga_part": bm["fpga_part"],
                    "target_clock_mhz": bm["target_clock_mhz"],
                    "phy_oneway_ns": bm["estimated_mac_phy_oneway_ns"],
                    "hdl_language": eda.hdl_info.detected_language,
                    "scorecard": card.to_dict(),
                }
            )

    # Strip Path objects before JSON serialization
    boards_clean = [{k: v for k, v in b.items() if k != "yaml_path"} for b in boards_meta]
    live_sessions = _collect_live_sessions(root)
    autopilot_campaigns = _collect_autopilot_campaigns(root)
    vivado_receipts = _collect_vivado_receipts(root)
    head_to_head = _collect_head_to_head(root)

    # Index best MET Vivado Post-PnR receipt by (strategy_id, board_id) to enrich matching evaluations
    receipt_index: dict[tuple[str, str], dict[str, Any]] = {}
    for vr in vivado_receipts:
        key = (str(vr.get("strategy_id", "")), str(vr.get("board_id", "")))
        prev = receipt_index.get(key)
        if prev is None:
            receipt_index[key] = vr
        else:
            # Prefer MET timing closure and lower physical T2T_ns
            if (vr.get("timing_met") and not prev.get("timing_met")) or (
                vr.get("timing_met") == prev.get("timing_met")
                and float(vr.get("physical_t2t_ns", 999)) < float(prev.get("physical_t2t_ns", 999))
            ):
                receipt_index[key] = vr
    for ev in evaluations:
        match = receipt_index.get((ev["strategy_id"], ev["board_id"]))
        if match is not None:
            ev["vivado_post_pnr"] = match

    summaries = [s["summary"] for s in live_sessions]
    met = sum(1 for r in vivado_receipts if r.get("timing_met"))

    return {
        "schema_version": 4,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "project": {
            "name": "TickForge",
            "tagline_en": "AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot",
            "tagline_zh": "面向高频交易的 AI Agent × FPGA 协同进化系统原型",
            "github_url": "https://github.com/Shameless0817/tickforge",
            "silicothon_url": "https://shameless0817.github.io/silicothon-site/",
            "report_url": "https://github.com/Shameless0817/tickforge/blob/main/REPORT.md",
            "dataset_seed": dataset_seed,
        },
        "provenance": {
            "recorded_ticks": sum(int(s.get("ticks_processed", 0)) for s in summaries),
            "verilator_audited_ticks": sum(int((s.get("verilator_audit") or {}).get("ticks_total", 0)) for s in summaries),
            "vivado_builds": len(vivado_receipts),
            "vivado_met": met,
            "vivado_missed": len(vivado_receipts) - met,
            # Device LUT totals from the AMD Alveo U280 / U50 data sheets
            "device_luts": {"alveo_u280_hft": 1303680, "alveo_u50_hft": 871680},
        },
        "frozen_contract": {
            "files": frozen_hashes,
            "risk_limits": {
                "max_order_qty": risk_limits.max_order_qty,
                "max_net_pos": risk_limits.max_net_pos,
                "price_collar_ticks": risk_limits.price_collar_ticks,
                "max_orders_per_window": risk_limits.max_orders_per_window,
                "rate_window_ns": risk_limits.rate_window_ns,
                "allow_cancel_during_kill_switch": risk_limits.allow_cancel_during_kill_switch,
            },
        },
        "frozen_contract_v2": {"files": frozen_v2_hashes},
        "boards": boards_clean,
        "strategies": strategies_meta,
        "evaluations": evaluations,
        "live_sessions": live_sessions,
        "autopilot_campaigns": autopilot_campaigns,
        "vivado_receipts": vivado_receipts,
        "head_to_head": head_to_head,
        "replay": build_replay(root),
        "u50_theater": build_u50_theater(root),
        "rtl_snippets": _collect_rtl_snippets(root),
    }


def export_static_site(
    *,
    repo_root: Path,
    out_dir: Path,
    work_dir: Path | None = None,
    dataset_seed: int = 20261221,
) -> tuple[Path, Path, dict[str, Any]]:
    """Build real measured payload and export standalone site/index.html + site/data.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = build_site_payload(repo_root=repo_root, work_dir=work_dir, dataset_seed=dataset_seed)
    data_path = out_dir / "data.json"
    html_path = out_dir / "index.html"
    data_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    html_path.write_text(render_tickforge_portal_html(payload), encoding="utf-8")
    return html_path, data_path, payload
