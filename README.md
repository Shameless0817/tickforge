<h1 align="center">TickForge</h1>

<p align="center"><b>AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot</b></p>

<p align="center">
  <b>English</b> · <a href="README_zh.md">简体中文</a> · <a href="https://shameless0817.github.io/tickforge/">Live Showcase Portal ↗</a> · <a href="docs/ARCHITECTURE.md">Architecture Spec</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%E2%80%933.13-3776ab?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/UL3524%20T2T-3.10%20ns%20(2%20cyc%20%C2%B7%200%20Jitter)-059669" alt="3.10 ns T2T">
  <img src="https://img.shields.io/badge/U50%20T2T-8.00%20ns%20(0%20DSP)-2563eb" alt="8.00 ns U50">
  <img src="https://img.shields.io/badge/RTL%20Audit-100%25%20Bit--Exact%20Verilator-059669" alt="Bit-Exact">
  <img src="https://img.shields.io/badge/Live%20Feeds-Binance%20%7C%20OKX%20%7C%20ITCH%205.0%20%7C%20FI--2010-6d28d9" alt="Feeds">
  <img src="https://img.shields.io/badge/Built%20On-Silicothon%20%2F%20HWForge-18181b" alt="HWForge">
</p>

TickForge closes the physical loop between **quantitative microstructure strategy design** and **nanosecond FPGA hardware synthesis**, reusing [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) with zero code duplication. Every candidate strategy executes behind a **SHA-256 locked AXI-Stream shell & immutable 6-gate hardware risk guard**, passes **100% bit-exact zero-jitter Verilator verification**, extracts physical latency via **HWForge + Vivado Post-PnR $F_{\max}$**, and feeds that exact nanosecond `T2T_ns` into a **Latency-Aware Limit Order Book & Queue Matching Simulator** and **Live Binance / OKX Shadow Paper Trading**.

![TickForge Interactive Showcase Portal — Overview & Co-Design Evolution](docs/screenshots/overview_portal.png)

---

## Measured Co-Design Results (100% Real Verilator + Latency-Aware Matching)

| Strategy | RTL Pipeline | Alveo U50 (`250 MHz`) | Alveo UL3524 (`644.5 MHz`) | UL3524 Val PnL / Sharpe | UL3524 **Sealed Held-Out** PnL / Sharpe | Cancel Win | Co-Design Score |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`ofi_mm_v0`** (Seed) | 4 cyc · 0 Jitter · 100% Bit-Exact | `16.00 ns` | `6.21 ns` | `-194.0` / `-0.23` | `-217.8` / `-0.25` *(Overfit)* | `100.0%` | `49.01 / 100` |
| **`ofi_mm_v1_fast`** (Evolved) | **2 cyc · 0 DSP · 0 Jitter · 100% Bit-Exact** | **`8.00 ns`** (`2.0×`) | **`3.10 ns`** (`2.0×`) | **`+419.8`** / **`1.41`** | **`+280.4`** / **`0.91`** *(No Overfit)* | **`100.0%`** | **`77.03 / 100`** |

**Latency Sensitivity Proof (Same `ofi_mm_v1_fast` Strategy, UL3524 Val Split):**
- **FPGA Verified RTL (`3.1 ns` / `17 ns` total reaction)**: **`+419.8 ticks`** (Sharpe `1.41`, Cancel Win `100.0%`, Toxic Fill `12.0%`)
- **FPGA 2× Slower (`43.1 ns` / `57 ns` total)**: `+248.8 ticks` (Sharpe `1.17` — +40 ns cuts PnL by 41%)
- **Kernel-Bypass C++ (`1.5 µs`)**: **`-54.4 ticks`** (Cancel Win `0.0%`, Toxic Fill `50.0%`)
- **Standard CPU Stack (`25 µs`)**: **`-82.0 ticks`** (Cancel Win `0.0%`)

**Real Live Binance WebSocket Shadow Paper Trading + Verilator RTL Audit:**
- `binance-vision:BTCUSDT`: **1,000 live ticks** (`13.38s`), `832` orders, `0` HardRisk rejects, live Post-Only maker fill, **Verilator RTL Audit `PASS` (100% Bit-Exact, 2 cycles = `3.10 ns`, `0` jitter, KillSwitch `OK`)**.
- `binance-vision:ETHUSDT`: **1,000 live ticks** (`13.06s`), `850` orders, `0` HardRisk rejects, **Verilator RTL Audit `PASS` (100% Bit-Exact, 2 cycles = `8.00 ns` U50, `0` jitter)**.

| Latency × Alpha Sensitivity (`FPGA ns` vs `CPU µs`) | Live Binance WebSocket Shadow Trading + Verilator Audit |
| --- | --- |
| ![Latency vs Alpha](docs/screenshots/latency_alpha_portal.png) | ![Live Binance Shadow Trading](docs/screenshots/live_crypto_shadow_portal.png) |

---

## Core Architecture

1. **Unified 256-bit AXI-Stream Wire Protocol (`hardware/frozen/tickforge_wire_pkg.sv` ↔ `tickforge/protocol/wire.py`)**: Single-beat 32-byte `TickMsg` / `OrderMsg` supporting Binance Spot/Futures, OKX v5, NASDAQ ITCH 5.0, FI-2010 LOB, and latency-sensitive microstructure streams.
2. **SHA-256 Frozen Shell & Immutable Hardware Risk Guard (`hardware/frozen/hard_risk_guard.sv`)**: Sits downstream of agent `strategy_core.sv` — enforces external Kill-Switch, max single-order qty, wire-snooped net inventory bounds, fat-finger price collar, timestamp-windowed rate limiter, and self-cross prevention in 1 registered cycle.
3. **Zero-Copy Reuse of Silicothon (`hwforge`)**: Imports `hwforge` for HDL language detection (`hdl_policy`), Vivado OOC Tcl generation (`vitis_builder`), Post-PnR timing/utilization/power report parsing (`vivado_rpt`), RTL lint auditing (`parse_rtl_robustness_audit`), and pluggable agent drivers (`claude-code` / `codex` / `gemini-cli` / `script`).
4. **Interactive Bilingual Showcase Portal (`tickforge/visualizer/` → `site/index.html`)**: Live at [https://shameless0817.github.io/tickforge/](https://shameless0817.github.io/tickforge/).

---

## Quick Start

```bash
git clone https://github.com/Shameless0817/tickforge.git
cd tickforge
uv sync --dev --python 3.12

# 1. Verify frozen shell & hard risk guard SHA-256 lock + run full pytest suite (15 tests, real Verilator + live WS)
uv run tickforge verify-frozen
uv run pytest -v

# 2. Evaluate evolved 2-cycle strategy on UL3524 or U50
uv run tickforge evaluate --strategy-dir hardware/strategies/ofi_mm_v1_fast --board configs/boards/alveo_ul3524_hft.yaml

# 3. Record live Binance or OKX WebSocket market data to 256-bit .tfbin
uv run tickforge record --venue binance-vision --symbol BTCUSDT --duration 20

# 4. Run live Shadow/Paper Trading + Post-Session Verilator RTL Bit-Exact Audit
uv run tickforge paper --venue binance-vision --symbol BTCUSDT \
  --strategy-dir hardware/strategies/ofi_mm_v1_fast --duration 20 --verbose-fills

# 5. Export or serve the interactive showcase portal locally
uv run tickforge export-site --out-dir site
uv run tickforge serve-site --port 18910

# 6. Launch Co-Design Autopilot Agent loop (Claude Code / Codex / Gemini CLI)
uv run tickforge autopilot --agent claude-code --model claude-opus-5-5 --effort high --iterations 3
```
