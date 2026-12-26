# TickForge architecture (`v0.7`)

What is proven and what is not is in [READINESS.md](READINESS.md). This page only says how the parts fit.

## Two separate order paths

```
Research loop    strategy (RTL + Python model) -> Verilator -> Vivado -> latency-aware simulator -> score
Hardware path    Ethernet/UDP feed -> parser -> strategy -> risk guard -> order frame       (simulated, routed, and run on a U50 from on-chip memory)
Software path    WebSocket or file -> strategy model -> order gateway -> Binance testnet     (dry-run default)
```

The hardware and software paths are not connected. The hardware path needs a venue with multicast market data
and a co-located order gateway. The software path is for crypto venues, which use WebSocket over TLS.

## Research loop

1. A strategy is a SystemVerilog core plus a Python model in `hardware/strategies/<name>/`. They must match bit
   for bit in Verilator, with constant latency.
2. Latency in nanoseconds is pipeline cycles divided by the routed maximum clock, or by the board's target clock
   when Vivado has not been run. Results say which. It covers on-chip logic only.
3. The simulator uses that latency to decide when orders and cancels reach the book, and charges exchange fees
   on traded value ([`tickforge/exchange/fees.py`](../tickforge/exchange/fees.py)). Set the real account's rates
   with `--maker-bps` and `--taker-bps`.
4. Autopilot shows an AI agent the training and validation results, lets it edit one strategy directory, and
   re-verifies. Scores use validation data. The held-out segment is reported at the end, but it sits in the same
   workspace, so hiding it from the agent relies on instructions, not isolation.

## Trust boundary

The agent may edit only its strategy directory. `hardware/frozen/` and `hardware/frozen_v2/` are written by
people and locked by SHA-256; `tickforge verify-frozen` and the tests refuse a changed file.

| | Guard v1 (`frozen/`) | Guard v2 (`frozen_v2/`) |
| --- | --- | --- |
| Used by | Strategy evaluation, the 11 routed builds, network path v1, the portal | Network path v2 |
| Checks | Kill, order size, net position, price collar, order rate, self-cross | The same, plus loss limit with fees, orders in flight, feed gap and staleness |
| On kill | Blocks new orders | Blocks new orders and sends cancels by itself |
| Instruments | One | Up to the build parameter, with separate limits |

## 256-bit wire format

Little-endian, 32 bytes per AXI-Stream beat. `tickforge_wire_pkg.sv` and `tickforge/protocol/wire.py` match.

| Bits | `TickMsg` | `OrderMsg` |
| --- | --- | --- |
| `[63:0]` | `ts_ns` | `ts_ns` of the triggering tick |
| `[95:64]` | `seq_num` | `seq_num` of the triggering tick |
| `[111:96]` | `symbol_id` | `symbol_id` |
| `[119:112]` | `msg_type`: 0 none, 1 best quotes, 2 book change, 3 trade, 4 fill, 6 order done (v2) | `action`: 0 none, 1 bid, 2 ask, 3 cancel all, 4 both sides |
| `[127:120]` | side, level, venue | `risk_flags`, set only by the guard |
| `[159:128]` | `bid_px`, or the price of a change, trade or fill | `bid_px` |
| `[191:160]` | `ask_px`; on a fill in v2, the signed fee | `ask_px` |
| `[223:192]` | `bid_qty`, or the quantity of a change, trade or fill | `bid_qty` |
| `[255:224]` | `ask_qty` | `ask_qty` |

Prices are in ticks and quantities in lots.

## Where to look

| Part | Code | Document |
| --- | --- | --- |
| Risk guard v2 | `hardware/frozen_v2/`, `tickforge/risk/guard_v2.py` | [RISK_GUARD_V2.md](RISK_GUARD_V2.md) |
| Network path | `hardware/net/` | [v1](NET_DATAPATH.md), [v2](NET_DATAPATH_V2.md) |
| Order gateway | `tickforge/execution/` | [EXECUTION_GATEWAY.md](EXECUTION_GATEWAY.md), [RUNBOOK.md](RUNBOOK.md) |
| Vivado results | `data/vivado_receipts/` | [VIVADO_PNR_REPORT.md](VIVADO_PNR_REPORT.md) |
| Strategy tests on history | `research/` | [RESULTS.md](../research/RESULTS.md) |

TickForge runs on its own. If `hwforge` from Silicothon is installed in the same environment, it is used for
report parsing and agent drivers; otherwise the built-in versions are.
