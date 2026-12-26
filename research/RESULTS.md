# Do any standard strategies survive real fees?

Point-in-time simulations on Binance's public archive (`data.binance.vision`, SHA-256 checksums
verified). Parameters are chosen on past data only, frozen, then run forward. No real orders.
Fee tiers quoted here are assumptions to check against the account actually used.
Run the scripts with `uv run --group research python research/<script>.py <data-dir>`.
`tests/test_walkforward_causality.py` checks that no choice depends on the days it is tested on.

| Strategy | Data | Result out-of-sample | Survives base-tier fees? |
| --- | --- | --- | --- |
| Spot/perp lead-lag | BTC trades, 12-21 Dec 2026, 34.8M prints | Perp leads by roughly 100 ms, but the edge is worth about 0.2-1.0 bps per round trip | **No.** Fails above about 0.5 bps per side |
| Simple market making | BTC perp quotes and trades, 21-30 Mar 2024, 159M events | No setting was profitable on the tuning days even at zero fee. On the test days the best setting picked with hindsight still loses 0.37 bps per fill at 1 ms and 0.75 at 100 ms | **No.** Needs a rebate of roughly 0.4-0.5 bps even at 1 ms |
| Funding-rate carry | BTC and ETH, Jan 2020 - Nov 2026 | 6.4% (BTC) and 6.8% (ETH) a year on capital over 2021-2026, falling to 1.3% and 0.9% in 2026 | **Yes, but the return has shrunk**, and it needs no FPGA |

## Lead-lag (`lead_lag_walkforward.py`)

- Tuned on 12-16 Dec, tested on 17-21 Dec. Correlation of 100 ms returns: +0.180 with the perp one step
  ahead, +0.120 with spot one step ahead, +0.701 at the same time.
- At 5 bps per side or more, no parameter set was profitable even on the tuning days, at any latency from
  1 to 100 ms. At 2 bps one set passed tuning (1 ms latency) and then lost on the test days.
- At zero fee the test shows +1.04 bps per trade at 1 ms and +0.80 at 100 ms. This is an upper bound, not
  an opportunity. A control with the perp shifted by one hour still "earns" about 0.46 bps when trading
  spot, so part of that figure is short-term price bounce or fill assumptions rather than lead-lag. The same
  control is close to zero (0.01-0.06 bps) when trading the perp.
- Perp timestamps are whole milliseconds, so nothing here can measure an advantage below 1 ms.

## Market making (`market_making_walkforward.py`)

- One small post-only order per side at the best price, tuned on 21-25 March, tested on 26-30 March 2024,
  the last days with public best-quote history. Older than the other data sets.
- After a fill the price moves against us by 0.58 bps within one second and 0.71 bps within ten.
- Reaction speed helps but does not rescue it: the best tuning-day result is -0.52 bps per fill at 1 ms and
  -0.99 bps at 100 ms, before fees.
- Queue modelling is optimistic (cancellations are assumed to be ahead of us). Only simple policies were
  tried, so this does not show that market making is impossible, only that this version does not work.

## Funding carry (`funding_carry_walkforward.py`)

- Long spot, short the same notional of perp, 1.5 dollars of capital per dollar of position, 30 bps to enter
  and exit in total. The rule is re-chosen each January from earlier years.
- By year, BTC: 2021 +19.9%, 2022 +1.0%, 2023 +5.0%, 2024 +7.5%, 2025 +3.3%, 2026 +1.3%.
  ETH: +23.9%, -0.4%, +4.7%, +8.1%, +3.1%, +0.9%. The average is dominated by 2021.
- The rule adds nothing: holding the position all the time returned slightly more (7.0% and 7.4%).
- The Sharpe ratio (9.2 and 7.4) is flattering and should not be quoted on its own. The simulation marks
  every 8 hours and leaves out liquidation of the short leg in a fast rally, margin top-ups, forced
  deleveraging, and exchange failure, which are the real risks of this trade.

## What this means for TickForge

The one strategy here that survives fees does not need a fast chip, and the two that need speed do not
survive fees at retail tiers. Speed becomes worth paying for only with near-zero or negative fees, a
co-located venue, or a better signal than these.
