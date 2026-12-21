"""Tests for SHA-256 Frozen Contract, Hard Risk Guard, and REAL Verilator Cycle-Accurate RTL Sim."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from hardware.strategies.ofi_mm_v0.golden import OfiMmV0Golden
from tickforge.hardware.verilator_runner import run_verilator_verification
from tickforge.protocol.adapters import MicrostructureConfig, generate_microstructure_stream
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_BID,
    ACT_NO_ACTION,
    ACT_QUOTE_BOTH,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    RISK_KILL_SWITCH,
    RISK_MAX_POS,
    RISK_MAX_QTY,
    RISK_PRICE_COLLAR,
    RISK_RATE_LIMIT,
    RISK_SELF_CROSS,
    SIDE_BID,
    OrderMsg,
    TickMsg,
)
from tickforge.risk.guard import (
    FrozenContractError,
    HardRiskGuard,
    RiskLimits,
    generate_frozen_manifest,
    verify_frozen_contract,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_frozen_contract_detects_tampering(tmp_path: Path) -> None:
    frozen_copy = tmp_path / "frozen"
    shutil.copytree(REPO_ROOT / "hardware" / "frozen", frozen_copy)
    generate_frozen_manifest(frozen_copy)
    verified = verify_frozen_contract(frozen_copy)
    assert "hard_risk_guard.sv" in verified

    # Tamper with hard_risk_guard.sv -> must fail closed!
    guard_sv = frozen_copy / "hard_risk_guard.sv"
    guard_sv.write_text(guard_sv.read_text(encoding="utf-8") + "\n// tampered\n", encoding="utf-8")
    with pytest.raises(FrozenContractError, match="TAMPERED"):
        verify_frozen_contract(frozen_copy)


def test_hard_risk_guard_enforces_all_six_limits() -> None:
    limits = RiskLimits(
        max_order_qty=20,
        max_net_pos=50,
        price_collar_ticks=30,
        max_orders_per_window=2,
        rate_window_ns=1000,
    )
    guard = HardRiskGuard(limits)
    guard.snoop_tick(
        TickMsg(ts_ns=100, seq_num=1, symbol_id=1, msg_type=MSG_BOOK_SNAPSHOT_L1, bid_px=10000, ask_px=10002, bid_qty=10, ask_qty=10)
    )
    # 1. Valid two-sided quote passes
    ok = guard.check_order(OrderMsg(ts_ns=100, seq_num=1, symbol_id=1, action=ACT_QUOTE_BOTH, bid_px=9999, ask_px=10003, bid_qty=10, ask_qty=10))
    assert ok.action == ACT_QUOTE_BOTH and ok.risk_flags == 0

    # 2. Fat-finger price collar + oversized qty + self-cross blocked
    bad = guard.check_order(OrderMsg(ts_ns=200, seq_num=2, symbol_id=1, action=ACT_QUOTE_BOTH, bid_px=10200, ask_px=10100, bid_qty=25, ask_qty=10))
    assert bad.action == ACT_NO_ACTION
    assert bad.risk_flags & RISK_MAX_QTY
    assert bad.risk_flags & RISK_PRICE_COLLAR
    assert bad.risk_flags & RISK_SELF_CROSS

    # 3. Position limit via authoritative FILL_REPORT snoop
    guard.snoop_tick(TickMsg(ts_ns=250, seq_num=3, symbol_id=1, msg_type=MSG_FILL_REPORT, side=SIDE_BID, bid_qty=45))
    pos_bad = guard.check_order(OrderMsg(ts_ns=300, seq_num=4, symbol_id=1, action=ACT_NEW_BID, bid_px=10000, bid_qty=10))
    assert pos_bad.action == ACT_NO_ACTION and (pos_bad.risk_flags & RISK_MAX_POS)

    # 4. Rate limit inside same 1000ns window (1 already passed, 2nd passes, 3rd rate-limited)
    ok2 = guard.check_order(OrderMsg(ts_ns=350, seq_num=5, symbol_id=1, action=ACT_NEW_BID, bid_px=10000, bid_qty=5))
    assert ok2.action == ACT_NEW_BID
    rl = guard.check_order(OrderMsg(ts_ns=400, seq_num=6, symbol_id=1, action=ACT_NEW_BID, bid_px=10000, bid_qty=5))
    assert rl.action == ACT_NO_ACTION and (rl.risk_flags & RISK_RATE_LIMIT)

    # 5. Kill-Switch blocks active orders but ALWAYS allows CANCEL_ALL
    guard.kill_switch = True
    ks_blk = guard.check_order(OrderMsg(ts_ns=2000, seq_num=7, symbol_id=1, action=ACT_NEW_BID, bid_px=10000, bid_qty=5))
    assert ks_blk.action == ACT_NO_ACTION and (ks_blk.risk_flags & RISK_KILL_SWITCH)
    ks_cxl = guard.check_order(OrderMsg(ts_ns=2001, seq_num=8, symbol_id=1, action=ACT_CANCEL_ALL))
    assert ks_cxl.action == ACT_CANCEL_ALL and ks_cxl.risk_flags == 0


def test_real_verilator_bit_exact_zero_jitter_and_tortures(tmp_path: Path) -> None:
    """Compile and run real Verilator RTL simulation on frozen shell + ofi_mm_v0."""
    ticks = generate_microstructure_stream(MicrostructureConfig(num_events=400, seed=77))
    # Inject a few own FILL_REPORT ticks mid-stream to exercise on-chip inventory & risk tracking
    ticks.insert(
        50,
        TickMsg(ts_ns=ticks[49].ts_ns + 10, seq_num=900001, symbol_id=1, msg_type=MSG_FILL_REPORT, side=SIDE_BID, bid_px=10000, bid_qty=15),
    )
    ticks.insert(
        120,
        TickMsg(ts_ns=ticks[119].ts_ns + 10, seq_num=900002, symbol_id=1, msg_type=MSG_FILL_REPORT, side=1, bid_px=10002, bid_qty=10),
    )

    res = run_verilator_verification(
        frozen_dir=REPO_ROOT / "hardware" / "frozen",
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
        tb_cpp=REPO_ROOT / "hardware" / "sim" / "tb_t2t_verilator.cpp",
        ticks=ticks,
        golden=OfiMmV0Golden(),
        risk_limits=RiskLimits.from_yaml(REPO_ROOT / "configs" / "risk_limits.yaml"),
        build_root=tmp_path / "build",
    )
    assert res.passed, f"Verilator failed: errors={res.errors}, mismatch={res.first_mismatch}"
    assert res.frozen_contract_ok
    assert res.lint_ok
    assert res.bit_exact_ok
    assert res.backpressure_passed
    assert res.reset_torture_passed
    assert res.kill_switch_passed
    assert res.orders_emitted > 200
    assert res.latency_p50_cycles == 4
    assert res.latency_p999_cycles == 4
    assert res.jitter_cycles == 0
    assert res.hw_final_net_pos == 5  # +15 buy - 10 sell
    assert res.rtl_audit.inferred_latches == 0
    assert res.rtl_audit.comb_loops_or_multidriven == 0
