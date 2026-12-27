<h1 align="center">TickForge</h1>

<p align="center"><b>AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot</b></p>
<p align="center"><i>"Prediction sets the deadline; silicon decides whether you make it."</i></p>

<p align="center">
  <b>English</b> · <a href="README_zh.md">简体中文</a> · <a href="https://shameless0817.github.io/tickforge/">Live Interactive Showcase ↗</a> · <a href="REPORT.md">Full Engineering Report</a> · <a href="docs/VIVADO_PNR_REPORT.md">11 Vivado Post-PnR Receipts</a> · <a href="DISCLAIMER.md">Disclaimer</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-500%2B%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/Vivado%20Post--PnR-5.64%20ns%20@%20354.5%20MHz%20(U280%20MET)-059669" alt="5.64 ns Post-PnR">
  <img src="https://img.shields.io/badge/Inline%20MLP%20RTL-14.03%20ns%20@%20285.1%20MHz%20(U50%20MET)-7c3aed" alt="14.03 ns Inline NN">
  <img src="https://img.shields.io/badge/Recorded%20Binance-524%2C917%20Ticks%20(3%20Pairs)-2563eb" alt="Recorded Binance ticks">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge closes the physical loop between **quantitative microstructure strategy design** and **nanosecond FPGA RTL synthesis**. Every candidate runs behind a **SHA-256 locked AXI-Stream shell & 6-gate hardware risk guard**, must match its Python model **bit for bit in Verilator**, and goes through **AMD Vivado `2022.2` place and route**. Designs that miss timing are listed as failures. The routed latency `T2T_ns` feeds **Latency-Aware Queue Matching** and **Live Binance / OKX Shadow Paper Trading**.

![TickForge Interactive Showcase Portal](docs/screenshots/overview_portal_en.png)

---

## Real Commercial Vivado `2022.2` Post-PnR & Multi-Paradigm Strategy Results

