# Readiness

Status on 26 December 2026. **Not ready for real money.** Orders can reach only a testnet or a mock, and no
strategy tested here earns enough after fees to justify the hardware.

"Proven" means a test in this repository fails if the claim stops being true, unless noted.

Earlier gateway versions stopped after **about eleven orders in a minute** on
the spot mock. Per-fill REST reads exhausted the 600-weight budget and left
no capacity to verify cancellation. The fee-enabled version stopped after
nine. The current gateway checks private balance and execution events locally,
reserves stop capacity and tests both venues under sustained load. These are
loopback results, not evidence of authenticated exchange compatibility.

## Proven

| Item | Evidence |
| --- | --- |
| Strategy RTL matches its Python model bit for bit | Verilator suite; first 2,000 ticks of three recordings |
| Strategy cores alone meet timing on U50 or U280 at the clocks listed | 11 Vivado 2022.2 routed builds, 6 met and 5 missed: [receipts](VIVADO_PNR_REPORT.md) |
| Simulator, paper trader and recorded-data scoring charge real fees by default | `tests/test_fees.py` |
| Risk guard v2: loss limit with fees, in-flight exposure, feed gap and staleness, cancel on kill, limits per instrument | RTL against Python in Verilator, directed and random: [design](RISK_GUARD_V2.md) |
| Ethernet frame to order frame, including bad frames, one lost line, bursts and trading halts | Verilator, bytes in to bytes out: [design](NET_DATAPATH.md) |
| The same path with risk guard v2: loss limit, staleness, cancel on silence, and no order approved before a stop can start sending after it | Verilator, native and ITCH, with an independent exposure ledger and stop check on every test: [design](NET_DATAPATH_V2.md) |
| The full network path with guard v2 meets 156.25 MHz on a U50, so 18 cycles are 115.2 ns without MAC, transceivers and board | Vivado 2022.2 place and route, slack +0.202 ns: [result](NET_DATAPATH_V2.md#place-and-route). `tests/test_net_receipts.py` ties it to the current RTL |
| The self-test with the full path meets 156.25 MHz inside the U50 shell | Vitis 2022.2 link, +0.055 ns setup and +0.009 ns hold for the whole design, +0.185 and +0.010 ns for the kernel. The first link missed by 0.679 ns: [record](BOARD_TEST.md) |
| The full path behaves on a real U50 as in simulation: 15 scenarios, every output byte, 18 cycles or 115.2 ns at the counted clock | One run on 26 December, fed from memory inside the chip: [result](BOARD_TEST.md#result-on-a-card), raw captures rechecked by `tests/test_card_run.py` |
| Gateway cannot address a production venue | Two independent host lists; changing either one fails a test |
| Gateway survives timeouts, lost replies, duplicates and a crash at every journal write, on a mock exchange | [design and failure matrix](EXECUTION_GATEWAY.md) |
| On the mock, spot base and USDT commissions reconcile exactly, revalue at the current mark, count toward daily loss and prevent unfunded sells | `tests/test_execution_spot_fees.py`, a pre-change v1 journal and an independent cashbook in `tests/test_execution_gateway.py` |
| On both mocks, 30+ accelerated minutes at one order/s and in separate runs with ten/s bursts; no self-induced 429, exact independent cashbooks, verified stops | `tests/test_execution_budget.py` also exercises every local budget cut, held and reordered reports, lost replies, disconnects and bounded audit deferral |
| Alert rules and runbook match the code | `tests/test_ops.py` |
| Every alert rule fires when it should and stays quiet in a normal session | `promtool test rules ops/prometheus_alerts_test.yml` with Prometheus 3.17.0. A real Prometheus scraping a dry-run gateway also raised five of the nine: rejections, slow data, halt, new alert, gateway down |
| After a halt the gateway keeps retrying until the venue confirms zero open orders | `tests/test_execution_safety.py`, with a mock that rate-limits the cancellation. Until 25 December `run` exited after one attempt and could leave the order resting |
| The three historical simulations choose parameters without seeing the days they are tested on | `tests/test_walkforward_causality.py`, which fails if any of five look-ahead errors is introduced |
| Autopilot scores and picks designs on validation data only | `tests/test_fees.py`. The two published campaigns ran before this and are not clean out-of-sample tests |

## Not proven

| Item | Why it matters | What would settle it |
| --- | --- | --- |
| A profitable strategy | Everything else is pointless without it. All five lose on BTC and ETH after a 10 bps fee; lead-lag and simple market making fail too ([results](../research/RESULTS.md)) | A signal that survives fees on data it never saw, then weeks of paper trading |
| Fee rates | Typical base-tier rates were assumed | The fee page of the account to be used, then `--maker-bps` and `--taker-bps` |
| Execution reports from a real order gateway into the hardware | The risk guard needs every fill with its fee, and every order that ends unfilled. The Python gateway does not produce that stream; tests feed it from a simulated venue | An adapter for the chosen venue |
| A trustworthy clock | The hardware refuses to trade without one, but cannot detect a clock that is wrong and claims to be right | PTP hardware and its monitoring |
| Timing inside a full board design | The self-test, which contains the whole path, now meets 156.25 MHz inside the U50 shell. A MAC and transceivers are not in that image and will compete for routing | Place and route with network ports |
| Network ports and long runs on a card | The card run used frames stored in the chip and lasted seconds. MAC, transceivers and cables add latency and can fail in ways memory cannot | A build with network ports, a loopback cable or test feed, and hours of traffic |
| Gateway against the real testnet | Signing, order acceptance and fill messages were tested only on a mock written from the same assumptions | A session with testnet keys |
| Actual spot fee attribution and available balance timing | Base on buys and USDT on sells are unverified assumptions. A nonzero third-asset charge still halts | Compare authenticated partial fills, commissions and free/locked balances on both sides against the account |
| Venue limits, server window resets, header accounting, balance event timing and emergency capacity | The reserve only protects against our own usage, not a real ban or competing client | Verify actual weights, quota scope, partial balance messages, account snapshots and stop behavior on the authorized testnet |
| CI on GitHub | The workflow has never run there, and the public repository does not contain it yet. Its steps were run by hand on 25 December in the same container on another Linux machine, from a clean clone: the first attempt failed two tests, later ones passed | First push |
| Alert delivery | No Alertmanager or pager is configured, so nobody is notified yet | Connect one and send a test page |

## Limits by design

- The network path needs a venue with multicast market data and a co-located order gateway. It cannot connect
  to Binance or OKX, which use WebSocket over TLS and TCP.
- Its order frame is a research format. A real venue needs its own protocol, a TCP session and certification.
- If both lines lose the same message, trading stops until reset. There is no replay or snapshot recovery.
- The gateway handles one account and one symbol, and never closes a position by itself.
- Spot fills remain gross wire lots. Fees can leave a sub-lot remainder; the gateway
  [reports the dust and rejects oversized sells](EXECUTION_GATEWAY.md#spot-commissions-risk-and-selling)
  without resizing the strategy's request. A finite opening buffer cannot fund
  unlimited equal-size round trips when each buy consumes a positive base fee.
- Ten orders/s is a burst limit. Full-history checks grow with session size;
  the [request budget](EXECUTION_GATEWAY.md#request-capacity-and-emergency-reserve)
  can eventually require an operational stop.

## Needs the owner

1. A network-attached U50 and a venue or test feed, for a test with real ports.
2. Testnet keys, created and kept by the owner, set only in the environment.
3. The real fee tier.
4. Approval before anything is published.

Real money would further need a production connection that does not exist here, legal and tax advice, venue
agreements, and an independent review. None of that is planned in this repository.
