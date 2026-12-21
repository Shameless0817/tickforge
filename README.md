<h1 align="center">TickForge</h1>

<p align="center"><b>AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot</b></p>
<p align="center"><i>"Prediction sets the deadline; silicon decides whether you make it."</i></p>

<p align="center">
  <b>English</b> · <a href="README_zh.md">简体中文</a> · <a href="https://shameless0817.github.io/tickforge/">Live Interactive Showcase ↗</a> · <a href="REPORT.md">Full Engineering Report</a> · <a href="docs/VIVADO_PNR_REPORT.md">Vivado Post-PnR Receipts</a> · <a href="DISCLAIMER.md">Disclaimer</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-15%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/Vivado%20Post--PnR-6.44%20ns%20@%20310.7%20MHz%20(U280)-059669" alt="6.44 ns Post-PnR">
  <img src="https://img.shields.io/badge/Codex%20Autopilot-94.0%2F100%20%C2%B7%20Held--Out%20Sharpe%205.35-6d28d9" alt="Codex Autopilot">
  <img src="https://img.shields.io/badge/Live%20Binance-454%2C861%20Ticks%20%C2%B7%20988%20Fills-2563eb" alt="Live Binance">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge closes the physical loop between **quantitative microstructure strategy design** and **nanosecond FPGA RTL synthesis**. Every candidate strategy runs behind a **SHA-256 locked AXI-Stream shell & immutable 6-gate hardware risk guard**, passes **100% bit-exact zero-jitter Verilator verification** and **real commercial AMD Vivado Post-PnR routing sign-off**, and feeds its physical `T2T_ns` directly into **Latency-Aware Queue Matching** and **Live Binance / OKX Shadow Paper Trading**.

![TickForge Interactive Showcase Portal](docs/screenshots/overview_portal.png)

---

## Real Commercial Vivado `2022.2` Post-PnR & Codex Autopilot Breakthrough

| Strategy | Origin | Silicon Part | Timing Closure | Routed **Post-PnR $F_{\max}$** | **Real Physical T2T** | LUTs (`%`) / DSP | UL3524 **Unseen Held-Out PnL (Sharpe)** | Co-Design Score |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`ofi_mm_v0`** | Seed (`4 cyc`) | Alveo U50 (`xcu50`) | **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-217.8` (`-0.25`, Overfit) | `49.01 / 100` |
| **`ofi_mm_v1_fast`** | Human (`2 cyc`) | Alveo U50 / U280 | **FAIL** (`-2.946 ns`) | `143.97 / 146.84 MHz` | `13.89 / 13.62 ns` | `2,977 (0.34%)` / `0` | `+280.4` (`0.91`) | `77.03 / 100` |
| **`autopilot_codex_v2`** | **`codex:gpt-6.3-astra` (`2 cyc`)** | **Alveo U50 (`250 MHz`)** | **MET (`+0.618 ns`)** | **`295.68 MHz`** | **`6.76 ns`** | **`931 (0.11%)` / `0`** | **`+1,123.1` (`5.21`, peak `5.35`)** | **`94.00 / 100`** |
| **`autopilot_codex_v2`** | **`codex:gpt-6.3-astra` (`2 cyc`)** | **Alveo U280 (`300 MHz`)** | **MET (`+0.115 ns`)** | **`310.72 MHz`** | **`6.44 ns`** (`2.18×`) | **`935 (0.07%)` / `0`** | **`+1,123.1` (`5.21`, peak `5.35`)** | **`94.00 / 100`** |

- **Real Commercial Vivado Post-PnR Caught Naive Fusion**: Hand-fusing OFI + Volatility EMA into 1 cycle (`ofi_mm_v1_fast`) failed 250/300 MHz timing closure (`143.97 MHz`, `13.89 ns`). By contrast, `codex:gpt-6.3-astra` autonomously rewrote the core into **115 lines of shallow parallel comparators & bit-reduction range checks (`931 LUTs`, `-68.7%` area)**, **closing 300 MHz timing on Alveo U280 (`310.72 MHz` Fmax, `6.44 ns` physical T2T)** while lifting unseen Sealed Held-Out Sharpe from `-0.25` to **`+5.35`**.
- **15-Minute Active-Session Real Live Binance WebSocket Audit**: Captured **454,861 live ticks** (`275,545 BTCUSDT` + `179,316 ETHUSDT`) and **988 real shadow fills** with **177 live HardRisk Guard interventions** and **100% post-session Verilator RTL bit-exact verification**. See full details in [REPORT.md](REPORT.md) and [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md).

---

## 3-Minute Quickstart (100% Standalone — Zero Private Dependencies)

Requires Python 3.11–3.13, [uv](https://docs.astral.sh/uv/), `g++`/`clang++`, and `verilator`. Optionally integrates with [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) when installed in the same environment.

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

# 1. Verify frozen shell & hard risk guard SHA-256 lock + run full pytest (15 tests, real Verilator + live WS)
uv run tickforge verify-frozen
uv run pytest -v

# 2. Run 3 standalone examples
uv run python examples/01_verify_rtl.py
uv run python examples/02_latency_vs_alpha.py
uv run python examples/03_live_binance_paper.py

# 3. Record live public Binance / OKX ticks & run Shadow Paper Trading + Verilator RTL audit
uv run tickforge paper --venue binance-vision --symbol BTCUSDT \
  --strategy-dir hardware/strategies/autopilot_codex_v2 --duration 60 --verbose-fills

# 4. Preview interactive showcase portal locally
uv run tickforge serve-site --port 18910
```

> **Research & Simulation Notice**: TickForge is an open-source research and hardware verification prototype, not financial advice. Shadow trading connects read-only to public market feeds and submits zero live orders. See [DISCLAIMER.md](DISCLAIMER.md).
