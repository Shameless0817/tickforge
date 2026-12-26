"""Unified Co-Design Evaluator: Hardware Deterministic Latency x Latency-Aware OOS Financial Alpha."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tickforge.exchange.simulator import ExchangeSimResult, LatencySweepPoint
from tickforge.hardware.eda_bridge import EdaSynthesisResult, compute_physical_latency_ns
from tickforge.hardware.verilator_runner import VerilatorRunResult


def _clamp100(v: float) -> float:
    return max(0.0, min(100.0, float(v)))


@dataclass(frozen=True)
class CoDesignScorecard:
    valid: bool
    hard_gates: dict[str, bool]
    gate_failures: tuple[str, ...]
    # Physical hardware metrics
    t2t_p50_ns: float
    t2t_p999_ns: float
    t2t_max_ns: float
    jitter_ns: float
    effective_fmax_mhz: float
    latency_provenance: str
    # Financial metrics (train / val / sealed held-out)
    train_metrics: dict[str, Any]
    val_metrics: dict[str, Any]
    heldout_metrics: dict[str, Any] | None
    latency_sweep: tuple[dict[str, Any], ...]
    fpga_vs_cpu_pnl_advantage_ticks: float
    overfit_warning: bool
    # Unified 4-pillar Co-Design scores (0-100)
    financial_score: float
    latency_score: float
    silicon_ppa_score: float
    robustness_stability_score: float
    composite_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "hard_gates": dict(self.hard_gates),
            "gate_failures": list(self.gate_failures),
            "hardware": {
                "t2t_p50_ns": round(self.t2t_p50_ns, 3),
                "t2t_p999_ns": round(self.t2t_p999_ns, 3),
                "t2t_max_ns": round(self.t2t_max_ns, 3),
                "jitter_ns": round(self.jitter_ns, 3),
                "effective_fmax_mhz": round(self.effective_fmax_mhz, 2),
                "latency_provenance": self.latency_provenance,
            },
            "financial": {
                "train": self.train_metrics,
                "val": self.val_metrics,
                "sealed_heldout": self.heldout_metrics,
                "fpga_vs_cpu_pnl_advantage_ticks": round(self.fpga_vs_cpu_pnl_advantage_ticks, 3),
                "overfit_warning": self.overfit_warning,
            },
            "latency_sweep": list(self.latency_sweep),
            "scores": {
                "financial_score": round(self.financial_score, 2),
                "latency_score": round(self.latency_score, 2),
                "silicon_ppa_score": round(self.silicon_ppa_score, 2),
                "robustness_stability_score": round(self.robustness_stability_score, 2),
                "composite_score": round(self.composite_score, 2),
            },
        }


def evaluate_codesign_candidate(
    *,
    verilator: VerilatorRunResult,
    eda: EdaSynthesisResult,
    train_sim: ExchangeSimResult,
    val_sim: ExchangeSimResult,
    heldout_sim: ExchangeSimResult | None = None,
    score_on_heldout: bool = True,
    latency_sweep: list[LatencySweepPoint] | None = None,
    target_t2t_ns: float = 20.0,
) -> CoDesignScorecard:
    """Compute hard gates and weighted 0-100 Co-Design Autopilot score."""
    fmax = eda.effective_fmax_mhz if eda.effective_fmax_mhz > 0 else 250.0
    p50_ns = compute_physical_latency_ns(max(1, verilator.latency_p50_cycles), fmax)
    p999_ns = compute_physical_latency_ns(max(1, verilator.latency_p999_cycles), fmax)
    max_ns = compute_physical_latency_ns(max(1, verilator.latency_max_cycles), fmax)
    jitter_ns = (verilator.jitter_cycles * 1000.0) / fmax

    hard_gates = {
        "frozen_contract_ok": verilator.frozen_contract_ok,
        "bit_exact_ok": verilator.bit_exact_ok,
        "protocol_torture_ok": (
            verilator.backpressure_passed
            and verilator.reset_torture_passed
            and verilator.kill_switch_passed
        ),
        "zero_jitter_ok": verilator.jitter_cycles == 0,
        "eda_timing_area_ok": eda.passed,
        "risk_compliance_ok": (val_sim.risk_rejections == 0 and train_sim.risk_rejections == 0),
    }
    failures = tuple(k for k, ok in hard_gates.items() if not ok)
    valid = len(failures) == 0

    # Latency advantage over CPU baseline
    fpga_vs_cpu_adv = 0.0
    sweep_dicts = tuple(p.to_dict() for p in (latency_sweep or ()))
    if latency_sweep and len(latency_sweep) >= 2:
        fpga_vs_cpu_adv = latency_sweep[0].net_pnl_ticks - latency_sweep[-1].net_pnl_ticks

    # Overfit audit (inspired by EvoQuantLab: flag sharp train -> val Sharpe collapse)
    overfit_warning = (
        train_sim.sharpe_ratio > 1.0 and val_sim.sharpe_ratio < 0.45 * train_sim.sharpe_ratio
    )

    # A final judge may score sealed data. Anything shown to an optimiser, or used to pick a
    # winner, must pass score_on_heldout=False so the sealed split stays sealed.
    eval_sim = heldout_sim if heldout_sim is not None and score_on_heldout else val_sim

    if not valid:
        return CoDesignScorecard(
            valid=False,
            hard_gates=hard_gates,
            gate_failures=failures,
            t2t_p50_ns=p50_ns,
            t2t_p999_ns=p999_ns,
            t2t_max_ns=max_ns,
            jitter_ns=jitter_ns,
            effective_fmax_mhz=fmax,
            latency_provenance=eda.provenance,
            train_metrics=train_sim.to_dict(),
            val_metrics=val_sim.to_dict(),
            heldout_metrics=heldout_sim.to_dict() if heldout_sim else None,
            latency_sweep=sweep_dicts,
            fpga_vs_cpu_pnl_advantage_ticks=fpga_vs_cpu_adv,
            overfit_warning=overfit_warning,
            financial_score=0.0,
            latency_score=0.0,
            silicon_ppa_score=0.0,
            robustness_stability_score=0.0,
            composite_score=0.0,
        )

    # 1. Financial Axis (45%): Sharpe (45 pts) + Net PnL/lot edge (25 pts) + Low Toxic Fill Rate (15 pts) + Drawdown Control (15 pts)
    sharpe_pts = _clamp100(max(0.0, eval_sim.sharpe_ratio) / 3.0 * 45.0)
    edge_pts = _clamp100(max(0.0, eval_sim.pnl_per_lot_ticks) / 0.6 * 25.0)
    toxic_pts = max(0.0, 15.0 * (1.0 - min(1.0, eval_sim.toxic_fill_rate / 0.40)))
    dd_ratio = eval_sim.max_drawdown_ticks / max(100.0, abs(eval_sim.net_pnl_ticks) + 100.0)
    dd_pts = max(0.0, 15.0 * (1.0 - min(1.0, dd_ratio)))
    # A strategy that loses money after fees earns nothing here: a low toxic-fill rate or a
    # controlled drawdown is not credit for a losing book.
    financial_score = (
        _clamp100(sharpe_pts + edge_pts + toxic_pts + dd_pts) if eval_sim.net_pnl_ticks > 0 else 0.0
    )

    # 2. Hardware Latency Axis (25%): P99.9 T2T_ns vs target_t2t_ns + FPGA-vs-CPU PnL advantage bonus
    lat_ratio = target_t2t_ns / max(1.0, p999_ns)
    lat_base = min(85.0, 75.0 * lat_ratio)
    adv_bonus = min(15.0, max(0.0, fpga_vs_cpu_adv / 150.0 * 15.0))
    latency_score = _clamp100(lat_base + adv_bonus)

    # 3. Silicon PPA Axis (20%): Uses real Vivado Post-PnR timing/utilization/power when available
    if eda.timing is not None and eda.utilization is not None:
        wns = eda.timing.kernel_wns_ns if eda.timing.kernel_wns_ns is not None else eda.timing.wns_ns
        slack_pts = min(40.0, 20.0 + 40.0 * max(0.0, wns))
        area_pts = max(0.0, 40.0 * (1.0 - eda.utilization.lut_pct / 40.0))
        pwr_pts = (
            max(0.0, 20.0 * (1.0 - eda.power.total_on_chip_power_w / 35.0))
            if eda.power is not None
            else 14.0
        )
        silicon_ppa_score = _clamp100(slack_pts + area_pts + pwr_pts)
    else:
        # Pre-PnR estimate (honestly capped below Post-PnR full credit to incentivize running Vivado!)
        silicon_ppa_score = 70.0

    # 4. Robustness & Anti-Overfit Stability Axis (10%)
    clean_pts = 50.0
    audit = verilator.rtl_audit
    clean_pts -= (
        15.0 * audit.inferred_latches
        + 15.0 * audit.comb_loops_or_multidriven
        + 10.0 * audit.blocking_in_seq
        + 3.0 * audit.width_or_lint_warnings
    )
    clean_pts = max(0.0, clean_pts)
    stability_pts = 20.0 if overfit_warning else 50.0
    robustness_stability_score = _clamp100(clean_pts + stability_pts)

    composite = _clamp100(
        0.45 * financial_score
        + 0.25 * latency_score
        + 0.20 * silicon_ppa_score
        + 0.10 * robustness_stability_score
    )

    return CoDesignScorecard(
        valid=True,
        hard_gates=hard_gates,
        gate_failures=(),
        t2t_p50_ns=p50_ns,
        t2t_p999_ns=p999_ns,
        t2t_max_ns=max_ns,
        jitter_ns=jitter_ns,
        effective_fmax_mhz=fmax,
        latency_provenance=eda.provenance,
        train_metrics=train_sim.to_dict(),
        val_metrics=val_sim.to_dict(),
        heldout_metrics=heldout_sim.to_dict() if heldout_sim else None,
        latency_sweep=sweep_dicts,
        fpga_vs_cpu_pnl_advantage_ticks=fpga_vs_cpu_adv,
        overfit_warning=overfit_warning,
        financial_score=financial_score,
        latency_score=latency_score,
        silicon_ppa_score=silicon_ppa_score,
        robustness_stability_score=robustness_stability_score,
        composite_score=composite,
    )
