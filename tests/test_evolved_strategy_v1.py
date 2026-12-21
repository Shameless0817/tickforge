"""Verification tests for evolved 2-cycle zero-DSP RTL strategy ofi_mm_v1_fast."""

from __future__ import annotations

from pathlib import Path

from hardware.strategies.ofi_mm_v1_fast.golden import OfiMmV1FastGolden
from tickforge.autopilot.runner import evaluate_strategy_once
from tickforge.hardware.verilator_runner import run_verilator_verification
from tickforge.protocol.adapters import MicrostructureConfig, generate_microstructure_stream
from tickforge.risk.guard import RiskLimits

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_ofi_mm_v1_fast_2_cycle_zero_jitter_bit_exact(tmp_path: Path) -> None:
    ticks = generate_microstructure_stream(MicrostructureConfig(num_events=400, seed=108))
    res = run_verilator_verification(
        frozen_dir=REPO_ROOT / "hardware" / "frozen",
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v1_fast",
        tb_cpp=REPO_ROOT / "hardware" / "sim" / "tb_t2t_verilator.cpp",
        ticks=ticks,
        golden=OfiMmV1FastGolden(),
        risk_limits=RiskLimits.from_yaml(REPO_ROOT / "configs" / "risk_limits.yaml"),
        build_root=tmp_path / "build_v1",
    )
    assert res.passed, f"v1 Verilator failed: {res.errors}"
    assert res.bit_exact_ok
    assert res.latency_p50_cycles == 2
    assert res.latency_p999_cycles == 2
    assert res.jitter_cycles == 0


def test_ofi_mm_v1_fast_outperforms_v0_seed_on_ul3524(tmp_path: Path) -> None:
    _, v0_card, _ = evaluate_strategy_once(
        repo_root=REPO_ROOT,
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
        board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_ul3524_hft.yaml",
        risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
        work_dir=tmp_path / "v0",
    )
    _, v1_card, _ = evaluate_strategy_once(
        repo_root=REPO_ROOT,
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v1_fast",
        board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_ul3524_hft.yaml",
        risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
        work_dir=tmp_path / "v1",
    )
    assert v0_card.valid and v1_card.valid
    assert v1_card.t2t_p999_ns < v0_card.t2t_p999_ns
    assert v1_card.composite_score > v0_card.composite_score
    assert v1_card.heldout_metrics is not None
    assert v1_card.heldout_metrics["net_pnl_ticks"] > 0.0
    assert v1_card.overfit_warning is False