| Strategy | Paradigm / Author | Routed Silicon (Best MET) | **Post-PnR $F_{\max}$** | **Physical T2T** | LUTs (`%`) / DSP | Synthetic Held-Out PnL (Sharpe)† | Simulated BTC PnL, 10 bps fee* | Simulated ETH PnL, 10 bps fee* |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex Zero-Carry Thermometer (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | `-10,334.4` (`-6.22`) | `-$6,862.83` | `-$712.59` |
| **`autopilot_codex_v2`** | **Codex Bit-Reduced L1 MM (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | `+108.3` (`0.67`) | `-$4,440.59` | `-$146.35` |
| **`lob_nn_v1`** | **Inline 6→8 ReLU→3 Quantized MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | `+29.6` (`0.22`) | `-$946.57` | `-$51.37` |
| **`ofi_mm_v1_fast`** | Human 1-Cyc Fused OFI+Vol (`2c`) | U50/U280 (**Timing FAIL**) | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `-131.5` (`-0.99`) | `-$1,955.38` | `-$5.30` |
| **`ofi_mm_v0`** | Seed 4-Cyc Pipelined OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-386.6` (`-0.70`) | `-$8,662.43` | `-$197.10` |

\* **No strategy here makes money after real fees.** These are simulated replays of recorded ticks at a base-tier 10 bps spot fee on every fill. Versions before `v0.7` charged about 0.007 bps and showed `autopilot_crypto_v3` at +$628.69 on BTC; it takes liquidity on every fill and breaks even at about 0.85 bps on BTC and 1.06 bps on ETH. Synthetic columns still use a small flat fee because synthetic prices have no real exchange behind them. Walk-forward tests on historical data are in [research/RESULTS.md](research/RESULTS.md).

† **Synthetic column (`v0.7` correction).** Results are for the board in the same row, at its target clock and a 140 ns link. Earlier versions printed the UL3524 result here (`+1,123.1` for `autopilot_codex_v2`, `+1,281.5` for `lob_nn_v1`), which assumed a 7 ns link and about 645 MHz. No design has been routed on that part, and the best routed clock on any part is 354 MHz. On the routed boards the best two are close to zero and the rest lose.

- **Sub-6 ns Routed Logic (`5.64 ns` MET on Alveo U280)**: `codex:gpt-6.3-astra` wrote a 3-bit unary thermometer shift-register momentum core (`autopilot_crypto_v3`) using only **`554 LUTs` (`0.04%` of U280, `0 DSP`)**, closing **350 MHz timing (`354.47 MHz` Fmax)**. T2T here is two pipeline cycles at post-route Fmax: on-chip logic only, without network ports or links, and not measured on a board.
- **`14.03 ns` Real Routed Inline Neural Network (`lob_nn_v1`)**: Fully-unrolled shift-add ternary/power-of-2 6→8 ReLU→3 MLP closes 250 MHz timing on Alveo U50 (`285.06 MHz`, `2,054 LUTs`, `0 DSP`, `2.243 W`). On synthetic held-out data its Sharpe is `0.22` on that board.
- **524,917 Recorded Binance Ticks**: Three 15-minute public WebSocket sessions (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`). The first 2,000 ticks of each session (6,000 total) were run through the RTL in Verilator and matched the golden model bit for bit; the rest were replayed on the golden model. Full analysis in [REPORT.md](REPORT.md) and [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md).

---

## Beyond the Strategy Core

**This is not ready for real money**; [docs/READINESS.md](docs/READINESS.md) lists what is proven and what is not.

- **[Risk guard v2](docs/RISK_GUARD_V2.md)**: loss limit including fees, in-flight exposure, feed gap and staleness checks, automatic cancel on kill, and separate limits per instrument. Checked in Verilator, and routed as part of the network path.
- **[Network path](docs/NET_DATAPATH.md)**: Ethernet/UDP market data to order frame, with two redundant lines and an ITCH 5.0 book. The [second version](docs/NET_DATAPATH_V2.md) uses risk guard v2 and meets 156.25 MHz on a U50 after place and route: 18 cycles, or 115.2 ns, from first beat in to first beat out, without MAC, transceivers and board. A [self-test on a real U50](docs/BOARD_TEST.md#result-on-a-card), fed from on-chip memory, matched the simulation byte for byte and cycle for cycle; network ports are still untested. It suits multicast venues and cannot connect to Binance or OKX.
- **[Order gateway](docs/EXECUTION_GATEWAY.md)**: testnet only, dry-run by default, with reconciliation, crash recovery and kill. Tested on a mock exchange, not yet with a real testnet account. See the [runbook](docs/RUNBOOK.md).
- **[Do common strategies survive fees?](research/RESULTS.md)**: lead-lag and simple market making do not. Funding carry does, but its return has shrunk to about 1% a year in 2026, and it needs no FPGA.

### Inside the Real Alveo U50: 18-Cycle Pipeline & Hardware Kill Veto

![Real Alveo U50 9-block hardware pipeline and same-cycle kill veto animation](docs/screenshots/u50_pipeline_demo.gif)

*Every clock beat above is driven by the real captures verified on `0000:01:00.1` (image `ed4556fd-ba3c-6ade-2c25-5c3f80e79417`, 156.262 MHz counted, 15/15 scenarios and 5,632 beats matching Verilator byte for byte; on-chip RAM replay, MAC-side logic only). Watch the [45 s 1080p 60fps showcase film (MP4)](docs/screenshots/tickforge_showcase_45s.mp4), explore the interactive chip theater & timing war room in the [live portal](https://shameless0817.github.io/tickforge/#u50), or inspect the [unedited 25 s U50 terminal recording (GIF)](docs/screenshots/u50_card_selftest.gif) ([MP4](docs/screenshots/u50_card_selftest.mp4) · [`.cast`](docs/screenshots/u50_card_selftest.cast)).*

---

## 3-Minute Quickstart (100% Standalone — Zero Private Dependencies)

Requires Python 3.11–3.13, [uv](https://docs.astral.sh/uv/), `g++`/`clang++`, and `verilator`. Optionally integrates with [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) when installed in the same environment.

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

# 1. Verify frozen shell & hard risk guard SHA-256 lock + run the full suite (500+ tests, 5 to 15 minutes, no network needed; node optional)
uv run tickforge verify-frozen
uv run pytest -v

# 2. Run 3 standalone examples
uv run python examples/01_verify_rtl.py
uv run python examples/02_latency_vs_alpha.py
uv run python examples/03_live_binance_paper.py

# 3. Preview interactive showcase portal locally
uv run tickforge serve-site --port 18910
```

> **Research & Simulation Notice**: TickForge is an open-source research and hardware verification prototype, not financial advice. Shadow trading connects read-only to public market feeds and sends no orders. The separate order gateway is dry-run by default and can reach only Binance testnets, never a production venue. See [DISCLAIMER.md](DISCLAIMER.md).
