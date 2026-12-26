"""Offline, opt-in condition sweep. Run from repo root with
python -m tests.net_v2_condition_sweep --scratch <build directory>.

Each @term@ is independently forced false/true (all zeros/ones for masks)
at exactly that syntactic occurrence, across its generated lanes. Compile
selector instrumentation ONLY in temporary copies. No selector in production.
Compare the unmutated trace first and count only functional discrepancies,
never compiler/runner failures or differences on don't-care bus lanes.
"""

import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from tests import test_net_datapath as v1
from tests import test_net_datapath_v2 as tb


# Context anchors fail on drift rather than silently losing mutation sites.
# Identical occurrences (e.g. the three priority ladders) get distinct IDs.
TERMS = {
    "net_snoop_v2": """
if (@venue == VENUE_IDS[i]@)
invalidating_o = @pending@ | {LANES{@gap_event_i@}}
(@time_fault_i@ ? '0 : @missed_while_unlocked@)
notifications = @invalidating_o@ | (@halted_i@ & @~previous_halt@)
{LANES{@book_fault_i@ && @!previous_book_fault@}}
eligible_alarm = |(@notifications@ & @alarm_mask_q@)
@notifications@ & @alarm_mask_q@ : @notifications@;
is_market = @md_type == MSG_BOOK_SNAPSHOT_L1@ || @md_type == MSG_BOOK_DELTA@ || @md_type == MSG_TRADE@;
valid_host = (@host_type == MSG_FILL_REPORT@ || @host_type == MSG_ORDER_DONE@)
@tick_side(exec_i) <= SIDE_ASK@ && @tick_bid_qty(exec_i) != 0@;
partial_book = @itch_i@ && @md_partial_i@
if (@host_lane == symbol_t'(i+1)@)
host_new = @!seen_host[i]@ || (@step != 0@ && @!step[31]@)
if (@md_lane == symbol_t'(i+1)@)
market_enabled = @!halted_i[i]@ && !(@partial_book@ && @mid_i[i] == 0@)
if (@poison[i]@)
eligible_md = @market_enabled@ && @is_market@ && @!gap_event_i@ && @!book_fault_i@ && @!time_fault_i@
want_md = @|notifications@ || (@md_valid_i@ && @eligible_md@)
if (@exec_valid_i@) grant
if (@retire_valid_i@) grant
if (@want_md@) grant
exec_ready_o = @rst_n@ && @grant == EXTERNAL@
md_ready_o = @rst_n@ && (@!eligible_md@ || (@grant == MARKET@ && @!(|notifications)@))
both = @order_action(retire_i) == ACT_QUOTE_BOTH@
ask = @order_action(retire_i) == ACT_NEW_ASK@ || @second_leg_q@
retire_ready_o = @rst_n@ && @grant == LOCAL@ && (@!both@ || @second_leg_q@)
if (@valid_host@ && @host_new@)
= @ask@ ?
if (@|notifications@)
if (@retire_lane == symbol_t'(i+1)@) retire_serial
strategy_fire_o = (@source_o == MARKET@ && @!partial_book@)
(@source_o == EXTERNAL@ && @host_type == MSG_FILL_REPORT@)
if (@!rst_n@)
pending <= @notifications@ & ~(@grant == MARKET@ ? @poison@ : '0)
if (@!(|notifications)@)
if (@grant == MARKET@) alarm_mask_q
if (@md_valid_i@ && @md_ready_o@ && @!eligible_md@)
if (@source_o == IDLE@)
second_leg_q <= @both@ && @!second_leg_q@
if (@!time_fault_i@)
if (@md_valid_i@ && @is_market@ && @md_lane == symbol_t'(i+1)@ && @mid_i[i] != 0@)
if (@lane == symbol_t'(i+1)@ && @source_o == EXTERNAL@)
if (@lane == symbol_t'(i+1)@ && (@source_o == EXTERNAL@ || @source_o == LOCAL@))
""",
    "net_strategy_v2": """
select_tick = @tick_fire_i@ && @tick_symbol(tick_i) == LANE@
accepted[i] = @!select_tick@ || @core_ready@
mismatch[i] = @valid[i]@ && @order_symbol(orders[i]) != LANE@
if (@valid[i]@) incoming
conflict = @|(valid & (valid - 1'b1))@ || @|mismatch@ || @!(&accepted)@
have = @|valid@ && @!conflict@
cancel = @have@ && @order_action(incoming) == ACT_CANCEL_ALL@
waiting = @|queued_q@
push = @cancel@ && !(|(@valid@ & @queued_q@))
pop = @waiting@ && @ready_i@
dequeue[i] = @pop@ && @order_symbol(cancels[rd_q]) == 16'(i+1)@
active_offer = @have@ && @!cancel@ && @!waiting@ && @!pressure_i@ && @slot_free_i@ && @!auto_due_i@
valid_o = @waiting@ || @active_offer@
candidate_o = @waiting@ ?
if (@!rst_n@)
if (@conflict@ || (@active_offer@ && @!ready_i@))
queued_q <= (@queued_q@ & @~dequeue@) | (@push@ ? @valid@ : '0)
if (@pop@) rd_q <= @rd_q == IW'(LANES-1)@ ?
if (@push@) begin
wr_q <= @wr_q == IW'(LANES-1)@ ?
else if (@cancel@)
if (@have@ && @!cancel@ && @!active_offer@)
if (@pressure_i@)
""",
    "order_queue": """
empty = @used_q == 0@
full = @used_q == count_t'(DEPTH)@
pressure_o = @used_q >= count_t'(DEPTH - 2)@
no_action = @order_action(order_i) == ACT_NO_ACTION@
owner[i] = @order_symbol(order_i) == 16'(i+1)@
stopped = @stop_i@ || |(@lane_stop_i@ & @owner@) || @stopped_while_held_q@
block_bypass = @stopped@ && @order_action(order_i) != ACT_CANCEL_ALL@
void_input = @!TRACK_RESERVATIONS@ && @valid_i@ && @!no_action@ && @block_bypass@
void_head = @!empty@ && (@!live_q[rd_q]@ || @stop_i@ || |(@owners[rd_q]@ & @lane_stop_i@))
@order_action(mem[rd_q]) != ACT_CANCEL_ALL@;
offer = @valid_i@ && @!no_action@ && @!void_input@
launch_data_o = @empty@ ?
dead_head = @!empty@ && @!live_q[rd_q]@
retire_valid_o = @TRACK_RESERVATIONS@ && @dead_head@
launch_o = @launch_ready_i@ && (@empty@ ? @offer@ && @!block_bypass@ : @!void_head@)
pop = @!empty@ && (@void_head@ ? (@!TRACK_RESERVATIONS@ || @retire_ready_i@) : @launch_ready_i@)
ready_o = @!offer@ || @!full@ || (@!TRACK_RESERVATIONS@ && @pop@)
push = @offer@ && @ready_o@ && !(@empty@ && @launch_o@)
if (@!rst_n@)
stopped_while_held_q <= @TRACK_RESERVATIONS@ && @valid_i@ && @!ready_o@ && @stopped@
if (@32'(used_next) > high_water_o@)
if (@push@) begin
if (@pop@) rd_q
if (@stop_i@ || |(@owners[i]@ & @lane_stop_i@))
if (@push@) live_q[wr_q] <= @!stopped@
32'(@void_head@ && @pop@)
if (@!valid_i@ || @ready_o@) pressure_check_q <= @!TRACK_RESERVATIONS@ && @pressure_o@ && @!stop_i@
if (@valid_i@ && @no_action@)
if (@pressure_check_q@ && @order_i[120+RISK_BIT_KILL_SWITCH]@)
""",
    tb.TOP: """
clock_valid = @time_synced_i@ && (@!itch_q@ || @now_ns_i < 64'd86400000000000@)
clock_bad = @!clock_valid@ || @now_ns_i < time_high@
guard_time <= @clock_valid@ ?
time_high_q <= @clock_bad@ ?
if (@!rst_n@)
.valid_i(@msg_valid@ && @itch_q@)
trading_halted_o = @itch_q@ ?
msg_ready = @itch_q@ ?
book_fault = @itch_q@ && (@merge_fault@ || @|book_errors_o@)
.md_i(@itch_q@ ? book_tick : body[255:0]), .md_valid_i(@itch_q@ ?
auto_debt[i] = @|hw_cancel_pending_o[i]@
.slot_free_i(@!checked_valid_o@ || @checked_ready_o@), .auto_due_i(@|auto_debt@)
global_stop = @kill_switch_i@ || @ended_o@ || @time_fault_o@ || @strategy_fault_o@
stop_lanes = @hw_feed_fault_o@ | @hw_loss_latched_o@ | @trading_halted_o@ |
@invalidating@ | {N{@book_fault@}};
.snoop_tick_fire(@|snoop_source_o@)
if (@order_symbol(queue_head) == 16'(i+1)@)
""",
}


