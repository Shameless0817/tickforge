"""Example 01: Verify SHA-256 frozen shell + compile & run real Verilator bit-exact RTL simulation."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hardware.strategies.ofi_mm_v1_fast.golden import OfiMmV1FastGolden
from tickforge.hardware.eda_bridge import compute_physical_latency_ns
from tickforge.hardware.verilator_runner import run_verilator_verification
from tickforge.protocol.adapters import MicrostructureConfig, generate_microstructure_stream
from tickforge.risk.guard import RiskLimits


def main() -> None:
    ticks = generate_microstructure_stream(MicrostructureConfig(num_events=300, seed=42))
    res = run_verilator_verification(
        frozen_dir=REPO_ROOT / "hardware" / "frozen",
        strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v1_fast",
        tb_cpp=REPO_ROOT / "hardware" / "sim" / "tb_t2t_verilator.cpp",
        ticks=ticks,
        golden=OfiMmV1FastGolden(),
        risk_limits=RiskLimits.from_yaml(REPO_ROOT / "configs" / "risk_limits.yaml"),
    )
    print(f"Passed: {res.passed} | Bit-Exact: {res.bit_exact_ok} | Lint Clean: {res.lint_ok}")
    print(f"Latency: P50={res.latency_p50_cycles} cyc, P99.9={res.latency_p999_cycles} cyc, Jitter={res.jitter_cycles} cyc")
    print(f"  -> Alveo U50 (250 MHz):      {compute_physical_latency_ns(res.latency_p999_cycles, 250.0):.2f} ns")
    print(f"  -> Alveo UL3524 (644.5 MHz): {compute_physical_latency_ns(res.latency_p999_cycles, 644.53125):.2f} ns")
    print(f"Tortures: Backpressure={res.backpressure_passed}, Reset={res.reset_torture_passed}, KillSwitch={res.kill_switch_passed}")


if __name__ == "__main__":
    main()
