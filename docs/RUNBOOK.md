# Operator runbook

For the order gateway in [EXECUTION_GATEWAY.md](EXECUTION_GATEWAY.md). It connects only to Binance
testnets or a local mock and cannot reach a production venue. Nothing here is a procedure for real money.
What is and is not proven is in [READINESS.md](READINESS.md).

## Rules

1. If in doubt, kill first and investigate second. A kill is always allowed.
2. A latched kill is not proof that orders are gone. Only `"zero_open_verified": true` is.
3. A kill cancels orders. **It does not close the position.** Decide that separately.
4. Never delete the state directory or edit `orders.jsonl` to get past an error. Copy it, then investigate.
5. One gateway, one account, one symbol. Do not trade the account by hand while it runs.

## Start of day

```sh
tickforge verify-frozen
tickforge gateway status --state-dir .tickforge_runs/gateway
tickforge gateway reconcile --state-dir .tickforge_runs/gateway
tickforge gateway run --state-dir .tickforge_runs/gateway --metrics-port 9464 --daily-loss 100
```

These are dry-run. For the testnet, use a separate state directory and add `--testnet --venue spot`
(or `futures`) to `reconcile` and `run`, with the testnet key and secret set in that shell only.
For first capture of a pre-funded spot account, check its balances independently and go straight
to `run --capture-baseline` once, before a standalone `reconcile` would compare against zero.
Alternatively, repeat the exact manual opening amounts on every mutating command.

Before feeding orders, confirm that `halt` is `null`, `position_lots` is what you expect, `active` is empty,
the machine clock is synchronised, and every alert below is loaded and quiet. On spot, `position_lots`
counts gross fills, not spendable units. Compare `base_balance` with free plus locked funds, and check
`base_fees` and `base_dust` (the remainder below one wire lot). The same gauges are exported with the
`tickforge_` prefix. `insufficient_free_base` is a local refusal, not a venue order. Check outstanding
sell locks and actual free units before requesting a smaller whole-lot order with a fresh ID.

## Spot buffer and capacity

For equal-size buys and sells, prefund a small **free base buffer** before capture.
Assuming the buy fee is in base and the sell fee in USDT, `R` round trips of `N`
lots at base fee fraction `f` require at least `ceil(R × N × f)` extra lots,
plus any other locked or simultaneously offered lots. Use the account's worst
applicable fee, allow for per-fill precision and leave a safety margin. At 10 bps
(`f=0.001`), buying and selling 5 lots 200 times consumes exactly one extra lot
in the mock. At the accepted ceiling of 100 bps it takes ten. **No finite buffer
lasts forever** at a positive base fee. Stop before it runs out; do not transfer
funds into a running ledger or relabel a shortfall as dust. A zero opening base
produces a warning even if the account might be fee-free.

`balance_pending` and `awaiting_execution` mean private reports have not yet
settled. Do not force a sell. `--settle-seconds` defaults to 0.5; a persistent
difference gets one REST audit, then a halt if still unexplained. A venue
insufficient-balance rejection is an ordinary rejection, not a retry instruction.

Ten orders per second is a **burst** cap. Allow for cancellations, history
pagination, clock sync, recovery and the reserved stop budget. Monitor
`tickforge_request_weight_used`, `tickforge_request_weight_limit`,
`tickforge_emergency_reserve`, `tickforge_request_budget_rejections_total`,
`tickforge_balance_pending`, `tickforge_reconciliation_deferred` and
`tickforge_reconciliations_deferred_total`. Reduce submission rate if capacity
is tight; never restart to bypass a quota. Keep `--weight-limit` consistent
on operator commands. Defaults: 600 weight/minute, full audit every 30 s,
maximum local deferral 65 s (`--max-reconcile-delay`).

## Stop

```sh
tickforge gateway kill --state-dir .tickforge_runs/gateway
tickforge gateway status --state-dir .tickforge_runs/gateway
```

Repeat `--testnet` and `--venue` on `kill` if the gateway was started with them. Exit code 0 with
`"zero_open_verified": true` means the venue confirmed no open orders. Otherwise log in to the venue and
cancel there. If the machine is unreachable, go straight to the venue.
The local reserve **does not bypass** a venue 429/418. A blocked kill is
latched but unverified. Check the venue immediately, respect `Retry-After`
and retry kill and reconciliation when the ban ends.

