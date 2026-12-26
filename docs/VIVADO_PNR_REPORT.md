# Vivado `2022.2` Full OOC Post-PnR Verification Receipts

11 builds of single strategy cores, then 3 runs of the [full network path](#full-network-path) and 2 links with the U50 shell.

All **11 builds** below executed full commercial **AMD Vivado `2022.2`** Out-of-Context Place-and-Route (`synth_design → opt_design → place_design → [phys_opt_design] → route_design`) on one server (Ubuntu 20.04.6 LTS, 12-core, 125 GiB RAM, `general.maxThreads=2`, `nice -n 15`) targeting the frozen top-level shell `t2t_shell_wrap` (including all 6 immutable gates of `hard_risk_guard.sv`).

Structured sanitized JSON receipts are committed under `data/vivado_receipts/<build_id>/receipt.json`.

## Complete 11-Build Routed Silicon Sign-Off Table

| Build ID | Strategy Paradigm | Silicon Part | Target Clock | Timing Met | WNS / WHS (ns) | **Routed $F_{\max}$ (MHz)** | Cycles | **Physical T2T (ns)** | LUTs (`%`) | FFs | DSP | On-Chip Power |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`autopilot_crypto_v3_u280_350`** | **Codex Zero-Carry Thermometer RTL** | `xcu280-fsvh2892-2L-e` | **`350 MHz` (`2.857 ns`)** | **MET** | **`+0.036 / +0.008`** | **`354.47 MHz`** | **`2`** | **`5.64 ns`** | **`554` (`0.04%`)** | `634` | `0` | `3.131 W` |
| **`autopilot_crypto_v3_u50`** | **Codex Zero-Carry Thermometer RTL** | `xcu50-fsvh2104-2-e` | **`300 MHz` (`3.333 ns`)** | **MET** | **`+0.147 / +0.012`** | **`313.84 MHz`** | **`2`** | **`6.37 ns`** | **`555` (`0.06%`)** | `630` | `0` | `2.215 W` |
| `autopilot_codex_v2_u280_350` | Codex Parallel-Compare RTL (push) | `xcu280-fsvh2892-2L-e` | `350 MHz` (`2.857 ns`) | Ceiling | `-0.116 / +0.002` | `336.34 MHz` | `2` | `5.95 ns` | `942` (`0.07%`) | `729` | `0` | `3.133 W` |
| `autopilot_codex_v2_u50_350` | Codex Parallel-Compare RTL (push) | `xcu50-fsvh2104-2-e` | `350 MHz` (`2.857 ns`) | Ceiling | `-0.295 / +0.016` | `317.24 MHz` | `2` | `6.30 ns` | `937` (`0.11%`) | `729` | `0` | `2.217 W` |
| **`autopilot_codex_v2_u280`** | **Codex Parallel-Compare RTL** | `xcu280-fsvh2892-2L-e` | **`300 MHz` (`3.333 ns`)** | **MET** | **`+0.115 / +0.011`** | **`310.72 MHz`** | **`2`** | **`6.44 ns`** | **`935` (`0.07%`)** | `729` | `0` | `3.132 W` |
| **`autopilot_codex_v2_u50`** | **Codex Parallel-Compare RTL** | `xcu50-fsvh2104-2-e` | **`250 MHz` (`4.000 ns`)** | **MET** | **`+0.618 / +0.015`** | **`295.68 MHz`** | **`2`** | **`6.76 ns`** | **`931` (`0.11%`)** | `729` | `0` | `2.216 W` |
| **`lob_nn_v1_u50`** | **Inline 6→8 ReLU→3 Quantized MLP** | `xcu50-fsvh2104-2-e` | **`250 MHz` (`4.000 ns`)** | **MET** | **`+0.492 / +0.010`** | **`285.06 MHz`** | **`4`** | **`14.03 ns`** | **`2,054` (`0.24%`)** | `1,300` | `0` | `2.243 W` |
| `lob_nn_v1_u280` | Inline 6→8 ReLU→3 Quantized MLP | `xcu280-fsvh2892-2L-e` | `300 MHz` (`3.333 ns`) | Ceiling | `-0.280 / +0.011` | `276.75 MHz` | `4` | `14.45 ns` | `2,066` (`0.16%`) | `1,300` | `0` | `3.166 W` |
| **`ofi_mm_v0_u50`** | Seed Pipelined OFI Baseline | `xcu50-fsvh2104-2-e` | `250 MHz` (`4.000 ns`) | **MET** | `+0.486 / +0.010` | `284.58 MHz` | `4` | `14.06 ns` | `2,100` (`0.24%`) | `1,432` | `0` | `2.245 W` |
| `ofi_mm_v1_fast_u280` | Human 1-Cyc Fused OFI+Vol | `xcu280-fsvh2892-2L-e` | `300 MHz` (`3.333 ns`) | **FAIL** | `-3.477 / +0.011` | `146.84 MHz` | `2` | `13.62 ns` | `2,993` (`0.23%`) | `1,020` | `0` | `3.169 W` |
| `ofi_mm_v1_fast_u50` | Human 1-Cyc Fused OFI+Vol | `xcu50-fsvh2104-2-e` | `250 MHz` (`4.000 ns`) | **FAIL** | `-2.946 / +0.012` | `143.97 MHz` | `2` | `13.89 ns` | `2,977` (`0.34%`) | `1,020` | `0` | `2.248 W` |

## Three Major Hardware Takeaways

1. **Sub-6 ns Routed Datacenter Silicon (`5.64 ns` @ `354.47 MHz` MET on Alveo U280)**: `autopilot_crypto_v3` (autonomously invented by `codex:gpt-6.3-astra`) replaced arithmetic carry chains with a 3-bit unary thermometer shift register (`{score[1:0], 1'b1}` / `{1'b0, score[2:1]}`), achieving **`5.64 ns` physical T2T** with only **`554 LUTs` (`0.04%` of U280)** and **`0 DSPs`** — **`2.49×` faster and `3.79×` smaller than Seed `ofi_mm_v0`**, and **`5.37×` smaller than human `ofi_mm_v1_fast`**.
2. **Real `14.03 ns` Routed Inline Neural Network Inference (`lob_nn_v1` MET @ 250 MHz U50)**: By quantizing the 6→8 ReLU→3 MLP weights strictly to `{-2, -1, 0, +1, +2}` (zero DSP multipliers) across 3 balanced pipeline stages, `lob_nn_v1` closed 250 MHz timing cleanly (`WNS = +0.492 ns`, `Fmax = 285.06 MHz`, `2,054 LUTs`, `0 DSP`, `2.243 W`) — executing end-to-end feature extraction + 2-layer neural inference + 6-gate hard risk check in **`14.03 ns`** (`~4,060×` faster than IEEE Access 2026 `LOB-FPGA` at `57 µs`).
3. **Physical Timing Closure Prevents Cycle-Count Mirage**: Naive single-cycle fusion (`ofi_mm_v1_fast`) failed both 250 MHz and 300 MHz closure (`143.97–146.84 MHz`, `13.62–13.89 ns`), proving why boardless real commercial Post-PnR sign-off is indispensable in hardware agent loops.

## Full network path

Ethernet/UDP frame in, order frame out, with risk guard v2 and four instruments (`tickforge_net_top_v2`). Details
and conditions are in [NET_DATAPATH_V2.md](NET_DATAPATH_V2.md#place-and-route).

| Run | Part | Target clock | Result | WNS / WHS (ns) | Failing endpoints | LUTs | FFs | BRAM / DSP | Power |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `net_v2_u50_156_first_try` | `xcu50-fsvh2104-2-e` | 156.25 MHz | **Missed** | `-0.965 / +0.044` | 2,619 | 21,744 (2.5%) | 13,845 | 12 / 4 | 2.57 W |
| `net_v2_u50_156_queue_change` | `xcu50-fsvh2104-2-e` | 156.25 MHz | **Missed** | `-0.002 / +0.024` | 4 | 22,372 (2.6%) | 13,981 | 10 / 4 | 2.56 W |
| `net_v2_u50_156` | `xcu50-fsvh2104-2-e` | 156.25 MHz | **Met** | `+0.202 / +0.040` | 0 | 21,956 (2.5%) | 14,092 | 10 / 4 | 2.53 W |

The same logic inside a complete U50 image, as part of the [self-test](BOARD_TEST.md). No network ports. The second image [ran on a card](BOARD_TEST.md#result-on-a-card):

| Link | Result | WNS / WHS, whole design (ns) | WNS / WHS, kernel (ns) | Kernel LUTs |
| --- | --- | --- | --- | --- |
| `selftest_u50_shell_first_link` | **Missed**, 2,226 endpoints | `-0.679` | | |
| `selftest_u50_shell_link` | **Met** | `+0.055 / +0.009` | `+0.185 / +0.010` | 26,321 |

At the routed clock, 18 simulated cycles from first beat in to first beat out are 115.2 ns. This excludes the MAC,
transceivers and board. It is not comparable with the 5.64 ns above, which covers a strategy core and guard v1 only.
Receipts are in `data/vivado_receipts_net/`.
