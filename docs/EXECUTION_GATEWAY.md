# TickForge execution gateway

Research only. **Production is deliberately omitted.** `gateway` does not reuse the
public market-data URLs, and does not change `paper`, the wire format, or frozen risk
logic. The default is offline dry-run. `binance.py` restricts routing; independently,
`transport.py` pins four literal TLS hosts on port 443 and rechecks the destination
at each socket open. Mock connections must be IPv4 loopback. Authentication and
all trading operations remain unverified against Binance.

## Operate

Use one local state directory, one writer, one dedicated test account and one
USDT symbol. Never share the account with another trader. Start with no orders or
trade history, a flat futures position, and **explicit** starting funds.

```sh
# Fund the virtual sell leg. No credentials or external connections.
python - <<'PY' | tickforge gateway run --state-dir .tickforge_runs/check --initial-base-lots 10
import json, time
stamp = dict(ts_ns=time.time_ns(), seq_num=1, symbol_id=1)
book = dict(bid_px=9999999, ask_px=10000001, bid_qty=10, ask_qty=10)
print(json.dumps({"tick": dict(**stamp, **book, msg_type=1)}))
print(json.dumps({"order": dict(**stamp, **book, action=4)}))
PY
tickforge gateway status --state-dir .tickforge_runs/check
tickforge gateway kill --state-dir .tickforge_runs/check --initial-base-lots 10
tickforge gateway reconcile --state-dir .tickforge_runs/check --initial-base-lots 10
tickforge gateway clear-kill --state-dir .tickforge_runs/check --initial-base-lots 10
```

- `run` accepts one JSON object per line on stdin or `--input FILE`: `tick` is a
  market `TickMsg`; `order` is an `OrderMsg` with optional sibling `kind` (`limit`,
  `ioc`, `market`, `post-only`). Use local Unix arrival nanoseconds, not replay
  timestamps. External fill reports are rejected. EOF cancels and verifies; a
  signal, halt, bad input or failed verification returns nonzero. Inspect stderr
  JSON events for individual risk/venue rejections; stdout is final ledger status.
- From Python use `with Gateway(path, strategy=golden) as g:` from
  `tickforge.execution`, check `g.start()` and supply `g.on_market_tick(tick)`
  or `g.submit(order)`. `start()` runs maintenance every 50 ms; with
  `background=False` call `poll()` yourself. Use `g.kill()` or send `CANCEL_ALL`
  before `close()`; closing the Python object alone only releases resources.
- Dry-run uses the BTCUSDT filters below (5 USDT spot, 50 USDT futures). Supply
  `dry_filters=Filters(...)` for another instrument. It journals virtual resting
  exposure and expires immediate orders without inventing fills. It sends **no**
  venue requests. `status` always reads the local ledger, not the exchange.
- Testnet requires **both** `--testnet` (`testnet=True`) and environment-only
  `TICKFORGE_TESTNET_API_KEY` / `TICKFORGE_TESTNET_API_SECRET`. No credential
  arguments, config, endpoint overrides, redirect following, proxy discovery,
  wire logging or production opt-in. Repeat the same `--venue spot|futures`,
  `--symbol`, `--symbol-id`, `--tick-size` and `--lot-size` on mutating commands.
  Without explicit wire units the CLI and `Gateway` use the selected venue's
  BTCUSDT tick and step below (symbol ID 1); testnet refreshes filters at startup.
  Match the producer's units and represent **every** fill exactly. Existing
  journals using the old defaults need `--tick-size 0.1 --lot-size 0.001`.
- Funding the account is separate from trading. By default the opening balances
  must be zero. For known funds repeat `--initial-quote` (USDT) and, on spot,
  `--initial-base-lots` on mutating commands. Alternatively, **after independently
  checking the spot account**, confirm its prefunding once with `gateway run
  --testnet --venue spot --capture-baseline` (`capture_baseline=True`). Do not
  combine this with manual amounts. Capture requires an untouched ledger, no
  orders or trade history and two identical snapshots. The fsynced `baseline`
  stores exact base and quote balances, including locked funds. Omit the flag
  thereafter: even repeating it cannot replace a committed baseline. Inspect
  `baseline_base`, `baseline_quote` and **traded** `position_lots` via `status`.
