# TickForge network + risk guard v2

`hardware/net/tickforge_net_top_v2.sv` is a separate, single-clock top. Use the
**v2** wire package and `hard_risk_guard_v2` from `hardware/frozen_v2`, never
both packages. Neither lock changes. The frozen v2 convenience shell snoops
only ticks accepted by a single strategy. This top instead connects the locked
guard's independent snoop and candidate ports directly; every transmitted order
still comes through the guard.

The dual 64-bit MAC ports, full-frame/FCS commit rule, Ethernet/VLAN/IPv4/UDP
checks, MoldUDP64 framing, 512-cycle A/B recovery window and 82-byte order
envelope are as in [the v1 MAC specification](NET_DATAPATH.md). Bad copies
give line warnings, not a kill. The changed admission, mapping, retirement
and clock contracts below **replace** the v1 policies. No AXI RX backpressure.
No MAC, TCP, TLS or exchange session implementation is included.

## Instruments and trust boundaries

- Set `itch_i` during synchronous active-low reset. Configure `VENUE_IDS`
  with unique nonzero 16-bit venue IDs, least significant first. Default
  `11,42,77,99` maps to risk/strategy lanes `1,2,3,4`. For more than four
  lanes supply a larger explicit map. Both native `symbol_id` and ITCH
  stock locate use this map. Configure each day; the ITCH R message does
  not reprogram it. ITCH has a shared 16-order table by default.
- Public input can supply only L1, delta or trade. Native `FILL_REPORT` (4)
  and `ORDER_DONE` (6) consume Mold sequence but are ignored, even with an
  otherwise valid body. NOPs and unknown instruments cannot trade.
  `md_dropped_o` counts suppressed decoded ticks; `ignored_o`/`skipped_o`
  are the earlier ITCH book filters.
- A separate, trusted `s_axis_exec_{tdata,tvalid,tready}` accepts one 256-bit
  little-endian `TickMsg` per handshake, in the **venue** namespace. Hold
  valid/data through stalls. For both sides put lots in `bid_qty` and fill
  price in `bid_px`. `ask_px` on a fill is the signed two's-complement
  **total** fee in tick-lots (negative rebate), not a rate or a per-lot cost.
  DONE ignores the fee. See [guard v2](RISK_GUARD_V2.md) for rounding.
- Provide reliable, ordered per-venue execution serials independent of market
  data. The first valid serial seeds the watermark; accept only forward
  differences 1 through `2^31-1` modulo `2^32`. Wrong type, unknown symbol,
  zero quantity, invalid side and stale/duplicate serials are consumed and
  counted in `exec_ignored_o` **before** either strategy or guard sees them.
  The private port is not an authenticator or reconciliation engine.
- The gateway must report every fill and every unfilled retirement exactly
  once, including expiry, replacement and cancelled residuals. Do not report
  queued orders that never appeared on the wire. The guard tracks aggregate
  lots, not exchange IDs; it cannot detect a falsely confirmed quantity or
  reconstruct missing executions. The existing Python gateway's `Fill.tick`
  alone is not this adapter: it does not encode the v2 fee or provide the
  complete DONE stream. No live gateway connection was tested.

## Snoop schedule and orders

`net_snoop_v2` rotates **host → local retirement → market**, skipping empty
sources and starting with host. Each continuously asserted source gets a slot
in at most three edges (0–2 wait cycles), independently of TX and cancellation
debt. A granted valid execution is snooped on that same edge. No pre-AXI host
queueing time is included. Market slots prioritize pending lane invalidations
round-robin before normal data. `snoop_source_o` is 0 idle, 1 host, 2 local,
3 market, 4 invalidation; `snoop_data_o` uses internal lane IDs.

Each lane's market serial starts at 1 and increments per delivered tick,
including separate serials for trade and post-trade L1 from one ITCH execution.
Mold arbitration remains global. Host reports and local DONEs share a **different**
contiguous internal execution serial per lane. A local DONE never advances the
external watermark. Only unique external fills update strategy inventory.

