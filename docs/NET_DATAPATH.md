# TickForge MAC datapath

`hardware/net/tickforge_net_top.sv` connects two `mold_rx` lanes, `line_merge`,
native/ITCH decode, the unchanged `t2t_shell_wrap`, `order_queue` and `order_tx`. The shell
boundary remains two 256-bit valid/ready streams. The test and OOC builds select
`autopilot_crypto_v3`; MAC, PCS, PHY and board I/O are outside this design.

This UDP path suits venues with multicast feeds and a **co-located order
gateway**. It cannot connect directly to Binance or OKX: those feeds use
WebSocket over TLS and TCP. A real order-entry session (for example OUCH over
SoupBinTCP) belongs in the gateway. There is no TCP, TLS or WebSocket here.

## MAC and packet admission

One `clk`, rising edges, synchronous active-low `rst_n`. Reset the MAC with the
top: reset discards partial frames, queues, counters, session, book and risk state.
Resume on a frame boundary. Drive `itch_i` during reset (0 native, 1 ITCH);
it is latched for the session. Address, port, session and capacity settings are
top-level parameters. Default A/B destinations:

- A: `01:00:5e:01:02:03`, `239.1.2.3:18000`.
- B: `01:00:5e:01:02:04`, `239.1.2.4:18001`.

Each RX consumes every `tvalid` beat; **no RX ready**. `tdata[7:0]` is byte
zero. `tkeep` must be `ff` except a nonempty contiguous low-lane mask on
`tlast`. The MAC removes preamble and FCS and supplies `tuser` for bad frames;
an error on **any** valid beat invalidates the packet. RX requires `tlast`
to delimit frames, even on errors. There is no idle-based resynchronization.

**Filter first.** Require a complete match on destination MAC, Ethernet II
`0800` (optionally one `8100` tag, TCI ignored), IP protocol 17, destination
IP and UDP port. A missing routing byte or mismatch counts only as filtered,
even on runts, bad FCS, ARP or malformed traffic. Use IHL (minimum five words)
to locate the port. Once addressed, require IPv4 IHL 5, nonzero TTL, valid IP
checksum, no fragments/reserved flag (DF allowed), IP length 48–1500 and exact
Ethernet/IP/UDP lengths. UDP checksum zero disables it; otherwise verify the
pseudo-header and datagram. A foreign Mold session here is malformed. These
checks do not authenticate a source.

Network integers are big-endian. MoldUDP64 is
`session[10] | first:u64 | count:u16 | (length:u16 | body[length])*`.
Default session is ASCII `TICKFORGE` plus one space. No sequence zero or wrap.
Count `0` is heartbeat, `ffff` is
end-of-session; both have no blocks and advertise the next sequence. Data
blocks advance by one, including ignored symbols. Lengths exclude their own
prefix and must exhaust the datagram exactly. Up to 42 native or 103 shortest
ITCH blocks fit. Split lengths and bodies need no alignment.

**Commit after FCS.** RX calculates checksums and assembles speculative blocks
while the wire is busy. Only a valid whole frame advances the committed write
pointer, one edge after `tlast`. No FCS-bad or wire-malformed packet can
update a book or reach the strategy. Each line has `2**RX_ADDR_BITS` block slots
(default 256) plus a prefetched head. Controls use one slot. Any failed
reservation rejects the entire frame, even if space opens before `tlast`.

## A/B and risk policy

`FIRST_SEQ` defaults to 1. For the same sequence, earliest valid `tlast` wins
(A on ties; no 64-bit clock wrap within a session). Drop stale blocks including
the old prefix of an overlap. Assume each line is ordered; there is no
same-line reassembly or replay request engine.

- Hold an ahead head in its line FIFO for `GAP_WAIT_CYCLES` (default 512)
  starting at the first merge cycle with evidence of the hole. Drain older
  duplicates and heartbeats from the other line without restarting the timer.
  An expected data block or EOS visible **on** the deadline wins. Otherwise
  take the ahead item and declare loss. A blocked output ages the timer to
  saturation; decide on the next available transfer. Progress resets the wait.
- If both heads are ahead, neither FIFO can repair the hole. Immediately
  advance to the lower sequence, breaking ties by arrival. A held FIFO filling
  drops the incoming frame as above, never the held head. Controls also wait
  for missing data but do not themselves consume a sequence.
- A later heartbeat advertising a higher next sequence reveals a lost final
  packet. If both lines go silent without such evidence, no sequence gap can
  be inferred. Staleness needs a separate risk watchdog (not in this frozen
  guard); wire it to `kill_switch_i`. Non-stale EOS closes until reset.

- `rx_a_o` / `rx_b_o`: `received = filtered + fcs + malformed + overflow + admitted`
  (exclusive, in that priority). FCS, malformed and overflow latch only
  `line_a_warning_o` or `line_b_warning_o`. Good redundant data remains usable.
