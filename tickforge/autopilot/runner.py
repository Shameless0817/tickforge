"""Co-Design Autopilot Loop orchestrator reusing HWForge's pluggable coding agent drivers.

Runs:
  [Agent edits strategy + RTL] -> [Frozen Contract Check] -> [Verilator Bit-Exact + Cycles/Jitter]
  -> [HWForge Vivado OOC/Post-PnR Fmax] -> [Latency-Aware Exchange Backtest (Train/Val/Sealed Held-out)]
  -> [Auditable Experiment Ledger + Sanitized Diagnostic Feedback for Next Cycle]
"""

from __future__ import annotations

import importlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from hwforge.harness.agent.drivers import AgentDriverConfig, create_agent_driver

from tickforge.autopilot.ledger import ExperimentLedger, LedgerEntry, hash_strategy_tree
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
from tickforge.hardware.verilator_runner import run_verilator_verification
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
    model: str = "claude-opus-5-5"
    reasoning_effort: str = "high"
    script_cmd: str | None = None
    run_vivado: bool = False
    include_heldout: bool = True
    dataset_seed: int = 20261221


def load_strategy_golden(strategy_dir: Path) -> tuple[str, StrategyProtocol]:
    """Instantiate the fixed-point golden model declared in strategy.yaml."""
    meta = yaml.safe_load((strategy_dir / "strategy.yaml").read_text(encoding="utf-8")) or {}
    strategy_id = str(meta.get("strategy_id") or strategy_dir.name)
    spec = str(meta.get("golden_module") or "")
    if ":" not in spec:
        raise ValueError(f"strategy.yaml must declare golden_module as 'pkg.mod:ClassName', got {spec!r}")
    mod_name, cls_name = spec.split(":", 1)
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
) -> tuple[str, CoDesignScorecard, EdaSynthesisResult]:
    """Run one complete hardware + latency-aware financial evaluation cycle."""
    frozen_dir = repo_root / "hardware" / "frozen"
    tb_cpp = repo_root / "hardware" / "sim" / "tb_t2t_verilator.cpp"
    board = load_board_profile(board_yaml)
    risk_limits = RiskLimits.from_yaml(risk_yaml)
    strategy_id, golden = load_strategy_golden(strategy_dir)

    splits = _load_or_generate_splits(ticks_file=ticks_file, dataset_seed=dataset_seed)

    # 1. Cycle-accurate Verilator verification (frozen contract + -Wall lint + bit-exact + torture)
    verilator_res = run_verilator_verification(
        frozen_dir=frozen_dir,
        strategy_dir=strategy_dir,
        tb_cpp=tb_cpp,
        ticks=splits["val"][:600],
        golden=golden,
        risk_limits=risk_limits,
        build_root=work_dir / "verilator_cache",
    )

    # 2. HWForge EDA Bridge (generates deterministic OOC Tcl; runs Vivado if enabled & available)
    if run_vivado:
        eda_res = run_vivado_ooc_synth(
            frozen_dir=frozen_dir,
            strategy_dir=strategy_dir,
            board=board,
            work_dir=work_dir / "vivado_ooc",
        )
    else:
        # Still inspect HDL via hwforge.harness.hdl_policy and generate OOC Tcl for reproducibility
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

    # 3. Latency-Aware Exchange Simulation using REAL measured FPGA T2T_ns!
    sim_cfg = ExchangeSimConfig(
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
    )

    scorecard = evaluate_codesign_candidate(
        verilator=verilator_res,
        eda=eda_res,
        train_sim=train_sim,
        val_sim=val_sim,
        heldout_sim=heldout_sim,
        latency_sweep=sweep,
    )
    return strategy_id, scorecard, eda_res


def build_agent_feedback_prompt(
    *,
    strategy_dir: Path,
    scorecard: CoDesignScorecard,
    iteration: int,
) -> str:
    """Build sanitized Hardware + Financial feedback prompt (never leaks sealed_heldout ticks)."""
    sanitized = {
        "iteration": iteration,
        "valid": scorecard.valid,
        "gate_failures": list(scorecard.gate_failures),
        "hardware": scorecard.to_dict()["hardware"],
        "train": scorecard.train_metrics,
        "val": scorecard.val_metrics,
        "fpga_vs_cpu_pnl_advantage_ticks": round(scorecard.fpga_vs_cpu_pnl_advantage_ticks, 2),
        "overfit_warning": scorecard.overfit_warning,
        "scores": scorecard.to_dict()["scores"],
    }
    return (
        f"You are TickForge Co-Design Autopilot (iteration {iteration}).\n"
        f"Editable strategy directory: {strategy_dir}\n"
        "RULES:\n"
        "1. NEVER modify anything under hardware/frozen/ (SHA-256 locked shell & hard risk guard).\n"
        "2. Keep golden.py and rtl/strategy_core.sv 100% bit-exact, zero-jitter, Verilator -Wall clean.\n"
        "3. Jointly optimize tick-to-trade latency (cycles & Fmax) AND out-of-sample risk-adjusted PnL.\n"
        f"Latest sanitized evaluation:\n{json.dumps(sanitized, indent=2)}\n"
    )