`net_strategy_v2` instantiates a separate unchanged `strategy_core` per lane:
neither inventory nor price history crosses symbols. Require an always-ready,
fixed-latency, II=1 core with at most one response per tick, identical across
lanes. Simultaneous outputs, wrong-lane responses or a missed input assert
sticky `strategy_fault_o` and stop trading. The standard build uses
`autopilot_crypto_v3`; tests also exercise two-sided `ofi_mm_v0`.

**Pressure is not kill.** `order_queue` has `2**TX_ADDR_BITS` slots (default
8, minimum 4) and empty bypass. At six occupied slots reserve room for a
registered guard output and a cancel. Refuse excess active candidates **before**
guard admission; these never reserve, request a cancel, consume rate credit
or stall market processing. `refused_o` also includes unavailable guard slots
and higher-priority cancels; `pressure_refused_o` counts the pressure subset.
The guard receives active offers only with a free output slot and no automatic
debt. Strategy CANCEL_ALL waits for ready; repeats for a queued symbol coalesce
(`coalesced_o`) only while no active order can intervene. Guard-generated
cancels are never coalesced here. `no_action_o` counts audit records suppressed
locally. The serializer still has an ideal ceiling of one order per 11 clocks;
all control delivery and complete draining require eventual MAC progress.

## Reservation ownership

1. The guard reserves at candidate admission. `checked_*_o` observes its
   registered lane-order output including the automatic qualifier; stalls do
   not create new reservations. `CANCEL_ALL` never releases lots.
2. A global stop or affected-lane inhibit invalidates active queued orders
   and even a held guard beat. Invalidation persists across resume. A stopped
   input joins the queue as invalid rather than competing with a simultaneous
   invalid head for the one snoop slot.
3. The head can **either** launch **or** retire. Hold an invalidated head
   through one local DONE per active leg, bid then ask for `QUOTE_BOTH`.
   `ask_qty` carries the originating order serial for local audit only.
   `local_done_o` counts legs and `voided_o` counts fully retired orders.
   Local credit is conservative until that snoop; it cannot be reused on
   the same edge. A stop blocks the launch **on the edge it appears**; the
   release starts one edge later. A full queue accepts nothing on the edge
   it frees a slot.
4. `launch_o` is the irrevocable transfer to `order_tx`. `launch_data_o`
   translates the lane back to the venue for **every** order, including
   automatic cancels. Once launched, a frame must finish, even if killed
   mid-frame or with its first beat stalled. Never return it locally. Only a
   trusted fill or DONE can retire its lots. Do not reset to clear a backlog.

### Stop invariant and boundary coverage

The default pytest job runs `Ledger.stop_invariant` on every v2 trace before
the cycle oracle, including the pre-reset interval of a replay. It uses raw
clock, kill, EOS, strategy, book, halt, transport, guard status, and pending
invalidation taps, **not** `global_stop`, `stop_lanes` or FIFO live bits.
Each newly observed registered approval gets its actual admission edge
(`t-1`), once per leg. Every active launch must have that exact outstanding
tag and an admission strictly newer than the last stopped edge of its lane.
Another order getting through after resume cannot rehabilitate the old tag.
The checker also requires serializer valid from the next cycle, stability
under stalls and agreement with the complete Ethernet frame. Cancels and
already-offered frames are exempt from the veto, not from wire checking.

The original router duplicated fresh book and halt edges in its exported
invalidation mask: on the rising edge that mask always covered them, then
either a pending bit or the guard gap covered each lane. An initially halted
lane was already unseeded/stale. The router now exports only outstanding and
transient invalidations; fresh book/halt stops go directly to the queue.
The internal notification request still includes both on the same cycle.
This removes the duplicate path without delaying a veto or a snoop. Tests
release TX `tlast` on each first stop edge, two clocks before the guard's
own gap is visible in those traces.

