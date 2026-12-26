"""Co-Design Autopilot Loop orchestrator with fresh golden loading, RTL diff capture & rollback safety.

Runs:
  [Iter 0 Seed Baseline] -> Loop i=1..N:
    [Agent edits rtl/strategy_core.sv + golden.py + HYPOTHESIS.md]
    -> [Frozen Contract Check] -> [Verilator Bit-Exact + Cycles/Jitter]
    -> [HWForge Vivado OOC/Post-PnR Fmax] -> [Latency-Aware Exchange Backtest (Train/Val/Sealed Held-out)]
    -> [Unified RTL Diff Capture + Rollback on Gate Failure + Auditable Experiment Ledger]
"""

from __future__ import annotations

import difflib
import importlib
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from tickforge._hwforge_compat import AgentDriverConfig, create_agent_driver
from tickforge.autopilot.ledger import ExperimentLedger, LedgerEntry, hash_strategy_tree
from tickforge.exchange.fees import CRYPTO_SPOT_BASE, SYNTHETIC_FLAT, FeeSchedule
from tickforge.exchange.simulator import (
    ExchangeSimConfig,
    StrategyProtocol,
    run_latency_aware_simulation,
    run_latency_sweep,
)
from tickforge.hardware.eda_bridge import (
    EdaSynthesisResult,
    compute_physical_latency_ns,
    load_board_profile,
    run_vivado_ooc_synth,
)
from tickforge.hardware.verilator_runner import VerilatorRunResult, run_verilator_verification
from tickforge.protocol.adapters import generate_dataset_splits
from tickforge.protocol.wire import TickMsg, read_ticks_bin
from tickforge.risk.guard import RiskLimits
from tickforge.scoring.codesign_score import CoDesignScorecard, evaluate_codesign_candidate


@dataclass(frozen=True)
class AutopilotConfig:
    repo_root: Path
    strategy_dir: Path
    board_yaml: Path
    risk_yaml: Path
    run_dir: Path
    agent_type: str = "script"  # "claude-code" | "codex" | "gemini-cli" | "script"
    model: str = "gpt-6.3-astra"
    reasoning_effort: str = "high"
    script_cmd: str | None = None
    run_vivado: bool = False
    include_heldout: bool = True
    dataset_seed: int = 20261221
    ticks_file: Path | None = None
    fees: FeeSchedule | None = None  # None: see default_fees
    agent_timeout_seconds: float = 240.0


def load_strategy_golden(strategy_dir: Path) -> tuple[str, StrategyProtocol]:
    """Instantiate the fixed-point golden model fresh from disk (avoids stale module cache across iterations)."""
    meta = yaml.safe_load((strategy_dir / "strategy.yaml").read_text(encoding="utf-8")) or {}
    strategy_id = str(meta.get("strategy_id") or strategy_dir.name)
    spec = str(meta.get("golden_module") or "")
    if ":" not in spec:
        raise ValueError(f"strategy.yaml must declare golden_module as 'pkg.mod:ClassName', got {spec!r}")
    mod_name, cls_name = spec.split(":", 1)

    golden_file = strategy_dir / "golden.py"
    if golden_file.is_file():
        unique_name = f"_tf_golden_{strategy_id}_{time.time_ns()}"
        mod_spec = importlib.util.spec_from_file_location(unique_name, golden_file)
        if mod_spec is not None and mod_spec.loader is not None:
            mod = importlib.util.module_from_spec(mod_spec)
            sys.modules[unique_name] = mod
            mod_spec.loader.exec_module(mod)
            cls = getattr(mod, cls_name)
            return strategy_id, cls()

    mod = importlib.import_module(mod_name)
    cls = getattr(mod, cls_name)
    return strategy_id, cls()


def _load_or_generate_splits(
    *,
    ticks_file: Path | None,
    dataset_seed: int,
) -> dict[str, list[TickMsg]]:
    if ticks_file is None:
        return generate_dataset_splits(base_seed=dataset_seed)
    all_ticks = read_ticks_bin(ticks_file)
    if len(all_ticks) < 30:
        raise ValueError(f"ticks_file must contain at least 30 ticks for train/val/heldout split, got {len(all_ticks)}")
    n = len(all_ticks)
    i1 = max(10, int(n * 0.40))
    i2 = max(i1 + 10, int(n * 0.70))
    return {
        "train": all_ticks[:i1],
        "val": all_ticks[i1:i2],
        "sealed_heldout": all_ticks[i2:],
    }


def default_fees(ticks_file: Path | None) -> FeeSchedule:
    """Recorded market data pays real fees; only the generated market uses its flat charge."""
    return SYNTHETIC_FLAT if ticks_file is None else CRYPTO_SPOT_BASE