def run_autopilot_iteration(
    cfg: AutopilotConfig,
    *,
    iteration: int = 1,
    invoke_agent: bool = True,
) -> dict[str, Any]:
    """Execute one auditable Autopilot Co-Design iteration and append to the ledger."""
    ledger = ExperimentLedger(cfg.run_dir)
    iter_dir = cfg.run_dir / f"iter_{iteration:03d}"
    iter_dir.mkdir(parents=True, exist_ok=True)

    # Pre-agent baseline / current state evaluation
    strategy_id, scorecard, eda_res = evaluate_strategy_once(
        repo_root=cfg.repo_root,
        strategy_dir=cfg.strategy_dir,
        board_yaml=cfg.board_yaml,
        risk_yaml=cfg.risk_yaml,
        work_dir=iter_dir,
        run_vivado=cfg.run_vivado,
        include_heldout=cfg.include_heldout,
        dataset_seed=cfg.dataset_seed,
    )

    agent_rc: int | None = None
    if invoke_agent:
        prompt = build_agent_feedback_prompt(
            strategy_dir=cfg.strategy_dir,
            scorecard=scorecard,
            iteration=iteration,
        )
        driver = create_agent_driver(
            AgentDriverConfig(
                agent_type=cfg.agent_type,
                model=cfg.model,
                reasoning_effort=cfg.reasoning_effort,
                script_cmd=cfg.script_cmd,
            )
        )
        cmd = driver.build_command(prompt=prompt, workdir=cfg.strategy_dir)
        proc = subprocess.run(cmd, cwd=str(cfg.repo_root), capture_output=True, text=True, check=False)
        agent_rc = proc.returncode
        (iter_dir / "agent_stdout.log").write_text(proc.stdout, encoding="utf-8")
        (iter_dir / "agent_stderr.log").write_text(proc.stderr, encoding="utf-8")

        # Re-evaluate post-agent changes
        strategy_id, scorecard, eda_res = evaluate_strategy_once(
            repo_root=cfg.repo_root,
            strategy_dir=cfg.strategy_dir,
            board_yaml=cfg.board_yaml,
            risk_yaml=cfg.risk_yaml,
            work_dir=iter_dir,
            run_vivado=cfg.run_vivado,
            include_heldout=cfg.include_heldout,
            dataset_seed=cfg.dataset_seed,
        )

    report = scorecard.to_dict()
    report["strategy_id"] = strategy_id
    report["iteration"] = iteration
    report["agent_returncode"] = agent_rc
    report["eda"] = eda_res.to_dict()
    (iter_dir / "evaluation_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    val_m = scorecard.val_metrics
    ho_m = scorecard.heldout_metrics
    entry = LedgerEntry(
        iteration=iteration,
        timestamp=time.time(),
        strategy_id=strategy_id,
        content_sha256=hash_strategy_tree(cfg.strategy_dir),
        hdl_language=eda_res.hdl_info.detected_language,
        valid=scorecard.valid,
        composite_score=scorecard.composite_score,
        t2t_p999_ns=scorecard.t2t_p999_ns,
        jitter_cycles=0 if scorecard.hard_gates.get("zero_jitter_ok") else 1,
        val_net_pnl_ticks=float(val_m["net_pnl_ticks"]),
        val_sharpe=float(val_m["sharpe_ratio"]),
        heldout_net_pnl_ticks=float(ho_m["net_pnl_ticks"]) if ho_m else None,
        heldout_sharpe=float(ho_m["sharpe_ratio"]) if ho_m else None,
        fpga_vs_cpu_pnl_adv=scorecard.fpga_vs_cpu_pnl_advantage_ticks,
        overfit_warning=scorecard.overfit_warning,
        gate_failures=scorecard.gate_failures,
    )
    ledger.append(entry)
    return report