An **active** guard beat cannot stall at production credit settings: admission
requires occupancy ≤ `depth-3`, and at most one previous beat can push on that
edge. At the next edge occupancy is ≤ `depth-2`, so the active result transfers.
Automatic cancels can fill the queue but are not active approvals. The test-only
`hardware/sim/net_v2_stub/saturate_guard.sv` bind forces only pressure low
to test the stronger queue contract with a real held guard beat. Neither the
bind nor the unequal-quote/fault core is included in OOC.

Native seeds 72101/72102 and ITCH seeds 72111/72112 each require five
MAC-stalled rising edges **per nominated cause** with a previously queued
active leg on an affected lane, and five with a simultaneously held active
guard beat in the bound harness. Each scenario runs with and without the
bind. Count incidents, not the number of asserted cycles:

- Kill, time fault, stale, guard gap, loss latch, direct invalidation, strategy
  fault, EOS and fatal: **each** 20 queued / 0 held at production credits and
  20 queued / 20 held under saturation.
- ITCH trading halt and terminal book fault: **each** 10 / 0 and 10 / 10.

That is 400 scored episodes. Reversible causes must clear in 1–20 clocks;
strategy fault, EOS, fatal and terminal book fault must instead stay latched.
The fatal campaign uses wide test-only position/quantity limits and three
profitable round trips to saturate actual PnL, not a forced alarm. A separate
48-hole alarm storm checks all four lanes within `3*N` clocks of every
notification; the largest measured lane-four wait was six clocks.

### Mutation coverage and remaining blind spots

The pytest gate compiles 33 individual integration mutants including the nine
previous survivors. No compile or lint failure counts. The separate reviewer
campaign also detected all 24 mutations. No stale launch was observed on
unmutated RTL; the two redundant signal paths described above were factored
without changing the combined stop truth table.

For the wider offline sweep run
`python -m tests.net_v2_condition_sweep --scratch /path/to/build`.
Each annotated term gets two selector values, stuck-0 and stuck-1 (vector
masks use all bits). Instrumentation exists only in temporary copies; selector
zero must pass the normal checker. This tests 251 syntactic sites: snoop 99,
strategy 48, queue 72 and top 32. It is not a netlist fault campaign: it
doesn't enumerate separate copies of generated lanes, elaboration guards,
arithmetic operators, data bits or locked internals.

V2 caught **462/502** variants. V1 caught another **18** in the shared queue
(selectors 295, 297, 298, 303–305, 307, 309, 392, 396, 403 and 409–415). Those
involve legacy throttle accounting, the untracked immediate drop path and
the v1 guard retaining idle data; v2 disconnects that telemetry, tracks every
reservation and zeroes idle data. The combined result was **480/502**.
The 22 surviving selector values below are not counted as detections.
Numbers in parentheses are sweep IDs, not line numbers.

- `net_snoop_v2`: `md_ready_o` in the drop counter stuck high (30) is
  implied by ineligibility out of reset. The `rst_n` qualifiers on retire,
  market and execution ready stuck high (80, 94, 98) are not observed in
  reset; the bench resets with no pending or offered traffic.
- `net_strategy_v2`: `!ready_i` or `active_offer` stuck low in the fault
  assertion (225, 227). An active offer requires a free slot and no auto
  debt, which guarantees readiness in the locked guard. No broken-guard
  stub is used.
- `order_queue`: v1 throttle attribution with kill flag forced high (296)
  would need a strategy-originated NO_ACTION while pressured, absent in
  the v1 momentum core. `pressure_o` stuck high (306) is masked by the
  kill flag and absence of an external stop. `!TRACK_RESERVATIONS` stuck
  high (308) only enables unused v2 telemetry. `ready_o` stuck high (310)
  and `!valid_i` stuck either way (311, 312) affect the attribution enable:
  invalid input is always ready, and while blocked the beat cannot be a
  NO_ACTION. The attribution register is overwritten before it can count.
