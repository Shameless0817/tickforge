# Research & Simulation Disclaimer

TickForge is an **open-source research, hardware verification, and simulation prototype** exploring AI-agent × FPGA co-design for ultra-low-latency market-making and microstructure systems.

## Important Boundaries

1. **Not Financial or Investment Advice**: Nothing in this repository, its documentation, or its showcase portal constitutes investment advice, trading recommendations, or a solicitation to buy or sell any financial instrument or digital asset.
2. **Boardless Simulation & Shadow Execution Scope**:
   - Hardware latency figures marked `target_clock_estimate` are computed from **cycle-accurate Verilator RTL simulation** divided by the target FPGA board's nominal clock frequency (`N_cycles * 1000 / F_target`). Full silicon sign-off requires Vivado/Vitis Place-and-Route timing closure (`WNS >= 0`, `WHS >= 0`) on the target silicon part.
   - Shadow / Paper Trading connects read-only to public market-data WebSockets (zero API keys, zero live exchange order submission) and simulates fills locally using a latency-aware queue model.
   - The separate order gateway is dry-run by default. With explicit flags and testnet credentials it can place orders on Binance **testnets**, which use play money. It contains no route to a production venue.
   - Synthetic microstructure backtest results (`train` / `val` / `sealed_heldout`) demonstrate causal latency sensitivity and do **not** guarantee real-world profitability on live exchanges.
3. **Production Deployment Requirements**: Any live trading deployment requires independent exchange protocol certification, hardware 10G/25G MAC & PHY validation, formal verification, regulatory compliance, and human-monitored kill-switches. Use at your own risk under the [Apache License 2.0](LICENSE).
