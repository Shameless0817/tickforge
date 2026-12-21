"""Direct integration bridge into Silicothon's HWForge EDA toolchain.

Reuses hwforge's battle-tested:
- HDL language detection (hwforge.harness.hdl_policy.detect_candidate_hdl)
- Deterministic Vivado OOC Tcl generation (hwforge.harness.vitis_builder.generate_ooc_synth_tcl)
- Vivado Post-PnR Timing (Intra Clock Table Fmax), Utilization & Power report parsers
- Stage 3 physical gate evaluator (hwforge.harness.vitis_builder.evaluate_stage3_gates)
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from hwforge.harness.hdl_policy import DetectedHdlInfo, detect_candidate_hdl
from hwforge.harness.parsers.vivado_rpt import (
    VivadoPowerSummary,
    VivadoTimingSummary,
    VivadoUtilizationSummary,
    parse_vivado_power_report,
    parse_vivado_timing_report,
    parse_vivado_utilization_report,
)
from hwforge.harness.portable_spec import ClockBand, FpgaExecutionProfile, ResourceCeilings
from hwforge.harness.vitis_builder import (
    Stage3GateResult,
    evaluate_stage3_gates,
    generate_ooc_synth_tcl,
)


@dataclass(frozen=True)
class BoardProfile:
    board_id: str
    board_name: str
    fpga_part: str
    shell_platform: str
    target_clock_mhz: float
    clock_min_mhz: float
    clock_max_mhz: float
    lut_pct_cap: float
    ff_pct_cap: float
    bram_pct_cap: float
    uram_pct_cap: float
    dsp_pct_cap: float
    estimated_mac_phy_oneway_ns: float

    def to_hwforge_profile(self) -> FpgaExecutionProfile:
        return FpgaExecutionProfile(
            profile_id=self.board_id,
            vendor="xilinx_amd",
            fpga_part=self.fpga_part,
            shell_platform=self.shell_platform,
            eda_toolchain="xilinx_vivado_2024.2",
            clock_band=ClockBand(
                min_mhz=self.clock_min_mhz,
                max_mhz=self.clock_max_mhz,
                default_target_mhz=self.target_clock_mhz,
            ),
            resource_ceilings=ResourceCeilings(
                limits_pct={
                    "lut_pct": self.lut_pct_cap,
                    "ff_pct": self.ff_pct_cap,
                    "bram_pct": self.bram_pct_cap,
                    "uram_pct": self.uram_pct_cap,
                    "dsp_pct": self.dsp_pct_cap,
                }
            ),
            hil_board_count=0,
        )


def load_board_profile(path: Path) -> BoardProfile:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cb = raw.get("clock_band_mhz") or {}
    rc = raw.get("resource_ceilings") or {}
    phy = raw.get("network_phy") or {}
    return BoardProfile(
        board_id=str(raw["board_id"]),
        board_name=str(raw["board_name"]),
        fpga_part=str(raw["fpga_part"]),
        shell_platform=str(raw.get("shell_platform", "")),
        target_clock_mhz=float(raw["target_clock_mhz"]),
        clock_min_mhz=float(cb.get("min", 150.0)),
        clock_max_mhz=float(cb.get("max", 350.0)),
        lut_pct_cap=float(rc.get("lut_pct", 40.0)),
        ff_pct_cap=float(rc.get("ff_pct", 40.0)),
        bram_pct_cap=float(rc.get("bram_pct", 50.0)),
        uram_pct_cap=float(rc.get("uram_pct", 50.0)),
        dsp_pct_cap=float(rc.get("dsp_pct", 50.0)),
        estimated_mac_phy_oneway_ns=float(phy.get("estimated_mac_phy_oneway_ns", 140.0)),
    )


def compute_physical_latency_ns(cycles: int, fmax_mhz: float) -> float:
    """Convert verified RTL cycle count + Post-PnR Fmax (MHz) -> deterministic latency in nanoseconds."""
    if cycles <= 0 or fmax_mhz <= 0:
        raise ValueError(f"invalid latency inputs: cycles={cycles}, fmax_mhz={fmax_mhz}")
    return (float(cycles) * 1000.0) / float(fmax_mhz)


@dataclass(frozen=True)
class EdaSynthesisResult:
    provenance: str  # "vivado_post_pnr" | "target_clock_estimate"
    board_id: str
    fpga_part: str
    hdl_info: DetectedHdlInfo
    effective_fmax_mhz: float
    timing: VivadoTimingSummary | None = None
    utilization: VivadoUtilizationSummary | None = None
    power: VivadoPowerSummary | None = None
    stage3_gates: Stage3GateResult | None = None
    tcl_path: Path | None = None
    errors: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        if self.errors:
            return False
        if self.stage3_gates is not None:
            return self.stage3_gates.passed
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "provenance": self.provenance,
            "board_id": self.board_id,
            "fpga_part": self.fpga_part,
            "hdl": self.hdl_info.to_dict(),
            "effective_fmax_mhz": round(self.effective_fmax_mhz, 2),
            "timing": self.timing.to_dict() if self.timing else None,
            "utilization": self.utilization.to_dict() if self.utilization else None,
            "power": self.power.to_dict() if self.power else None,
            "stage3_gates": self.stage3_gates.to_dict() if self.stage3_gates else None,
            "errors": list(self.errors),
        }


def _rtl_scan_dir(strategy_dir: Path) -> Path:
    rtl_sub = strategy_dir / "rtl"
    return rtl_sub if rtl_sub.is_dir() else strategy_dir


def evaluate_vivado_reports(
    *,
    board: BoardProfile,
    strategy_dir: Path,
    timing_rpt: Path,
    utilization_rpt: Path,
    power_rpt: Path | None = None,
) -> EdaSynthesisResult:
    """Parse Vivado timing/utilization/power reports using HWForge parsers & check Stage 3 gates."""
    hdl_info = detect_candidate_hdl(_rtl_scan_dir(strategy_dir))
    timing = parse_vivado_timing_report(
        timing_rpt.read_text(encoding="utf-8"),
        requested_clock_mhz=board.target_clock_mhz,
    )
    util = parse_vivado_utilization_report(utilization_rpt.read_text(encoding="utf-8"))
    power = (
        parse_vivado_power_report(power_rpt.read_text(encoding="utf-8"))
        if (power_rpt is not None and power_rpt.is_file())
        else None
    )
    gates = evaluate_stage3_gates(
        profile=board.to_hwforge_profile(),
        timing=timing,
        utilization=util,
    )
    return EdaSynthesisResult(
        provenance="vivado_post_pnr",
        board_id=board.board_id,
        fpga_part=board.fpga_part,
        hdl_info=hdl_info,
        effective_fmax_mhz=timing.fmax_mhz,
        timing=timing,
        utilization=util,
        power=power,
        stage3_gates=gates,
        errors=gates.violations if not gates.passed else (),
    )


def run_vivado_ooc_synth(
    *,
    frozen_dir: Path,
    strategy_dir: Path,
    board: BoardProfile,
    work_dir: Path,
    vivado_bin: str = "vivado",
    max_threads: int = 8,
    timeout_seconds: float = 1800.0,
) -> EdaSynthesisResult:
    """Generate deterministic Vivado OOC script via HWForge and run synthesis if Vivado is present."""
    hdl_info = detect_candidate_hdl(_rtl_scan_dir(strategy_dir))
    work_dir.mkdir(parents=True, exist_ok=True)
    report_dir = work_dir / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)

    rtl_files = [
        frozen_dir / "tickforge_wire_pkg.sv",
        frozen_dir / "hard_risk_guard.sv",
        *list(hdl_info.rtl_files),
        frozen_dir / "t2t_shell_wrap.sv",
    ]
    xdc_path = frozen_dir / "constraints_u50.xdc"
    tcl_text = generate_ooc_synth_tcl(
        top_module="t2t_shell_wrap",
        fpga_part=board.fpga_part,
        rtl_files=rtl_files,
        frozen_xdc=xdc_path,
        report_dir=report_dir,
        max_threads=max_threads,
    )
    tcl_path = work_dir / "ooc_synth.tcl"
    tcl_path.write_text(tcl_text, encoding="utf-8")

    resolved_vivado = shutil.which(vivado_bin)
    if resolved_vivado is None:
        return EdaSynthesisResult(
            provenance="target_clock_estimate",
            board_id=board.board_id,
            fpga_part=board.fpga_part,
            hdl_info=hdl_info,
            effective_fmax_mhz=board.target_clock_mhz,
            tcl_path=tcl_path,
        )

    proc = subprocess.run(
        [resolved_vivado, "-mode", "batch", "-nojournal", "-nolog", "-source", str(tcl_path)],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    if proc.returncode != 0:
        return EdaSynthesisResult(
            provenance="vivado_post_pnr",
            board_id=board.board_id,
            fpga_part=board.fpga_part,
            hdl_info=hdl_info,
            effective_fmax_mhz=0.0,
            tcl_path=tcl_path,
            errors=(f"vivado OOC failed (rc={proc.returncode}): {proc.stderr.strip()[:400]}",),
        )

    timing_rpt = report_dir / "timing_summary.rpt"
    util_rpt = report_dir / "utilization.rpt"
    power_rpt = report_dir / "power.rpt"
    if not (timing_rpt.is_file() and util_rpt.is_file()):
        return EdaSynthesisResult(
            provenance="vivado_post_pnr",
            board_id=board.board_id,
            fpga_part=board.fpga_part,
            hdl_info=hdl_info,
            effective_fmax_mhz=0.0,
            tcl_path=tcl_path,
            errors=("vivado completed without producing timing_summary.rpt / utilization.rpt",),
        )

    res = evaluate_vivado_reports(
        board=board,
        strategy_dir=strategy_dir,
        timing_rpt=timing_rpt,
        utilization_rpt=util_rpt,
        power_rpt=power_rpt if power_rpt.is_file() else None,
    )
    return EdaSynthesisResult(
        provenance=res.provenance,
        board_id=res.board_id,
        fpga_part=res.fpga_part,
        hdl_info=res.hdl_info,
        effective_fmax_mhz=res.effective_fmax_mhz,
        timing=res.timing,
        utilization=res.utilization,
        power=res.power,
        stage3_gates=res.stage3_gates,
        tcl_path=tcl_path,
        errors=res.errors,
    )
