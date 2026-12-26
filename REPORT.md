# TickForge Engineering & Verification Report (`v0.7`)

**Live Interactive Showcase Portal**: [https://shameless0817.github.io/tickforge/](https://shameless0817.github.io/tickforge/)  
**Repository**: [https://github.com/Shameless0817/tickforge](https://github.com/Shameless0817/tickforge) · **中文版报告**: [REPORT_zh.md](REPORT_zh.md) · **Full 11-Build Vivado Receipts**: [docs/VIVADO_PNR_REPORT.md](docs/VIVADO_PNR_REPORT.md)

---

## Executive Summary

TickForge is an open-source **AI-Agent × FPGA Co-Design High-Frequency Trading Autopilot** built and tested with **5 verified RTL strategies**, **11 real commercial AMD Vivado `2022.2` routed Post-PnR builds**, **2 real multi-iteration Codex (`gpt-6.3-astra`) Autopilot campaigns**, and **524,917 recorded Binance ticks (3 active 15-minute pairs)** It shows that **jointly optimizing trading logic and RTL under physical EDA constraints can cut latency and area sharply**. It does not show a profitable strategy: none here survives real fees.

> **Fees (`v0.7`)**: The simulator, paper trader, head-to-head replay and Autopilot scoring on recorded data now charge base-tier exchange fees by default (10 bps on spot). All five strategies lose money on BTC and ETH at that rate, and none makes money on SOL. A strategy that loses money now earns no financial score. Both Autopilot campaigns below ran before this change and were optimised at near-zero fees.
>
> **Synthetic results (`v0.7`)**: The table in section 1 now shows each strategy on the board it was routed for. Earlier versions printed UL3524 results there (`+1,123.1` and `+1,281.5` for the best two). Those assumed about 645 MHz on a part where nothing has been routed; the best routed clock on any part is 354 MHz.
>
> **Held-out data (`v0.7`)**: Earlier versions called the agent's held-out segment unseen. That was too strong. The segment's PnL was never shown, but the composite score was computed on it, and that score was shown to the agent and used to pick the best round. In practice the agent saw one such number, the seed's; every later round scored the maximum on validation and held-out data alike, so the pick would have been the same. The files were also readable in the workspace, so the seal relied on instructions. The score now uses validation data only. Treat the campaign's held-out figures as indicative, not as a clean out-of-sample test.
>
> **Correction (`v0.6`)**: Earlier versions presented `autopilot_crypto_v3` as profitable. That was wrong in practice. The Binance replays are simulations that charged takers 0.30 price ticks per lot, about 0.007 bps. The strategy takes liquidity on every fill and breaks even at about 0.85 bps on BTC and 1.06 bps on ETH; at a typical 10 bps spot fee the BTC replay loses about $6,863 instead of gaining $628.69. The BTC recording was also the agent's own improvement data, so it is not out-of-sample. On synthetic held-out data the strategy loses 10,334 ticks (Sharpe −6.22). The register is 3 bits wide, not 4, and Verilator checked 6,000 of the 524,917 ticks, not all of them.

### Headline Empirically Verified Results

| Milestone | Authoritative Evidence | Measured Result |
| --- | --- | --- |
| **Fastest Routed Post-PnR Silicon** | AMD Vivado `2022.2` Full OOC Post-PnR (`xcu280-fsvh2892-2L-e`, 350 MHz **MET**) | **`5.64 ns`** physical T2T (`2 cyc @ 354.47 MHz`, `WNS +0.036 ns`, **`554 LUTs` [0.04%]**, `0 DSP`, `3.131 W`) |
| **Real Routed Inline Neural Network** | AMD Vivado `2022.2` Full OOC Post-PnR (`lob_nn_v1`, `xcu50-fsvh2104-2-e`, 250 MHz **MET**) | **`14.03 ns`** inline 6→8 ReLU→3 MLP T2T (`4 cyc @ 285.06 MHz`, `2,054 LUTs`, `0 DSP`, `2.243 W`; synthetic Held-Out Sharpe `0.22` on this board) |
| **Codex Autopilot #1 (Synthetic Toxic Sweeps)** | 4-Iter `codex:gpt-6.3-astra` (`data/autopilot_campaigns/codex_ul3524_run/`) | Composite **`49.0 → 94.0 / 100`** (old scoring), Held-Out Sharpe `-0.25 → +5.35` on synthetic data, assuming an **unrouted** UL3524 at about 645 MHz with a 7 ns link; on the routed U280 the final design scores `0.67`. Val MaxDD `-93.8%`, U280 Post-PnR **`6.44 ns` MET** (`5.95 ns` ceiling) |
| **Codex Autopilot #2 (Real Binance BTCUSDT)** | 4-Iter `codex:gpt-6.3-astra` on real Binance stream (`codex_real_binance_btc/`) | Held-out segment of the same recording, near-zero fee: **`-17,246 → +4,026 ticks`** (improved every iteration); **zero-carry 3-bit thermometer shift-register RTL (`5.64 ns` MET)** |
| **Head-to-Head Multi-Strategy Replay** | Simulated replay of all 5 strategies on identical recorded 120k-tick `BTCUSDT` & unseen `ETHUSDT`, 10 bps fee | All five lose. `autopilot_crypto_v3`: `-$6,862.83` on `BTCUSDT` and `-$712.59` on `ETHUSDT`; it breaks even at **0.85 / 1.06 bps** |
| **Public Binance Recordings** | 3 × 15-min WS sessions (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`) | **`524,917` recorded ticks**, **`991` shadow fills**, **`177` HardRisk interventions**, **6,000 ticks bit-exact in Verilator** |

---

## 1. Five Hardware Strategy Paradigms Compared (Verilator + Vivado `2022.2` Post-PnR)

| Strategy | Paradigm / Author | Routed Silicon (Best MET Build) | Routed $F_{\max}$ | **Physical T2T** | LUTs (`%`) / DSP | Synthetic Held-Out PnL (Sharpe) | Simulated BTC PnL, 10 bps fee | Simulated ETH PnL, 10 bps fee |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3`** | **Codex Thermometer-Shift Momentum (`2c`)** | **U280 350 MHz MET** (`+0.036 ns`) | **`354.47 MHz`** | **`5.64 ns`** | **`554 (0.04%)` / `0`** | `-10,334.4` (`-6.22`) | `-$6,862.83` | `-$712.59` |
| **`autopilot_codex_v2`** | **Codex Bit-Reduced L1 MM (`2c`)** | **U280 300 MHz MET** (`+0.115 ns`) | **`310.72 MHz`** | **`6.44 ns`** | **`935 (0.07%)` / `0`** | `+108.3` (`0.67`) | `-$4,440.59` | `-$146.35` |
| **`lob_nn_v1`** | **Inline 6→8 ReLU→3 Quantized MLP (`4c`)** | **U50 250 MHz MET** (`+0.492 ns`) | **`285.06 MHz`** | **`14.03 ns`** | **`2,054 (0.24%)` / `0`** | `+29.6` (`0.22`) | `-$946.57` | `-$51.37` |
| **`ofi_mm_v1_fast`** | Human 1-Cyc Fused OFI+Vol (`2c`) | U50/U280 (**Timing FAIL**) | `143.97 MHz` | `13.89 ns` | `2,977 (0.34%)` / `0` | `-131.5` (`-0.99`) | `-$1,955.38` | `-$5.30` |
| **`ofi_mm_v0`** | Seed 4-Cyc Pipelined OFI (`4c`) | U50 250 MHz **MET** (`+0.486 ns`) | `284.58 MHz` | `14.06 ns` | `2,100 (0.24%)` / `0` | `-386.6` (`-0.70`) | `-$8,662.43` | `-$197.10` |

---

## 2. Two Autonomous Hardware Microarchitecture Discoveries by `codex:gpt-6.3-astra`

1. **Zero-Carry Thermometer Shift-Register Momentum (`autopilot_crypto_v3`)**:
   Instead of using an integer saturating counter (which synthesizes an adder carry chain + comparator), Codex encoded a 0..3 momentum state as a 3-bit unary thermometer shift register (`{score[1:0], 1'b1}` on uptick, `{1'b0, score[2:1]}` on downtick), turning threshold detection into a direct wire tap (`bullish = next_score[1]`). Result: **354.47 MHz Post-PnR $F_{\max}$**, **`5.64 ns` physical T2T**, and **`554 LUTs`**!
2. **Two's-Complement Bit-Reduction Inventory Check (`autopilot_codex_v2`)**:
   Replaced signed range comparisons (`-3 <= inv <= 3`) with pure bit-reduction gates (`(|inv[1:0]) && ((~|inv[31:2]) || (&inv[31:2]))`), closing **300 MHz timing MET on Alveo U280 (`310.72 MHz`, `6.44 ns` T2T, `935 LUTs`)**.

---

## 3. Beyond the Strategy Core

- **Risk guard v2** ([design](docs/RISK_GUARD_V2.md)): loss limit including fees, in-flight exposure, feed gap and staleness, automatic cancel, limits per instrument. RTL and Python agree cycle by cycle in Verilator.
- **Network path** ([v1](docs/NET_DATAPATH.md), [v2 with guard v2](docs/NET_DATAPATH_V2.md)): Ethernet/UDP market data to order frame. The v2 path meets 156.25 MHz on a U50 after place and route (slack +0.202 ns, 21,956 LUTs). From first beat in to first beat out that is 18 cycles or 115.2 ns for the native format and 25 cycles or 160.0 ns for ITCH, without MAC, transceivers and board. The first run missed by 0.965 ns and is [recorded too](docs/VIVADO_PNR_REPORT.md#full-network-path). On 26 December 2026 it [ran on a real U50](docs/BOARD_TEST.md#result-on-a-card), fed from on-chip memory: 15 scenarios matched the simulation byte for byte and cycle for cycle. Network ports are untested.
- **Order gateway** ([design](docs/EXECUTION_GATEWAY.md)): Binance testnets only, dry-run by default. Tested on a mock exchange, not with a real testnet account.
- **Strategy tests on public history** ([results](research/RESULTS.md)): lead-lag and simple market making lose after fees; funding carry survives with a shrinking return.
- **What is and is not proven**: [docs/READINESS.md](docs/READINESS.md).

---

## 4. Standalone Reproducibility & Verification

- **Zero Private Dependencies**: `uv sync --dev --python 3.12 && uv run pytest -v` passes 500+ tests on a machine with Verilator and node (the 4 portal-model tests skip without node) (no `../silicothon` required; optional runtime delegation to `hwforge` when co-installed).
- **Live Binance Recordings**: `BTCUSDT` (`275,545` ticks, `15.2 min`), `ETHUSDT` (`179,316` ticks, `15.1 min`), and `SOLUSDT` (`70,056` ticks, `15.2 min`). The first 2,000 ticks of each were audited bit-exact on Verilator.
- **Research Disclaimer**: See [DISCLAIMER.md](DISCLAIMER.md) — research and hardware verification prototype only, not financial advice.
