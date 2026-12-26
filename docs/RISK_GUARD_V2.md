# TickForge pre-trade risk guard v2

V2 is opt-in. Compile `hardware/frozen_v2/tickforge_wire_pkg.sv` **instead of** the
v1 package, then the v2 guard, one unchanged `strategy_core`, and `t2t_shell_wrap_v2`.
The 256-bit wire layout is unchanged. `verify_frozen_contract_v2(Path("hardware/frozen_v2"))`
checks the three RTL digests against the trusted schema-2 manifest. The strategy and
YAML are not part of that lock.

## Per-symbol build configuration

Lane `i` owns exactly the 16-bit symbol `i+1` (`NUM_INSTRUMENTS=4`, range 1–65535).
Each lane has independent state **and synthesis-time limits**. The values below
are defaults, not venue calibrations. Set all seven lists in `configs/risk_limits_v2.yaml`
in ascending symbol order, one integer per lane. For example, set each price
collar and loss budget in that instrument's own ticks and tick-lots.

Load `limits = RiskLimitsV2.from_yaml(path)` once. Pass it to `HardRiskGuardV2(limits)`
and use `limits.rtl_parameters()` for **either** SV top, or splice
`*limits.verilator_overrides()` into a Verilator argument list. This generates
sized packed literals with symbol 1 in the least significant slice. Do not pass
one scalar to a multi-lane packed parameter. Python constructor scalars broadcast
before packing; YAML requires explicit lists. Widths are 32 bits for quantity,
position, collar and message count; 64 for both durations and loss. All are
positive except that a zero collar is allowed. Net cap and loss magnitude
must fit positive signed values. Preserve the build's configuration separately.

## Order contract

Unmapped snoops are ignored. Unmapped orders and unknown actions are rejected
with `FEED_FAULT`. The one
exception is `CANCEL_ALL`: always forward the exact symbol, even if unmapped,
without touching another lane. A mapped `NO_ACTION` is inert.

At a strategy `valid && ready` edge, check the **pre-edge** state, current kill
and current time. Reserve accepted active legs immediately, including orders
waiting for the NIC. One output register, II=1 when not arbitrating or stalled:
the earliest output transfer is the next edge. Passes clear the strategy's flag
byte. Rejects retain time, sequence, symbol and prices; action becomes `NO_ACTION`,
quantities become zero, and the unsigned 32-bit saturating reject count increments.
Bits accumulate; a failed leg rejects the entire quote.

- **0 KILL_SWITCH:** external synchronous `kill_switch_i` stops all active orders.
- **1 MAX_QTY:** each active leg must have 1–20 lots inclusive.
- **2 MAX_POS:** require `net + open_buy + new_buy <= 100` for bids and
  `net - open_sell - new_sell >= -100` for asks. Never offset the two sides.
  Compare 34-bit signed sums; net is signed 32-bit, reservations unsigned 32-bit.
  `MAX_NET_POS <= 2^31-1` bounds admitted open lots to at most `2^32-1`.
- **3 PRICE_COLLAR:** nonzero price within ±50 ticks inclusive of the last valid
  L1 mid, `floor((bid + ask)/2)` with 33-bit sum. Cache clipped unsigned bands.
- **4 RATE_LIMIT:** 64 accepted active messages per 1,000 ns fixed window; a quote
  counts once. Only trusted `now_ns_i` at admission starts a lane's window
  `[start, start + RATE_WINDOW_NS)`. The next accepted active order at or
  after its end starts a new window. Strategy timestamps are payload only.
  Track the maximum guard time since reset on **every** clock, including idle
  and stalled clocks. Below that maximum, reject all active orders with bit 4,
  even on unused lanes; freeze all window state until time catches up. A wrap
  is a backward step. A 65-bit deadline cannot wrap into an early expiry.
  This is a fixed admission window, not a sliding or NIC transmission cap.
- **5 SELF_CROSS:** `QUOTE_BOTH` requires `bid_px < ask_px`. No cross-order matching.
- **6 LOSS_LIMIT** and **7 FEED_FAULT:** per-lane inhibits specified below.

**Kill and the loss latch also block position-reducing orders.** Automatic
cancels withdraw orders, not inventory. The host or gateway must flatten an
open position through its independent controlled path and reconcile executions.

## Exchange and feed

`snoop_tick_fire` is the accepted tick handshake, independent of order acceptance.
There are two per-symbol 32-bit serial spaces. The first event establishes each
watermark; thereafter only `0 < (seq - last) mod 2^32 < 2^31` advances it.
Duplicates, old and ambiguous half-range serials do nothing. Normalize global
feeds upstream. NOPs and unknown tick types are not market updates.

- **Executions:** `FILL_REPORT=4` and `ORDER_DONE=6` share the execution stream.
  Use `bid_qty` on `side` (0 buy, 1 sell), and `bid_px` as the fill price on
  either side. Ignore invalid sides and zero quantities. Subtract from that
  side's open lots, clamping at zero **before** any concurrent reservation.
  Only fills move net, by the full signed quantity. A concurrent overfill blocks
  new exposure on that side; a retirement gives no same-edge credit.
  Neither cancel nor replacement releases lots. The gateway must report every
  non-filled retirement, including replaces, duplicate suppression, post-only
  rejection, expiry and cancelled residuals. V1 `StreamingPaperBroker` does not
  do this. Require reliable, ordered execution reports: no order IDs, execution
  gap recovery or protection from a falsely confirmed quantity.
