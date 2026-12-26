"""Example 02: Quantify how nanosecond FPGA latency beats CPU microseconds under toxic sweeps."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hardware.strategies.ofi_mm_v1_fast.golden import OfiMmV1FastGolden
from tickforge.exchange.fees import SYNTHETIC_FLAT
from tickforge.exchange.simulator import run_latency_sweep
from tickforge.protocol.adapters import generate_dataset_splits


def main() -> None:
    splits = generate_dataset_splits(base_seed=20261221)
    points = run_latency_sweep(
        splits["val"],
        OfiMmV1FastGolden(),
        fpga_t2t_ns=3.10,       # 2 cycles @ 644.5 MHz (Alveo UL3524)
        link_oneway_ns=7.0,     # GTF <3ns transceiver + short co-lo fiber
        fees=SYNTHETIC_FLAT,    # generated market, not a real venue
    )
    print(f"{'Target':<28} {'Compute':>10} {'Reaction':>10} {'Net PnL':>10} {'Sharpe':>8} {'CancelWin':>10}")
    print("-" * 82)
    for p in points:
        print(
            f"{p.label:<28} {p.compute_latency_ns:>8.1f}ns {p.total_reaction_ns:>8d}ns "
            f"{p.net_pnl_ticks:>+10.1f} {p.sharpe_ratio:>8.2f} {p.cancel_win_rate*100:>9.1f}%"
        )


if __name__ == "__main__":
    main()