- For offline integration, run `python -m pytest tests/test_execution_*.py`.
  `MockExchange` in `tickforge.execution.mock` exposes `ports` for
  `local_ports=mock.ports` / `--mock-ports HTTP WS` with the explicit testnet
  flag and **disposable fake** environment credentials. Both listeners bind
  `127.0.0.1`; only use trusted local processes. The mock has one price level,
  spot sell locks and injectable funding (`mock.fund`). `spot_fee_rate` is a
  fraction (e.g. `Decimal("0.001")`), zero by default; it charges buys in base
  and sells in USDT. It emits balance snapshots before/after executions, can
  delay or coalesce snapshots and independently enforces weight and order
  windows. It does not model quote credit limits or margin.
- `run` reports a loopback `--metrics-port` (default ephemeral). Scrape
  `http://127.0.0.1:PORT/metrics` for heartbeat epoch, active orders, position,
  halt state, counters and decision-to-send / send-to-ack sums and counts in
  seconds. Watch heartbeat age independently. `on_alert(code)` adds a synchronous
  hook to JSON alerts; keep callbacks fast and non-reentrant.

## Dispatch, recovery and risk

`Gateway` serializes execution, private events and reconciliation. `QUOTE_BOTH`
is post-only; a crossing leg leaves the old side alone. Unchanged resting
price/remaining size preserves priority. Singles clear the opposite side, use
limit GTC when passive and limit IOC when crossing. Replacements cancel first.
Legs are **not atomic**; a later leg can be refused. Only explicit `market`
requests are unpriced: the collar and notional use executable L1 and a conservative
upper mark at dispatch, **not** a guarantee against subsequent slippage.

The hard guard runs first. Independent software checks run per leg after rounding
and again after connect/TLS immediately before sending. Decimal bids and size
round down, asks up; never increase quantity to meet a minimum. Reject incompatible
grids. At 100,000 USDT/BTC, five lots exactly meet the respective 5/50 USDT
minimums. Below 25,000 USDT/BTC the 20-lot cap cannot reach either minimum;
orders are rejected, never upsized. Defaults: 20 lots/order, 100 **traded** lots
worst long or short (never net opposing orders), 10,000 USDT gross traded inventory plus outstanding
orders, 50 ticks from mid, 10 submissions per rolling second, both L1 sides fresh
within 2 s. Daily loss is 100 USDT vs the first fresh UTC-day mark, including
both commission currencies and signed funding as recognized. Prefunding affects neither
the strategy, guard, notional nor marked trading P&L. A stale book with resting
orders or a loss breach trips a kill.
The CLI can set `--max-notional`, `--daily-loss`, `--max-orders`; Python `Limits`
cannot loosen hard quantity, position or collar caps.

`orders.jsonl` is a POSIX `flock`-protected v1 write-ahead journal. Each numbered
record has CRC32 and a newline commit marker. Every append is fsynced **before**
applying it in memory or issuing the associated request; directory entries are
synced on creation/latch changes. Only an unterminated final fragment is truncated
before appending again. A corrupt complete line, sequence gap or scope change
refuses startup. Use local storage honoring fsync; CRC is not tamper protection.
`fill.fee` remains the USDT amount. New records add `fill.base_fee` as an exact
decimal string in the symbol's base asset. Missing `base_fee` means zero on
legacy v1 records. Replay does not rewrite old lines or infer historical rates.

The client ID hashes journal scope and the wire `(ts_ns, seq_num, symbol_id)` plus
a side suffix. Never reuse this identity for a different command. A durable digest
rejects conflicting retries. Retries return known legs; a crash between command
reservation and dispatch can omit a leg, never duplicate it. Pending-new, live,
partially-filled, pending-cancel, filled, cancelled, rejected, expired and unknown
are persisted. Cumulative execution detects missing trades; only unique trade IDs
move inventory. `MSG_FILL_REPORT` uses `side`, `bid_px` and `bid_qty` for **both**
sides. Replay rebuilds guard inventory and replays fills into a reset strategy;
it does not reconstruct prior market observations or external callback effects.

## Private events and reconciliation

Subscribe **before** startup reconciliation. Seed the in-memory balance mirror
only from an exact REST comparison. Spot `outboundAccountPosition` carries
free and locked quantities by asset; USD-M `ACCOUNT_UPDATE` carries USDT wallet
balance and one-way position. These are **observations**, never ledger writes.
Apply only the assets present, using the newest update time per asset (`u` or
`T`; arrival order breaks ties). Trades still use unique IDs, not timestamps.
Compare totals exactly, and on spot also compare free funds against residual
order locks and any additional hold confirmed by the last REST snapshot.