- `order_queue`: `valid_i` forced high in the held-stop latch (338) is
  implied by `!ready_o`. `TRACK_RESERVATIONS` high there (340) changes
  only v1, which consumes stopped actives immediately and exempts cancels.
  The pop's `!TRACK_RESERVATIONS` low (363) is masked by v1's tied-high
  retirement ready; tracking high in `retire_valid_o` (382) drives an
  unused v1 pin. Both polarities already match v2's configuration.
  `!empty` high in the void test (408) changes nothing, because every use
  of that result checks for an empty queue itself.
- `order_queue`, v1 only: accepting on the edge a full queue pops
  (351, 352, 353). No v1 trace in the sweep offers an order to a full queue,
  so this is **not covered**, not proven harmless.
- `tickforge_net_top_v2`: snoop fire stuck high (442) presents lane zero
  on idle cycles, ignored by the guard. `!checked_valid_o` stuck low in
  slot availability (465) is masked by the queue always being ready for
  invalid input.

## Time, stops and recovery

Supply continuously advancing, trusted `now_ns_i` in the market's time domain
and assert `time_synced_i` only with a healthy clock. **ITCH uses ns since
midnight**, not Unix ns. A missing lock, out-of-day ITCH time or rollback below
the high watermark asserts `time_fault_o` and global kill. During unlock or an
invalid epoch, hold guard time at the last trusted high; never let a bad epoch
seed it. After rollback wait until time catches up. Relocking after missed
updates invalidates the affected seeded books. Both clock inputs are checked and
registered first, so a fault or a deadline acts **one cycle** after it appears at
the pins. Hold reset for at least two cycles. A falsely asserted lock with
a small offset or a frozen clock cannot be detected reliably from packets;
the external clock monitor must withdraw lock. Use reconciled session reset
at midnight.

- **Stale:** before the first valid L1, no exposure and no cancel solely for
  missing seed. At `last_md_ns + STALE_NS` the guard inhibits and schedules
  an automatic cancel even with both MACs idle. On an otherwise healthy
  seeded lane a fresh, contiguous valid market update restores freshness.
  A future or backward market timestamp instead sets a gap.
- **Transport gap:** missing symbols are unknowable. Immediately inhibit all
  lanes, then give each guard lane a tagged invalidation snoop (zero-price
  delta, explicitly invalid under v2, never sent to a strategy). This also
  works for a heartbeat-only gap. Discard the jumping data block. `gap_o`
  remains historical; `hw_gap_o` clears per lane only on a subsequent
  contiguous, correctly timed, uncrossed L1. Trades and deltas cannot heal it.
- **ITCH:** do not seed on the initial one-sided book. Losing a side after
  seeding invalidates that lane. A non-T trading action inhibits the lane;
  require T and a new valid book. An unrecovered Mold gap or book error makes
  the incremental table untrustworthy: stop the session, reconcile, reset
  and replay from known empty state. No GLIMPSE/replay client is supplied.
- **Loss:** `PnL <= -LOSS_LIMIT_TICKS` latches per lane. Recover strictly
  above the threshold, allow the mark/fill pipeline to mature, then pulse
  the lane's `clear_loss_i` bit. Breach dominates clear. Neither clear nor
  cancel flattens inventory or rebases cash. Other inhibits still apply.
- External kill, EOS, clock fault and strategy contract failure are global
  guard kills. Deassert external kill only after reconciliation. EOS, fatal
  overflow, terminal book errors and strategy failure require reset. Reset
  both MAC and logic only at a reconciled flat, order-free boundary with
  outstanding execution/retirement traffic drained.

## Verification and OOC

