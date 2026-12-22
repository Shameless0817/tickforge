<h1 align="center">TickForge</h1>

<p align="center"><b>AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot</b></p>
<p align="center"><i>"Prediction sets the deadline; silicon decides whether you make it."</i></p>

<p align="center">
  <b>English</b> · <a href="README_zh.md">简体中文</a> · <a href="https://shameless0817.github.io/tickforge/">Live Interactive Showcase ↗</a> · <a href="REPORT.md">Full Engineering Report</a> · <a href="docs/VIVADO_PNR_REPORT.md">11 Vivado Post-PnR Receipts</a> · <a href="DISCLAIMER.md">Disclaimer</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-24%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/Vivado%20Post--PnR-5.64%20ns%20@%20354.5%20MHz%20(U280%20MET)-059669" alt="5.64 ns Post-PnR">
  <img src="https://img.shields.io/badge/Inline%20MLP%20RTL-14.03%20ns%20@%20285.1%20MHz%20(U50%20MET)-7c3aed" alt="14.03 ns Inline NN">
  <img src="https://img.shields.io/badge/Recorded%20Binance-524%2C917%20Ticks%20(3%20Pairs)-2563eb" alt="Recorded Binance ticks">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge closes the physical loop between **quantitative microstructure strategy design** and **nanosecond FPGA RTL synthesis**. Every candidate runs behind a **SHA-256 locked AXI-Stream shell & immutable 6-gate hardware risk guard**, passes **100% bit-exact zero-jitter Verilator verification** and **real commercial AMD Vivado `2022.2` Post-PnR routing sign-off**, and feeds its physical `T2T_ns` directly into **Latency-Aware Queue Matching** and **Live Binance / OKX Shadow Paper Trading**.

![TickForge Interactive Showcase Portal](docs/screenshots/overview_portal.png)

---

## Real Commercial Vivado `2022.2` Post-PnR & Multi-Paradigm Strategy Results

| Strategy | Paradigm / Author | Routed Silicon (Best MET) | **Post-PnR $F_{\max}$** | **Physical T2T** | LUTs (`%`) / DSP | Synthetic Held-Out PnL (Sharpe) | Simulated BTC PnL, near-zero fee* | Simulated ETH PnL, near-zero fee* |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex Zero-Carry Thermometer (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | `-10,334.4` (`-6.22`) | `+$628.69` (`$198.9` DD) | `+$83.08` (`$1.57` DD) |
| **`autopilot_codex_v2`** | **Codex Bit-Reduced L1 MM (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | **`+1,123.1` (`5.05`, peak `5.35`)** | `-$741.82` | `-$4.15` |
| **`lob_nn_v1`** | **Inline 6→8 ReLU→3 Quantized MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | **`+1,281.5` (`5.84`)** | `-$345.34` | `-$4.75` |
| **`ofi_mm_v1_fast`** | Human 1-Cyc Fused OFI+Vol (`2c`) | U50/U280 (**Timing FAIL**) | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `+280.4` (`0.91`) | `-$319.90` | `+$1.21` |
| **`ofi_mm_v0`** | Seed 4-Cyc Pipelined OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-217.8` (`-0.25`, Overfit) | `-$1,362.87` | `-$19.85` |

\* **These profits do not survive real fees.** The replay is a simulation on recorded ticks that charged takers 0.30 price ticks per lot, about 0.007 bps. `autopilot_crypto_v3` takes liquidity on every fill, so it breaks even at about 0.85 bps on BTC (1.06 bps on ETH). At a typical 10 bps spot fee the same BTC replay loses about $6,863. The BTC recording also supplied the data the agent improved on, so it is not out-of-sample; ETH is.

- **Sub-6 ns Routed Logic (`5.64 ns` MET on Alveo U280)**: `codex:gpt-6.3-astra` wrote a 3-bit unary thermometer shift-register momentum core (`autopilot_crypto_v3`) using only **`554 LUTs` (`0.04%` of U280, `0 DSP`)**, closing **350 MHz timing (`354.47 MHz` Fmax)**. T2T here is two pipeline cycles at post-route Fmax: on-chip logic only, without network ports or links, and not measured on a board.
- **`14.03 ns` Real Routed Inline Neural Network (`lob_nn_v1`)**: Fully-unrolled shift-add ternary/power-of-2 6→8 ReLU→3 MLP closes 250 MHz timing on Alveo U50 (`285.06 MHz`, `2,054 LUTs`, `0 DSP`, `2.243 W`) with **`5.84`** unseen Held-Out Sharpe on UL3524.
- **524,917 Recorded Binance Ticks**: Three 15-minute public WebSocket sessions (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`). The first 2,000 ticks of each session (6,000 total) were run through the RTL in Verilator and matched the golden model bit for bit; the rest were replayed on the golden model. Full analysis in [REPORT.md](REPORT.md) and [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md).

---

## 3-Minute Quickstart (100% Standalone — Zero Private Dependencies)

Requires Python 3.11–3.13, [uv](https://docs.astral.sh/uv/), `g++`/`clang++`, and `verilator`. Optionally integrates with [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) when installed in the same environment.

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

# 1. Verify frozen shell & hard risk guard SHA-256 lock + run full pytest (24 tests, real Verilator + live WS; node optional)
uv run tickforge verify-frozen
uv run pytest -v

# 2. Run 3 standalone examples
uv run python examples/01_verify_rtl.py
uv run python examples/02_latency_vs_alpha.py
uv run python examples/03_live_binance_paper.py

# 3. Preview interactive showcase portal locally
uv run tickforge serve-site --port 18910
```

> **Research & Simulation Notice**: TickForge is an open-source research and hardware verification prototype, not financial advice. Shadow trading connects read-only to public market feeds and submits zero live orders. See [DISCLAIMER.md](DISCLAIMER.md).
