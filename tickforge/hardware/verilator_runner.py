"""Cycle-accurate Verilator compilation, execution, bit-exact checking & HWForge RTL auditing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hwforge.harness.hdl_policy import detect_candidate_hdl
from hwforge.harness.scoring import RtlRobustnessAudit, parse_rtl_robustness_audit

from tickforge.exchange.simulator import StrategyProtocol
from tickforge.protocol.wire import OrderMsg, TickMsg, read_orders_bin, write_ticks_bin
from tickforge.risk.guard import HardRiskGuard, RiskLimits, verify_frozen_contract


@dataclass(frozen=True)
class VerilatorRunResult:
    passed: bool
    frozen_contract_ok: bool
    lint_ok: bool
    bit_exact_ok: bool
    backpressure_passed: bool
    reset_torture_passed: bool
    kill_switch_passed: bool
    ticks_total: int
    orders_emitted: int
    total_cycles: int
    latency_min_cycles: int
    latency_p50_cycles: int
    latency_p99_cycles: int
    latency_p999_cycles: int
    latency_max_cycles: int
    jitter_cycles: int
    hw_final_net_pos: int
    hw_final_ref_mid: int
    hw_risk_reject_cnt: int
    rtl_audit: RtlRobustnessAudit
    first_mismatch: str = ""
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "frozen_contract_ok": self.frozen_contract_ok,
            "lint_ok": self.lint_ok,
            "bit_exact_ok": self.bit_exact_ok,
            "backpressure_passed": self.backpressure_passed,
            "reset_torture_passed": self.reset_torture_passed,
            "kill_switch_passed": self.kill_switch_passed,
            "ticks_total": self.ticks_total,
            "orders_emitted": self.orders_emitted,
            "total_cycles": self.total_cycles,
            "latency_min_cycles": self.latency_min_cycles,
            "latency_p50_cycles": self.latency_p50_cycles,
            "latency_p99_cycles": self.latency_p99_cycles,
            "latency_p999_cycles": self.latency_p999_cycles,
            "latency_max_cycles": self.latency_max_cycles,
            "jitter_cycles": self.jitter_cycles,
            "hw_final_net_pos": self.hw_final_net_pos,
            "hw_final_ref_mid": self.hw_final_ref_mid,
            "hw_risk_reject_cnt": self.hw_risk_reject_cnt,
            "rtl_audit": self.rtl_audit.to_dict(),
            "first_mismatch": self.first_mismatch,
            "errors": list(self.errors),
        }


def _hash_sources(files: list[Path]) -> str:
    h = hashlib.sha256()
    for p in files:
        h.update(p.name.encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def compute_expected_orders(
    ticks: list[TickMsg],
    golden: StrategyProtocol,
    *,
    risk_limits: RiskLimits | None = None,
    strategy_latency_cycles: int = 3,
) -> list[OrderMsg]:
    """Compute cycle-accurate expected orders for II=1 streaming through strategy + hard_risk_guard."""
    golden.reset()
    guard = HardRiskGuard(risk_limits or RiskLimits())
    guard.reset()

    # In II=1 streaming, hard_risk_guard snoops ticks `strategy_latency_cycles` ahead of
    # the order exiting strategy_core. Model that exact causal schedule for 100% bit-exact checks.
    pending_strat: dict[int, OrderMsg] = {}
    out: list[OrderMsg] = []
    n = len(ticks)
    for cyc in range(n + strategy_latency_cycles + 2):
        # 1. Check order arriving at hard_risk_guard at `cyc` (BEFORE snoop edge registers)
        if cyc in pending_strat:
            out.append(guard.check_order(pending_strat.pop(cyc)))
        # 2. Tick enters shell at `cyc`: snoop updates risk state on clock edge, strategy computes order
        if cyc < n:
            tick = ticks[cyc]
            guard.snoop_tick(tick)
            ord_msg = golden.on_tick(tick)
            if ord_msg is not None:
                pending_strat[cyc + strategy_latency_cycles] = ord_msg
    return out


def run_verilator_verification(
    *,
    frozen_dir: Path,
    strategy_dir: Path,
    tb_cpp: Path,
    ticks: list[TickMsg],
    golden: StrategyProtocol | None = None,
    risk_limits: RiskLimits | None = None,
    build_root: Path | None = None,
    verilator_bin: str = "verilator",
) -> VerilatorRunResult:
    """Verify frozen contract, lint with Verilator -Wall, build & execute RTL sim, verify bit-exactness."""
    # Gate 1: SHA-256 Frozen Shell & Risk Guard Contract Check
    verify_frozen_contract(frozen_dir)

    verilator_exe = shutil.which(verilator_bin)
    if verilator_exe is None:
        raise RuntimeError(f"verilator binary not found on PATH: {verilator_bin}")

    rtl_scan = strategy_dir / "rtl" if (strategy_dir / "rtl").is_dir() else strategy_dir
    hdl_info = detect_candidate_hdl(rtl_scan)
    if not hdl_info.rtl_files:
        raise ValueError(f"no RTL files found in {strategy_dir}")

    sv_files = [
        frozen_dir / "tickforge_wire_pkg.sv",
        frozen_dir / "hard_risk_guard.sv",
        *list(hdl_info.rtl_files),
        frozen_dir / "t2t_shell_wrap.sv",
    ]

    # Gate 1b: Verilator -Wall static lint & HWForge RTL cleanliness audit
    lint_proc = subprocess.run(
        [verilator_exe, "--lint-only", "-Wall", "--top-module", "t2t_shell_wrap", *[str(p) for p in sv_files]],
        capture_output=True,
        text=True,
        check=False,
    )
    lint_ok = lint_proc.returncode == 0

    src_hash = _hash_sources([*sv_files, tb_cpp])
    cache_dir = (build_root or (Path.cwd() / ".tickforge_build")) / f"verilator_{src_hash}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    sim_bin = cache_dir / "Vt2t_shell_wrap"

    # Build Verilator simulator (cached by exact source SHA-256)
    if not sim_bin.is_file():
        jobs = max(1, min(8, os.cpu_count() or 2))
        build_cmd = [
            verilator_exe,
            "--cc",
            "--exe",
            "--build",
            "-j",
            str(jobs),
            "-O2",
            "-CFLAGS",
            "-std=c++17",
            "--Wno-UNUSEDPARAM",
            "--Wno-UNUSEDSIGNAL",
            "--top-module",
            "t2t_shell_wrap",
            "--Mdir",
            str(cache_dir),
            "-o",
            str(sim_bin),
            *[str(p) for p in sv_files],
            str(tb_cpp),
        ]
        bproc = subprocess.run(build_cmd, capture_output=True, text=True, check=False)
        if bproc.returncode != 0:
            audit = parse_rtl_robustness_audit(verilator_stderr=lint_proc.stderr + "\n" + bproc.stderr)
            return VerilatorRunResult(
                passed=False,
                frozen_contract_ok=True,
                lint_ok=lint_ok,
                bit_exact_ok=False,
                backpressure_passed=False,
                reset_torture_passed=False,
                kill_switch_passed=False,
                ticks_total=len(ticks),
                orders_emitted=0,
                total_cycles=0,
                latency_min_cycles=0,
                latency_p50_cycles=0,
                latency_p99_cycles=0,
                latency_p999_cycles=0,
                latency_max_cycles=0,
                jitter_cycles=0,
                hw_final_net_pos=0,
                hw_final_ref_mid=0,
                hw_risk_reject_cnt=0,
                rtl_audit=audit,
                errors=(f"verilator build failed: {bproc.stderr.strip()[:500]}",),
            )

    run_dir = cache_dir / "last_run"
    run_dir.mkdir(parents=True, exist_ok=True)
    ticks_bin = run_dir / "input_ticks.bin"
    orders_bin = run_dir / "output_orders.bin"
    verdict_json = run_dir / "verdict.json"
    write_ticks_bin(ticks_bin, ticks)

    rproc = subprocess.run(
        [str(sim_bin), str(ticks_bin), str(orders_bin), str(verdict_json)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if not verdict_json.is_file():
        audit = parse_rtl_robustness_audit(verilator_stderr=lint_proc.stderr)
        return VerilatorRunResult(
            passed=False,
            frozen_contract_ok=True,
            lint_ok=lint_ok,
            bit_exact_ok=False,
            backpressure_passed=False,
            reset_torture_passed=False,
            kill_switch_passed=False,
            ticks_total=len(ticks),
            orders_emitted=0,
            total_cycles=0,
            latency_min_cycles=0,
            latency_p50_cycles=0,
            latency_p99_cycles=0,
            latency_p999_cycles=0,
            latency_max_cycles=0,
            jitter_cycles=0,
            hw_final_net_pos=0,
            hw_final_ref_mid=0,
            hw_risk_reject_cnt=0,
            rtl_audit=audit,
            errors=(f"verilator sim crashed (rc={rproc.returncode}): {rproc.stderr.strip()[:400]}",),
        )

    v = json.loads(verdict_json.read_text(encoding="utf-8"))
    actual_orders = read_orders_bin(orders_bin)

    # Bit-exact verification against Python Golden Strategy + HardRiskGuard
    bit_exact_ok = True
    first_mismatch = ""
    if golden is not None:
        # Strategy pipeline latency = measured T2T latency minus 1 cycle for HardRiskGuard
        strat_lat = max(0, int(v.get("latency_p50_cycles", 4)) - 1)
        expected_orders = compute_expected_orders(
            ticks,
            golden,
            risk_limits=risk_limits,
            strategy_latency_cycles=strat_lat,
        )
        if len(actual_orders) != len(expected_orders):
            bit_exact_ok = False
            first_mismatch = f"order count mismatch: rtl={len(actual_orders)} vs golden={len(expected_orders)}"
        else:
            for idx, (ao, eo) in enumerate(zip(actual_orders, expected_orders)):
                if ao != eo:
                    bit_exact_ok = False
                    first_mismatch = f"order[{idx}] mismatch: rtl={ao} vs golden={eo}"
                    break

    bp_ok = bool(v.get("backpressure_passed", False))
    rst_ok = bool(v.get("reset_torture_passed", False))
    ks_ok = bool(v.get("kill_switch_passed", False))
    sim_ok = bool(v.get("passed", False))

    audit = parse_rtl_robustness_audit(
        verilator_stderr=lint_proc.stderr,
        backpressure_passed=bp_ok,
        reset_torture_passed=rst_ok,
    )

    errors: list[str] = []
    if not lint_ok:
        errors.append(f"verilator -Wall lint warning/error: {lint_proc.stderr.strip()[:300]}")
    if not bit_exact_ok:
        errors.append(first_mismatch)
    if not bp_ok:
        errors.append("AXI-Stream backpressure torture failed")
    if not rst_ok:
        errors.append("mid-flight soft-reset torture failed")
    if not ks_ok:
        errors.append("hardware kill-switch enforcement failed")

    overall_passed = sim_ok and lint_ok and bit_exact_ok and bp_ok and rst_ok and ks_ok

    return VerilatorRunResult(
        passed=overall_passed,
        frozen_contract_ok=True,
        lint_ok=lint_ok,
        bit_exact_ok=bit_exact_ok,
        backpressure_passed=bp_ok,
        reset_torture_passed=rst_ok,
        kill_switch_passed=ks_ok,
        ticks_total=int(v["ticks_total"]),
        orders_emitted=int(v["orders_emitted"]),
        total_cycles=int(v["total_cycles"]),
        latency_min_cycles=int(v["latency_min_cycles"]),
        latency_p50_cycles=int(v["latency_p50_cycles"]),
        latency_p99_cycles=int(v["latency_p99_cycles"]),
        latency_p999_cycles=int(v["latency_p999_cycles"]),
        latency_max_cycles=int(v["latency_max_cycles"]),
        jitter_cycles=int(v["jitter_cycles"]),
        hw_final_net_pos=int(v["hw_final_net_pos"]),
        hw_final_ref_mid=int(v["hw_final_ref_mid"]),
        hw_risk_reject_cnt=int(v["hw_risk_reject_cnt"]),
        rtl_audit=audit,
        first_mismatch=first_mismatch,
        errors=tuple(errors),
    )