Run `python -m pytest -s tests/test_net_datapath_v2.py` with Verilator 5.054
and C++17. Both builds use `RiskLimitsV2.from_yaml(...).rtl_parameters()`
from `configs/risk_limits_v2.yaml`. The cycle oracle uses `HardRiskGuardV2`,
Python strategy goldens, byte parsing and a dictionary book. A separate
handshake ledger uses only DUT observations and decoded frames. It checks
each lane's net and open lots every edge, unique release tags, and the
partition of admitted legs into wire vs local. Stop during TX: 5 legs =
1 wire + 4 local; two-sided: 10 = 2 + 8. Seeds 61231/61232 (native) and
55011/55012 (ITCH): 2,550 RX frames, 1,687 TX frames, 433 admitted legs =
408 wire + 25 local, 386 fills and 398 gateway DONEs. Simulation is finite,
not a formal proof.

One-message, primed momentum strategy, valid clock, no competing snoop,
empty queue and TX ready: measured **first/last RX to first TX** in clocks
is unchanged from v1: native **18/7**, native VLAN **19/7**, ITCH A **25/13**
with or without VLAN. Arbitration and mapping are combinational; pressure
refusal precedes the existing guard register. Contention, recovery and TX
backlog add variable delay. In the idle stale test the first cancel beat
transferred four cycles after the clock input passed the deadline.

## Place and route

**Met at 156.25 MHz on a U50** (`xcu50-fsvh2104-2-e`, Vivado 2022.2, out of context), the standard clock for a
64-bit 10G Ethernet interface: +0.202 ns setup and +0.040 ns hold slack, no failing or unconstrained endpoint, no
routing error.

| | First beat in to first beat out | Last beat in to first beat out |
| --- | --- | --- |
| Native, 96-byte frame | 18 cycles, **115.2 ns** | 7 cycles, 44.8 ns |
| ITCH add, 100-byte frame | 25 cycles, 160.0 ns | 13 cycles, 83.2 ns |

These are simulated cycles times the routed clock period. Most of the first column is waiting for the rest of the
frame, because nothing is acted on before its checksum. MAC, transceivers, cables and the board are not included.
A [run on a U50](BOARD_TEST.md#result-on-a-card), fed from on-chip memory, counted the same cycles.

Resources: 21,956 LUTs (2.5% of the device), 14,092 flip-flops, 10 block RAMs, 4 DSPs, and an estimated 2.53 W, of
which 0.31 W is dynamic. Receipt: `data/vivado_receipts_net/net_v2_u50_156/`. It lists the SHA-256 of every source
file, and `tests/test_net_receipts.py` fails if the RTL changes without a new run.

- **The first run missed by 0.965 ns** (receipt `net_v2_u50_156_first_try`). `now_ns_i` ran unregistered through
  the clock check, the snoop arbiter and the guard, 29 logic levels, and the line merge compared sequence numbers
  straight from block RAM. The clock check is now registered, sequence numbers are read into flip-flops, and the
  size of a gap is counted one cycle later. Market-to-order latency did not change.
- **The next version met alone (+0.038 ns) but failed inside the U50 shell** by 0.679 ns; see the
  [self-test](BOARD_TEST.md). A stop ran from the guard through the queue and the arbiter back into the guard in one
  cycle. Reservations now return one cycle after the stop. The launch is still blocked in the same cycle.
- **That change alone then missed by 0.002 ns** (receipt `net_v2_u50_156_queue_change`) on the path from a book event
  through the arbiter into the guard. The arbiter now prepares the next serial of every requester, the one-sided book
  flag and the gap flag beside its choice, not after it. Old and new arbiter gave identical outputs in every one of
  60 million random cycles, and latency did not change.
- **322.265625 MHz is not supported.** The slowest path uses the whole 6.4 ns. Halving it needs more pipeline
  stages, and so more cycles.
- Expect less slack in a full board design, where the shell, MAC and transceivers compete for routing.

To repeat, set `TICKFORGE_PYTHON` to a Python 3.11 or newer with PyYAML, then from a build directory run
`vivado -mode batch -source /path/to/hardware/net/ooc_synth_v2.tcl -tclargs 156.25`.
