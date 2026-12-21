"""Optional HWForge (Silicothon) integration layer with zero-dependency standalone fallbacks.

When ``hwforge`` (from https://github.com/Shameless0817/silicothon) is installed, TickForge
delegates directly to ``hwforge.harness.*`` for multi-vendor HDL routing, Vivado/Vitis report
parsing, Stage 3 physical gates, RTL linting audit, and coding agent drivers.

When TickForge is cloned standalone (e.g. external contributors or GitHub Actions CI without
the sibling ``silicothon`` repo), this module supplies exact API-compatible implementations so
every test, Verilator simulation, live Crypto session, and portal export works out of the box.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol

try:
    from hwforge.harness.agent.drivers import AgentDriverConfig, create_agent_driver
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
    from hwforge.harness.scoring import RtlRobustnessAudit, parse_rtl_robustness_audit
    from hwforge.harness.vitis_builder import (
        Stage3GateResult,
        evaluate_stage3_gates,
        generate_ooc_synth_tcl,
    )

    HWFORGE_BACKEND = "hwforge"
except ImportError:
    HWFORGE_BACKEND = "standalone"

    # ---- Minimal standalone API-compatible implementations ----

    @dataclass(frozen=True)
    class DetectedHdlInfo:  # type: ignore[no-redef]
        delivery_mode: str
        detected_language: str
        rtl_files: tuple[Path, ...]
        hls_files: tuple[Path, ...]
        generator_sources: tuple[str, ...]

        def to_dict(self) -> dict[str, Any]:
            return {
                "delivery_mode": self.delivery_mode,
                "detected_language": self.detected_language,
                "rtl_file_count": len(self.rtl_files),
                "hls_file_count": len(self.hls_files),
                "generator_sources": list(self.generator_sources),
            }

    def detect_candidate_hdl(candidate_dir: Path) -> DetectedHdlInfo:  # type: ignore[no-redef]
        if not candidate_dir.is_dir():
            return DetectedHdlInfo("unknown", "Unknown", (), (), ())
        all_files = sorted(p for p in candidate_dir.rglob("*") if p.is_file())
        sv = [p for p in all_files if p.suffix.lower() == ".sv"]
        v = [p for p in all_files if p.suffix.lower() == ".v"]
        vhd = [p for p in all_files if p.suffix.lower() in {".vhd", ".vhdl"}]
        cpp = [p for p in all_files if p.suffix.lower() in {".cpp", ".cc", ".cxx"}]
        rtl = tuple(sorted(sv + v + vhd))
        hls = tuple(sorted(cpp))
        gens: list[str] = []
        if any(p.suffix.lower() == ".scala" for p in all_files):
            gens.append("Chisel/SpinalHDL")
        if any(p.suffix.lower() == ".py" for p in all_files):
            gens.append("Python-HDL")
        langs: list[str] = []
        if sv:
            langs.append("SystemVerilog")
        if v:
            langs.append("Verilog")
        if vhd:
            langs.append("VHDL")
        if cpp:
            langs.append("Vitis HLS C++")
        mode = "hybrid" if (rtl and hls) else ("rtl" if rtl else ("hls" if hls else "unknown"))
        base = " + ".join(langs) if langs else "Unknown"
        detected = f"{'/'.join(gens)} -> {base}" if (gens and langs) else ("/".join(gens) if gens else base)
        return DetectedHdlInfo(mode, detected, rtl, hls, tuple(gens))

    @dataclass(frozen=True)
    class ClockBand:  # type: ignore[no-redef]
        min_mhz: float
        max_mhz: float
        default_target_mhz: float

        def contains(self, mhz: float) -> bool:
            return self.min_mhz <= mhz <= self.max_mhz

    @dataclass(frozen=True)
    class ResourceCeilings:  # type: ignore[no-redef]
        limits_pct: Mapping[str, float]

        def check(self, usage_pct: Mapping[str, float]) -> dict[str, bool]:
            return {k: float(usage_pct.get(k, 0.0)) <= float(v) for k, v in self.limits_pct.items()}

    @dataclass(frozen=True)
    class FpgaExecutionProfile:  # type: ignore[no-redef]
        profile_id: str
        vendor: str
        fpga_part: str
        shell_platform: str
        eda_toolchain: str
        clock_band: ClockBand
        resource_ceilings: ResourceCeilings
        hil_board_count: int = 0

    @dataclass(frozen=True)
    class VivadoTimingSummary:  # type: ignore[no-redef]
        requested_clock_mhz: float
        achieved_clock_mhz: float
        wns_ns: float
        tns_ns: float
        whs_ns: float
        ths_ns: float
        estimated_fmax_mhz: float | None = None
        kernel_clock_name: str | None = None
        kernel_wns_ns: float | None = None
        kernel_whs_ns: float | None = None

        @property
        def timing_met(self) -> bool:
            return self.wns_ns >= 0.0 and self.whs_ns >= 0.0

        @property
        def fmax_mhz(self) -> float:
            if self.estimated_fmax_mhz is not None:
                return self.estimated_fmax_mhz
            eff_ns = (1000.0 / self.requested_clock_mhz) - self.wns_ns
            return 1000.0 / eff_ns if eff_ns > 0 else self.achieved_clock_mhz

        def to_dict(self) -> dict[str, Any]:
            return {
                "requested_clock_mhz": round(self.requested_clock_mhz, 2),
                "achieved_clock_mhz": round(self.achieved_clock_mhz, 2),
                "estimated_fmax_mhz": round(self.fmax_mhz, 2),
                "wns_ns": round(self.wns_ns, 4),
                "tns_ns": round(self.tns_ns, 4),
                "whs_ns": round(self.whs_ns, 4),
                "ths_ns": round(self.ths_ns, 4),
                "kernel_clock_name": self.kernel_clock_name,
                "kernel_wns_ns": round(self.kernel_wns_ns, 4) if self.kernel_wns_ns is not None else None,
                "kernel_whs_ns": round(self.kernel_whs_ns, 4) if self.kernel_whs_ns is not None else None,
            }

    @dataclass(frozen=True)
    class VivadoUtilizationSummary:  # type: ignore[no-redef]
        lut_used: int
        lut_pct: float
        ff_used: int
        ff_pct: float
        bram_used: float
        bram_pct: float
        uram_used: int
        uram_pct: float
        dsp_used: int
        dsp_pct: float
        slr_utilization_pct: dict[str, float] = field(default_factory=dict)

        def to_dict(self) -> dict[str, Any]:
            return {
                "lut_used": self.lut_used,
                "lut_pct": round(self.lut_pct, 2),
                "ff_used": self.ff_used,
                "ff_pct": round(self.ff_pct, 2),
                "bram_used": self.bram_used,
                "bram_pct": round(self.bram_pct, 2),
                "uram_used": self.uram_used,
                "uram_pct": round(self.uram_pct, 2),
                "dsp_used": self.dsp_used,
                "dsp_pct": round(self.dsp_pct, 2),
            }

    @dataclass(frozen=True)
    class VivadoPowerSummary:  # type: ignore[no-redef]
        total_on_chip_power_w: float
        dynamic_power_w: float
        static_power_w: float

        def to_dict(self) -> dict[str, Any]:
            return {
                "total_on_chip_power_w": round(self.total_on_chip_power_w, 3),
                "dynamic_power_w": round(self.dynamic_power_w, 3),
                "static_power_w": round(self.static_power_w, 3),
            }

    _TIMING_ROW = re.compile(
        r"^\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+\d+\s+\d+\s+"
        r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+\d+\s+\d+",
        re.MULTILINE,
    )
    _INTRA_ROW = re.compile(
        r"^\s*([A-Za-z0-9_./-]+)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+\d+\s+\d+\s+"
        r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+\d+\s+\d+",
        re.MULTILINE,
    )

    def parse_vivado_timing_report(  # type: ignore[no-redef]
        report_text: str, *, requested_clock_mhz: float, max_critical_paths: int = 5
    ) -> VivadoTimingSummary:
        sec = report_text.split("Design Timing Summary", 1)[1] if "Design Timing Summary" in report_text else report_text
        m = _TIMING_ROW.search(sec)
        if m is None:
            raise ValueError("could not locate Design Timing Summary row in Vivado timing report")
        wns, tns, whs, ths = float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
        period_ns = 1000.0 / requested_clock_mhz
        eff_ns = period_ns - wns
        est_fmax = 1000.0 / eff_ns if eff_ns > 0 else 0.0
        achieved = min(est_fmax, requested_clock_mhz) if wns >= 0 else est_fmax
        k_name = None
        k_wns = None
        k_whs = None
        if "Intra Clock Table" in report_text:
            intra_sec = report_text.split("Intra Clock Table", 1)[1]
            for im in _INTRA_ROW.finditer(intra_sec):
                if im.group(1) in {"ap_clk", "clk_kernel_00_unbuffered_net", "clk_kernel_00"}:
                    k_name, k_wns, k_whs = im.group(1), float(im.group(2)), float(im.group(4))
                    k_eff = period_ns - k_wns
                    if k_eff > 0:
                        est_fmax = 1000.0 / k_eff
                    break
        return VivadoTimingSummary(
            requested_clock_mhz=requested_clock_mhz,
            achieved_clock_mhz=achieved,
            wns_ns=wns,
            tns_ns=tns,
            whs_ns=whs,
            ths_ns=ths,
            estimated_fmax_mhz=est_fmax,
            kernel_clock_name=k_name,
            kernel_wns_ns=k_wns,
            kernel_whs_ns=k_whs,
        )

    def parse_vivado_utilization_report(report_text: str) -> VivadoUtilizationSummary:  # type: ignore[no-redef]
        table: dict[str, tuple[float, float]] = {}
        used_idx: int | None = None
        util_idx: int | None = None
        for line in report_text.splitlines():
            s = line.strip()
            if not (s.startswith("|") and s.endswith("|")):
                continue
            cells = [c.strip() for c in s.strip("|").split("|")]
            low = [c.lower() for c in cells]
            if "used" in low and any("util" in c for c in low):
                used_idx = low.index("used")
                util_idx = next(i for i, c in enumerate(low) if "util" in c)
                continue
            if used_idx is not None and util_idx is not None and len(cells) > max(used_idx, util_idx):
                try:
                    table.setdefault(
                        cells[0].rstrip("*").strip().lower(),
                        (float(cells[used_idx]), float(cells[util_idx].rstrip("%").lstrip("<"))),
                    )
                except ValueError:
                    continue

        def _get(*keys: str) -> tuple[float, float]:
            for k in keys:
                if k in table:
                    return table[k]
            return 0.0, 0.0

        lut_u, lut_p = _get("clb luts", "slice luts")
        ff_u, ff_p = _get("clb registers", "slice registers")
        bram_u, bram_p = _get("block ram tile", "block ram")
        uram_u, uram_p = _get("uram")
        dsp_u, dsp_p = _get("dsps", "dsp")
        return VivadoUtilizationSummary(int(round(lut_u)), lut_p, int(round(ff_u)), ff_p, bram_u, bram_p, int(round(uram_u)), uram_p, int(round(dsp_u)), dsp_p)

    def parse_vivado_power_report(report_text: str) -> VivadoPowerSummary:  # type: ignore[no-redef]
        def _f(pat: str) -> float:
            m = re.search(pat, report_text)
            return float(m.group(1)) if m else 0.0

        return VivadoPowerSummary(
            _f(r"Total On-Chip Power \(W\)\s*\|\s*(\d+(?:\.\d+)?)"),
            _f(r"Dynamic \(W\)\s*\|\s*(\d+(?:\.\d+)?)"),
            _f(r"Device Static \(W\)\s*\|\s*(\d+(?:\.\d+)?)"),
        )

    @dataclass(frozen=True)
    class Stage3GateResult:  # type: ignore[no-redef]
        timing_closure_ok: bool
        clock_in_band_ok: bool
        resource_ceiling_ok: bool
        resource_checks: dict[str, bool]
        violations: tuple[str, ...]

        @property
        def passed(self) -> bool:
            return self.timing_closure_ok and self.clock_in_band_ok and self.resource_ceiling_ok

        def to_dict(self) -> dict[str, Any]:
            return {
                "timing_closure_ok": self.timing_closure_ok,
                "clock_in_band_ok": self.clock_in_band_ok,
                "resource_ceiling_ok": self.resource_ceiling_ok,
                "resource_checks": dict(self.resource_checks),
                "violations": list(self.violations),
            }

    def evaluate_stage3_gates(  # type: ignore[no-redef]
        *, profile: FpgaExecutionProfile, timing: VivadoTimingSummary, utilization: VivadoUtilizationSummary
    ) -> Stage3GateResult:
        viols: list[str] = []
        t_ok = timing.timing_met
        if not t_ok:
            viols.append(f"timing closure failed: WNS={timing.wns_ns:.4f}ns, WHS={timing.whs_ns:.4f}ns")
        c_ok = profile.clock_band.contains(timing.achieved_clock_mhz)
        if not c_ok:
            viols.append(f"clock {timing.achieved_clock_mhz:.2f} MHz outside legal band")
        rc = profile.resource_ceilings.check(utilization.to_dict())
        r_ok = all(rc.values())
        if not r_ok:
            viols.append("resource ceiling exceeded")
        return Stage3GateResult(t_ok, c_ok, r_ok, rc, tuple(viols))

    def generate_ooc_synth_tcl(  # type: ignore[no-redef]
        *, top_module: str, fpga_part: str, rtl_files: list[Path], frozen_xdc: Path, report_dir: Path, max_threads: int = 8
    ) -> str:
        reads = "\n".join(
            f"read_vhdl -vhdl2008 {{{p}}}" if p.suffix.lower() in {".vhd", ".vhdl"} else f"read_verilog -sv {{{p}}}"
            for p in rtl_files
        )
        return (
            f"# Auto-generated by TickForge (standalone OOC synthesis)\n"
            f"set_param general.maxThreads {max_threads}\n"
            f"{reads}\n"
            f"read_xdc {{{frozen_xdc}}}\n"
            f"synth_design -top {top_module} -part {fpga_part} -mode out_of_context\n"
            f"file mkdir {{{report_dir}}}\n"
            f"report_timing_summary -delay_type min_max -max_paths 5 -file {{{report_dir}/timing_summary.rpt}}\n"
            f"report_utilization -file {{{report_dir}/utilization.rpt}}\n"
            f"report_power -file {{{report_dir}/power.rpt}}\n"
            f"exit\n"
        )

    @dataclass(frozen=True)
    class RtlRobustnessAudit:  # type: ignore[no-redef]
        inferred_latches: int = 0
        comb_loops_or_multidriven: int = 0
        blocking_in_seq: int = 0
        width_or_lint_warnings: int = 0
        vivado_critical_warnings: int = 0
        backpressure_passed: bool | None = None
        reset_torture_passed: bool | None = None

        def to_dict(self) -> dict[str, Any]:
            return {
                "inferred_latches": self.inferred_latches,
                "comb_loops_or_multidriven": self.comb_loops_or_multidriven,
                "blocking_in_seq": self.blocking_in_seq,
                "width_or_lint_warnings": self.width_or_lint_warnings,
                "vivado_critical_warnings": self.vivado_critical_warnings,
                "backpressure_passed": self.backpressure_passed,
                "reset_torture_passed": self.reset_torture_passed,
            }

    def parse_rtl_robustness_audit(  # type: ignore[no-redef]
        *,
        verilator_stderr: str = "",
        vivado_log: str = "",
        backpressure_passed: bool | None = None,
        reset_torture_passed: bool | None = None,
    ) -> RtlRobustnessAudit:
        comb = f"{verilator_stderr}\n{vivado_log}"
        latches = len(re.findall(r"%Warning-LATCH\b|Synth\s+8-327\b", comb, re.IGNORECASE))
        loops = len(re.findall(r"%Warning-(?:UNOPTFLAT|MULTIDRIVEN)\b|Synth\s+8-(?:295|6859)\b", comb, re.IGNORECASE))
        blk = len(re.findall(r"%Warning-BLKSEQ\b", comb, re.IGNORECASE))
        lint_w = len(re.findall(r"%Warning-(?:WIDTH|CASEINCOMPLETE|COMBDLY)\b", verilator_stderr, re.IGNORECASE))
        crit = len(re.findall(r"^\s*CRITICAL WARNING:", vivado_log, re.MULTILINE))
        return RtlRobustnessAudit(latches, loops, blk, lint_w, crit, backpressure_passed, reset_torture_passed)

    @dataclass(frozen=True)
    class AgentDriverConfig:  # type: ignore[no-redef]
        agent_type: str
        model: str = "gpt-5"
        reasoning_effort: str = "max"
        agent_runtime_dir: Path | None = None
        script_cmd: str | None = None

    class _AgentDriver(Protocol):
        def build_command(self, *, prompt: str, workdir: Path) -> list[str]: ...

    class _SimpleDriver:
        def __init__(self, cfg: AgentDriverConfig) -> None:
            self.cfg = cfg

        def build_command(self, *, prompt: str, workdir: Path) -> list[str]:
            t = self.cfg.agent_type
            if t == "script":
                if not self.cfg.script_cmd:
                    raise ValueError("ScriptAgentDriver requires script_cmd")
                return ["bash", "-lc", self.cfg.script_cmd]
            if t == "claude-code":
                return [
                    "claude", "-p", prompt, "--model", self.cfg.model,
                    "--effort", self.cfg.reasoning_effort,
                    "--output-format", "stream-json",
                    "--permission-mode", "bypassPermissions",
                    "--add-dir", str(workdir),
                ]
            if t == "codex":
                return [
                    "codex",
                    "exec",
                    "--model",
                    self.cfg.model,
                    "-c",
                    f'model_reasoning_effort="{self.cfg.reasoning_effort}"',
                    "-c",
                    'approval_policy="never"',
                    "--sandbox",
                    "workspace-write",
                    "--ephemeral",
                    "--cd",
                    str(workdir),
                    "--json",
                    prompt,
                ]
            if t == "gemini-cli":
                return [
                    "gemini", "-p", prompt, "--model", self.cfg.model,
                    "--thinking-level", self.cfg.reasoning_effort, "--yolo",
                ]
            raise ValueError(f"unsupported agent_type: {t!r}")

    def create_agent_driver(cfg: AgentDriverConfig) -> _AgentDriver:  # type: ignore[no-redef]
        return _SimpleDriver(cfg)


__all__ = [
    "HWFORGE_BACKEND",
    "AgentDriverConfig",
    "ClockBand",
    "DetectedHdlInfo",
    "FpgaExecutionProfile",
    "ResourceCeilings",
    "RtlRobustnessAudit",
    "Stage3GateResult",
    "VivadoPowerSummary",
    "VivadoTimingSummary",
    "VivadoUtilizationSummary",
    "create_agent_driver",
    "detect_candidate_hdl",
    "evaluate_stage3_gates",
    "generate_ooc_synth_tcl",
    "parse_rtl_robustness_audit",
    "parse_vivado_power_report",
    "parse_vivado_timing_report",
    "parse_vivado_utilization_report",
]
