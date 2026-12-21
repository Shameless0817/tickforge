# TickForge Architecture Specification (`v0.1`)

## 1. Design Philosophy: Strategy × Silicon Co-Design
Traditional HFT engineering splits into two disconnected silos:
- Quant researchers optimize signals assuming zero or static execution latency.
- FPGA engineers optimize nanoseconds on frozen specs without measuring out-of-sample P&L impact.

TickForge couples both into one auditable closed loop powered by Silicothon's `hwforge` EDA harness:
1. **Verified Physical Latency**: Every candidate strategy must synthesize cleanly behind a SHA-256 locked AXI-Stream shell (`t2t_shell_wrap.sv`) + immutable hardware risk guard (`hard_risk_guard.sv`), pass 100% bit-exact Verilator simulation with `jitter_cycles == 0`, and compute physical latency via `T2T_ns = cycles * 1000 / Post-PnR Fmax`.
2. **Latency-Aware Exchange Matching**: That exact `T2T_ns` (+ board MAC/PHY one-way propagation) governs when orders and `CANCEL_ALL` messages physically hit the matching engine. Faster FPGA pipelines win race-to-cancel events before informed toxic sweeps and capture better passive queue priority.
3. **Human Risk Sovereignty**: `hard_risk_guard.sv` snoops inbound ticks and `FILL_REPORT` messages independently of `strategy_core`. Agents cannot edit anything in `hardware/frozen/`.

## 2. Unified 256-bit Wire Format (`tickforge_wire_pkg.sv` ↔ `tickforge/protocol/wire.py`)

Little-endian 4 × 64-bit words (32 bytes per AXI-Stream beat):

| Bits | `TickMsg` Field | `OrderMsg` Field |
| --- | --- | --- |
| `[63:0]` | `ts_ns` (uint64) | `ts_ns` (echoed triggering tick ts) |
| `[95:64]` | `seq_num` (uint32) | `seq_num` (echoed triggering seq) |
| `[111:96]` | `symbol_id` (uint16) | `symbol_id` (uint16) |
| `[119:112]` | `msg_type` (`0=NOP, 1=L1_SNAP, 2=DELTA, 3=TRADE, 4=FILL`) | `action` (`0=NOOP, 1=BID, 2=ASK, 3=CANCEL_ALL, 4=QUOTE_BOTH`) |
| `[127:120]` | `[1:0] side`, `[3:2] level_idx`, `[7:4] venue_id` | `risk_flags` (set exclusively by frozen `hard_risk_guard.sv`) |
| `[159:128]` | `bid_px` (or `px` for DELTA/TRADE/FILL) | `bid_px` (uint32 ticks) |
| `[191:160]` | `ask_px` (uint32 ticks) | `ask_px` (uint32 ticks) |
| `[223:192]` | `bid_qty` (or `qty` for DELTA/TRADE/FILL) | `bid_qty` (uint32 lots) |
| `[255:224]` | `ask_qty` (uint32 lots) | `ask_qty` (uint32 lots) |

## 3. Dependency on Silicothon (`hwforge`)
TickForge depends on `hwforge` via `pyproject.toml` (`[tool.uv.sources] hwforge = { path = "../silicothon", editable = true }`), reusing without code duplication:
- `hwforge.harness.hdl_policy.detect_candidate_hdl`
- `hwforge.harness.vitis_builder.generate_ooc_synth_tcl` & `evaluate_stage3_gates`
- `hwforge.harness.parsers.vivado_rpt` (`parse_vivado_timing_report`, `parse_vivado_utilization_report`, `parse_vivado_power_report`)
- `hwforge.harness.scoring.parse_rtl_robustness_audit`
- `hwforge.harness.agent.drivers.create_agent_driver`
- Silicothon Docker images (`silicothon/alveo-thin:ubuntu2204`, `silicothon/vivado-baked:2024.2`) for Linux Vivado/Vitis Post-PnR execution.

## 4. Roadmap to Live Paper Trading & Physical FPGA HIL
- **Phase 1 (Current MVP)**: Boardless end-to-end co-design loop (Verilator + HWForge Vivado OOC/Post-PnR + Latency-Aware Exchange Sim + Crypto/ITCH/FI-2010 adapters + `ofi_mm_v0` seed).
- **Phase 2**: Live Crypto WebSocket Shadow/Paper Trading bridge (`Binance` / `OKX` live L2 book → `TickMsg` → Verilator/C++ shadow engine) + inline low-bit ML/LUT-Net strategy (`lob_ml_v1`) + Linux `U50_PC` real Vivado Post-PnR receipts.
- **Phase 3**: Physical FPGA HIL drop-in (attach `t2t_shell_wrap.sv` directly behind 10G/25G low-latency Ethernet MAC + UDP/TCP IP on Alveo U50 / X3522 / UL3524).
