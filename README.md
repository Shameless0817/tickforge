<h1 align="center">TickForge</h1>

<p align="center"><b>AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot</b></p>
<p align="center"><i>"Prediction sets the deadline; silicon decides whether you make it."</i></p>

<p align="center">
  <b>English</b> · <a href="README_zh.md">简体中文</a> · <a href="https://shameless0817.github.io/tickforge/">Live Interactive Showcase ↗</a> · <a href="docs/ARCHITECTURE.md">Architecture</a> · <a href="DISCLAIMER.md">Disclaimer</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Tests-15%20passed%20(Real%20Verilator)-059669" alt="Tests">
  <img src="https://img.shields.io/badge/UL3524%20T2T-3.10%20ns%20(2%20cyc%20%C2%B7%200%20Jitter)-059669" alt="3.10 ns T2T">
  <img src="https://img.shields.io/badge/U50%20T2T-8.00%20ns%20(0%20DSP)-2563eb" alt="8.00 ns U50">
  <img src="https://img.shields.io/badge/RTL%20Audit-100%25%20Bit--Exact%20Verilator-059669" alt="Bit-Exact">
  <img src="https://img.shields.io/badge/Live%20Feeds-Binance%20%7C%20OKX%20%7C%20ITCH%205.0%20%7C%20FI--2010-6d28d9" alt="Feeds">
  <img src="https://img.shields.io/badge/License-Apache%202.0-18181b" alt="Apache 2.0">
</p>

TickForge closes the physical loop between **quantitative microstructure strategy design** and **nanosecond FPGA RTL synthesis**. Every candidate strategy runs behind a **SHA-256 locked AXI-Stream shell & immutable 6-gate hardware risk guard**, passes **100% bit-exact zero-jitter Verilator verification**, and injects its physical latency `T2T_ns` directly into a **Latency-Aware Limit Order Book & Queue Matching Simulator** and **Live Binance / OKX Shadow Paper Trading**.

- **100% Standalone Out of the Box**: Zero private dependencies — `git clone`, `uv sync`, and `uv run pytest` run real Verilator RTL compilation & live mock WebSocket tests on any Linux/macOS machine.
- **Optional Silicothon (`hwforge`) Deep Integration**: Seamlessly upgrades into [Silicothon / `hwforge`](https://shameless0817.github.io/silicothon-site/) when installed alongside it for Vivado/Vitis Post-PnR $F_{\max}$ extraction and multi-vendor EDA orchestration.

![TickForge Interactive Showcase Portal](docs/screenshots/overview_portal.png)

---

## Measured Co-Design Results (Verilator Cycle-Accurate + Latency-Aware Matching)

| Strategy | RTL Pipeline | Alveo U50 (`250 MHz`*) | Alveo UL3524 (`644.5 MHz`*) | UL3524 Val PnL / Sharpe | UL3524 **Sealed Held-Out** PnL / Sharpe | Cancel Win | Co-Design Score |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`ofi_mm_v0`** (Seed) | 4 cyc · 0 Jitter · 100% Bit-Exact | `16.00 ns` | `6.21 ns` | `-194.0` / `-0.23` | `-217.8` / `-0.25` *(Overfit)* | `100.0%` | `49.01 / 100` |
| **`ofi_mm_v1_fast`** (Evolved) | **2 cyc · 0 DSP · 0 Jitter · 100% Bit-Exact** | **`8.00 ns`** (`2.0×`) | **`3.10 ns`** (`2.0×`) | **`+419.8`** / **`1.41`** | **`+280.4`** / **`0.91`** *(No Overfit)* | **`100.0%`** | **`77.03 / 100`** |

*\*Latencies are `Verilator verified cycles × target board clock` (`target_clock_estimate`); Vivado OOC/Post-PnR sign-off is supported via `tickforge synth-ooc` / `--use-vivado` on Linux EDA hosts.*

| Latency × Alpha Sensitivity (`FPGA ns` vs `CPU µs`) | Live Binance WebSocket Shadow Trading + Verilator Audit |
| --- | --- |
| ![Latency vs Alpha](docs/screenshots/latency_alpha_portal.png) | ![Live Binance Shadow Trading](docs/screenshots/live_crypto_shadow_portal.png) |

---

## 3-Minute Quickstart (Standalone)

Requires Python 3.11–3.13, [uv](https://docs.astral.sh/uv/), `g++`/`clang++`, and `verilator`.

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
  --strategy-dir hardware/strategies/ofi_mm_v1_fast --duration 20 --verbose-fills

# 4. Preview interactive showcase portal locally
uv run tickforge serve-site --port 18910
```

## Examples & Repo Layout

| Path | Purpose |
| --- | --- |
| `hardware/frozen/` | SHA-256 locked 256-bit wire package, `t2t_shell_wrap.sv`, immutable 6-gate `hard_risk_guard.sv`, and XDC constraints |
| `hardware/strategies/` | Swappable agent-evolvable strategies (`ofi_mm_v0` 4-cycle seed → `ofi_mm_v1_fast` 2-cycle zero-DSP evolved) |
| `tickforge/protocol/` | 256-bit binary codec + Binance, OKX, NASDAQ ITCH 5.0, FI-2010 & synthetic microstructure adapters |
| `tickforge/exchange/` | Latency-aware limit order book & race-to-cancel queue priority matching simulator |
| `tickforge/live/` | Async Binance/OKX WebSocket recorder + Streaming Shadow Paper Broker + Post-Session Verilator RTL audit |
| `tickforge/visualizer/` | Standalone bilingual interactive showcase portal generator (`tickforge export-site` → GitHub Pages) |
| `examples/` | 3 ready-to-run scripts (`01_verify_rtl.py`, `02_latency_vs_alpha.py`, `03_live_binance_paper.py`) |

> **Research & Simulation Notice**: TickForge is an open-source research and hardware verification prototype, not financial advice. Shadow trading connects read-only to public market feeds and submits zero live orders. See [DISCLAIMER.md](DISCLAIMER.md).