- **Fill fee:** on `FILL_REPORT` only, `ask_px` (bits 191:160) is a signed
  two's-complement 32-bit **total cost for this report** in whole tick-lots.
  Positive costs reduce PnL; negative rebates increase it. The gateway rounds
  the signed total toward +infinity (cost up, rebate magnitude down) before
  encoding; do not multiply by quantity again. Use `encode_fill_fee(cost)`
  and `TickMsg.fill_fee_ticks` or SV `tick_fill_fee`. `ORDER_DONE` ignores
  this field. The v1 paper broker leaves it at zero; a v2 gateway must supply
  actual fees, since hardware cannot infer them. At 450,000 ticks, 10 bps on
  one lot costs 450 tick-lots.
- **Market:** snapshots, deltas and trades share the market sequence. A forward
  jump other than +1, malformed payload, backwards timestamp or timestamp ahead
  of `now_ns_i` sets `hw_gap_o`. Advance the serial watermark but freeze mid and
  freshness. Only a **subsequent contiguous valid L1 snapshot** clears the gap;
  the jumping packet cannot resync itself. Require `0 < bid < ask` for snapshots
  and reconstructed L1. Deltas use nonzero `bid_px` on either valid side; level
  zero updates the best price. Valid trades have side, positive price and lots.
  Trades and deeper deltas refresh time without changing mid.
- **Stale:** inhibit before the first valid snapshot or unless
  `last_valid_market_ts <= now_ns_i < last_valid_market_ts + STALE_NS` (1,000,000 ns).
  Use the same PTP time domain and 65-bit deadlines for both time gates. Check
  every clock, even in silence or stalls. A fresh valid market update can restore
  freshness, not clear a gap. `FEED_FAULT` combines stale, gap and fatal overflow.

## Marking, loss and cancellation

Signed 64-bit tick-lots PnL equals fee-adjusted cash plus net times current mid.
Accumulate `net * (new_mid - old_mid)` on marks and
`signed_fill_qty * (mid - fill_price) - fee` on fills. Before the first mark
use zero mid (cash including fees), suppressing the loss test. One shared
signed 33×33 multiplier uses four registered partial products off the order path.
At E+3 subtract the sign-extended fee from the outer terms in parallel with
the cross terms; combine in 66 bits before saturation. No extra multiplier,
no 32-bit negation of `INT_MIN`, one fill or mark per clock.
For a snoop at edge E, the saturating accumulator updates at E+5 and the loss
latch at E+6, even under back-pressure. E+7 is the first inhibited admission;
transient losses are not skipped. `PnL <= -1,000` sets the latch. Synchronous
`clear_loss_i[i]` clears only a recovered lane; breach dominates clear. Clear
does not rebase cash. Net/PnL saturation or cancel counter overflow sets sticky
`hw_fatal_o`, requiring reconciliation and reset.

Each sampled rising kill (all lanes), loss latch or feed alarm (gap, stale
after seeding, or fatal) adds one cancel per affected lane. Simultaneous causes
coalesce; later independent edges count even while stalled. Initial lack of a
book alone does not trigger a cancel. A newly detected gap affects decisions
from the next edge. Starting one edge after a request, select pending lanes
round-robin into free output slots; decrement only on loading that register.
Automatic cancels carry `now_ns_i` at issue, full symbol, zero sequence, flags,
prices and quantities, and `m_axis_order_auto_o=1`. They precede ordinary traffic;
competing strategy cancels get at least every other free slot. No risk gate
rejects a cancel. Delivery requires downstream progress and at most `2^32-1`
unserved requests per lane. Sustained overload may starve new orders.

**AXI commitment:** an already admitted beat, including its qualifier, cannot
be withdrawn or rewritten during a stall. It can transfer after kill; its
cancel follows. Hold strategy valid/data until ready. Synchronous `rst_n=0`
aborts pending traffic and clears all state, including pipeline tags. Reset
only at a reconciled, flat, order-free session boundary; it is not a kill.
The guard does not partition or repair the strategy's own state.

## Verification

`HardRiskGuardV2.step(now_ns, tick=..., order=..., out_ready=...)` models one
edge. Supply a tick only on snoop fire. The result gives pre-edge input ready
and post-edge registered output; `out_ready` consumes the previous output.
`python -m pytest -s tests/test_risk_guard_v2.py` runs strict lint, an OFI shell
smoke test, directed and seeded cycle comparisons, independent accounting/AXI
checks and temporary RTL mutants. The C++ monitor reconstructs fixed windows
from actual admissions and guard time, independent of the Python model.
Each mutant is re-locked and must lint and build before a simulation mismatch
counts. The guard has been routed only inside the
[network path](NET_DATAPATH_V2.md#place-and-route), which meets 156.25 MHz on a
U50. The original 300 MHz goal is not met there: the slowest path of that design
runs from the clock register through the timestamp and book checks of this guard.
