"""TickForge unified CLI (`tickforge`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from tickforge.autopilot.runner import (
    AutopilotConfig,
    evaluate_strategy_once,
    load_strategy_golden,
    run_autopilot_campaign,
    run_autopilot_iteration,
)
from tickforge.exchange.fees import SYNTHETIC_FLAT, FeeSchedule, custom
from tickforge.exchange.simulator import run_latency_sweep
from tickforge.execution.cli import add_gateway_parser
from tickforge.hardware.eda_bridge import load_board_profile, run_vivado_ooc_synth
from tickforge.live.feeds import CryptoFeedConfig
from tickforge.live.paper_trader import PaperFillEvent, PaperSessionConfig, run_paper_trading_session
from tickforge.live.recorder import record_live_stream
from tickforge.protocol.adapters import generate_dataset_splits
from tickforge.risk.guard import RiskLimits, generate_frozen_manifest, verify_frozen_contract
from tickforge.risk.guard_v2 import verify_frozen_contract_v2
from tickforge.visualizer.site_builder import export_static_site

console = Console()


def _default_repo_root() -> Path:
    return Path.cwd().resolve()


def _cmd_lock_frozen(args: argparse.Namespace) -> int:
    frozen_dir = Path(args.frozen_dir).resolve()
    manifest = generate_frozen_manifest(frozen_dir)
    console.print(
        f"[green]Locked {len(manifest['files'])} frozen hardware files[/green] -> {frozen_dir / 'frozen_manifest.json'}"
    )
    for name, sha in manifest["files"].items():
        console.print(f"  {name}: {sha}")
    return 0


def _cmd_verify_frozen(args: argparse.Namespace) -> int:
    frozen_dir = Path(args.frozen_dir).resolve()
    verified = verify_frozen_contract(frozen_dir)
    console.print(f"[green]PASS[/green] SHA-256 frozen shell & hard risk guard verified ({len(verified)} files).")
    v2_dir = frozen_dir.parent / "frozen_v2"
    if v2_dir.is_dir():
        verified = verify_frozen_contract_v2(v2_dir)
        console.print(f"[green]PASS[/green] SHA-256 risk guard v2 verified ({len(verified)} files).")
    return 0


def _add_fee_args(parser: argparse.ArgumentParser, default: str) -> None:
    parser.add_argument("--maker-bps", type=float, default=None, help=f"Account maker fee in basis points (default: {default})")
    parser.add_argument("--taker-bps", type=float, default=None, help="Account taker fee in basis points; give both or neither")


def _fees(args: argparse.Namespace) -> FeeSchedule | None:
    if args.maker_bps is None and args.taker_bps is None:
        return None
    if args.maker_bps is None or args.taker_bps is None:
        raise SystemExit("give both --maker-bps and --taker-bps, or neither")
    try:
        return custom(args.maker_bps, args.taker_bps)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def _cmd_evaluate(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    strategy_dir = Path(args.strategy_dir).resolve()
    board_yaml = Path(args.board).resolve()
    risk_yaml = Path(args.risk).resolve()
    work_dir = Path(args.work_dir).resolve()
    ticks_file = Path(args.ticks_file).resolve() if args.ticks_file else None

    sid, card, eda = evaluate_strategy_once(
        repo_root=root,
        strategy_dir=strategy_dir,
        board_yaml=board_yaml,
        risk_yaml=risk_yaml,
        work_dir=work_dir,
        run_vivado=args.use_vivado,
        include_heldout=not args.no_heldout,
        dataset_seed=args.seed,
        ticks_file=ticks_file,
        fees=_fees(args),
    )

    if args.json:
        out = card.to_dict()
        out["strategy_id"] = sid
        out["eda"] = eda.to_dict()
        print(json.dumps(out, indent=2))
        return 0 if card.valid else 1

    status = (
        "[bold green]PASS[/bold green]"
        if card.valid
        else f"[bold red]FAIL ({', '.join(card.gate_failures)})[/bold red]"
    )
    console.print(f"\n[bold]TickForge Co-Design Evaluation[/bold] · Strategy: [cyan]{sid}[/cyan] · Status: {status}")
    console.print(
        f"  Board: {eda.board_id} ({eda.fpga_part}) · HDL: {eda.hdl_info.detected_language} · "
        f"Provenance: {card.latency_provenance}"
    )
    console.print(
        f"  Hardware T2T: P50={card.t2t_p50_ns:.2f} ns · P99.9={card.t2t_p999_ns:.2f} ns · "
        f"Jitter={card.jitter_ns:.2f} ns @ {card.effective_fmax_mhz:.2f} MHz"
    )

    tbl = Table(title="Latency-Aware Exchange Backtest (Train / Val / Sealed Held-Out)")
    tbl.add_column("Split")
    tbl.add_column("Net PnL (ticks)", justify="right")
    tbl.add_column("Sharpe", justify="right")
    tbl.add_column("Maker Fills", justify="right")
    tbl.add_column("Toxic Fill %", justify="right")
    tbl.add_column("Cancel Win %", justify="right")
    tbl.add_column("Max DD", justify="right")

    for name, m in [
        ("train", card.train_metrics),
        ("val", card.val_metrics),
        ("sealed_heldout", card.heldout_metrics),
    ]:
        if m is None:
            continue
        tbl.add_row(
            name,
            f"{m['net_pnl_ticks']:.1f}",
            f"{m['sharpe_ratio']:.2f}",
            str(m["maker_fills"]),
            f"{m['toxic_fill_rate']*100:.1f}%",
            f"{m['cancel_win_rate']*100:.1f}%",
            f"{m['max_drawdown_ticks']:.1f}",
        )
    console.print(tbl)

    if card.latency_sweep:
        sw = Table(title="Latency Sensitivity Sweep (Same Strategy, Val Split)")
        sw.add_column("Execution Target")
        sw.add_column("Compute Latency", justify="right")
        sw.add_column("Total Reaction", justify="right")
        sw.add_column("Net PnL (ticks)", justify="right")
        sw.add_column("Sharpe", justify="right")
        sw.add_column("Toxic Fill %", justify="right")
        sw.add_column("Cancel Win %", justify="right")
        for p in card.latency_sweep:
            sw.add_row(
                p["label"],
                f"{p['compute_latency_ns']:.1f} ns",
                f"{p['total_reaction_ns']} ns",
                f"{p['net_pnl_ticks']:.1f}",
                f"{p['sharpe_ratio']:.2f}",
                f"{p['toxic_fill_rate']*100:.1f}%",
                f"{p['cancel_win_rate']*100:.1f}%",
            )
        console.print(sw)

    console.print(
        f"  [bold]Co-Design Composite Score: {card.composite_score:.2f} / 100[/bold] "
        f"(Finance={card.financial_score:.1f} · Latency={card.latency_score:.1f} · "
        f"PPA={card.silicon_ppa_score:.1f} · Robustness={card.robustness_stability_score:.1f})"
    )
    return 0 if card.valid else 1


def _cmd_record(args: argparse.Namespace) -> int:
    cfg = CryptoFeedConfig(
        venue=args.venue,
        symbol=args.symbol,
        tick_size=args.tick_size,
        lot_size=args.lot_size,
        include_depth=not args.l1_only,
        ws_url_override=args.ws_url,
    )
    console.print(
        f"[bold]Recording Live Crypto Feed[/bold] · venue=[cyan]{cfg.venue}[/cyan] · "
        f"symbol=[cyan]{cfg.symbol}[/cyan] · duration={args.duration}s"
    )
    summary = record_live_stream(
        cfg,
        out_dir=Path(args.out_dir).resolve(),
        duration_seconds=args.duration,
        max_ticks=args.max_ticks,
    )
    if args.json:
        print(json.dumps(summary.to_dict(), indent=2))
        return 0
    console.print(
        f"[green]Recorded {summary.ticks_recorded} ticks[/green] "
        f"({summary.l1_snapshots} L1 snapshots, {summary.trades_recorded} trades, "
        f"{summary.msg_per_sec:.1f} msg/s, avg spread={summary.avg_spread_ticks:.2f} ticks)"
    )
    console.print(f"  Price range: ${summary.min_mid_usd:,.2f} – ${summary.max_mid_usd:,.2f}")
    console.print(f"  Binary stream -> {summary.ticks_bin_path}")
    return 0


def _cmd_paper(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    replay_path = Path(args.replay).resolve() if args.replay else None
    feed_cfg = (
        None
        if replay_path is not None
        else CryptoFeedConfig(
            venue=args.venue,
            symbol=args.symbol,
            tick_size=args.tick_size,
            lot_size=args.lot_size,
            include_depth=not args.l1_only,
            ws_url_override=args.ws_url,
        )
    )
    cfg = PaperSessionConfig(
        repo_root=root,
        strategy_dir=Path(args.strategy_dir).resolve(),
        board_yaml=Path(args.board).resolve(),
        risk_yaml=Path(args.risk).resolve(),
        out_dir=Path(args.out_dir).resolve(),
        feed_cfg=feed_cfg,
        replay_ticks_bin=replay_path,
        duration_seconds=args.duration,
        max_ticks=args.max_ticks,
        verify_rtl=not args.skip_rtl_audit,
        crypto_link_oneway_ns=args.link_ns,
        fees=_fees(args),
    )

    def _log_fill(ev: PaperFillEvent) -> None:
        if args.verbose_fills:
            console.print(
                f"  [dim]FILL[/dim] {ev.side:4s} {ev.qty_base:.4f} @ ${ev.price_usd:,.2f} "
                f"| inv={ev.inventory_lots:+d} lots | MTM=${ev.mtm_pnl_usd:+.4f}"
            )

    res = run_paper_trading_session(cfg, on_fill=_log_fill)
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
        return 0

    console.print(
        f"\n[bold]TickForge Shadow / Paper Trading Summary[/bold] · "
        f"mode=[cyan]{res.mode}[/cyan] · {res.venue}:{res.symbol} · strategy=[cyan]{res.strategy_id}[/cyan]"
    )
    console.print(
        f"  Ticks: {res.ticks_processed} ({res.elapsed_seconds:.2f}s) · "
        f"Orders: {res.orders_submitted} · HardRisk Rejects: {res.risk_rejections} · "
        f"Fills: {res.maker_fills} maker / {res.taker_fills} taker"
    )
    console.print(
        f"  FPGA T2T: [green]{res.fpga_t2t_ns:.2f} ns[/green] ({res.board_id}) · "
        f"Mid: ${res.final_mid_usd:,.2f} · Inv: {res.final_inventory_lots:+d} lots · "
        f"Net PnL: [bold]${res.net_pnl_usd:+.4f}[/bold] ({res.net_pnl_ticks:+.1f} ticks) · "
        f"Max DD: ${res.max_drawdown_usd:.4f}"
    )
    if res.verilator_audit is not None:
        va = res.verilator_audit
        vstat = "[bold green]PASS (100% Bit-Exact)[/bold green]" if va["passed"] else "[bold red]FAIL[/bold red]"
        console.print(
            f"  Post-Session Verilator RTL Audit: {vstat} · "
            f"P50={va['latency_p50_cycles']} cyc · P99.9={va['latency_p999_cycles']} cyc · "
            f"Jitter={va['jitter_cycles']} cyc · KillSwitch={'OK' if va['kill_switch_passed'] else 'FAIL'}"
        )
    console.print(f"  Artifacts -> {res.summary_json_path}")
    return 0


def _cmd_latency_sweep(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    _, golden = load_strategy_golden(Path(args.strategy_dir).resolve())
    risk_limits = RiskLimits.from_yaml(Path(args.risk).resolve())
    splits = generate_dataset_splits(base_seed=args.seed)
    points = run_latency_sweep(
        splits[args.split],
        golden,
        fpga_t2t_ns=args.fpga_ns,
        link_oneway_ns=args.link_ns,
        risk_limits=risk_limits,
        fees=_fees(args) or SYNTHETIC_FLAT,
    )
    print(json.dumps([p.to_dict() for p in points], indent=2))
    return 0


def _cmd_synth_ooc(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    board = load_board_profile(Path(args.board).resolve())
    res = run_vivado_ooc_synth(
        frozen_dir=root / "hardware" / "frozen",
        strategy_dir=Path(args.strategy_dir).resolve(),
        board=board,
        work_dir=Path(args.work_dir).resolve(),
        vivado_bin=args.vivado_bin,
    )
    print(json.dumps(res.to_dict(), indent=2))
    return 0 if res.passed else 1


def _cmd_autopilot(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    cfg = AutopilotConfig(
        repo_root=root,
        strategy_dir=Path(args.strategy_dir).resolve(),
        board_yaml=Path(args.board).resolve(),
        risk_yaml=Path(args.risk).resolve(),
        run_dir=Path(args.run_dir).resolve(),
        agent_type=args.agent,
        model=args.model,
        reasoning_effort=args.effort,
        script_cmd=args.script_cmd,
        run_vivado=args.use_vivado,
        dataset_seed=args.seed,
        ticks_file=Path(args.ticks_file).resolve() if args.ticks_file else None,
        fees=_fees(args),
    )
    traj = run_autopilot_campaign(
        cfg,
        iterations=args.iterations,
        invoke_agent=not args.eval_only,
    )
    for e in traj["iterations"]:
        console.print(
            f"  [cyan]Iter {e['iteration']:03d}[/cyan] ({e['agent_label']}) · valid={e['valid']} · "
            f"T2T={e['t2t_p999_ns']:.2f} ns ({e['latency_cycles']} cyc) · "
            f"val_PnL={e['val_net_pnl_ticks']:+.1f} · heldout_PnL={e['heldout_net_pnl_ticks'] or 0:+.1f} · "
            f"score={e['composite_score']:.2f}/100 · diff=+{e['rtl_lines_added']}/-{e['rtl_lines_removed']}"
        )
    console.print(f"[green]Trajectory written ->[/green] {cfg.run_dir / 'trajectory.json'}")
    best = traj.get("best_entry")
    return 0 if best and best.get("valid") else 1


def _cmd_export_site(args: argparse.Namespace) -> int:
    root = Path(args.repo_root).resolve()
    out_dir = Path(args.out_dir).resolve()
    html_p, data_p, payload = export_static_site(
        repo_root=root,
        out_dir=out_dir,
        dataset_seed=args.seed,
    )
    console.print(
        f"[green]Exported TickForge Showcase Portal[/green] · "
        f"{len(payload['strategies'])} strategies × {len(payload['boards'])} boards · "
        f"{len(payload['live_sessions'])} live Crypto sessions"
    )
    console.print(f"  HTML -> {html_p}")
    console.print(f"  JSON -> {data_p}")
    return 0


def _cmd_serve_site(args: argparse.Namespace) -> int:
    import functools
    import http.server
    import socketserver

    site_dir = Path(args.site_dir).resolve()
    if not (site_dir / "index.html").is_file():
        export_static_site(repo_root=Path(args.repo_root).resolve(), out_dir=site_dir)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site_dir))
    console.print(f"[green]Serving TickForge Showcase[/green] -> http://{args.host}:{args.port}/")
    with socketserver.TCPServer((args.host, args.port), handler) as httpd:
        httpd.serve_forever()
    return 0


def build_parser() -> argparse.ArgumentParser:
    root = _default_repo_root()
    p = argparse.ArgumentParser(prog="tickforge", description="TickForge: AI-Agent x FPGA HFT Co-Design Autopilot")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_lock = sub.add_parser("lock-frozen", help="Generate SHA-256 manifest for hardware/frozen/")
    p_lock.add_argument("--frozen-dir", default=str(root / "hardware" / "frozen"))
    p_lock.set_defaults(func=_cmd_lock_frozen)

    p_ver = sub.add_parser("verify-frozen", help="Verify SHA-256 locks on hardware/frozen/ and hardware/frozen_v2/")
    p_ver.add_argument("--frozen-dir", default=str(root / "hardware" / "frozen"))
    p_ver.set_defaults(func=_cmd_verify_frozen)

    p_ev = sub.add_parser("evaluate", help="Run full Verilator + HWForge + Latency-Aware Backtest evaluation")
    p_ev.add_argument("--repo-root", default=str(root))
    p_ev.add_argument("--strategy-dir", default=str(root / "hardware" / "strategies" / "ofi_mm_v0"))
    p_ev.add_argument("--board", default=str(root / "configs" / "boards" / "alveo_u50_hft.yaml"))
    p_ev.add_argument("--risk", default=str(root / "configs" / "risk_limits.yaml"))
    p_ev.add_argument("--work-dir", default=str(root / ".tickforge_build"))
    p_ev.add_argument("--ticks-file", default=None, help="Optional recorded .tfbin stream (e.g., from tickforge record)")
    p_ev.add_argument("--use-vivado", action="store_true", help="Run real Vivado OOC synthesis if installed")
    p_ev.add_argument("--no-heldout", action="store_true")
    p_ev.add_argument("--seed", type=int, default=20261221)
    p_ev.add_argument("--json", action="store_true")
    _add_fee_args(p_ev, "10 on recorded data, a small flat charge on synthetic data")
    p_ev.set_defaults(func=_cmd_evaluate)

    p_rec = sub.add_parser("record", help="Record live Crypto WebSocket market data (Binance / OKX) to 256-bit .tfbin")
    p_rec.add_argument("--venue", choices=["binance", "binance-vision", "binance-futures", "okx"], default="okx")
    p_rec.add_argument("--symbol", default="BTC-USDT-SWAP")
    p_rec.add_argument("--duration", type=float, default=20.0)
    p_rec.add_argument("--max-ticks", type=int, default=None)
    p_rec.add_argument("--tick-size", type=float, default=None)
    p_rec.add_argument("--lot-size", type=float, default=None)
    p_rec.add_argument("--l1-only", action="store_true")
    p_rec.add_argument("--ws-url", default=None)
    p_rec.add_argument("--out-dir", default=str(root / "data" / "recordings" / "live_capture"))
    p_rec.add_argument("--json", action="store_true")
    p_rec.set_defaults(func=_cmd_record)

    p_pap = sub.add_parser("paper", help="Run live Crypto Shadow/Paper Trading (or offline .tfbin replay) + RTL audit")
    p_pap.add_argument("--repo-root", default=str(root))
    p_pap.add_argument("--strategy-dir", default=str(root / "hardware" / "strategies" / "ofi_mm_v0"))
    p_pap.add_argument("--board", default=str(root / "configs" / "boards" / "alveo_u50_hft.yaml"))
    p_pap.add_argument("--risk", default=str(root / "configs" / "risk_limits.yaml"))
    p_pap.add_argument("--venue", choices=["binance", "binance-vision", "binance-futures", "okx"], default="okx")
    p_pap.add_argument("--symbol", default="BTC-USDT-SWAP")
    p_pap.add_argument("--replay", default=None, help="Offline replay from recorded ticks.tfbin instead of live WS")
    p_pap.add_argument("--duration", type=float, default=20.0)
    p_pap.add_argument("--max-ticks", type=int, default=None)
    p_pap.add_argument("--tick-size", type=float, default=None)
    p_pap.add_argument("--lot-size", type=float, default=None)
    p_pap.add_argument("--l1-only", action="store_true")
    p_pap.add_argument("--ws-url", default=None)
    p_pap.add_argument("--link-ns", type=float, default=15_000.0)
    p_pap.add_argument("--skip-rtl-audit", action="store_true")
    p_pap.add_argument("--verbose-fills", action="store_true")
    p_pap.add_argument("--out-dir", default=str(root / ".tickforge_runs" / "paper_session"))
    p_pap.add_argument("--json", action="store_true")
    _add_fee_args(p_pap, "10 on spot, 2 maker and 5 taker on perpetuals")
    p_pap.set_defaults(func=_cmd_paper)

    p_sw = sub.add_parser("latency-sweep", help="Measure strategy PnL sensitivity from FPGA ns to CPU us")
    p_sw.add_argument("--repo-root", default=str(root))
    p_sw.add_argument("--strategy-dir", default=str(root / "hardware" / "strategies" / "ofi_mm_v0"))
    p_sw.add_argument("--risk", default=str(root / "configs" / "risk_limits.yaml"))
    p_sw.add_argument("--split", choices=["train", "val", "sealed_heldout"], default="val")
    p_sw.add_argument("--fpga-ns", type=float, default=16.0)
    p_sw.add_argument("--link-ns", type=float, default=120.0)
    p_sw.add_argument("--seed", type=int, default=20261221)
    _add_fee_args(p_sw, "a small flat charge, since the data is synthetic")
    p_sw.set_defaults(func=_cmd_latency_sweep)

    p_ooc = sub.add_parser("synth-ooc", help="Generate HWForge Vivado OOC Tcl and run synthesis")
    p_ooc.add_argument("--repo-root", default=str(root))
    p_ooc.add_argument("--strategy-dir", default=str(root / "hardware" / "strategies" / "ofi_mm_v0"))
    p_ooc.add_argument("--board", default=str(root / "configs" / "boards" / "alveo_u50_hft.yaml"))
    p_ooc.add_argument("--work-dir", default=str(root / ".tickforge_build" / "vivado_ooc"))
    p_ooc.add_argument("--vivado-bin", default="vivado")
    p_ooc.set_defaults(func=_cmd_synth_ooc)

    p_ap = sub.add_parser("autopilot", help="Run Co-Design Autopilot Agent loop with auditable ledger")
    p_ap.add_argument("--repo-root", default=str(root))
    p_ap.add_argument("--strategy-dir", default=str(root / "hardware" / "strategies" / "ofi_mm_v0"))
    p_ap.add_argument("--board", default=str(root / "configs" / "boards" / "alveo_u50_hft.yaml"))
    p_ap.add_argument("--risk", default=str(root / "configs" / "risk_limits.yaml"))
    p_ap.add_argument("--run-dir", default=str(root / ".tickforge_runs" / "run_001"))
    p_ap.add_argument("--agent", choices=["claude-code", "codex", "gemini-cli", "script"], default="script")
    p_ap.add_argument("--model", default="claude-opus-5-5")
    p_ap.add_argument("--effort", default="high")
    p_ap.add_argument("--script-cmd", default="echo 'no-op script agent'")
    p_ap.add_argument("--iterations", type=int, default=1)
    p_ap.add_argument("--eval-only", action="store_true")
    p_ap.add_argument("--use-vivado", action="store_true")
    p_ap.add_argument("--ticks-file", default=None, help="Optional real recorded .tfbin stream for Autopilot optimization")
    p_ap.add_argument("--seed", type=int, default=20261221)
    _add_fee_args(p_ap, "10 on recorded data, a small flat charge on synthetic data")
    p_ap.set_defaults(func=_cmd_autopilot)

    p_exp = sub.add_parser("export-site", help="Export static interactive TickForge showcase portal (site/index.html)")
    p_exp.add_argument("--repo-root", default=str(root))
    p_exp.add_argument("--out-dir", default=str(root / "site"))
    p_exp.add_argument("--seed", type=int, default=20261221)
    p_exp.set_defaults(func=_cmd_export_site)

    p_srv = sub.add_parser("serve-site", help="Serve the interactive TickForge showcase portal locally")
    p_srv.add_argument("--repo-root", default=str(root))
    p_srv.add_argument("--site-dir", default=str(root / "site"))
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=18910)
    p_srv.set_defaults(func=_cmd_serve_site)

    add_gateway_parser(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