- `accepted_o` counts unique data blocks before payload selection;
  `duplicates_o` counts stale data, `after_end_o` non-stale data after EOS.
  `heartbeats_o` / `ends_o` count valid control copies. `gaps_o` counts jumps,
  `missing_o` their total size. `gap_o` / `ended_o` latch until reset.
- `ignored_o` counts unsubscribed/ignored ITCH messages before sequence taint;
  `skipped_o` counts the subset skipped by type.
  `ticks_o` counts `tick_fire_o` on the passive `tick_data_o` tap, `tx_frames_o`
  completed TX frames. Counters wrap at 32 bits except 64-bit expected/missing.
- `feed_fault_o` sticks on unrecovered gaps, book errors or new data after
  EOS. Feed fault, EOS, external kill or a halt of the trading symbol inhibit
  new orders. The frozen guard's position, mid and reject count remain exposed.

## Payloads

Native is **TickForge's own normalized format**, not an exchange protocol:
one 32-byte little-endian `TickMsg` per block, exactly `wire.py` (`<QIHBBIIII`).
Keep the embedded sequence unchanged; only Mold sequence arbitrates. Require
type 0–4, side 0/1, `0 < bid < ask` for L1, positive trade price and positive
trade/fill quantity. Supply a single instrument per native stream: the frozen
strategy and guard have one market reference and inventory.

Checked against the supplied Nasdaq TotalView-ITCH 5.0 specification, §§1.1–1.8
(revision log through April 28, 2023). All 23 types require exact body lengths;
an unknown type or wrong length rejects the entire packet. No offset changes
were needed for the original eight. Common zero-based offsets: type 0, locate
1, tracking 3, 48-bit ns since midnight 5. Order reference is at 11 for the
eight order/trade messages. Require valid time, nonzero locate for handled
events, positive order/trade quantities and prices, Price(4) ≤ 2,000,000,000.
Stock text, MPID, tracking and match IDs are not checked.

- A (36), F (40): B/S at 19, shares at 20, stock at 24, Price(4) at 32;
  F appends MPID at 36. P (44) appends match at 36; trade only. The current
  spec sends reference zero and always `B` for P. Preserve the indicator,
  **not** an inference about the aggressor.
- E (31), C (36): shares at 19, match at 23. Reduce displayed quantity;
  E trades at resting price, C at execution price (32) only if printable (31)
  is `Y`. `N` still changes the book. Aggressor is opposite the resting side.
- X (23) reduces by shares at 19, D (19) deletes. U (35) replaces in place
  using new reference at 19, shares at 27, price at 31, retaining side.
- H (25), Stock Trading Action (§1.2.2): stock at 11, state 19, reserved
  20, reason 21. Both subscribed locates start halted pending their opening
  `T`. Only `T` permits trading; `H` halted, `P` paused, `Q` quotation only
  and any other value inhibit it. Retire changes in book output order so a
  later resume cannot release earlier halted ticks. `trading_halted_o[0/1]`
  tracks the two locates. Market data continues during a halt.
- Accept and count, without applying further semantics: `S12 R39 Y20 L26
  V35 W12 K28 J35 h21 Q40 B19 I50 N20 O48`. Zero locate is legal on
  market-wide records such as S, V, W and K. This is a displayed-book
  decoder, not a tape correction, operational-halt (`h`) or circuit-breaker
  engine. Configure locates for each trading day; R does not remap them.

`LOCATE_0/1` default to 11/42. Both appear on the tap, only the first trades.
`itch_book` alternates lookup and update of `2**ORDER_BITS` live orders (16
shared by default). A registered reduction tree recomputes best prices and
exact aggregate shares from **all** live orders for that locate. Emit an L1
after each book update, zero for absent sides, without repairing locked/crossed
prices. Emit any printable trade first. Both ticks carry the same exchange time,
low 32 Mold sequence bits, locate as symbol and venue 3. Use raw $0.0001 price
units, not the adapter's lossy cent conversion; size the risk collar accordingly.

`book_errors_o[4:0]` in increasing bit order: unknown/wrong-locate/duplicate
reference, capacity, over-reduction, top quantity wider than 32 bits, sequence
taint on input. Book consistency is checked **per event after deduplication**.
Suppress the failing event and all successors until reset; earlier correct
ticks may drain, including from that packet. Replay from a known empty book.

## TX and measured latency

Default TX `02:00:00:00:00:01` → `02:00:00:00:00:02`, `192.0.2.1:19000` →
`192.0.2.2:19001`. Ethernet II / IPv4 (68 bytes, DF, TTL 64) / UDP (48 bytes)
/ big-endian u64 frame sequence starting at 1 / little-endian 32-byte
`OrderMsg`. Both checksums supplied. 82 bytes before MAC FCS, so no minimum
frame padding; 11 transfers, final keep `03`. TX holds all signals on stall.

