"""Example 03: Replay recorded live Binance BTCUSDT ticks through Shadow Paper Trading + Verilator RTL audit."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tickforge.live.paper_trader import PaperSessionConfig, run_paper_trading_session


def main() -> None:
    recorded_bin = REPO_ROOT / "data" / "live_sessions" / "binance_btcusdt" / "ticks.tfbin"
    res = run_paper_trading_session(
        PaperSessionConfig(
            repo_root=REPO_ROOT,
            strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v1_fast",
            board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_ul3524_hft.yaml",
            risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
            out_dir=REPO_ROOT / ".tickforge_runs" / "example_replay_btc",
            replay_ticks_bin=recorded_bin,
            verify_rtl=True,
        )
    )
    print(f"Replayed {res.ticks_processed} live Binance BTCUSDT ticks | Orders={res.orders_submitted} | Maker Fills={res.maker_fills}")
    print(f"FPGA T2T={res.fpga_t2t_ns:.2f} ns | HardRisk Rejects={res.risk_rejections} | Net PnL=${res.net_pnl_usd:+.4f}")
    if res.verilator_audit:
        print(f"Verilator Audit Passed: {res.verilator_audit['passed']} (Bit-Exact={res.verilator_audit['bit_exact_ok']})")


if __name__ == "__main__":
    main()