def evaluate_strategy_once(
    *,
    repo_root: Path,
    strategy_dir: Path,
    board_yaml: Path,
    risk_yaml: Path,
    work_dir: Path,
    run_vivado: bool = False,
    include_heldout: bool = True,
    dataset_seed: int = 20261221,
    ticks_file: Path | None = None,
    fees: FeeSchedule | None = None,
) -> tuple[str, CoDesignScorecard, EdaSynthesisResult]:
    """Run one complete hardware + latency-aware financial evaluation cycle."""
    sid, card, eda, _ = _evaluate_strategy_detailed(
        repo_root=repo_root,
        strategy_dir=strategy_dir,
        board_yaml=board_yaml,
        risk_yaml=risk_yaml,
        work_dir=work_dir,
        run_vivado=run_vivado,
        include_heldout=include_heldout,
        dataset_seed=dataset_seed,
        ticks_file=ticks_file,
        fees=fees,
    )
    return sid, card, eda


def _evaluate_strategy_detailed(
    *,
    repo_root: Path,
    strategy_dir: Path,
    board_yaml: Path,
    risk_yaml: Path,
    work_dir: Path,
    run_vivado: bool = False,
    include_heldout: bool = True,
    dataset_seed: int = 20261221,
    ticks_file: Path | None = None,
    fees: FeeSchedule | None = None,
    score_on_heldout: bool = True,
) -> tuple[str, CoDesignScorecard, EdaSynthesisResult, VerilatorRunResult]:
    frozen_dir = repo_root / "hardware" / "frozen"
    tb_cpp = repo_root / "hardware" / "sim" / "tb_t2t_verilator.cpp"
    board = load_board_profile(board_yaml)
    risk_limits = RiskLimits.from_yaml(risk_yaml)
    strategy_id, golden = load_strategy_golden(strategy_dir)

    splits = _load_or_generate_splits(ticks_file=ticks_file, dataset_seed=dataset_seed)

    verilator_res = run_verilator_verification(
        frozen_dir=frozen_dir,
        strategy_dir=strategy_dir,
        tb_cpp=tb_cpp,
        ticks=splits["val"][:600],
        golden=golden,
        risk_limits=risk_limits,
        build_root=work_dir / "verilator_cache",
    )

    if run_vivado:
        eda_res = run_vivado_ooc_synth(
            frozen_dir=frozen_dir,
            strategy_dir=strategy_dir,
            board=board,
            work_dir=work_dir / "vivado_ooc",
        )
    else:
        eda_res = run_vivado_ooc_synth(
            frozen_dir=frozen_dir,
            strategy_dir=strategy_dir,
            board=board,
            work_dir=work_dir / "vivado_ooc",
            vivado_bin="__skip_vivado_boardless_fast__",
        )

    fmax = eda_res.effective_fmax_mhz if eda_res.effective_fmax_mhz > 0 else board.target_clock_mhz
    p999_cyc = max(1, verilator_res.latency_p999_cycles)
    t2t_ns = compute_physical_latency_ns(p999_cyc, fmax)

    fees = fees or default_fees(ticks_file)
    sim_cfg = ExchangeSimConfig(
        fees=fees,
        compute_latency_ns=t2t_ns,
        link_oneway_ns=board.estimated_mac_phy_oneway_ns,
    )
    train_sim = run_latency_aware_simulation(splits["train"], golden, sim_cfg=sim_cfg, risk_limits=risk_limits)
    val_sim = run_latency_aware_simulation(splits["val"], golden, sim_cfg=sim_cfg, risk_limits=risk_limits)
    heldout_sim = (
        run_latency_aware_simulation(splits["sealed_heldout"], golden, sim_cfg=sim_cfg, risk_limits=risk_limits)
        if include_heldout
        else None
    )
    sweep = run_latency_sweep(
        splits["val"],
        golden,
        fpga_t2t_ns=t2t_ns,
        link_oneway_ns=board.estimated_mac_phy_oneway_ns,
        risk_limits=risk_limits,
        fees=fees,
    )

    scorecard = evaluate_codesign_candidate(
        verilator=verilator_res,
        eda=eda_res,
        train_sim=train_sim,
        val_sim=val_sim,
        heldout_sim=heldout_sim,
        score_on_heldout=score_on_heldout,
        latency_sweep=sweep,
    )
    return strategy_id, scorecard, eda_res, verilator_res


def _compute_unified_diff(before_text: str, after_text: str, label: str) -> tuple[int, int, str]:
    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(),
            after_text.splitlines(),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=2,
            lineterm="",
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    excerpt = "\n".join(diff_lines[:48])
    return added, removed, excerpt