`order_queue` bypasses when empty, otherwise buffers `2**TX_ADDR_BITS` orders
(default 64; use at least four). `order_high_water_o` excludes the serializer.
`NO_ACTION` increments `no_action_o` and never consumes a slot or TX sequence.
At 62 occupied slots, temporarily assert guard kill for new candidates, leaving
one credit for the registered guard and one for a cancel. `throttled_o` counts
pressure-killed records when no other stop was asserted. This is admission
control, not unlimited order bandwidth. It clears as the FIFO drains.

A trading stop invalidates queued active orders, including those in the guard
output register (`voided_o`), even across a short stop/resume. A frame already
launched into the serializer must finish, even with a stalled first beat.
`CANCEL_ALL` is preserved in order; no automatic cancel is synthesized. If
even cancels fill the queue, the shell must stall. A permanently blocked MAC
or unbounded cancel traffic can exhaust finite RX storage.

**Capacity.** With TX always ready the AXI ceiling is one order per 11 clocks,
or `f/11` (nominal 14.20 / 29.30 million/s at 156.25 / 322.265625 MHz, not
routed measurements). A real 10 Gb/s link including FCS, preamble and IFG is
at most `10^10 / (8 × (82+4+8+12))` ≈ 11.79 million/s. The frozen limiter uses
**message timestamps** (64 active orders per 1,000 ns), not elapsed MAC cycles.

For `k=1,2,4,8,42` untagged native blocks, RX takes `ceil((62+34k)/8)` =
12, 17, 25, 42, 187 beats. One order per block demands 0.92, 1.29, 1.76, 2.10,
2.47 times AXI capacity. In the back-to-back tests, 5 ns timestamp spacing
admits at most 64/200 in steady state: high-water marks 0, 15, 28, 35, 45
with **zero pressure rejects**. At 10 ns (64/100), `k≥4` overloads TX. At
2,000 ns the limiter never binds; the 3,999–4,032 tick probe required 0, 847,
1,665, 2,030, 2,349 pressure rejections respectively. All 15 runs saw zero
RX overflow, feed faults and on-wire no-actions.

Verilator 5.054, primed strategy, one triggering block, empty queues, no
bubbles, TX ready. Edge differences to the first accepted TX beat, unchanged
from before the bounded wait and bypass queue:

- Native 96 bytes: **18 cycles from first RX, 7 from last**. VLAN 100: **19 / 7**.
- ITCH A 100 bytes: **25 / 13**. VLAN 104: **25 / 13**.

After last RX: commit +1, prefetch +2, merge +3, native shell input +4,
strategy/guard +6, TX +7. ITCH adds lookup, update and four tree cycles.
Waiting for FCS costs the remaining packet beats plus the commit edge:
no further beats after a single complete native block, but 175 more after
block one of 42 untagged. These are simulation cycles, not routed timing.

## Reproduction and limits

From the repo root run `python -m pytest -s tests/test_net_datapath.py` with
Verilator and a C++17 compiler. `reference.py` parses bytes and sums a Python
dictionary book; `scoreboard.py` predicts clocks, risk, stalls and counters
from stimulus alone. Native seeds 20261220–22: 65,849 frames, 73,677 ticks,
10,526 TX frames. ITCH seed 503: 986 frames, 4,688 messages, 5,615 ticks,
1,853 TX frames. Seeds 7001/7002 add random bytes and bit flips. All 15
mutants linted, compiled and produced observable mismatches, including early
reservation failure followed by space at `tlast`, EOS racing a guard decision
and a lone B warning. Finite simulation is not formal proof or feed certification.

`net_async_fifo.sv` is separate, for **stallable** streams only. Use common
`arst_n` to flush both domains, not unilateral reset. Registered Gray pointers
cross two synchronizer stages; depth is `2**ADDR_BITS`, `ADDR_BITS >= 2`.
At integration constrain Gray source Q → first synchronizer D in both directions
with datapath max delay and bus skew no greater than the faster clock period;
do not mask those paths with broad clock-group exceptions. Run CDC and timing
reports. Four clock-ratio simulations do not model metastability.

Vivado 2022.2 OOC: from a build directory run
`vivado -mode batch -source /path/to/hardware/net/ooc_synth.tcl -tclargs 322.265625`, then repeat with
`156.25`. Separate XDCs target `xcu50-fsvh2104-2-e`; routed checkpoint and
timing, utilization, route and power reports go to `reports_<MHz>`. **This
top has not been routed.** The [v2 path](NET_DATAPATH_V2.md#place-and-route), which
shares the receivers, merge, book and transmitter, meets 156.25 MHz on a U50.

At 322.265625 MHz inspect the 64-bit sequence/arrival comparisons through the
deadline selector and missing-count addition, the 512-bit RX alignment mux
and UDP accumulation, the order CAM match/mux and quantity update, the
registered BBO reductions, and the TX-ready → FIFO → guard → strategy stall
chain. Also check the frozen timestamp-window arithmetic and wide FIFO bypass.
These are expected timing risks, not measured critical paths.