def instrument(directory):
    sites = {}
    for module, patterns in TERMS.items():
        path = directory / (module + ".sv")
        text = path.read_text()
        locations = {}
        for pattern in patterns.strip().splitlines():
            matches = list(re.finditer(re.escape(pattern.replace("@", "")), text))
            if not matches:
                raise ValueError(f"missing {module}: {pattern}")
            for match in matches:
                for j, term in enumerate(re.finditer(r"@([^@]+)@", pattern)):
                    start = match.start() + term.start() - 2*j
                    assert start not in locations
                    locations[start] = term[1]
        for start, term in sorted(locations.items(), reverse=True):
            assert text[start:start+len(term)] == term
            number = len(sites)+1
            line = text.count("\n", 0, start) + 1
            sites[number] = f"{module}:{line} {term}"
            # Unsized single-bit fill preserves both scalar and mask widths.
            expr = f"((tf_poke == {number}) ? '0 : (tf_poke == {number+1}) ? '1 : ({term}))"
            text = text[:start] + expr + text[start+len(term):]
            sites[number+1] = sites[number]
        slot = text.index("\n);") + 3
        selector = '\n    int unsigned tf_poke;\n    initial if (!$value$plusargs("poke=%d", tf_poke)) tf_poke = 0;\n'
        path.write_text(text[:slot] + selector + text[slot:])
    return sites