def _snapshot_strategy(strategy_dir: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for rel in ("rtl/strategy_core.sv", "golden.py", "strategy.yaml", "HYPOTHESIS.md"):
        src = strategy_dir / rel
        if src.is_file():
            dst = dest_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def _restore_strategy(src_dir: Path, strategy_dir: Path) -> None:
    for rel in ("rtl/strategy_core.sv", "golden.py", "strategy.yaml"):
        src = src_dir / rel
        if src.is_file():
            dst = strategy_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def build_agent_feedback_prompt(
    *,
    strategy_dir: Path,
    board_yaml: Path,
    scorecard: CoDesignScorecard,
    verilator: VerilatorRunResult | None,
    iteration: int,
    history: list[dict[str, Any]] | None = None,
    ticks_file: Path | None = None,
    fees: FeeSchedule | None = None,
) -> str:
    """Build sanitized Hardware + Financial feedback prompt (NEVER leaks sealed_heldout metrics or ticks)."""
    ticks_flag = f" --ticks-file {ticks_file}" if ticks_file is not None else ""
    if fees is not None:
        ticks_flag += f" --maker-bps {fees.maker_bps:g} --taker-bps {fees.taker_bps:g}"
    sanitized_history = [
        {
            "iter": h["iteration"],
            "valid": h["valid"],
            "cycles": h.get("latency_cycles"),
            "t2t_ns": h["t2t_p999_ns"],
            "val_pnl": h["val_net_pnl_ticks"],
            "val_sharpe": h["val_sharpe"],
            "val_max_dd": h.get("val_max_dd"),
            "overfit": h["overfit_warning"],
            "hypothesis": h.get("hypothesis", "")[:140],
            "gate_failures": h["gate_failures"],
        }
        for h in (history or [])
    ]
    sanitized = {
        "iteration": iteration,
        "valid": scorecard.valid,
        "gate_failures": list(scorecard.gate_failures),
        "verilator_errors": list(verilator.errors) if verilator else [],
        "latency_cycles": verilator.latency_p999_cycles if verilator else None,
        "hardware": scorecard.to_dict()["hardware"],
        "train": scorecard.train_metrics,
        "val": scorecard.val_metrics,
        "fpga_vs_cpu_pnl_advantage_ticks": round(scorecard.fpga_vs_cpu_pnl_advantage_ticks, 2),
        "overfit_warning": scorecard.overfit_warning,
        "scores": scorecard.to_dict()["scores"],
        "fees": (fees or default_fees(ticks_file)).to_dict(),
        "prior_iterations": sanitized_history,
    }
    return (
        f"You are TickForge Co-Design Autopilot (iteration {iteration}).\n"
        f"Editable strategy directory ONLY: {strategy_dir}\n"
        "STRICT RULES:\n"
        "1. ONLY edit files inside the editable strategy directory: rtl/strategy_core.sv, golden.py, strategy.yaml, and HYPOTHESIS.md.\n"
        "2. NEVER touch hardware/frozen/, tickforge/, tests/, or any other strategy directory.\n"
        "3. Keep rtl/strategy_core.sv and golden.py 100% BIT-EXACT, ZERO-JITTER (II=1), Verilator -Wall ZERO-WARNING, and synthesizable SystemVerilog-2012 (shift/add fixed-point, avoid DSP bloat).\n"
        "4. Write a concise 1-2 sentence explanation of THIS iteration's hardware+alpha change into "
        f"{strategy_dir / 'HYPOTHESIS.md'}.\n"
        "5. Before finishing, ALWAYS self-verify with:\n"
        f"   uv run tickforge evaluate --strategy-dir {strategy_dir} --board {board_yaml}{ticks_flag} --no-heldout --json\n"
        "   and fix any Verilator lint or bit-exact mismatch before exiting!\n"
        "6. Optimize BOTH hardware pipeline latency (fewer cycles, 0 jitter) AND out-of-sample Val Sharpe/PnL & low MaxDD without overfitting Train. PnL is after the fees below; a strategy that loses money on Val gets no financial score.\n"
        f"Latest sanitized diagnostics (sealed_heldout is strictly hidden):\n{json.dumps(sanitized, indent=2)}\n"
    )


def _make_ledger_entry(
    *,
    iteration: int,
    strategy_id: str,
    strategy_dir: Path,
    agent_label: str,
    scorecard: CoDesignScorecard,
    eda_res: EdaSynthesisResult,
    verilator_res: VerilatorRunResult,
    hypothesis: str = "",
    rtl_added: int = 0,
    rtl_removed: int = 0,
    rtl_diff_excerpt: str = "",
    rolled_back: bool = False,
) -> LedgerEntry:
    val_m = scorecard.val_metrics
    ho_m = scorecard.heldout_metrics
    return LedgerEntry(
        iteration=iteration,
        timestamp=time.time(),
        strategy_id=strategy_id,
        agent_label=agent_label,
        content_sha256=hash_strategy_tree(strategy_dir),
        hdl_language=eda_res.hdl_info.detected_language,
        valid=scorecard.valid,
        composite_score=scorecard.composite_score,
        latency_cycles=verilator_res.latency_p999_cycles,
        t2t_p999_ns=scorecard.t2t_p999_ns,
        jitter_cycles=verilator_res.jitter_cycles,
        val_net_pnl_ticks=float(val_m["net_pnl_ticks"]),
        val_sharpe=float(val_m["sharpe_ratio"]),
        val_max_dd=float(val_m["max_drawdown_ticks"]),
        cancel_win_rate=float(val_m["cancel_win_rate"]),
        heldout_net_pnl_ticks=float(ho_m["net_pnl_ticks"]) if ho_m else None,
        heldout_sharpe=float(ho_m["sharpe_ratio"]) if ho_m else None,
        fpga_vs_cpu_pnl_adv=scorecard.fpga_vs_cpu_pnl_advantage_ticks,
        overfit_warning=scorecard.overfit_warning,
        gate_failures=scorecard.gate_failures,
        hypothesis=hypothesis,
        rtl_lines_added=rtl_added,
        rtl_lines_removed=rtl_removed,
        rtl_diff_excerpt=rtl_diff_excerpt,
        rolled_back=rolled_back,
    )


def run_autopilot_iteration(
    cfg: AutopilotConfig,
    *,
    iteration: int = 1,
    invoke_agent: bool = True,
    best_snapshot_dir: Path | None = None,
    best_val_score: float = -1.0,
) -> dict[str, Any]:
    """Execute one auditable Autopilot Co-Design iteration, capturing RTL diff & rolling back on invalid gate."""
    ledger = ExperimentLedger(cfg.run_dir)
    iter_dir = cfg.run_dir / f"iter_{iteration:03d}"
    iter_dir.mkdir(parents=True, exist_ok=True)
    rtl_path = cfg.strategy_dir / "rtl" / "strategy_core.sv"
    before_rtl = rtl_path.read_text(encoding="utf-8") if rtl_path.is_file() else ""

    strategy_id, scorecard, eda_res, verilator_res = _evaluate_strategy_detailed(
        repo_root=cfg.repo_root,
        strategy_dir=cfg.strategy_dir,
        board_yaml=cfg.board_yaml,
        risk_yaml=cfg.risk_yaml,
        work_dir=iter_dir / "pre",
        run_vivado=cfg.run_vivado,
        include_heldout=cfg.include_heldout,
        dataset_seed=cfg.dataset_seed,
        ticks_file=cfg.ticks_file,
        fees=cfg.fees,
        # The score is shown to the agent and picks the winner, so it must not see sealed data.
        score_on_heldout=False,
    )

    agent_rc: int | None = None
    agent_label = f"{cfg.agent_type}:{cfg.model}" if invoke_agent else "baseline"
    if invoke_agent:
        prompt = build_agent_feedback_prompt(
            strategy_dir=cfg.strategy_dir,
            board_yaml=cfg.board_yaml,
            scorecard=scorecard,
            verilator=verilator_res,
            iteration=iteration,
            history=ledger.read_all(),
            ticks_file=cfg.ticks_file,
            fees=cfg.fees,
        )
        driver = create_agent_driver(
            AgentDriverConfig(
                agent_type=cfg.agent_type,
                model=cfg.model,
                reasoning_effort=cfg.reasoning_effort,
                script_cmd=cfg.script_cmd,
            )
        )
        cmd = driver.build_command(prompt=prompt, workdir=cfg.repo_root)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cfg.repo_root),
                capture_output=True,
                text=True,
                timeout=cfg.agent_timeout_seconds,
                check=False,
            )
            agent_rc = proc.returncode
            (iter_dir / "agent_stdout.log").write_text(proc.stdout, encoding="utf-8")
            (iter_dir / "agent_stderr.log").write_text(proc.stderr, encoding="utf-8")
        except subprocess.TimeoutExpired as exc:
            agent_rc = 124
            (iter_dir / "agent_stderr.log").write_text(f"agent timed out: {exc}\n", encoding="utf-8")

        strategy_id, scorecard, eda_res, verilator_res = _evaluate_strategy_detailed(
            repo_root=cfg.repo_root,
            strategy_dir=cfg.strategy_dir,
            board_yaml=cfg.board_yaml,
            risk_yaml=cfg.risk_yaml,
            work_dir=iter_dir / "post",
            run_vivado=cfg.run_vivado,
            include_heldout=cfg.include_heldout,
            dataset_seed=cfg.dataset_seed,
            ticks_file=cfg.ticks_file,
            fees=cfg.fees,
            score_on_heldout=False,
        )

    after_rtl = rtl_path.read_text(encoding="utf-8") if rtl_path.is_file() else ""
    rtl_added, rtl_removed, rtl_diff_excerpt = _compute_unified_diff(
        before_rtl, after_rtl, "rtl/strategy_core.sv"
    )
    (iter_dir / "rtl.diff").write_text(rtl_diff_excerpt + "\n", encoding="utf-8")

    hyp_path = cfg.strategy_dir / "HYPOTHESIS.md"
    hypothesis = (
        hyp_path.read_text(encoding="utf-8").strip().splitlines()[0][:280]
        if hyp_path.is_file() and hyp_path.read_text(encoding="utf-8").strip()
        else ("Seed baseline evaluation before agent edits." if not invoke_agent else "Agent co-design iteration.")
    )

    # Smart rollback: if candidate broke hard gates, log honestly and restore best valid snapshot
    rolled_back = False
    if invoke_agent and best_snapshot_dir is not None and best_snapshot_dir.is_dir():
        if not scorecard.valid:
            _restore_strategy(best_snapshot_dir, cfg.strategy_dir)
            rolled_back = True
        elif scorecard.composite_score >= best_val_score:
            _snapshot_strategy(cfg.strategy_dir, best_snapshot_dir)

    report = scorecard.to_dict()
    report["strategy_id"] = strategy_id
    report["iteration"] = iteration
    report["agent_label"] = agent_label
    report["agent_returncode"] = agent_rc
    report["hypothesis"] = hypothesis
    report["rtl_lines_added"] = rtl_added
    report["rtl_lines_removed"] = rtl_removed
    report["rolled_back"] = rolled_back
    report["eda"] = eda_res.to_dict()
    (iter_dir / "evaluation_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    entry = _make_ledger_entry(
        iteration=iteration,
        strategy_id=strategy_id,
        strategy_dir=cfg.strategy_dir,
        agent_label=agent_label,
        scorecard=scorecard,
        eda_res=eda_res,
        verilator_res=verilator_res,
        hypothesis=hypothesis,
        rtl_added=rtl_added,
        rtl_removed=rtl_removed,
        rtl_diff_excerpt=rtl_diff_excerpt,
        rolled_back=rolled_back,
    )
    ledger.append(entry)
    return report


