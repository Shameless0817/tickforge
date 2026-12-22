# TickForge Engineering & Verification Report (`v0.4`)

**Live Interactive Showcase Portal**: [https://shameless0817.github.io/tickforge/](https://shameless0817.github.io/tickforge/)  
**Repository**: [https://github.com/Shameless0817/tickforge](https://github.com/Shameless0817/tickforge) · **中文版报告**: [REPORT_zh.md](REPORT_zh.md) · **Full 11-Build Vivado Receipts**: [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)

---

## Executive Summary

TickForge is an open-source **AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot** proving across **5 verified RTL strategies**, **11 real commercial AMD Vivado `2022.2` routed Post-PnR builds**, **2 real multi-iteration Codex (`gpt-6.3-astra`) Autopilot campaigns**, and **524,917 real live Binance ticks (3 active 15-minute pairs)** that **jointly optimizing trading microstructure and RTL silicon under physical EDA constraints unlocks dramatic simultaneous gains in latency, area, and out-of-sample risk-adjusted return**.

### Headline Empirically Verified Results

| Milestone | Authoritative Evidence | Measured Result |
| --- | --- | --- |
| **Fastest Routed Post-PnR Silicon** | AMD Vivado `2022.2` Full OOC Post-PnR (`xcu280-fsvh2892-2L-e`, 350 MHz **MET**) | **`5.64 ns`** physical T2T (`2 cyc @ 354.47 MHz`, `WNS +0.036 ns`, **`554 LUTs` [0.04%]**, `0 DSP`, `3.131 W`) |
| **Real Routed Inline Neural Network** | AMD Vivado `2022.2` Full OOC Post-PnR (`lob_nn_v1`, `xcu50-fsvh2104-2-e`, 250 MHz **MET**) | **`14.03 ns`** inline 6→8 ReLU→3 MLP T2T (`4 cyc @ 285.06 MHz`, `2,054 LUTs`, `0 DSP`, `2.243 W`, UL3524 Held-Out Sharpe **`5.84`**) |
| **Codex Autopilot #1 (Synthetic Toxic Sweeps)** | 4-Iter `codex:gpt-6.3-astra` (`data/autopilot_campaigns/codex_ul3524_run/`) | Composite **`49.0 → 94.0 / 100`**, Unseen Held-Out Sharpe **`-0.25 → +5.35`**, Val MaxDD **`-93.8%`**, U280 Post-PnR **`6.44 ns` MET** (`5.95 ns` ceiling) |
| **Codex Autopilot #2 (Real Binance BTCUSDT)** | 4-Iter `codex:gpt-6.3-astra` on real Binance stream (`codex_real_binance_btc/`) | Unseen real Binance Held-Out PnL **`-17,246 → +4,026 ticks`** (+monotonic every iter); **Zero-carry 4-bit thermometer shift-register RTL (`5.64 ns` MET!)** |
| **Head-to-Head Real Binance Multi-Strategy** | Replay of all 5 strategies on identical 120k-tick real `BTCUSDT` & unseen `ETHUSDT` | `autopilot_crypto_v3`: **`+$628.69`** on `BTCUSDT` (`+$1,991.56` vs Seed) & **`+$83.08` (`$1.57` MaxDD)** zero-shot on unseen `ETHUSDT` |
| **Live Public Binance Wire Audits** | 3 × 15-min live WS sessions (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`) | **`524,917` live ticks**, **`991` shadow fills**, **`177` live HardRisk interventions**, **100% Verilator bit-exact PASS** |

---

## 1. Five Hardware Strategy Paradigms Compared (Verilator + Vivado `2022.2` Post-PnR)

| Strategy | Paradigm / Author | Routed Silicon (Best MET Build) | Routed $F_{\max}$ | **Physical T2T** | LUTs (`%`) / DSP | UL3524 Held-Out PnL (Sharpe) | Real Binance BTCUSDT 120k PnL | Real Binance ETHUSDT 120k PnL |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex Thermometer-Shift Momentum (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | Crypto-specialized | **`+$628.69`** (`$198.9` DD) | **`+$83.08`** (`$1.57` DD) |
| **`autopilot_codex_v2`** | **Codex Bit-Reduced L1 MM (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | **`+1,123.1` (`5.05`, peak `5.35`)** | `-$741.82` | `-$4.15` |
| **`lob_nn_v1`** | **Inline 6→8 ReLU→3 Quantized MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | **`+1,281.5` (`5.84`)** | `-$345.34` | `-$4.75` |
| **`ofi_mm_v1_fast`** | Human 1-Cyc Fused OFI+Vol (`2c`) | U50/U280 (**Timing FAIL**) | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `+280.4` (`0.91`) | `-$319.90` | `+$1.21` |
| **`ofi_mm_v0`** | Seed 4-Cyc Pipelined OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-217.8` (`-0.25`, Overfit) | `-$1,362.87` | `-$19.85` |

---

## 2. Two Autonomous Hardware Microarchitecture Discoveries by `codex:gpt-6.3-astra`

1. **Zero-Carry Thermometer Shift-Register Momentum (`autopilot_crypto_v3`)**:
   Instead of using an integer saturating counter (which synthesizes an adder carry chain + comparator), Codex encoded a 0..4 momentum state as a 4-bit unary thermometer shift register (`{score[2:0], 1'b1}` on uptick, `{1'b0, score[3:1]}` on downtick), turning threshold detection into direct wire taps (`bullish = next_score[2]`, `bearish = !next_score[1]`). Result: **354.47 MHz Post-PnR $F_{\max}$**, **`5.64 ns` physical T2T**, and **`554 LUTs`**!
2. **Two's-Complement Bit-Reduction Inventory Check (`autopilot_codex_v2`)**:
   Replaced signed range comparisons (`-3 <= inv <= 3`) with pure bit-reduction gates (`(|inv[1:0]) && ((~|inv[31:2]) || (&inv[31:2]))`), closing **300 MHz timing MET on Alveo U280 (`310.72 MHz`, `6.44 ns` T2T, `935 LUTs`)** with `5.35` unseen Held-Out Sharpe!

---

## 3. Standalone Reproducibility & Verification

- **Zero Private Dependencies**: `uv sync --dev --python 3.12 && uv run pytest -v` passes **`20 passed`** cleanly on any machine with Verilator (no `../silicothon` required; optional runtime delegation to `hwforge` when co-installed).
- **Live Binance Recordings**: `BTCUSDT` (`275,545` ticks, `15.2 min`), `ETHUSDT` (`179,316` ticks, `15.1 min`), and `SOLUSDT` (`70,056` ticks, `15.2 min`) — all audited 100% bit-exact post-session on Verilator.
- **Research Disclaimer**: See [DISCLAIMER.md](DISCLAIMER.md) — research and hardware verification prototype only, not financial advice.