An acknowledgement can report execution before its individual trades arrive.
Collect racing frames for up to 25 ms without REST. A balance may lead or lag
one or several executions, and one snapshot may cover multiple fills. Start
`--settle-seconds` (default 0.5 s) at the first mismatch or missing fill. A
matching state clears it; another mismatching update **cannot** extend it.
This is an ordering grace period, not a numeric tolerance. Block new risk with
`awaiting_execution` while cumulative fills are missing; `balance_pending`
refuses spot sells during a mismatch.

At expiry issue one full REST comparison, coalescing a simultaneous scheduled
check, gap or unknown order. A consistent snapshot reseeds the mirror. If still
unexplained, latch and run the **separate emergency cancellation verification**.
Likewise reconnect before recovering a stream gap and always query the original
ID of an ambiguous POST. Never re-POST. Freeze new dispatch during mandatory
recovery. REST snapshots are not atomic; an inconsistent audit fails closed.

- **Trades:** after a successful comparison, journal `trade_cursor` as one past
  the highest REST-confirmed ID. Stream fills do not advance it. An explicit
  incremental `g.reconcile()` requests
  `fromId=max(0, trade_cursor - 32)` and check the complete returned suffix.
  This is **32 numeric IDs**, not 32 account fills or a time interval. Sparse
  IDs can shorten the window. A history-only insertion/deletion older than the
  overlap may remain undetected until a full scan from zero: startup, scheduled
  (`--reconcile-seconds`, default 30 s), stream gap, ambiguous submission,
  persistent difference, kill, before clearing a kill, `gateway reconcile`
  or `g.reconcile(full=True)`.
- **Spot:** base free + locked = opening base + traded lots × lot size − base
  commissions; quote free + locked = opening quote + trade cash − quote fees.
  Both identities are exact, including on incremental scans, with no dust tolerance.
- **USD-M:** one-way position = traded lots × lot size. Wallet = opening USDT +
  realized P&L − fees + signed funding. Scan all exchange-visible funding pages
  on each comparison, accepting only the configured symbol's USDT `FUNDING_FEE`
  rows. Journal each `tranId` once, including late rows with earlier timestamps
  or lower IDs. Exact duplicates have no effect; conflicting rows halt. If the
  wallet moves before income appears, allow stream settlement, then require
  exact evidence from income on the audit. A remaining difference halts; late
  evidence cannot clear the latch. No inferred credits or balancing adjustments.

## Request capacity and emergency reserve

`--max-orders` is a rolling **burst ceiling**, not sustainable throughput.
After bootstrap, every REST request must fit all advertised `REQUEST_WEIGHT`
and `ORDERS` windows from `exchangeInfo` plus the local weight ceiling
(`--weight-limit`, default 600/minute). Keep the stricter cap for equal
windows. Use server-time-aligned windows and the higher of local charges and
response-header usage. Charge before I/O, including timeouts. A new POST costs
one assumed weight unit; 10/s continuously would leave **nothing** for safety
or audits. Venue numbers, reset semantics and actual costs remain unverified.

For the usual single-page case the local reserve is **78 spot / 51 USD-M**:

- Keep a stop-only floor of 62 / 46 for clock sync, DELETE-all, two open-order
  reads, up to two order queries, trades, account and futures income. Protect
  additional pages before new risk, counting all known fills plus one possible
  trade per remaining or proposed lot, and observed income rows plus one.
- Above that floor, protect another 16 / 5 for ordinary cancellation and its
  verification. Replacements preflight the cancel and new legs together. Orders,
  reconnects and routine audits cannot draw from either layer. Only a stop
  may use the last floor. A kill still requires exact comparison and a final
  empty open-order read; it does not infer success from a DELETE response.
- Local pressure causes `request_budget` refusals before dispatch, a counter and
  one alert per episode. A refused request is not queued. Audits wait at most
  `--max-reconcile-delay` (default 65 s) from the missed due time, then
  `reconciliation_overdue` halts and uses the reserve. Successful recovery
  releases the block. Budget for growing full-history scans; a finite window
  may eventually no longer admit a full scan plus a stop. Insufficient startup
  capacity refuses startup.
- The reserve controls **this process only**. It cannot override a venue ban,
  unreported usage by another client, unexpectedly large history, an incorrect
  route weight, lost connectivity or a storage failure. A real 429/418 blocks
  even cancellation during cooldown. Follow the [runbook](RUNBOOK.md).

## Spot commissions, risk and selling