def cases():
    yield "private", tb.private_case()
    yield "contention", tb.contention_case()
    yield "itch", tb.itch_case()
    yield "debt", tb.debt_case()
    yield "alarms", tb.alarm_storm()
    yield "halt", tb.halt_case()
    yield "loss", tb.lane_loss_case()
    yield "relock", tb.relock_case()
    yield "selective_relock", tb.selective_relock()
    yield "epoch_native", tb.native_epoch()
    yield "alarm_wrap", tb.alarm_wrap()
    yield "terminal_pipeline", tb.book_error_in_pipeline()
    yield "transport", tb.itch_transport_gap()
    yield "stale", tb.stale_case()
    yield "gap", tb.gap_case()
    for mode in ("unlocked", "epoch", "rollback"):
        yield mode, tb.time_case(mode)
    yield "short", tb.short_stop()
    yield "held", tb.short_stop(True)
    yield "held_without_stop", tb.held_without_stop()
    yield "refilled", tb.refilled_while_retiring()
    yield "one_sided", tb.one_sided_case()
    yield "empty_kill", tb.bypass_stop(False)
    yield "empty_stale", tb.bypass_stop(True)
    yield "warm_reset", tb.reset_pair()[1]
    yield "cancel_ring", tb.cancel_ring()
    yield "unequal", tb.unequal_case()
    for marker in (50001, 50002, 50003, 50006):
        yield f"strategy{marker}", tb.strategy_violation(marker)
    for cause in ("book", "invalidation", "halt"):
        yield f"head_{cause}", tb.head_race(cause)
    for mode, cause in ((False, "gap"), (True, "gap"), (True, "eos"), (True, "invalidation")):
        yield f"{mode}_{cause}", tb.stop_episode(72101, mode, cause, False)[0]
    yield "native_random", tb.random_traffic(61232, False)
    yield "itch_random", tb.random_traffic(55011, True)


