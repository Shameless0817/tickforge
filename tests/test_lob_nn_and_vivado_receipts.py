"""Tests for inline neural network strategy lob_nn_v1, autopilot_codex_v2, Vivado Post-PnR receipts & standalone compat."""

from __future__ import annotations

import json
from pathlib import Path

from hardware.strategies.autopilot_codex_v2.golden import OfiMmV0Golden as CodexV2Golden
from hardware.strategies.lob_nn_v1.golden import LobNnV1Golden
from tickforge._hwforge_compat import HWFORGE_BACKEND, detect_candidate_hdl
from tickforge.autopilot.runner import evaluate_strategy_once
from tickforge.hardware.verilator_runner import run_verilator_verification
from tickforge.protocol.adapters import MicrostructureConfig, generate_microstructure_stream
from tickforge.risk.guard import RiskLimits

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_lob_nn_v1_inline_neural_net_verilator_bit_exact(tmp_path: Path) -> None:
    ticks = generate_microstructure_stream(MicrostructureConfig(num_events=400, seed=314))
    res = run_verilator_verification(
        frozen_dir=REPO_ROOT / "hardware" / "frozen",
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "lob_nn_v1",
        tb_cpp=REPO_ROOT / "hardware" / "sim" / "tb_t2t_verilator.cpp",
        ticks=ticks,
        golden=LobNnV1Golden(),
        risk_limits=RiskLimits.from_yaml(REPO_ROOT / "configs" / "risk_limits.yaml"),
        build_root=tmp_path / "build_nn",
    )
    assert res.passed, f"lob_nn_v1 Verilator failed: {res.errors}"
    assert res.bit_exact_ok
    assert res.latency_p50_cycles == 4
    assert res.latency_p999_cycles == 4
    assert res.jitter_cycles == 0


def test_lob_nn_v1_achieves_strong_oos_sharpe_on_ul3524(tmp_path: Path) -> None:
    sid, card, _ = evaluate_strategy_once(
        repo_root=REPO_ROOT,
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "lob_nn_v1",
        board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_ul3524_hft.yaml",
        risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
        work_dir=tmp_path / "eval_nn",
    )
    assert sid == "lob_nn_v1"
    assert card.valid
    assert card.composite_score >= 90.0
    assert card.heldout_metrics is not None
    assert card.heldout_metrics["sharpe_ratio"] >= 4.0


def test_autopilot_codex_v2_2_cycle_verilator_bit_exact(tmp_path: Path) -> None:
    ticks = generate_microstructure_stream(MicrostructureConfig(num_events=400, seed=512))
    res = run_verilator_verification(
        frozen_dir=REPO_ROOT / "hardware" / "frozen",
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "autopilot_codex_v2",
        tb_cpp=REPO_ROOT / "hardware" / "sim" / "tb_t2t_verilator.cpp",
        ticks=ticks,
        golden=CodexV2Golden(),
        risk_limits=RiskLimits.from_yaml(REPO_ROOT / "configs" / "risk_limits.yaml"),
        build_root=tmp_path / "build_codex",
    )
    assert res.passed, f"autopilot_codex_v2 Verilator failed: {res.errors}"
    assert res.bit_exact_ok
    assert res.latency_p999_cycles == 2
    assert res.jitter_cycles == 0


def test_vivado_post_pnr_receipts_physics_and_sanitization() -> None:
    rec_root = REPO_ROOT / "data" / "vivado_receipts"
    receipts = sorted(rec_root.glob("*/receipt.json"))
    assert len(receipts) >= 5
    for rp in receipts:
        raw = rp.read_text(encoding="utf-8")
        assert "/Users/" not in raw and "/home/" not in raw, f"host path leaked in {rp}"
        d = json.loads(raw)
        expected_t2t = d["latency_cycles"] * 1000.0 / d["fmax_mhz"]
        assert abs(d["physical_t2t_ns"] - expected_t2t) < 0.05
        assert d["lut_used"] > 0 and d["ff_used"] > 0
        if d["wns_ns"] >= 0 and d["whs_ns"] >= 0:
            assert d["timing_met"] is True
        else:
            assert d["timing_met"] is False


def test_standalone_hwforge_compat_backend() -> None:
    assert HWFORGE_BACKEND in {"standalone", "hwforge"}
    info = detect_candidate_hdl(REPO_ROOT / "hardware" / "strategies" / "lob_nn_v1" / "rtl")
    assert info.delivery_mode == "rtl"
    assert info.detected_language == "SystemVerilog"