Use the actual asset and amount on **each fill**, not the order side or an
estimated tier. Different trades in one order can use different assets. An
identical trade ID is applied once; changing its charge is a discrepancy. Zero
has no currency, even if one report labels it and another doesn't. Accept spot
charges in USDT or the configured base asset with up to 18 decimal places.
Keep base fees in Decimal asset units, never quantized to lots. Negative or
implausible spot charges halt with `invalid_commission`. The ceiling is 100 bps
of the fill's base quantity or quote value, respectively: the schedule module's
upper bound, ten times the assumed 10 bps spot tier, not a rate forecast.
Any nonzero third-asset charge halts with `unsupported_commission_asset`.
USD-M keeps its signed USDT commissions, funding and position accounting.

Let `W = signed filled lots × lot size` and `E = W − cumulative base fees`.
Both exclude opening funds.

- Strategy and `HardRiskGuard` receive full executed integer lots (`position_lots`).
  Fees are not fictitious sell fills. The guard alone cannot bound fractional
  short exposure; the independent software limits also check `E`.
- Worst long is `max(W, E) + remaining buys`; worst short is
  `min(W, E) − 1.01 × remaining sells`, including the proposed order, in
  base units. Thus fees never grant extra buy capacity or hide short risk.
  Gross notional uses `max(abs(W), abs(E))` at the ask plus all open/new
  quantities at their conservative order marks. Sell quantities include the
  same 100 bps stress from `exchange/fees.py`; opposite legs never offset.
- Equity is trade cash + `E × current midpoint` − USDT commissions. This
  revalues every base debit at the current mark, including half ticks.
  Daily loss and its gauge use opening equity minus this same value.
- After cancellations, require the latest private balance and ledger to agree.
  No per-sell REST request. Cap principal at the smaller of streamed free base and
  `opening base + E − outstanding sell remainders`. Never subtract locks twice,
  credit an unfilled buy, or count the pending order itself twice. Dry-run uses
  the local cap. Check again before dispatch using that snapshot. Insufficient
  funds (`insufficient_free_base`) journal a local rejection at the original
  quantity with `sent_ns=0`. A grid reduction (`sell_grid_reduction`) is also
  refused. Never automatically resize or resend; submit a new decision.

