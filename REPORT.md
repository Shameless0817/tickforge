# TickForge Engineering & Verification Report (`v0.3`)

**Live Interactive Showcase Portal**: [https://shameless0817.github.io/tickforge/](https://shameless0817.github.io/tickforge/)  
**Repository**: [https://github.com/Shameless0817/tickforge](https://github.com/Shameless0817/tickforge) · **中文版报告**: [REPORT_zh.md](REPORT_zh.md) · **Vivado Sign-Off Details**: [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)

---

## Executive Summary

TickForge is an end-to-end **AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot** prototype demonstrating that **jointly optimizing trading microstructure logic and FPGA RTL microarchitecture under real physical EDA sign-off** outperforms isolated software quant tuning and naive cycle-only RTL optimization.

All numbers in this report are **100% empirically measured** from four authoritative verification pipelines:
1. **Commercial AMD Vivado `2022.2` Full Routed OOC Post-PnR** (`synth_design → opt_design → place_design → route_design`) on real AMD Alveo U50 (`xcu50-fsvh2104-2-e`) & Alveo U280 (`xcu280-fsvh2892-2L-e`) silicon parts (**5 completed routed builds**).
2. **Cycle-Accurate Verilator `5.054` RTL Simulation** behind a SHA-256 locked AXI-Stream shell & immutable 6-gate hardware risk guard (`100%` bit-exact equivalence, `0` jitter, `0` `-Wall` warnings, backpressure/reset/kill-switch tortures).
3. **Real Frontier AI Coding Agent (`codex:gpt-6.3-astra`) 4-Iteration Co-Design Autopilot Campaign** starting from the 4-cycle Seed baseline (`ofi_mm_v0`) with `sealed_heldout` strictly hidden.
4. **15-Minute Active-Session Live Public Binance WebSocket Shadow Paper Trading** across `BTCUSDT` and `ETHUSDT` (**454,861 live ticks**, **988 real shadow fills**, **100% post-session Verilator RTL bit-exact audit pass**).

---

## 1. Real AMD Vivado `2022.2` Post-PnR Silicon Results (Why Physical Timing Matters)

All 5 builds ran full `synth_design → opt_design → place_design → route_design` on `t2t_shell_wrap` (`strategy_core` + frozen `hard_risk_guard`) on `U50_server` (Ubuntu 20.04, 12-core, 125 GiB RAM, Vivado 2022.2, `general.maxThreads=2`, `nice -n 15`):

| Build ID | Strategy | Silicon Part & Target | Timing Met | Routed WNS / WHS | **Post-PnR Kernel $F_{\max}$** | **Real Physical T2T** | LUT (`%`) | FF | DSP | On-Chip Power |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `ofi_mm_v0_u50` | Seed Baseline (`4 cyc`) | `xcu50-fsvh2104-2-e` (250 MHz) | **MET** | `+0.486 / +0.010 ns` | `284.58 MHz` | `14.06 ns` | `2,100` (`0.24%`) | `1,432` | `0` | `2.245 W` |
| `ofi_mm_v1_fast_u50` | Human 1-Cyc Fused (`2 cyc`) | `xcu50-fsvh2104-2-e` (250 MHz) | **FAIL** | `-2.946 / +0.012 ns` | `143.97 MHz` | `13.89 ns` | `2,977` (`0.34%`) | `1,020` | `0` | `2.248 W` |
| `ofi_mm_v1_fast_u280` | Human 1-Cyc Fused (`2 cyc`) | `xcu280-fsvh2892-2L-e` (300 MHz) | **FAIL** | `-3.477 / +0.011 ns` | `146.84 MHz` | `13.62 ns` | `2,993` (`0.23%`) | `1,020` | `0` | `3.169 W` |
| **`autopilot_codex_v2_u50`** | **Codex AI Agent (`2 cyc`)** | **`xcu50-fsvh2104-2-e` (250 MHz)** | **MET** | **`+0.618 / +0.015 ns`** | **`295.68 MHz`** | **`6.76 ns`** | **`931` (`0.11%`)** | **`729`** | **`0`** | **`2.216 W`** |
| **`autopilot_codex_v2_u280`** | **Codex AI Agent (`2 cyc`)** | **`xcu280-fsvh2892-2L-e` (300 MHz)** | **MET** | **`+0.115 / +0.011 ns`** | **`310.72 MHz`** | **`6.44 ns`** | **`935` (`0.07%`)** | **`729`** | **`0`** | **`3.132 W`** |

### Key Hardware Finding
- **Cycle count alone is deceptive**: Hand-fusing OFI + Volatility EMA + dynamic spread + clamping into a single cycle (`ofi_mm_v1_fast`) halved cycle latency (`4 → 2 cycles`), **but doubled critical-path combinational depth (`6.95 ns`), collapsing Post-PnR $F_{\max}$ to `143.97 MHz` (`WNS = -2.946 ns`)**—yielding almost zero net physical speedup (`14.06 ns → 13.89 ns`).
- **True Strategy × Silicon Co-Design wins on silicon**: `autopilot_codex_v2` (autonomously designed by `codex:gpt-6.3-astra`) replaced deep sequential EMA chains with shallow parallel 32-bit comparators and bit-reduction range checks (`(~|inventory_q[31:2]) || (&inventory_q[31:2])`), **closing 300 MHz timing on Alveo U280 (`WNS = +0.115 ns`, Post-PnR $F_{\max} = 310.72\text{ MHz}$)** at **`6.44 ns` physical T2T (`2.18×` faster than Seed, `2.11×` faster than Human v1)** while cutting LUT usage by **`68.7%`** (`2,977 → 931 LUTs`, `0.11%` of U50).

---

## 2. Real Multi-Iteration Codex (`gpt-6.3-astra`) Co-Design Autopilot Trajectory

Starting from `ofi_mm_v0` (`Iter 0`), `codex:gpt-6.3-astra` ran 4 autonomous co-design iterations targeting `alveo_ul3524_hft.yaml` (`data/autopilot_campaigns/codex_ul3524_run/trajectory.json`). The agent received **only Train/Val & hardware cycle diagnostics**; `sealed_heldout` remained strictly hidden throughout:

| Iter | Agent | RTL Diff (`strategy_core.sv`) | Cycles / T2T (UL3524) | Val PnL (Sharpe) | **Unseen Sealed Held-Out PnL (Sharpe)** | Val Max DD | FPGA vs CPU Adv | Score |
| :---: | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `0` | Seed Baseline (`ofi_mm_v0`) | `+0 / -0` | `4 cyc` / `6.21 ns` | `-194.0` (`-0.23`) | `-217.8` (`-0.25`, Overfit) | `960.4` | `+1,308.1` | `49.01` |
| `1` | `codex:gpt-6.3-astra` | `+50 / -343` | **`2 cyc` / `3.10 ns`** | `+668.6` (`3.60`) | `+1,042.0` (`4.76`) | `116.9` | `+1,644.6` | `94.00` |
| `2` | `codex:gpt-6.3-astra` | `+38 / -29` | **`2 cyc` / `3.10 ns`** | `+720.1` (`3.72`) | **`+1,198.6` (`5.35`)** | `83.4` | **`+2,192.1`** | `94.00` |
| `3` | `codex:gpt-6.3-astra` | `+9 / -3` | **`2 cyc` / `3.10 ns`** | `+756.7` (`4.43`) | `+1,105.3` (`5.33`) | `59.2` | `+2,117.5` | `94.00` |
| `4` | `codex:gpt-6.3-astra` | `+17 / -17` | **`2 cyc` / `3.10 ns`** | **`+762.8` (`4.44`)** | `+1,123.1` (`5.21`) | **`59.1`** | `+2,102.7` | **`94.00`** |

- Every iteration passed **Verilator `-Wall` zero-warning lint, 100% bit-exact Golden match, 0-cycle jitter, AXI-Stream backpressure, soft-reset, and hardware Kill-Switch tortures** (`5 / 5` valid).
- Val Max Drawdown dropped by **`93.8%`** (`960.4 → 59.1`), and unseen Sealed Held-Out Sharpe improved from **`-0.25` → `+5.35`**.

---

## 3. 15-Minute Active-Session Real Live Binance Shadow Paper Trading

Executed live against public `binance-vision` WebSockets (`@bookTicker` + `@aggTrade` + `@depth5@100ms`) during active Monday US-overlap hours (`15:33–15:48 UTC`), with zero API keys and zero real exchange orders submitted (`data/live_sessions/`):

| Live Session | Duration | Real Live Ticks | Wire Rate | Shadow Orders | Maker / Taker Fills | HardRisk Guard Rejects | Ending Inv | Live MTM PnL (USD) | Post-Session Verilator RTL Audit |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`binance-vision:BTCUSDT`** (`ofi_mm_v1_fast` @ UL3524) | `910.0 s` (`15.2 min`) | **`275,545`** | `302.8 msg/s` | `221,428` | `936 / 9` (`66.35 BTC` vol) | **`177` caught live** | `-19 lots` | `-$631.94` *(trend rally `$45,002 → $45,205`)* | **`PASS` · 100% Bit-Exact · `2 cyc` · `0` Jitter · KillSwitch OK** |
| **`binance-vision:ETHUSDT`** (`ofi_mm_v1_fast` @ U50) | `908.4 s` (`15.1 min`) | **`179,316`** | `197.4 msg/s` | `125,376` | `43 / 0` (`7.30 ETH` vol) | `0` | `-2 lots` | `-$0.22` *(Max DD `$8.93`)* | **`PASS` · 100% Bit-Exact · `2 cyc` · `0` Jitter · KillSwitch OK** |

### Real-World Microstructure Insights Captured
- On `BTCUSDT` (`+$203` unidirectional 15-minute trend rally from `$45,002` to `$45,205`), **`HardRiskGuard` actively fired 177 real pre-trade rejections** during live burst windows without ever letting inventory breach hard caps (`±100 lots`), while demonstrating honest adverse-selection dynamics for a symmetric passive market maker in a trending crypto market.
- On `ETHUSDT` (range-bound `$1,477–$1,481`), `ofi_mm_v1_fast` executed 43 clean Post-Only maker fills with near-flat end inventory (`-2 lots`) and near-breakeven MTM (`-$0.22`).
- Both sessions passed **100% post-session Verilator RTL bit-exact verification** on the recorded real exchange wire streams.

---

## 4. Verification & Reproducibility Matrix

- **Standalone Zero-Private-Dependency Packaging**: Verified with `uv sync --dev --python 3.12` (no `../silicothon` required) + automatic runtime delegation to `hwforge` when installed alongside Silicothon.
- **Automated Test Suite**: `uv run pytest -v` → **`15 passed`** covering 256-bit wire codec, Binance/OKX/ITCH 5.0/FI-2010 adapters, SHA-256 frozen tamper detection, 6-gate HardRiskGuard, real Verilator RTL bit-exact + backpressure + reset + kill-switch tortures, latency-aware exchange sensitivity, mock live WS + paper trading, Vivado report parser, and static portal export.
- **Disclaimer**: See [DISCLAIMER.md](DISCLAIMER.md) — research and hardware verification prototype only; not financial advice.
