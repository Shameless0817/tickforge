# Vivado `2022.2` Full OOC Post-PnR Verification Receipts (`U50_server`)

All five builds below executed full commercial **AMD Vivado `2022.2`** Out-of-Context Place-and-Route (`synth_design → opt_design → place_design → route_design`) on `U50_server` (`vxserver`, Ubuntu 20.04.6 LTS, 12-core, 125 GiB RAM, `general.maxThreads=2`, `nice -n 15`) targeting the frozen top-level shell `t2t_shell_wrap` (`tickforge_wire_pkg.sv` + `hard_risk_guard.sv` + `strategy_core.sv` + `t2t_shell_wrap.sv`).

Structured sanitized JSON receipts are stored under `data/vivado_receipts/<build_id>/receipt.json`.

## Summary Table

| Build ID | Strategy | Silicon Part | Target Clock | Timing Met | WNS (ns) | WHS (ns) | **Routed $F_{\max}$ (MHz)** | Verified Cycles | **Physical T2T (ns)** | LUTs (`%`) | FFs (`%`) | DSP | On-Chip Power (W) |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `ofi_mm_v0_u50` | `ofi_mm_v0` (Seed) | `xcu50-fsvh2104-2-e` | `250 MHz` (`4.000 ns`) | **MET** | `+0.486` | `+0.010` | `284.58` | `4` | `14.06` | `2,100` (`0.24%`) | `1,432` (`0.08%`) | `0` | `2.245` |
| `ofi_mm_v1_fast_u50` | `ofi_mm_v1_fast` (Human) | `xcu50-fsvh2104-2-e` | `250 MHz` (`4.000 ns`) | **FAIL** | `-2.946` | `+0.012` | `143.97` | `2` | `13.89` | `2,977` (`0.34%`) | `1,020` (`0.06%`) | `0` | `2.248` |
| `ofi_mm_v1_fast_u280` | `ofi_mm_v1_fast` (Human) | `xcu280-fsvh2892-2L-e` | `300 MHz` (`3.333 ns`) | **FAIL** | `-3.477` | `+0.011` | `146.84` | `2` | `13.62` | `2,993` (`0.23%`) | `1,020` (`0.04%`) | `0` | `3.169` |
| **`autopilot_codex_v2_u50`** | **`autopilot_codex_v2` (Codex)** | **`xcu50-fsvh2104-2-e`** | **`250 MHz` (`4.000 ns`)** | **MET** | **`+0.618`** | **`+0.015`** | **`295.68`** | **`2`** | **`6.76`** | **`931` (`0.11%`)** | **`729` (`0.04%`)** | **`0`** | **`2.216`** |
| **`autopilot_codex_v2_u280`** | **`autopilot_codex_v2` (Codex)** | **`xcu280-fsvh2892-2L-e`** | **`300 MHz` (`3.333 ns`)** | **MET** | **`+0.115`** | **`+0.011`** | **`310.72`** | **`2`** | **`6.44`** | **`935` (`0.07%`)** | **`729` (`0.03%`)** | **`0`** | **`3.132`** |

## Engineering Analysis

1. **Physical Timing Closure Exposes Combinational Bottlenecks**: `ofi_mm_v1_fast` fused OFI EMA, Volatility EMA, dynamic half-spread, and passive price clamping into a single combinational stage. Although Verilator reported 2 cycles, Vivado Place-and-Route measured a `6.95 ns` worst path (`143.97 MHz` on U50 / `146.84 MHz` on U280), failing both 250 MHz and 300 MHz timing closure and neutralizing the theoretical 2× cycle reduction (`13.89 ns` vs Seed `14.06 ns`).
2. **AI-Authored `autopilot_codex_v2` Achieves True Physical Speedup + 68.7% Area Reduction**: `codex:gpt-6.3-astra` simplified the hot path into 115 lines of parallel 32-bit comparators, shift-by-1 depth checks, and pure bit-reduction inventory range logic (`(~|inventory_q[31:2]) || (&inventory_q[31:2])`). In Vivado `2022.2` Post-PnR, it cleanly closed timing at both **250 MHz on Alveo U50 (`295.68 MHz` Fmax, `6.76 ns` T2T)** and **300 MHz on Alveo U280 (`310.72 MHz` Fmax, `6.44 ns` T2T)** using only **`931–935 LUTs` (`0.07%–0.11%` of device)**, **`0 DSPs`**, and **`2.216–3.132 W`**.
3. **Device Licensing Note**: `xcvu9p` / `xcvu2p` (Alveo UL3524) were not included in `U50_server`'s Vivado `2022.2` license; UL3524 figures in the portal are therefore clearly labeled as `target_clock_estimate` while U50 and U280 carry full **`Vivado 2022.2 Post-PnR`** sign-off receipts.