After any halt except a signal, `run` refuses orders but **stays up until the venue confirms zero open
orders**, retrying every `--reconcile-seconds`. With `--metrics-port` it also stays for at least
`--halt-linger` seconds (default 60), so that Prometheus sees `TradingHalted` and not just a missing
process. Keep the scrape interval at 15 s or less. SIGTERM or Ctrl-C ends it at once, **even if the
cancellation is unconfirmed**; then check the venue yourself.

To resume, find the cause, stop the process, then:

```sh
tickforge gateway reconcile --state-dir .tickforge_runs/gateway
tickforge gateway clear-kill --state-dir .tickforge_runs/gateway
```

`clear-kill` refuses while anything differs from the venue. There is deliberately no way to force it.

## Monitoring

Load [`ops/prometheus_alerts.yml`](../ops/prometheus_alerts.yml) and scrape `127.0.0.1:9464/metrics`.
After changing a rule, run `promtool test rules ops/prometheus_alerts_test.yml`.

| Alert | First action |
| --- | --- |
| `GatewayDown` | Check the venue for open orders before restarting anything |
| `GatewayFrozen` | `kill`; if it does not verify within 10 s, cancel at the venue |
| `TradingHalted` | Find the code below; do not clear until the cause is known |
| `DailyLossNearLimit` | Decide now whether to stop; at the limit it halts by itself |
| `MarketDataSlow` | Check the feed; with resting orders it halts at 2 s |
| `RejectionBurst` | Read the `risk_rejection` reasons; suspect the strategy, not the limit |
| `NewGatewayAlert` | Look up the code below |
| `SlowAcknowledgements` | Check the network and the venue status page |
| `ReconciliationStalled` | `kill`, then compare the account by hand |

## Alert codes

| Code | Meaning | Action |
| --- | --- | --- |
| `kill_switch` | Operator, signal or `KILL` file | Expected if you did it |
| `daily_loss` | Loss limit reached, fees and funding included | Stop for the day; review before clearing |
| `stale_market` | Quotes too old while orders were resting | Repair the feed, reconcile, clear |
| `cancellation_unverified` | Cancellation could not be issued or verified | **Go to the venue now** |
| `unknown_order` | Ambiguous submission; recovery queries the original ID, never re-sends | Watch; new orders are blocked until resolved |
| `spot_base_buffer` | No opening spot base; buying N lots may leave less than N available | Check actual fees and size a free buffer before equal-size trading |
| `request_budget` | Local capacity exhausted; one warning per episode, orders refused or audit deferred | Reduce traffic and watch for resumption after reset; protect the emergency reserve |
| `reconciliation_overdue` | Local quota blocked comparison past the configured deadline; kill latched | Verify remote zero, check usage and history size, reconcile before clearing |
| `venue_rejected` | The venue refused an order | Check filters, balance and permissions |
| `unsupported_commission_asset` | A nonzero charge was not in the spot pair's base asset or USDT (USD-M: USDT only) | Confirm cancellations at the venue. Check fee-token settings and the trade ledger. Do not ignore or convert the missing asset to clear the halt |
| `invalid_commission` | Invalid amount, spot charge outside 0–100 bps, or a trade's reported commission changed | Check REST and stream trade IDs, asset, units and amounts against the account. Keep halted until reconciled |
| `stream_gap` | Private stream dropped and was rebuilt | Watch; repeated drops mean network trouble |
| `reconciliation_failed` | Venue and ledger differ | Do not clear until every difference is explained |
| `startup_failed` | First comparison or connection failed | Check key, clock, funds and foreign orders |
| `execution_failed` | Unexpected error while placing | Keep the journal, reconcile, find the bug |
| `maintenance_failed` | Unexpected error in the background loop | Same |
| `journal_unavailable` | The disk refused a write | Check space and permissions; cancel at the venue |
| `kill_file_unavailable` | The `KILL` file could not be written | Same; the in-memory kill still applies |
| `clear_refused` | `clear-kill` found a difference | Reconcile and explain it first |

## Drills

Run on the mock or testnet before relying on any of this, and again after each upgrade: kill during quoting,
unplug the network, kill the process with orders resting and restart it, fill the disk, set the clock 10 s
wrong, and send a duplicate order. Write down the time from trigger to verified zero open orders.

## Backup and upgrade

Copy the state directory only while the gateway is stopped. Upgrade when flat: kill, verify zero open orders,
back up, install, run the full test suite, reconcile, then clear.