def legacy(directory, net, sites, survivors):
    """Exercise the v1-only logic in the shared FIFO. V1 emits only valid
    handshakes and counters; compare those bytes to its checked baseline."""
    queue = {i for i in survivors if sites[i].startswith("order_queue:")}
    if not queue:
        return
    exe = v1.build(directory / "legacy", net)
    isolated = v1.Stimulus()
    isolated.put(v1.frame(0, 1, [v1.native(1)]))
    p = isolated.put(v1.frame(0, 2, [v1.native(2)]))
    # A final audit record clears v1's otherwise retained idle payload.
    # Check a spurious send during a bubble by bytes, not a drain timeout.
    bubble = v1.Stimulus()
    bubble.put(v1.frame(0, 1, [v1.native(1), v1.native(2)]))
    bubble.now += 40
    final = bubble.put(v1.frame(0, 3, [v1.native(3)]))
    overload = v1.burst(42, spacing_ns=2000, limit=500)
    # 40 queued from the first packet plus 22 pushes from the second.
    # A concurrent external kill must not count as a pressure refusal.
    pressure_edge = overload.inputs[1].last + 28
    for case, options in [(bubble, dict(kill=[final.last+5])), (isolated, dict(kill=[p.last+6])), (overload, {}),
                          (overload, dict(kill=[pressure_edge], hold_until=overload.now)),
                          (overload, dict(kill=range(650, 700), seed=37)),
                          (v1.burst(4, limit=230), dict(kill=range(20, 70)))]:
        wave, ctl = case.encode(**options)
        v1.compare(v1.run(exe, wave), v1.predict(case.inputs, ctl))
        baseline = subprocess.check_output([exe], input=wave, timeout=30)
        for i in sorted(queue & survivors):
            if subprocess.check_output([exe, f"+poke={i}"], input=wave, timeout=30) != baseline:
                survivors.remove(i)


def run(directory, selected):
    net = directory / "net"
    shutil.copytree(tb.NET, net)
    sites = instrument(net)
    survivors = set(selected or sites)
    total = len(survivors)
    binaries = {}
    for label, s in cases():
        limits = tb.three_lanes() if label == "cancel_ring" else tb.LIMITS
        mode = (s.stub, s.saturate, limits)
        if mode not in binaries:
            binaries[mode] = tb.build(directory / f"obj{len(binaries)}", net, stub=s.stub,
                                      saturate=s.saturate, limits=limits)
        exe = binaries[mode]
        wave, edges, counts, waits = tb.stimulus(s, limits=limits)
        prefix = tb.stimulus(tb.reset_pair()[0])[0] if label == "warm_reset" else b""
        skip = (len(prefix)//64-4)*(tb.HEADER.size+tb.LANE.size*limits.num_instruments) if prefix else 0

        def simulate(index):
            return subprocess.run([exe, f"+poke={index}"], input=prefix+wave, capture_output=True,
                                  timeout=30, check=True).stdout

        def score(result):
            if prefix:
                tb.audit(result, 0, prefix, limits.num_instruments, False)
            tb.score_trace(result, wave, edges, counts, waits, limits, s.itch, skip)

        baseline = simulate(0)
        score(baseline)
        for index in sorted(survivors):
            result = simulate(index)
            if result != baseline:
                try:
                    score(result)
                except AssertionError:
                    survivors.remove(index)
        print(label, "remaining", len(survivors), flush=True)
    print("v2-only survivors:", *sorted(survivors), flush=True)
    legacy(directory, net, sites, survivors)
    print(f"{len(sites)//2} condition terms; {total-len(survivors)}/{total} detected")
    for i in sorted(survivors):
        print(f"survived {i:3d} stuck-{(i-1)%2} {sites[i]}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--only", nargs="+", type=int, help="rerun a subset of printed indices")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="net_sweep_", dir=args.scratch) as d:
        run(Path(d), args.only)
