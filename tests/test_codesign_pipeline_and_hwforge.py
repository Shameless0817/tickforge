"""End-to-end tests verifying HWForge integration (Vivado parsers, HDL policy, Agent driver) & Autopilot loop."""

from __future__ import annotations

from pathlib import Path

from tickforge.autopilot.ledger import ExperimentLedger
from tickforge.autopilot.runner import AutopilotConfig, evaluate_strategy_once, run_autopilot_iteration
from tickforge.hardware.eda_bridge import (
    compute_physical_latency_ns,
    evaluate_vivado_reports,
    load_board_profile,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# Realistic Vivado 2022.2/2024.2 Alveo U50 Post-PnR timing, utilization, and power reports
SAMPLE_VIVADO_TIMING_RPT = """
| Design Timing Summary
------------------------------------------------------------------------------------------------
    WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints      WHS(ns)      THS(ns)  THS Failing Endpoints  THS Total Endpoints     WPWS(ns)     TPWS(ns)  TPWS Failing Endpoints  TPWS Total Endpoints
    -------      -------  ---------------------  -------------------      -------      -------  ---------------------  -------------------     --------     --------  ----------------------  --------------------
      0.512        0.000                      0                 2410        0.048        0.000                      0                 2410        1.250        0.000                       0                  1024

| Clock Summary
------------------------------------------------------------------------------------------------
Clock                         Waveform(ns)       Period(ns)      Frequency(MHz)
-----                         ------------       ----------      --------------
ap_clk                        {0.000 2.000}      4.000           250.000

| Intra Clock Table
------------------------------------------------------------------------------------------------
Clock             WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints      WHS(ns)      THS(ns)  THS Failing Endpoints  THS Total Endpoints
-----             -------      -------  ---------------------  -------------------      -------      -------  ---------------------  -------------------
ap_clk              0.512        0.000                      0                 2410        0.048        0.000                      0                 2410
"""

SAMPLE_VIVADO_UTIL_RPT = """
+-------------------------+------+-------+-----------+-------+
|        Site Type        | Used | Fixed | Available | Util% |
+-------------------------+------+-------+-----------+-------+
| CLB LUTs                | 1840 |     0 |    871680 |  0.21 |
| CLB Registers           | 2150 |     0 |   1743360 |  0.12 |
| Block RAM Tile          |    0 |     0 |      1344 |  0.00 |
| URAM                    |    0 |     0 |       640 |  0.00 |
| DSPs                    |    1 |     0 |      5952 |  0.02 |
+-------------------------+------+-------+-----------+-------+
"""

SAMPLE_VIVADO_POWER_RPT = """
| Total On-Chip Power (W)  | 4.820 |
| Dynamic (W)              | 1.190 |
| Device Static (W)        | 3.630 |
"""


def test_hwforge_vivado_report_bridge_computes_post_pnr_t2t_ns(tmp_path: Path) -> None:
    t_rpt = tmp_path / "timing_summary.rpt"
    u_rpt = tmp_path / "utilization.rpt"
    p_rpt = tmp_path / "power.rpt"
    t_rpt.write_text(SAMPLE_VIVADO_TIMING_RPT, encoding="utf-8")
    u_rpt.write_text(SAMPLE_VIVADO_UTIL_RPT, encoding="utf-8")
    p_rpt.write_text(SAMPLE_VIVADO_POWER_RPT, encoding="utf-8")

    board = load_board_profile(REPO_ROOT / "configs" / "boards" / "alveo_u50_hft.yaml")
    eda = evaluate_vivado_reports(
        board=board,
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
        timing_rpt=t_rpt,
        utilization_rpt=u_rpt,
        power_rpt=p_rpt,
    )
    assert eda.passed
    assert eda.hdl_info.detected_language == "SystemVerilog"
    # 1000 / (4.000 - 0.512) = 286.697 MHz
    assert 286.0 < eda.effective_fmax_mhz < 287.5
    # 4 cycles @ 286.7 MHz = 13.95 ns physical T2T!
    t2t_ns = compute_physical_latency_ns(4, eda.effective_fmax_mhz)
    assert 13.8 < t2t_ns < 14.1
    assert eda.utilization is not None and eda.utilization.lut_used == 1840
    assert eda.power is not None and eda.power.total_on_chip_power_w == 4.82


def test_end_to_end_codesign_evaluation_and_autopilot_ledger(tmp_path: Path) -> None:
    sid, card, eda = evaluate_strategy_once(
        repo_root=REPO_ROOT,
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
        board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_u50_hft.yaml",
        risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
        work_dir=tmp_path / "eval_work",
        run_vivado=False,
        include_heldout=True,
    )
    assert sid == "ofi_mm_v0"
    assert card.valid, f"Co-Design evaluation failed gates: {card.gate_failures}"
    assert card.t2t_p999_ns == 16.0  # 4 cycles @ 250 MHz U50 target clock
    assert card.jitter_ns == 0.0
    assert card.fpga_vs_cpu_pnl_advantage_ticks > 0.0
    # The seed loses money on sealed data, so only latency, silicon and robustness score.
    assert card.heldout_metrics["net_pnl_ticks"] < 0 and card.financial_score == 0.0
    assert 0.0 < card.composite_score < 50.0
    assert eda.tcl_path is not None and eda.tcl_path.is_file()

    # Exercise Autopilot runner with HWForge ScriptAgentDriver + Auditable Ledger
    run_dir = tmp_path / "autopilot_run"
    cfg = AutopilotConfig(
        repo_root=REPO_ROOT,
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
        board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_u50_hft.yaml",
        risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
        run_dir=run_dir,
        agent_type="script",
        script_cmd="echo 'autopilot smoke check'",
    )
    rep = run_autopilot_iteration(cfg, iteration=1, invoke_agent=True)
    assert rep["valid"] is True
    assert rep["agent_returncode"] == 0

    ledger = ExperimentLedger(run_dir)
    entries = ledger.read_all()
    assert len(entries) == 1
    assert entries[0]["strategy_id"] == "ofi_mm_v0"
    assert entries[0]["t2t_p999_ns"] == 16.0
    assert (run_dir / "summary.json").is_file()