def run_autopilot_campaign(
    cfg: AutopilotConfig,
    *,
    iterations: int = 4,
    invoke_agent: bool = True,
) -> dict[str, Any]:
    """Run a full multi-iteration Co-Design campaign starting from Iter 0 baseline and exporting trajectory.json."""
    ledger = ExperimentLedger(cfg.run_dir)
    best_snap = cfg.run_dir / "best_snapshot"
    board = load_board_profile(cfg.board_yaml)

    # Iteration 0: Record initial seed baseline cleanly
    base_rep = run_autopilot_iteration(cfg, iteration=0, invoke_agent=False)
    best_score = float(base_rep["scores"]["composite_score"]) if base_rep.get("valid") else -1.0
    if base_rep.get("valid"):
        _snapshot_strategy(cfg.strategy_dir, best_snap)

    for i in range(1, iterations + 1):
        rep = run_autopilot_iteration(
            cfg,
            iteration=i,
            invoke_agent=invoke_agent,
            best_snapshot_dir=best_snap,
            best_val_score=best_score,
        )
        if rep.get("valid") and float(rep["scores"]["composite_score"]) >= best_score:
            best_score = float(rep["scores"]["composite_score"])

    # Restore best valid snapshot at campaign end so strategy_dir holds the winning design
    if best_snap.is_dir():
        _restore_strategy(best_snap, cfg.strategy_dir)

    return ledger.export_trajectory(
        campaign_meta={
            "campaign_id": cfg.run_dir.name,
            "agent": f"{cfg.agent_type}:{cfg.model}",
            "reasoning_effort": cfg.reasoning_effort,
            "board_id": board.board_id,
            "board_name": board.board_name,
            "target_clock_mhz": board.target_clock_mhz,
            "dataset_seed": cfg.dataset_seed,
            "fees": (cfg.fees or default_fees(cfg.ticks_file)).to_dict(),
            "scored_on": "val",
            "finished_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    )