Example: buying ten 0.00001 BTC lots with a 0.00000010 BTC debit and no
opening BTC leaves 0.00009990 BTC. Ten lots are refused; selling nine, if
filters permit and the sale fee is in USDT, leaves 0.00000990 BTC. `status`
and Prometheus (prefix `tickforge_`) expose `base_fees`, `traded_base`,
`base_balance` and `base_dust`. Dust is the total holding's remainder below one
wire lot, **not** a promise the rest is free or above venue minimums.
`spot_base_buffer` warns on a zero opening base because the account fee tier is
not established by public metadata. A finite buffer funds only a finite number
of equal-size cycles; see [buffer sizing](RUNBOOK.md#spot-buffer-and-capacity).

## Failure matrix and operator response

- **Timeout, lost reply, 5xx or crash at send:** persist `unknown`, query the
  original client ID, reconcile trades. Never retry the POST. “Not found” is not
  proof of non-acceptance: remain halted if unresolved, even after restart.
- **Duplicate, late or reordered events:** deduplicate exact trades, never regress
  terminal state. Conflicting IDs/terms, an unexplained cancel, interrupted cancel,
  missing history, foreign activity or account differences latch and alert.
- **Disconnect / keepalive failure:** reconnect, resubscribe and recover via REST
  under the dispatch lock. An unexplained recovery failure halts. **429 / 418:**
  venue cooldown honors integer `Retry-After` (418 floor 120 s);
  no automatic POST replay. Venue weight/cooldown counters are process-local;
  respect the ban through restart. Order-rate reservations are durable.
- **Kill:** `gateway kill`, `KILL` in the state directory, SIGINT/SIGTERM during
  `run`, or `g.kill()` latch before waiting for an in-flight send. Cancel **all
  orders for the configured symbol**, query pending IDs and verify remote zero
  opens and the ledger. Killing does not flatten inventory. A busy writer gets a
  durable file request; `kill` waits up to 10 s for verification.
- **Storage failure, rate ban or unavailable venue:** cancellation may be
  unverified. Stop inputs, check the testnet account independently, cancel any
  leftovers, preserve the ledger and retry `kill`/`reconcile` when available.
  Never treat a local latch as proof of remote cancellation. Stop the writer,
  investigate every difference and only then `clear-kill`; clearing requires
  empty orders and a clean comparison. Deleting the file alone cannot clear a
  journalled halt. There is no force-clear or automatic rebaseline.

## Verified public observations — 22 Dec 2026

Operator-reported unauthenticated checks, not a credentialed integration test:

- `https://testnet.binance.vision/api/v3/time` and
  `https://testnet.binancefuture.com/fapi/v1/time` responded;
  `X-MBX-USED-WEIGHT-1M` was present.
- BTCUSDT `exchangeInfo` decoded on both. Spot: tick `0.01`, step `0.00001`,
  minimum `5` USDT and `LIMIT_MAKER` listed. USD-M: tick `0.10`, step `0.0001`,
  minimum `50` USDT and `GTX` listed.
- `ws-api.testnet.binance.vision` and `stream.binancefuture.com` accepted TLS.
  Futures returned `-2014` for a missing key; spot returned `-1102` for a
  missing signature. Neither result verifies authentication or order acceptance.

## Unverified Binance assumptions — check before testnet

The contract is isolated in `tickforge/execution/binance.py`. Local tests establish
internal consistency, **not** Binance compatibility.

1. Recheck testnet ownership, API versions and account permissions. Verify the
   private upgrades at `wss://ws-api.testnet.binance.vision/ws-api/v3` and
   `wss://stream.binancefuture.com/ws/<listenKey>`. No redirects or alternate ports.
2. Check `/api/v3` and `/fapi/v1` paths, methods, query-string signing for all
   verbs, ASCII HMAC keys, `X-MBX-APIKEY`, URL encoding/order, hex HMAC-SHA256,
   `time.serverTime` milliseconds, midpoint offset, `recvWindow` (5000 ms default,
   up to 60000), skew bounds and `-1021` handling.
3. Check other symbols, market averaging, disabled filters, maximum notional
   and rules (percent price, open-order limits, precision, STP) not modeled locally.
4. Check POST/GET/DELETE `order`, `newClientOrderId` length/charset, lookup and
   retention by `origClientOrderId`, `RESULT` response fields, `LIMIT_MAKER`,
   `GTX`, `GTC`, `IOC`, `MARKET`, base quantities, status/expiration mapping,
   `openOrders`, Spot DELETE `openOrders` and futures DELETE `allOpenOrders`.
5. Verify every route weight, simultaneous `rateLimits` intervals, UTC resets,
   order/IP scope, `X-MBX-USED-WEIGHT-*` and `X-MBX-ORDER-COUNT-*` semantics,
   429/418 rejection semantics and retry units. The mock defaults (1,200 weight
   per minute and 100 new orders per 10 seconds) are **not** claims about
   testnet limits. Verify definite non-acceptance
   for error codes `-1013/-1021/-1100/-1111/-2010/-2015/-2019/-5022`.
6. Validate signed Spot `userDataStream.subscribe.signature` (sorted parameters,
   `subscriptionId`, `event.executionReport`), futures POST/PUT `listenKey`,
   20-minute renewal, ping/pong, expiration and reconnect limits,
   `ORDER_TRADE_UPDATE.o`, `outboundAccountPosition.B` and `ACCOUNT_UPDATE.a.B/P`
   partial snapshots, timestamps, lock treatment, original IDs, cumulative/last
   fill, commission, realized P&L and transaction-time fields on both streams.
7. Verify Spot `account`, `myTrades`, futures `/fapi/v2/account`, `userTrades`,
   `BOTH` position mode, wallet definitions, exact REST/stream trade ID and time
   equivalence, `fromId=0` inclusive ascending pagination (`limit=1000`), history
   windows and testnet resets. Third-asset commissions, transfers, hedge mode,
   nonintegral wire fills and unrelated account activity are unsupported.
8. Check signed `GET /fapi/v1/income` with `symbol`, `incomeType=FUNDING_FEE`,
   one-based `page`, `limit=1000`, weight 30, default retention window, and
   `tranId` uniqueness within that income type. Verify `asset`, `symbol`, signed
   `income`, millisecond `time`, duplicate behavior and wallet publication lag.
   Missed funding outside the visible window cannot be reconstructed automatically.
9. Confirm actual spot commission rates and assets per execution, REST
   `commission`/`commissionAsset` vs stream `n`/`N`, precision, discounts,
   free/locked updates and cancellation timing. The sell funding check assumes
   sales normally pay commission in USDT; it does not reserve an extra base
   debit for the proposed sale. A base charge is accounted for if reported.
   A snapshot is not a reservation; a subsequent change may still cause a
   venue refusal. None of this behavior was verified with an authenticated account.
