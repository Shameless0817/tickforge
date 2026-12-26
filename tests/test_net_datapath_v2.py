"""Ethernet to Ethernet, trusted reports, and an independent reservation audit."""

from __future__ import annotations

import heapq
import random
import shutil
import struct
import subprocess
from collections import Counter
from dataclasses import fields, replace
from pathlib import Path

import pytest

from hardware.net.reference import decode_tx, frame
from hardware.net.scoreboard import GAP_WAIT
from hardware.net.scoreboard_v2 import COUNTERS, HOST, INVALIDATE, LOCAL, MARKET, VENUES, Model
from tests.test_net_datapath import Stimulus, msg, trading
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL, ACT_NEW_ASK, ACT_NEW_BID, ACT_QUOTE_BOTH,
    MSG_BOOK_SNAPSHOT_L1, MSG_FILL_REPORT, MSG_ORDER_DONE, MSG_TRADE,
    OrderMsg, TickMsg, encode_fill_fee,
)
from tickforge.risk.guard import verify_frozen_contract
from tickforge.risk.guard_v2 import RiskLimitsV2, verify_frozen_contract_v2

ROOT = Path(__file__).resolve().parents[1]
HW = ROOT / "hardware"
NET = HW / "net"
FROZEN = HW / "frozen_v2"
LIMITS = RiskLimitsV2.from_yaml(ROOT / "configs/risk_limits_v2.yaml")
FATAL_LIMITS = replace(LIMITS, max_order_qty=2_000_000_000, max_net_pos=2_147_483_647)
TOP = "tickforge_net_top_v2"
MODULES = "net_pkg mold_rx line_merge itch_book net_snoop_v2 net_strategy_v2 order_queue order_tx".split()
BASE = 1_000_000_000
ZERO = bytes(32)
HEADER = struct.Struct("<10B32s32s32sQ12BI")
LANE = struct.Struct("<iIIIqIQI")
SUMMARY = struct.Struct("<12I2Q22I")


def build(path, net=NET, *, maker=False, limits=LIMITS, stub=False, saturate=False):
    verify_frozen_contract(HW / "frozen")
    verify_frozen_contract_v2(FROZEN)
    strat = "ofi_mm_v0" if maker else "autopilot_crypto_v3"
    core = HW / "sim/net_v2_stub/strategy_core.sv" if stub else HW / "strategies" / strat / "rtl/strategy_core.sv"
    args = [
        "-Wall", "--top-module", TOP,
        *(f"-G{k}={v}" for k, v in limits.rtl_parameters().items()),
        FROZEN / "tickforge_wire_pkg.sv", FROZEN / "hard_risk_guard_v2.sv",
        core,
        *([HW / "sim/net_v2_stub/saturate_guard.sv"] if saturate else []),
        *(net / f"{m}.sv" for m in [*MODULES, TOP]),
    ]
    lint = subprocess.run(["verilator", "--lint-only", *args], capture_output=True, text=True, timeout=30)
    assert lint.returncode == 0, lint.stderr
    proc = subprocess.run([
        "verilator", "--cc", "--exe", "--build", "-j", "4", "-CFLAGS",
        f"-std=c++17 -DTF_LANES={limits.num_instruments}", "--Mdir", path, *args,
        HW / "sim/tb_net_v2.cpp",
    ], capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    return path / f"V{TOP}"


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    return build(tmp_path_factory.mktemp("net_v2"))


@pytest.fixture(scope="module")
def stub(tmp_path_factory):
    return build(tmp_path_factory.mktemp("quote"), stub=True)


@pytest.fixture(scope="module")
def saturated(tmp_path_factory):
    return build(tmp_path_factory.mktemp("saturation"), stub=True, saturate=True)


@pytest.fixture(scope="module")
def saturation_limits(tmp_path_factory):
    return {clamp: build(tmp_path_factory.mktemp("wide"), stub=True, saturate=clamp, limits=FATAL_LIMITS)
            for clamp in (False, True)}


def l1(px, venue=11, ts=BASE, seq=555):
    # Deliberately non-contiguous and reused public serials.
    return TickMsg(ts, seq, venue, MSG_BOOK_SNAPSHOT_L1, bid_px=px, ask_px=px+4,
                   bid_qty=25, ask_qty=25).pack()


def report(seq, qty, *, venue=11, side=0, px=10003, fee=0, done=False):
    return TickMsg(BASE, seq, venue, MSG_ORDER_DONE if done else MSG_FILL_REPORT, side=side,
                   bid_qty=qty, bid_px=px, ask_px=encode_fill_fee(fee))


def legs(o):
    if o.action in (ACT_NEW_BID, ACT_QUOTE_BOTH):
        yield 0, o.bid_qty, o.bid_px
    if o.action in (ACT_NEW_ASK, ACT_QUOTE_BOTH):
        yield 1, o.ask_qty, o.ask_px


class Traffic(Stimulus):
    def __init__(self, *, itch=False, stub=False, saturate=False):
        super().__init__(itch=itch)
        self.stub, self.saturate = stub, saturate
        self.next_seq = 1
        self.exec = []
        self.pause, self.kill, self.unsynced = set(), set(), set()
        self.time_steps, self.clear = {}, {}
        self.seed = None
        self.drain = 1050

    def send(self, blocks, *, line=0, vlan=False, **kw):
        pkt = self.put(frame(line, self.next_seq, blocks, vlan=vlan), line, **kw)
        self.next_seq += len(blocks)
        return pkt


def stimulus(s, *, maker=False, limits=LIMITS):
    """Host holds valid/data until a predicted handshake; check each against RTL."""
    model = Model(s.inputs, s.itch, limits, maker=maker, stub=s.stub, saturate=s.saturate)
    raw, ctl = s.encode(kill=s.kill)
    n = s.now + s.drain
    assert n <= len(ctl)
    wave = bytearray(64*n)
    expected = {}
    offset = 0
    reports = [(at, i, r) for i, (at, r) in enumerate(s.exec)]
    heapq.heapify(reports)
    sent = len(reports)
    offer = None
    waits = []
    rng = random.Random(s.seed)
    serial = Counter()
    next_report = Counter()
    clock = BASE, True
    for t in range(n):
        wave[64*t:64*t+21] = raw[21*t:21*t+21]
        if t in s.pause:
            ctl[t] &= ~2
            wave[64*t+20] = ctl[t]
        if offer is None and reports and reports[0][0] <= t:
            offer = heapq.heappop(reports)[2]
            began = t
        offset += s.time_steps.get(t, 0)
        now, synced, clear = BASE + 4*t + offset, t not in s.unsynced, s.clear.get(t, 0)
        struct.pack_into("<BBxQ32s", wave, 64*t+21, int(synced) | (2 if offer else 0), clear,
                         now, offer.pack() if offer else ZERO)
        seen, clock = clock, (now, synced)  # the design registers its clock inputs once
        if not ctl[t] & 1:
            continue
        e = model.step(t, ctl[t], *seen, clear, offer)
        expected[t] = e
        if e.exec_ready:
            assert offer and t - began <= 2
            waits.append(t - began)
            offer = None
        # The simulated gateway may retire only lots on a completed wire
        # frame. No report is generated from an admission or local discard.
        if s.seed is not None and (o := model.completed):
            v = o.symbol_id
            for side, qty, px in legs(o):
                filled = rng.randint(0, qty)
                for amount, done in ((filled, False), (qty-filled, True)):
                    if not amount:
                        continue
                    serial[v] += 1
                    r = report((0xFFFFFFF0 + serial[v]) & 0xFFFFFFFF, amount, venue=v, side=side,
                               px=px, fee=rng.randint(-9, 19), done=done)
                    next_report[v] = max(next_report[v], t + rng.randint(1, 35))
                    heapq.heappush(reports, (next_report[v], sent, r))
                    sent += 1
    assert len(waits) == sent and not reports and not offer
    assert not any(model.feed.lines) and not model.feed.merged and not any(model.feed.tree)
    assert not model.orders and not model.remaining and not model.guard.output and not model.cancels
    assert not model.notify and not any(x.pending_cancels for x in model.guard.instruments)
    return bytes(wave), expected, model.stats, waits


class Mismatch(AssertionError):
    pass


def check(t, what, got, expected):
    if got != expected:
        raise Mismatch(f"edge {t} {what}: {got} != {expected}")


class Ledger:
    """Only actual DUT handshakes and decoded bytes. No HardRiskGuardV2 here."""

    def __init__(self):
        self.pending = {}
        self.live, self.open, self.net = Counter(), Counter(), Counter()
        self.issued = self.local = self.on_wire = 0
        self.held = self.inflight = None
        self.frames, self.retirements = [], []
        self.bytes = bytearray()
        self.stalled = None
        self.admitted_at, self.queued = {}, set()
        self.last_stop, self.previous = {}, Counter()
        self.stops = []
        self.began, self.widths = {}, {}
        self.last_gaps = 0
        self.gap_edges, self.alarms = [], []

    def stop_invariant(self, t, h, ctl, n):
        """No stale authorization can start a frame. Never consult the model,
        stop_lanes, global_stop, queue live bits or a proposed next state.
        A registered guard result first seen at t was admitted at t-1.
        """
        loss, gap, stale, feed, fatal, halt, time, strategy, eos, book, invalidating, _, gaps = h[14:]
        all_lanes = (1 << n) - 1
        causes = dict(loss=loss, gap=gap, stale=stale, fatal=fatal, halt=halt,
                      invalidation=all_lanes if gaps != self.last_gaps else invalidating,
                      kill=all_lanes if ctl & 4 else 0, time=all_lanes if time else 0,
                      strategy=all_lanes if strategy else 0, eos=all_lanes if eos else 0,
                      book=all_lanes if book else 0)
        if gaps != self.last_gaps:
            self.gap_edges.append(t)
        self.last_gaps = gaps
        blocked = feed
        for cause, mask in causes.items():
            blocked |= mask
            rise = mask & ~self.previous[cause]
            changed = mask ^ self.previous[cause]
            while changed:
                bit = changed & -changed
                if bit & mask:
                    self.began[cause, bit] = t
                else:
                    start = self.began.pop((cause, bit))
                    self.widths[cause, start, bit] = t-start
                changed ^= bit
            self.previous[cause] = mask
            if rise:
                # Measure the state *entering* the edge. Count only active
                # legs already queued for a newly affected instrument.
                queued = any((rise >> (i-1)) & 1 for i, _, _ in self.queued)
                held = False
                if h[2] and not h[3]:
                    o = OrderMsg.unpack(h[11])
                    held = bool(list(legs(o)) and (rise >> (o.symbol_id-1)) & 1)
                self.stops.append((cause, t, queued, held, bool(h[6] and not ctl & 2),
                                   bool(h[6] and h[8] and ctl & 2)))
        for i in range(1, n+1):
            if blocked & (1 << (i-1)):
                self.last_stop[i] = t
        # launch hands off to the serializer on this edge. The corresponding
        # first valid must be offered on the next cycle, ready or not. A stop
        # while that offer is stalled cannot retract or reclassify it.
        check(t, "serializer commitment", bool(h[6]), self.inflight is not None)
        if h[5]:
            o = OrderMsg.unpack(h[12])
            if o.action != ACT_CANCEL_ALL:
                check(t, "mapped active launch", o.symbol_id in VENUES[:n], True)
                i = VENUES.index(o.symbol_id) + 1
                for side, _, _ in legs(o):
                    tag = (i, o.seq_num, side)
                    when = self.admitted_at.get(tag, -1)
                    stop = self.last_stop.get(i, -1)
                    if when <= stop:
                        raise Mismatch(f"edge {t} stopped order {tag}: admission {when}, last stop {stop}")

    def observe(self, t, header, lanes, ctl, itch):
        ready = ctl & 2
        _, source, valid, taken, auto, launch, tv, keep, last, user, sn, checked, issued, data = header[:14]
        if self.held:
            check(t, "guard stalled", (valid, checked, auto), (1, *self.held))
        elif valid:
            # First observation of the registered result of the previous
            # edge. Never count an approved but backpressured beat twice.
            o = OrderMsg.unpack(checked)
            for side, qty, _ in legs(o):
                tag = (o.symbol_id, o.seq_num, side)
                check(t, "duplicate reservation", tag in self.pending, False)
                self.pending[tag] = qty
                self.admitted_at[tag] = t-1
                self.open[o.symbol_id, side] += qty
                self.issued += 1
        self.stop_invariant(t, header, ctl, len(lanes))
        if valid and taken:
            o = OrderMsg.unpack(checked)
            self.queued.update((o.symbol_id, o.seq_num, side) for side, *_ in legs(o))
        delivered = header[25]
        tick = TickMsg.unpack(sn)
        if source == INVALIDATE:
            self.alarms.append((t, tick.symbol_id))
        partial = itch and tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and not 0 < tick.bid_px < tick.ask_px
        check(t, "strategy input", delivered, int((source == HOST and tick.msg_type == MSG_FILL_REPORT)
                                                  or (source == MARKET and not partial)))
        self.held = (checked, auto) if valid and not taken else None
        for i, values in enumerate(lanes, 1):
            check(t, f"ledger lane {i}", values[:3], (self.net[i], self.open[i, 0], self.open[i, 1]))
        if source in (HOST, LOCAL):
            r = TickMsg.unpack(sn)
            k = r.symbol_id, r.side
            if source == LOCAL:
                tag = r.symbol_id, r.ask_qty, r.side
                check(t, "local release", (r.msg_type, self.pending.pop(tag, None)), (6, r.bid_qty))
                self.queued.discard(tag)
                self.admitted_at.pop(tag)
                self.local += 1
                self.retirements.append((t, tag))
            else:
                check(t, "private report exceeds completed wire lots", self.live[k] >= r.bid_qty, True)
                self.live[k] -= r.bid_qty
                if r.msg_type == MSG_FILL_REPORT:
                    self.net[r.symbol_id] += (-1 if r.side else 1)*r.bid_qty
            self.open[k] -= r.bid_qty
        if self.stalled:
            check(t, "TX stalled", (tv, keep, last, user, data), self.stalled)
        self.stalled = (tv, keep, last, user, data) if tv and not ready else None
        if tv and ready:
            if not self.bytes:
                self.first = t
            self.bytes.extend(data.to_bytes(8, "little")[:keep.bit_count()])
            if last:
                seq, o = decode_tx(bytes(self.bytes))
                check(t, "wire order", (seq, o), (len(self.frames)+1, self.inflight))
                check(t, "on-wire NO_ACTION", o.action == 0, False)
                for side, qty, _ in legs(o):
                    self.live[VENUES.index(o.symbol_id)+1, side] += qty
                    self.on_wire += 1
                self.frames.append((self.first, t, o))
                self.inflight = None
                self.bytes.clear()
        if launch:
            check(t, "double launch", self.inflight, None)
            self.inflight = o = OrderMsg.unpack(issued)
            check(t, "launch symbol", o.symbol_id in VENUES[:len(lanes)], True)
            lane = VENUES.index(o.symbol_id) + 1
            for side, qty, _ in legs(o):
                # Irrevocable even before a stalled first beat. A subsequent
                # local DONE with this tag will now fail the pending lookup.
                tag = (lane, o.seq_num, side)
                check(t, "launch reservation", self.pending.pop(tag, None), qty)
                self.queued.discard(tag)
                self.admitted_at.pop(tag)

    def finish(self):
        check("end", "ledger drain", bool(self.pending or self.queued or self.held or self.inflight or self.bytes), False)
        check("end", "leg partition", (self.issued, self.open), (self.on_wire + self.local, self.live))


def audit(result, offset, wave, n, itch):
    """First pass: only observed taps and applied stimulus, including reset prefixes."""
    ledger = Ledger()
    for t in range(len(wave)//64):
        ctl = wave[64*t+20]
        if not ctl & 1:
            continue
        h = HEADER.unpack_from(result, offset)
        offset += HEADER.size
        lanes = tuple(LANE.unpack_from(result, offset + i*LANE.size) for i in range(n))
        offset += LANE.size * n
        ledger.observe(t, h, lanes, ctl, itch)
    ledger.finish()
    return ledger


def verify(exe, s, *, maker=False, limits=LIMITS, after_reset_from=None):
    wave, expected, counts, waits = stimulus(s, maker=maker, limits=limits)
    prefix, skip = b"", 0
    if after_reset_from is not None:
        prefix, earlier, _, _ = stimulus(after_reset_from, maker=maker, limits=limits)
        skip = len(earlier) * (HEADER.size + LANE.size * limits.num_instruments)
    proc = subprocess.run([exe], input=prefix + wave, capture_output=True, timeout=90)
    assert proc.returncode == 0, proc.stderr.decode()
    result, offset = proc.stdout, skip
    if prefix:
        audit(result, 0, prefix, limits.num_instruments, after_reset_from.itch)
    return score_trace(result, wave, expected, counts, waits, limits, s.itch, offset)


def score_trace(result, wave, expected, counts, waits, limits, itch, offset=0):
    """Shared by pytest and the compiled condition sweep. Audit before model comparison."""
    ledger = audit(result, offset, wave, limits.num_instruments, itch)
    for t, e in expected.items():
        h = HEADER.unpack_from(result, offset)
        offset += HEADER.size
        lanes = tuple(LANE.unpack_from(result, offset + i*LANE.size) for i in range(limits.num_instruments))
        offset += LANE.size * len(lanes)
        check(t, "ready/source", h[:2], (int(e.exec_ready), e.source))
        check(t, "snoop", h[10], e.tick.pack() if e.tick else ZERO)
        check(t, "guard handshake", h[2:5], (int(e.checked is not None), int(e.ready), int(e.automatic)))
        check(t, "guard result", h[11], e.checked.pack() if e.checked else ZERO)
        check(t, "launch", (h[5], h[12]), (int(e.launch is not None), e.launch.pack() if e.launch else ZERO))
        check(t, "TX valid", h[6], int(e.remaining > 0))
        if e.remaining:
            check(t, "TX framing", h[7:10], (3 if e.remaining == 1 else 255, int(e.remaining == 1), 0))
        check(t, "flags", h[14:22], e.flags)
        check(t, "risk registers", lanes, e.lanes)
    stats = dict(zip(COUNTERS, SUMMARY.unpack(result[offset:]), strict=True))
    for label, value in stats.items():
        check("end", label, value, counts[label])
    return ledger, expected, stats, waits


def short_stop(held=False):
    s = Traffic(stub=True, saturate=held)
    p = s.send([l1(10000+i) for i in range(12 if held else 4)])
    s.pause.update(range(4, p.last+80))
    s.kill.add(p.last + (16 if held else 8))
    return s


def test_stop_during_held_approval(saturated):
    # Simulation-only bind removes pressure headroom, not the frozen guard.
    # Even with all eight slots full, an actual approved beat must stay held
    # and poisoned through a one-edge kill. Its push is after deassertion.
    s = short_stop(True)
    ledger, edges, st, _ = verify(saturated, s)
    t = min(s.kill)
    assert ("kill", t, True, True, True, False) in ledger.stops
    assert st["high_water"] == 8 and not edges[t-1].ready and not edges[t].ready
    # Marked on t, bid leg released on t+1, ask leg on t+2: the slot is free on t+3.
    pushed = next(k for k in range(t+1, t+20) if edges[k].ready)
    assert pushed == t+3 and all(edges[k].checked == edges[t].checked for k in range(t, pushed+1))
    assert ledger.on_wire == 2 and st["voided"] == 9 and st["local_done"] == 18
    assert all(o.action == ACT_CANCEL_ALL for *_, o in ledger.frames[1:])


def held_without_stop():
    s = short_stop(True)
    s.kill.clear()
    return s


def refilled_while_retiring():
    """The held beat refills the queue, so its write slot is again the dead head's.
    Private reports take the arbiter just then and keep that head waiting."""
    s = short_stop(True)
    t = min(s.kill)
    s.exec = [(t+k, report(900+k, 1, venue=0)) for k in range(2, 14)]
    return s


def test_full_queue_does_not_revive_a_voided_head(saturated):
    s = refilled_while_retiring()
    t = min(s.kill)
    ledger, edges, st, _ = verify(saturated, s)
    # The point of the case: a head with one leg returned waits through foreign grants.
    local = [k for k in sorted(edges) if edges[k].source == LOCAL]
    assert any(b - a > 1 for a, b in zip(local[::2], local[1::2])), [k-t for k in local]
    assert ledger.on_wire == 2 and st["voided"] == 9 and st["local_done"] == 18
    assert all(o.action == ACT_CANCEL_ALL for *_, o in ledger.frames[1:])


def test_held_approval_without_stop_is_not_retired(saturated):
    ledger, edges, _, _ = verify(saturated, held_without_stop())
    assert any(e.checked and not e.ready for e in edges.values())
    assert not ledger.local and ledger.on_wire == 20


def bypass_stop(lane_only):
    s = Traffic(stub=True)
    t = s.send([l1(10000)]).last + 6
    if lane_only:
        s.time_steps[t-1] = LIMITS.stale_ns[0] - 4*(t-1)  # seen by the design at edge t
    else:
        s.kill.add(t)
    return s


@pytest.mark.parametrize("lane_only", [False, True])
def test_stop_on_empty_bypass(stub, lane_only):
    ledger, _, st, _ = verify(stub, bypass_stop(lane_only))
    assert st["voided"] == 1 and ledger.local == 2 and not ledger.on_wire
    assert [o.symbol_id for *_, o in ledger.frames] == ([11] if lane_only else list(VENUES))


def test_stop_on_push(stub):
    s = short_stop()
    ledger, edges, st, _ = verify(stub, s)
    t = min(s.kill)
    assert ("kill", t, True, False, True, False) in ledger.stops
    assert edges[t].checked.action == ACT_QUOTE_BOTH and edges[t].ready
    assert (t+1) not in s.kill and any(c > t and tag[1] == edges[t].checked.seq_num
                                      for c, tag in ledger.retirements)
    assert ledger.on_wire == 2 and st["voided"] == 2 and st["no_action"] == 1


def unequal_case():
    s = Traffic(stub=True)
    # Preserve prior wire reservations on both instruments. The discretionary
    # cancel then occupies TX while two opposite asymmetries enter the FIFO.
    s.send([l1(10000, 11), l1(20001, 42)])
    s.now += 55
    p = s.send([l1(50004), l1(50004), l1(10001, 11), l1(20000, 42)])
    s.pause.update(range(p.last, p.last+80))
    s.kill.add(p.last+15)
    return s


def test_void_unequal_legs_both_directions(stub):
    s = unequal_case()
    ledger, edges, st, _ = verify(stub, s)
    before = edges[s.inputs[1].start].lanes
    after = edges[max(edges)].lanes
    assert [x[1:3] for x in before[:2]] == [x[1:3] for x in after[:2]] == [(3, 7), (7, 3)]
    assert [(e.tick.symbol_id, e.tick.side, e.tick.bid_qty) for e in edges.values() if e.source == LOCAL] == [
        (1, 0, 7), (1, 1, 3), (2, 0, 3), (2, 1, 7)]
    assert st["voided"] == 2 and ledger.local == 4


def strategy_violation(marker=50001):
    s = Traffic(stub=True)
    p = s.send([l1(10000, 11), l1(20001, 42), l1(10002), l1(20003, 42),
                l1(10004), l1(marker), l1(10005), l1(10006)])
    s.pause.update(range(4, p.last+100))
    s.now += 210
    s.send([l1(10009), l1(20011, 42)])
    return s


@pytest.mark.parametrize("marker", [50001, 50002, 50003, 50006],
                         ids=["wrong_lane", "collision", "not_ready", "wrong_cancel"])
def test_strategy_violation_is_global_and_sticky(stub, marker):
    s = strategy_violation(marker)
    ledger, edges, st, _ = verify(stub, s)
    fault = s.inputs[0].last + (10 if marker == 50003 else 11)
    assert all(edge.flags[7] == int(t >= fault) for t, edge in edges.items())
    assert ("strategy", fault, True, False, True, False) in ledger.stops
    assert st["voided"] >= 2 and st["no_action"] >= 2
    assert ledger.on_wire == 2 and ledger.local == 2*st["voided"]
    assert [(o.symbol_id, o.action, o.seq_num) for *_, o in ledger.frames[1:]] == [
        (v, ACT_CANCEL_ALL, 0) for v in VENUES]


def head_race(cause):
    s = Traffic(stub=True, itch=cause != "invalidation")
    if s.itch:
        s.send([trading("T"), msg("A", 1, px=10000, ts=BASE),
                msg("F", 2, side=b"S", px=10005, ts=BASE),
                msg("U", 1, new=3, px=10001, ts=BASE+1)])
        s.now += 60
        if cause == "halt":
            edge = s.send([trading("H")]).last + 11
        else:
            edge = s.send([msg("D", 999, ts=BASE+2)]).last + 6
    else:
        s.send([l1(10000), l1(10001)])
        s.now += 60
        s.next_seq += 1
        edge = s.send([]).last + 4 + GAP_WAIT
    # Exactly ten transfers before the incident. On its first edge tlast
    # frees the serializer and the old quote would otherwise bypass the stop.
    s.pause.update(range(4, edge-10))
    return s


@pytest.mark.parametrize("cause", ["book", "invalidation", "halt"])
def test_first_stop_edge_coincides_with_tx_grant(stub, cause):
    s = head_race(cause)
    ledger, edges, st, _ = verify(stub, s)
    t = max(s.pause)+11
    assert (cause, t, True, False, False, True) in ledger.stops
    # The poison takes this slot, so the guard's own feed_fault is not visible until
    # t+1: on edge t only the direct stop terms can veto the launch. The reservation
    # goes back from t+1, once the queue entry is marked.
    assert [edges[k].source for k in (t, t+1)] == [INVALIDATE, LOCAL]
    assert [edges[k].flags[3] & 1 for k in (t, t+1)] == [0, 1]
    assert ledger.frames[0][1] == t and ledger.on_wire == 2 and st["voided"] == 1
    assert all(o.action == ACT_CANCEL_ALL for *_, o in ledger.frames[1:])


def alarm_storm():
    s = Traffic()
    # Both ordered heads continually advance with holes, one new global
    # notification every four cycles. A saturated private port consumes
    # alternating grants (reject unknown symbol without injecting a fill).
    for i in range(48):
        s.put(frame(i % 2, i+2, []), i % 2, at=4+4*i)
    s.exec = [(4, report(i, 1, venue=0)) for i in range(280)]
    return s


def test_repeated_low_alarms_cannot_starve_high_lanes(sim):
    ledger, _, st, _ = verify(sim, alarm_storm())
    assert st["gaps"] == len(ledger.gap_edges) == 48
    # Each outstanding lane is served within N market grants, each at
    # most three clocks apart. Measure at the actual snoop tap.
    bound = 3 * LIMITS.num_instruments
    for start in ledger.gap_edges:
        assert {i for t, i in ledger.alarms if start <= t < start + bound} == {1, 2, 3, 4}
    print("alarm lane 4 max wait", max(min(t-start for t, i in ledger.alarms if t >= start and i == 4)
                                       for start in ledger.gap_edges), "bound", bound)


def alarm_wrap():
    s = itch_case()
    s.now += 140
    p = s.send([trading("H", 77), trading("H", 42)])
    s.exec = [(p.last+11, report(i, 1, venue=0)) for i in range(8)]
    s.now += 80
    s.next_seq += 1
    s.send([])
    return s


def test_alarm_wrap_then_idle_restarts_low(sim):
    ledger, _, _, _ = verify(sim, alarm_wrap())
    assert [lane for _, lane in ledger.alarms] == [3, 2, 1, 2, 3, 4]


def book_error_in_pipeline():
    s = Traffic(itch=True)
    s.send([trading("T"), msg("A", 1, ts=BASE), msg("F", 2, side=b"S", px=1250031, ts=BASE),
            msg("U", 1, new=3, px=1250020, ts=BASE), msg("D", 999, ts=BASE)])
    return s


def test_terminal_book_fault_suppresses_inflight_snapshots(sim):
    ledger, edges, st, _ = verify(sim, book_error_in_pipeline())
    assert st["book_errors"] and not any(e.source == MARKET for e in edges.values())
    assert not ledger.issued and edges[max(edges)].flags[1] == 15


def reset_pair():
    first, clean = Traffic(stub=True), Traffic(stub=True)
    first.send([l1(50001)])  # sticky fault, no open orders after cancels
    clean.send([l1(50007)])  # non-selected cores alone deassert ready
    return first, clean


def test_warm_reset_clears_fault_and_unselected_busy_is_harmless(stub):
    first, clean = reset_pair()
    ledger, _, st, _ = verify(stub, clean, after_reset_from=first)
    assert ledger.on_wire == 2 and not st["high_water"]


@pytest.mark.parametrize("itch", [False, True])
@pytest.mark.parametrize("vlan", [False, True])
def test_latency(sim, itch, vlan):
    s = Traffic(itch=itch)
    if itch:
        s.send([trading("T"), msg("A", 1, ts=BASE), msg("F", 2, side=b"S", px=1250031, ts=BASE)])
        trigger = msg("A", 3, px=1250020, ts=BASE)
    else:
        s.send([l1(10000)])
        trigger = l1(10001)
    s.now += 64
    rx = s.send([trigger], line=1, vlan=vlan)
    ledger, _, _, _ = verify(sim, s)
    assert len(ledger.frames) == 1 and ledger.frames[0][2].action == ACT_NEW_BID
    first = ledger.frames[0][0]
    latency = (first-rx.start, first-rx.last)
    assert latency == ((25, 13) if itch else (18+int(vlan), 7))
    print(f"v2 latency itch={itch} vlan={vlan} first/last={latency} cycles")


def pressure_case():
    s = Traffic()
    for p in range(24):
        s.send([l1(10000 + 100*i + (p*6+j) % 11, venue)
                for j in range(6) for i, venue in enumerate(VENUES)])
    s.pause.update(range(4, s.now+20))
    return s


def test_pressure_neither_kills_nor_reserves(sim):
    s = pressure_case()
    ledger, edges, stats, _ = verify(sim, s)
    assert stats["accepted"] == 576 and stats["high_water"] == 7
    assert stats["pressure_refused"] == stats["refused"] == 564
    assert not stats["gaps"] and not stats["a_overflow"] and not stats["voided"]
    assert sum(e.source == MARKET for e in edges.values()) == 576
    assert not any(e.automatic for e in edges.values())
    assert ledger.issued == ledger.on_wire == 8 and not ledger.local
    assert all(o.action != ACT_CANCEL_ALL for _, _, o in ledger.frames)


def stop_case(maker=False, *, stall_first=False):
    s = Traffic()
    packet = s.send([l1(10000 + (0 if maker else i)) for i in range(16)])
    first = packet.last + (9 if maker else 8)
    stop = first + 3
    s.kill.update(range(stop, stop+80))
    s.pause.update(range(first if stall_first else stop, stop+40))
    return s


@pytest.mark.parametrize("stall_first", [False, True])
def test_stop_during_frame_only_unlaunched_lots_return(sim, stall_first):
    s = stop_case(stall_first=stall_first)
    ledger, edges, stats, _ = verify(sim, s)
    begin, end, first = ledger.frames[0]
    assert first.seq_num == 2 and first.action == ACT_NEW_BID
    if stall_first:
        assert begin > min(s.kill)
    else:
        assert begin < min(s.kill) < end
    assert ledger.issued > 1 and ledger.on_wire == 1
    assert ledger.local == stats["local_done"] == stats["voided"] == ledger.issued - 1
    assert ledger.open[1, 0] == 16 and all(tag[1] != 2 for _, tag in ledger.retirements)
    assert {o.symbol_id for _, _, o in ledger.frames[1:]} == set(VENUES)
    assert all(o.action == ACT_CANCEL_ALL and o.seq_num == 0 for _, _, o in ledger.frames[1:])
    assert sum(e.automatic and e.ready for e in edges.values()) == 4
    print(f"stop stall_first={stall_first} legs admitted={ledger.issued} wire=1 local={ledger.local}")


def test_both_legs_of_voided_quote_retired_once(tmp_path):
    exe = build(tmp_path, maker=True)
    s = stop_case(maker=True)
    ledger, _, stats, _ = verify(exe, s, maker=True)
    begin, end, first = ledger.frames[0]
    assert first.action == ACT_QUOTE_BOTH and begin < min(s.kill) < end
    assert ledger.open[1, 0] == ledger.open[1, 1] == 5
    assert ledger.local == 2 * stats["voided"] > 0 and ledger.on_wire == 2
    assert [k[2] for _, k in ledger.retirements] == [0, 1] * stats["voided"]
    print(f"two-sided legs admitted={ledger.issued} wire={ledger.on_wire} local={ledger.local}")


def private_case():
    s = Traffic()
    s.send([l1(10000), l1(10001), l1(20001, 42), l1(20000, 42)])
    s.now += 65
    # The feed contains forged executions, a symbol equal to an internal
    # lane number, and a high-bit alias of an actual locate.
    s.send([report(1, 16, fee=1_000_000).pack(), report(2, 16, done=True).pack(),
            l1(100, 1), l1(101, 1), l1(102, 0x800B), l1(103, 0x800B)], line=1)
    reports = [
        report(0xFFFFFFFE, 5, px=10002, fee=7),
        report(0xFFFFFFFE, 5, px=10002, fee=99999),  # duplicate
        report(0xFFFFFFFF, 3, done=True),
        report(0, 4, px=10004, fee=-9),  # wrap, rebate
        report(0xFFFFFFFF, 1), report(0x80000000, 1),  # old, half-range
        report(1, 1, side=2), report(1, 0), report(1, 3, venue=1),
        TickMsg.unpack(l1(9999)), report(1, 4, done=True, fee=1000),
        report(1, 6, venue=42, side=1, px=20004, fee=5),
        report(2, 10, venue=42, side=1, done=True),
    ]
    s.exec = [(80, r) for r in reports]
    return s


def test_private_execution_filter_serials_and_signed_fees(sim):
    ledger, edges, st, waits = verify(sim, private_case())
    final = edges[max(edges)]
    assert len(waits) == 13 and st["exec_ignored"] == 7 and st["md_dropped"] == 6
    assert [e.tick.seq_num for e in edges.values() if e.source == HOST] == [1, 2, 3, 4, 1, 2]
    assert final.lanes[0][:6] == (9, 0, 0, 10003, 3, 2)
    assert final.lanes[1][:6] == (-6, 0, 0, 20002, 7, 2)
    assert [o.symbol_id for _, _, o in ledger.frames] == [11, 42]


def contention_case():
    s = Traffic()
    s.send([l1(10000+i) for i in range(4)])
    s.now += 75
    packet = s.send([l1(10005 + i % 7) for i in range(42)])
    s.pause.update(range(packet.last+10, packet.last+90))
    s.kill.update(range(packet.last+14, packet.last+155))
    s.exec = [(packet.last+10, report(i, 1, done=i % 3 != 0, fee=i % 5 - 2)) for i in range(1, 25)]
    return s


def test_snoop_contention_and_external_serial_after_local_done(sim):
    ledger, edges, stats, waits = verify(sim, contention_case())
    assert len(waits) == 24 and max(waits) == 2
    serials = [e.tick.seq_num for e in edges.values() if e.source in (HOST, LOCAL)]
    assert stats["local_done"] > 0 and not stats["exec_ignored"]
    assert serials == list(range(1, 25 + stats["local_done"]))
    assert ledger.net[1] == 8 and ledger.live[1, 0] == 40
    assert any(o.action == ACT_CANCEL_ALL and o.seq_num for *_, o in ledger.frames)


def itch_case():
    s = Traffic(itch=True)
    blocks = [b"S" + bytes(10) + b"Q", trading("T", 1234), msg("A", 700, loc=1234, ts=BASE)]
    for i, v in enumerate(VENUES):
        px, ref = 10000 + i*10000, i*100 + 1
        blocks += [trading("T", v), msg("A", ref, loc=v, px=px, ts=BASE),
                   msg("F", ref+1, loc=v, side=b"S", px=px+8, ts=BASE),
                   msg("E", ref, loc=v, qty=1, ts=BASE+1),
                   msg("P", 0, loc=v, px=px+2, ts=BASE+2),
                   msg("A", ref+2, loc=v, px=px+1, ts=BASE+4)]
    s.send(blocks, vlan=True)
    return s


def test_itch_global_sequences_expand_per_lane_and_map_back(sim):
    ledger, edges, stats, _ = verify(sim, itch_case())
    assert stats["ignored"] == 3 and stats["md_dropped"] == 4
    assert not any(e.flags[1] for e in edges.values())
    for i, v in enumerate(VENUES, 1):
        ticks = [e.tick for e in edges.values() if e.source == MARKET and e.tick.symbol_id == i]
        assert [(x.seq_num, x.msg_type) for x in ticks] == [(1, 1), (2, 3), (3, 1), (4, 3), (5, 1)]
        assert ticks[1].ts_ns == ticks[2].ts_ns
        assert [o.symbol_id for _, _, o in ledger.frames][i-1] == v
        assert ledger.open[i, 0] == 16
    assert len(ledger.frames) == 4


def halt_case():
    s = itch_case()
    s.now += 110
    s.send([trading("P", 42), msg("X", 103, loc=42, qty=1, ts=BASE+5),
            msg("X", 3, qty=1, ts=BASE+5)])
    s.now += 90
    s.send([trading("T", 42), msg("P", 0, loc=42, ts=BASE+6)])
    s.now += 55
    s.send([msg("X", 103, loc=42, qty=1, ts=BASE+7)])
    return s


def test_itch_halt_is_lane_local_and_resume_needs_book(sim):
    s = halt_case()
    ledger, edges, _, _ = verify(sim, s)
    assert [o.symbol_id for *_, o in ledger.frames if o.action == ACT_CANCEL_ALL] == [42]
    assert {e.flags[1] for e in edges.values()} == {0, 2}
    assert edges[s.now-2].flags[1] == 2 and edges[max(edges)].flags[1] == 0
    assert ledger.frames[-1][2].symbol_id == 42


def seeded():
    s = Traffic()
    s.send([l1(10000), l1(10001)])
    return s


def stale_case():
    s = seeded()
    s.time_steps[100] = LIMITS.stale_ns[0] - 400  # input expires at edge 100, seen at 101
    return s


def test_silent_stale_cancel_and_fresh_recovery(sim):
    s = stale_case()
    ledger, edges, _, _ = verify(sim, s)
    assert not edges[100].flags[2] & 1 and edges[101].flags[2] & 1
    assert len(ledger.frames) == 2 and ledger.frames[1][0] == 104
    cancel = ledger.frames[1][2]
    assert (cancel.action, cancel.symbol_id, cancel.seq_num) == (3, 11, 0)
    assert ledger.open[1, 0] == 16  # cancelling does not settle a live reservation
    s.now = 180
    s.send([l1(10002, ts=BASE+LIMITS.stale_ns[0]+100)])
    ledger, edges, _, _ = verify(sim, s)
    assert ledger.frames[-1][2].action == ACT_NEW_BID and not edges[max(edges)].flags[2] & 1


def gap_case(*, heartbeat=False):
    s = seeded()
    s.now += 55
    s.next_seq += 1
    s.send([] if heartbeat else [l1(10002)])
    return s


@pytest.mark.parametrize("heartbeat", [False, True])
def test_native_upstream_gap_and_per_lane_snapshot_recovery(sim, heartbeat):
    s = gap_case(heartbeat=heartbeat)
    s.now += 640
    s.send([TickMsg(BASE, 99, 11, MSG_TRADE, bid_px=10003, bid_qty=2).pack()])
    s.now += 50
    s.send([l1(10004)])
    s.now += 50
    s.send([l1(20000, v) for v in VENUES[1:]])
    ledger, edges, stats, _ = verify(sim, s)
    assert stats["gaps"] == stats["missing"] == 1
    assert sum(e.source == INVALIDATE for e in edges.values()) == 4
    assert edges[s.inputs[3].start].flags[1] == 15 and edges[s.inputs[4].start].flags[1] == 14
    assert not edges[max(edges)].flags[1]
    assert [o.symbol_id for *_, o in ledger.frames if o.action == ACT_CANCEL_ALL] == list(VENUES)
    assert [o.bid_px for *_, o in ledger.frames if o.action == ACT_NEW_BID] == [10005, 10008]


def itch_transport_gap():
    s = Traffic(itch=True)
    s.send([trading("T"), msg("A", 1, ts=BASE), msg("F", 2, side=b"S", px=1250031, ts=BASE)])
    s.next_seq += 1
    s.send([msg("A", 3, px=1250020, ts=BASE)])
    s.now += 620
    s.send([trading("T"), msg("A", 4, px=1250025, ts=BASE)])
    return s


def test_itch_gap_requires_reconciled_reset_and_replay(sim):
    s = itch_transport_gap()
    ledger, edges, stats, _ = verify(sim, s)
    assert stats["book_errors"] & 16 and edges[max(edges)].flags[1] == 15
    assert not ledger.issued and len(ledger.frames) == 4
    replay, _, _, _ = verify(sim, itch_case(), after_reset_from=s)
    assert replay.on_wire == 4


def loss_case():
    s = seeded()
    s.exec = [(70, report(1, 1, fee=LIMITS.loss_limit_ticks[0])), (130, report(2, 1, fee=-200))]
    s.clear = {100: 1, 160: 2, 220: 1}  # still breaching, wrong lane, finally recovered
    s.now = 165
    s.send([l1(10000)])
    s.now = 235
    s.send([l1(9999)])
    return s


def test_fee_loss_latch_clear_and_readmission(sim):
    ledger, edges, stats, _ = verify(sim, loss_case())
    assert edges[76].lanes[0][4] == -1000 and not edges[76].flags[0]
    assert edges[77].flags[0] == edges[110].flags[0] == edges[220].flags[0] == 1
    assert edges[150].lanes[0][4] == -800 and not edges[221].flags[0]
    assert [o.action for *_, o in ledger.frames] == [1, 3, 2]
    assert stats["rejects"] == 1 and ledger.open[1, 0] == 14 and ledger.open[1, 1] == 16


def time_case(mode):
    s = seeded()
    if mode == "future":
        s.time_steps[4] = -100000
    if mode == "old":
        s.time_steps[4] = LIMITS.stale_ns[0] + 100
    if mode == "unlocked":
        s.unsynced.update(range(4, s.now+100))
    if mode == "epoch":
        s = itch_case()
        s.time_steps[4] = 1_700_000_000_000_000_000
    if mode == "rollback":
        s.time_steps[s.inputs[0].last+2] = -40
    return s


@pytest.mark.parametrize("mode", ["future", "old", "unlocked", "epoch", "rollback"])
def test_bad_time_refuses_trading(sim, mode):
    s = time_case(mode)
    ledger, edges, _, _ = verify(sim, s)
    assert not ledger.issued and all(o.action == ACT_CANCEL_ALL for *_, o in ledger.frames)
    if mode in ("unlocked", "epoch", "rollback"):
        assert any(e.flags[6] for e in edges.values())


def relock_case():
    s = seeded()
    s.unsynced.update(range(75, 125))
    s.now = 80
    s.send([l1(10500)])
    s.now = 155
    s.send([TickMsg(BASE+500, 5, 11, MSG_TRADE, bid_px=10003, bid_qty=1).pack()])
    s.now = 220
    s.send([l1(10002, ts=BASE+800)])
    return s


def test_relock_cannot_reuse_a_book_with_missing_updates(sim):
    ledger, edges, st, _ = verify(sim, relock_case())
    assert st["md_dropped"] == 1 and edges[126].source == INVALIDATE
    assert edges[200].flags[1] == 1 and edges[max(edges)].flags[1] == 0
    assert [o.bid_px for *_, o in ledger.frames if o.action == ACT_NEW_BID] == [10005, 10006]


def selective_relock():
    s = Traffic()
    s.send([l1(10000, v) for v in VENUES[:3]])
    s.unsynced.update(range(95, 165))
    s.now = 105
    s.send([l1(10002, 11), report(1, 1, venue=42).pack()])
    return s


def native_epoch():
    s = Traffic()
    s.time_steps[4] = 1_700_000_000_000_000_000
    s.send([l1(px, ts=BASE+s.time_steps[4]) for px in (10000, 10002)])
    return s


def test_unlocked_only_loses_valid_market_updates_and_native_supports_epoch(sim):
    ledger, edges, _, _ = verify(sim, selective_relock())
    assert ledger.alarms == [(166, 1)] and edges[200].flags[1] == 1
    assert verify(sim, native_epoch())[0].on_wire == 1


def one_sided_case():
    s = Traffic(itch=True)
    s.send([b"S" + bytes(10) + b"Q", trading("T", 11),
            msg("A", 1, px=10000, ts=BASE),                    # bid only: dropped
            msg("E", 1, qty=1, ts=BASE+1),                     # a trade on that book, then its snapshot
            msg("A", 2, side=b"S", px=10000, ts=BASE+2),       # locked, bid == ask: dropped
            msg("A", 3, side=b"S", px=9999, ts=BASE+3)])       # crossed: dropped
    s.send([msg("D", 3, ts=BASE+4), msg("D", 2, ts=BASE+5),
            msg("A", 4, side=b"S", px=10008, ts=BASE+6)])      # first real quote
    return s


def test_one_sided_and_locked_books_before_the_first_quote(sim):
    """An unseeded lane takes trades, but no snapshot until bid < ask strictly."""
    _, edges, stats, _ = verify(sim, one_sided_case())
    ticks = [e.tick for e in edges.values() if e.source == MARKET]
    assert [(t.seq_num, t.msg_type) for t in ticks] == [(1, 3), (2, 1)]
    assert (ticks[1].bid_px, ticks[1].ask_px) == (10000, 10008)
    assert stats["md_dropped"] == 6
    # Neither the locked nor the crossed book may have marked the lane bad.
    assert not any(e.flags[1] for e in edges.values())


def test_partial_itch_invalidates_only_after_seed(sim):
    s = Traffic(itch=True)
    s.send([trading("T"), msg("A", 1, ts=BASE), msg("F", 2, side=b"S", px=1250031, ts=BASE)])
    s.now += 50
    s.send([msg("D", 2, ts=BASE+1)])
    s.now += 50
    s.send([msg("A", 3, side=b"S", px=1250035, ts=BASE+2)])
    ledger, edges, _, _ = verify(sim, s)
    assert edges[s.inputs[1].start].flags[1] == 0 and edges[s.inputs[2].start].flags[1] == 1
    assert not edges[max(edges)].flags[1] and len(ledger.frames) == 1
    assert ledger.frames[0][2].action == ACT_CANCEL_ALL


def test_eos_cancels_all_but_accepts_late_trusted_done(sim):
    s = seeded()
    s.now = 70
    s.put(frame(1, 3, [], count=0xFFFF), 1)
    s.send([l1(10002)])
    s.exec = [(160, report(1, 16, done=True))]
    ledger, _, stats, _ = verify(sim, s)
    assert stats["ends"] == stats["after_end"] == 1
    assert [o.symbol_id for *_, o in ledger.frames[1:]] == list(VENUES)
    assert ledger.on_wire == 1 and not ledger.local and not ledger.open[1, 0]


def lane_loss_case():
    s = seeded()
    s.now = 100
    p = s.send([l1(20000, 42)] + [l1(10000 + v + j, v) for j in range(4) for v in (11, 42)])
    s.pause.update(range(100, p.last+100))
    s.exec = [(p.last+14, report(1, 1, fee=2000))]
    return s


def test_only_breached_lane_loses_queued_orders(sim):
    ledger, edges, stats, _ = verify(sim, lane_loss_case())
    assert edges[max(edges)].flags[0] == 1
    assert stats["voided"] > 0 and {k[0] for _, k in ledger.retirements} == {1}
    assert any(o.symbol_id == 42 and o.action == ACT_NEW_BID for *_, o in ledger.frames)
    assert [o.symbol_id for *_, o in ledger.frames if o.action == ACT_CANCEL_ALL] == [11]


def debt_case():
    s = Traffic()
    s.kill.update((8, 10, 12, 14, 16))
    s.pause.update(range(4, 300))
    s.send([l1(10000+i, VENUES[i % 4]) for i in range(40)])
    return s


def test_automatic_debt_drains_without_stalling_snoops(sim):
    ledger, edges, st, _ = verify(sim, debt_case())
    assert [o.symbol_id for *_, o in ledger.frames] == list(VENUES) * 5
    assert not ledger.issued and st["high_water"] == 8
    assert all(e.automatic for e in edges.values() if e.checked)
    assert sum(e.source == MARKET for e in edges.values()) == 40
    assert max(t for t, e in edges.items() if e.source == MARKET) < 300


def test_nonuniform_three_lane_configuration(tmp_path):
    columns = {f.name: getattr(LIMITS, f.name)[:3] for f in fields(LIMITS) if f.name != "num_instruments"}
    columns["max_order_qty"] = (15, 16, 17)
    limits = RiskLimitsV2(3, **columns)
    exe = build(tmp_path, limits=limits)
    s = Traffic()
    s.send([l1(10000+j, v) for j in range(2) for v in VENUES])
    ledger, _, st, _ = verify(exe, s, limits=limits)
    assert [o.symbol_id for *_, o in ledger.frames] == [42, 77]
    assert st["rejects"] == 1 and st["md_dropped"] == 2


def cancel_ring():
    s = Traffic(stub=True)
    p = s.send([l1(50004, v) for _ in range(9) for v in VENUES[:3]])
    s.pause.update(range(4, p.last+65))
    return s


def three_lanes():
    return RiskLimitsV2(3, **{f.name: getattr(LIMITS, f.name)[:3] for f in fields(LIMITS)
                               if f.name != "num_instruments"})


def test_three_lane_discretionary_cancel_ring_and_coalescing(tmp_path):
    limits = three_lanes()
    exe = build(tmp_path, stub=True, limits=limits)
    ledger, _, st, _ = verify(exe, cancel_ring(), limits=limits)
    assert st["coalesced"] and len(ledger.frames) + st["coalesced"] == 27
    assert {o.symbol_id for *_, o in ledger.frames} == set(VENUES[:3])


def random_traffic(seed, itch):
    """Valid exchange state plus line faults, skew and discontinuous wall time."""
    s = Traffic(itch=itch)
    s.seed = seed
    rng = random.Random(seed)
    ref = dict(zip(VENUES, range(1, 5)))
    next_ref = 1000
    shift = 0
    if itch:
        for i, v in enumerate(VENUES):
            s.send([trading("T", v), msg("A", ref[v], loc=v, px=10000+i*1000, qty=10000, ts=BASE),
                    msg("F", 11+i, loc=v, side=b"S", px=10016+i*1000, ts=BASE)])
    for i in range(450):
        if i and i % 91 == 0:
            s.now += 100
            delta = LIMITS.stale_ns[0] + rng.randint(1, 300)
            s.time_steps[s.now] = delta
            s.now += 60
            shift += delta
        if i % 41 == 33:
            s.kill.update(range(s.now, s.now+rng.randint(1, 13)))
        if i % 43 == 42:
            s.clear[s.now] = rng.randrange(16)
        if not itch and i in (170, 390):
            s.next_seq += 1
        ts = BASE + s.now*4 + shift
        blocks = []
        for _ in range(rng.randint(1, 7)):
            idx = rng.randrange(4)
            v = VENUES[idx]
            px = 10000 + 1000*idx + rng.randint(-4, 4)
            if itch:
                if rng.randrange(6):
                    blocks.append(msg("U", ref[v], new=next_ref, loc=v, ts=ts, px=px, qty=10000))
                    ref[v], next_ref = next_ref, next_ref+1
                else:
                    blocks.append(msg("E", ref[v], qty=1, loc=v, ts=ts))
            else:
                blocks.append(l1(px, v, ts, rng.getrandbits(32)))
        line, at = rng.randrange(2), s.now
        raw = frame(line, s.next_seq, blocks, vlan=bool(rng.getrandbits(1)))
        bad = rng.randrange(8) == 0
        s.put(raw, line, fcs_beat=(len(raw)-1)//8 if bad else None)
        if bad or rng.randrange(3) == 0:
            s.put(frame(1-line, s.next_seq, blocks), 1-line, at=at+rng.randrange(12))
        s.next_seq += len(blocks)
        if rng.randrange(10) == 0:
            s.pause.update(range(at, at+rng.randint(10, 85)))
        s.now += rng.randrange(6)
    s.pause.update(t for t in range(s.now) if rng.randrange(5) == 0)
    s.drain = 1800
    return s


@pytest.mark.parametrize("itch,seed", [(False, 61231), (False, 61232), (True, 55011), (True, 55012)])
def test_constrained_random(sim, itch, seed):
    s = random_traffic(seed, itch)
    ledger, edges, st, waits = verify(sim, s)
    reports = [e.tick for e in edges.values() if e.source == HOST]
    fills = [r for r in reports if r.msg_type == MSG_FILL_REPORT]
    assert len(fills) > 20 and min(x.fill_fee_ticks for x in fills) < 0 < max(x.fill_fee_ticks for x in fills)
    assert not any(ledger.open.values()) and not st["exec_ignored"] and max(waits) <= 2
    assert st["a_warning"] and st["b_warning"] and st["gaps"] == (0 if itch else 2)
    assert any(e.automatic for e in edges.values()) and ledger.local
    print(f"random itch={itch} seed={seed} frames={len(s.inputs)} TX={len(ledger.frames)} "
          f"legs admitted={ledger.issued} wire={ledger.on_wire} local={ledger.local} "
          f"fills={len(fills)} DONE={len(reports)-len(fills)} exec_max_wait={max(waits)}")


def stop_episode(seed, itch, cause, clamp):
    """One independently reset, byte-driven stop, randomized within a hit window."""
    rng = random.Random(seed)
    s = Traffic(itch=itch, stub=True, saturate=clamp)
    v = rng.choice(VENUES)
    ref = 0

    def update(px, ts=BASE):
        nonlocal ref
        if not itch:
            return l1(px, v, ts)
        ref += 1
        if ref == 1:
            return msg("A", ref, loc=v, px=px, ts=ts)
        return msg("U", ref-1, loc=v, new=ref, px=px, ts=ts)

    def packet(blocks):
        return s.send(blocks, line=rng.randrange(2), vlan=bool(rng.getrandbits(1)))

    def round_trip(at, index):
        # Real fills, both bounded by a previously completed frame. Three
        # profitable round trips overflow signed PnL without forcing state.
        for side, px in enumerate((50005, 2_000_000_000)):
            s.exec.append((at+side, report(2*index+side, 2_000_000_000, venue=v, side=side, px=px)))

    for i in range(3 if cause == "fatal" else 1):
        batch = [update(50005 if cause == "fatal" else 49980)]
        if itch and not i:
            batch = [trading("T", v), *batch, msg("F", 999, loc=v, side=b"S", px=50020, ts=BASE)]
        p = packet(batch)
        if cause == "fatal" and i < 2:
            round_trip(p.last+40, i)
        s.now += rng.randint(62, 78)
    burst = packet([update(rng.randint(49980, 49999)) for _ in range(rng.randint(11, 15))])
    s.now += rng.randint(50, 72)
    t = s.now
    width = rng.randint(1, 20)
    if cause == "kill":
        s.kill.update(range(t, t+width))
    elif cause == "time":
        if rng.randrange(2):
            s.unsynced.update(range(t, t+width))
        else:
            s.time_steps[t] = -4*(width+1)
    elif cause == "stale":
        expiry = LIMITS.stale_ns[VENUES.index(v)]
        fresh = packet([update(49991, BASE + expiry)])
        t = fresh.last + (10 if itch else 4) - min(17, width) + 1
        s.time_steps[t] = expiry - 4*t
    elif cause == "loss":
        # Positive fee breaches, a subsequent rebate recovers. Vary the
        # explicit clear edge, not the guard's fixed PnL pipeline.
        fee = LIMITS.loss_limit_ticks[VENUES.index(v)] + 100
        s.exec.extend([(t-7, report(1, 1, venue=v, px=49999, fee=fee)),
                       (t-6, report(2, 1, venue=v, side=1, px=49999, fee=-300))])
        s.clear[t+width-1] = 1 << VENUES.index(v)
    elif cause in ("gap", "halt"):
        if itch:
            padding = [b"S" + bytes(10) + b"Q"] * rng.randint(0, 13)
            if cause == "halt":
                packet([trading(rng.choice("HPQ"), v), *padding, trading("T", v), update(49992)])
            else:
                old = ref
                ref = 0
                packet([msg("D", old, loc=v, ts=BASE), *padding, update(49992)])
        else:
            # A zero-price delta is rejected by the guard, not by Mold.
            packet([TickMsg(BASE, 1, v, 2).pack(), *([ZERO]*rng.randint(0, 14)), update(49993)])
    elif cause == "invalidation":
        s.next_seq += 1
        # Simultaneous ahead heads prove a real Mold hole immediately.
        for line in (0, 1):
            s.put(frame(line, s.next_seq, []), line, at=t)
        if not itch:
            packet([update(49994)])
    elif cause == "book":
        packet([msg("D", 888, loc=v, ts=BASE)])
    elif cause == "eos":
        line = rng.randrange(2)
        s.put(frame(line, s.next_seq, [], count=0xffff), line)
    elif cause == "strategy":
        packet([update(rng.choice((50001, 50003)))])
    elif cause == "fatal":
        round_trip(t-7, 2)
    else:
        raise ValueError(cause)
    # Keep the first offered frame stalled through the incident, sometimes
    # after accepting several beats. Remaining held orders are still local.
    first_offer = burst.last + (17 if itch else 7)
    s.now = max(t, s.now) + rng.randint(50, 90)
    s.pause.update(range(first_offer + rng.randrange(7), s.now))
    s.drain = 230
    return s, 1 << VENUES.index(v), burst.start


@pytest.mark.parametrize("itch,seed", [(False, 72101), (False, 72102), (True, 72111), (True, 72112)])
@pytest.mark.parametrize("clamp", [False, True], ids=["production_credits", "pressure_clamped"])
def test_random_stop_overlaps(stub, saturated, saturation_limits, itch, seed, clamp):
    rng = random.Random(seed)
    short = ["kill", "time", "stale", "gap", "loss", "invalidation"]
    terminal = ["strategy", "eos", "fatal"]
    if itch:
        short.append("halt")
        terminal.append("book")
    counts = {}
    for cause in short + terminal:
        queue_hits = held_hits = 0
        for _ in range(5):
            s, target, start = stop_episode(rng.getrandbits(32), itch, cause, clamp)
            exe = saturated if clamp else stub
            if cause == "fatal":
                exe = saturation_limits[clamp]
            ledger, _, _, _ = verify(exe, s, limits=FATAL_LIMITS if cause == "fatal" else LIMITS)
            events = [hit for hit in ledger.stops if hit[0] == cause and hit[1] >= start]
            assert events, (seed, cause, ledger.stops)
            _, at, queued, held, stalled, _ = events[0]
            if cause in short:
                assert 1 <= ledger.widths.get((cause, at, target), 0) <= 20, (seed, cause, ledger.widths)
            else:
                assert (cause, target) in ledger.began, (seed, cause, ledger.stops)
            queue_hits += int(stalled and queued)
            held_hits += int(stalled and held)
        assert queue_hits >= 5 and held_hits == (5 if clamp else 0), (seed, cause, queue_hits, held_hits)
        counts[cause] = (queue_hits, held_hits)
    print(f"overlaps seed={seed} itch={itch} pressure_clamped={clamp} queue/held={counts}")


# Only untrusted integration RTL is mutated. Compile/lint errors, crashes,
# timeouts and oracle errors are NOT a kill: require a sampled discrepancy.
MUTANTS = {
    "stop_during_stall_forgotten": ("order_queue", "|| stopped_while_held_q;",
                                    "|| (stopped_while_held_q && 1'b0);", lambda: short_stop(True)),
    "stopped_order_queued_live": ("order_queue", "if (push) live_q[wr_q] <= !stopped;",
                                  "if (push) live_q[wr_q] <= 1;", short_stop),
    "ask_leg_returns_bid_qty": ("net_snoop_v2", "ask ? order_ask_qty(retire_i) : order_bid_qty(retire_i)",
                                "order_bid_qty(retire_i) | (order_ask_qty(retire_i) & {32{order_bid_qty(retire_i) == 0}})",
                                unequal_case),
    "strategy_fault_not_stopping": (TOP, "|| time_fault_o || strategy_fault_o;",
                                    "|| time_fault_o || (strategy_fault_o && 1'b0);", strategy_violation),
    "book_fault_not_voiding": (TOP, "invalidating | {N{book_fault}};", "invalidating;", lambda: head_race("book")),
    "invalidation_not_voiding": (TOP, "invalidating | {N{book_fault}};",
                                "(invalidating & {N{1'b0}}) | {N{book_fault}};", lambda: head_race("invalidation")),
    "halt_not_voiding": (TOP, "hw_loss_latched_o | trading_halted_o |", "hw_loss_latched_o |",
                         lambda: head_race("halt")),
    "done_updates_strategy": ("net_snoop_v2", "(source_o == EXTERNAL && host_type == MSG_FILL_REPORT)",
                              "(source_o == EXTERNAL)", private_case),
    "alarm_only_low_lanes": ("net_snoop_v2", "alarm_mask_q <= ~(poison | (poison - 1'b1));",
                             "alarm_mask_q <= '1;", alarm_storm),
    "pressure_kill": (TOP, "global_stop = kill_switch_i", "global_stop = pressure || kill_switch_i", pressure_case),
    "admit_full": ("net_strategy_v2", "!pressure_i && slot_free_i", "slot_free_i", pressure_case),
    "cross_lane_strategy": ("net_strategy_v2", "tick_symbol(tick_i) == LANE;",
                            "(tick_symbol(tick_i) == LANE || (LANE == 2 && tick_symbol(tick_i) == 1));", itch_case),
    "lose_strategy_cancel": ("net_strategy_v2", "wire push = cancel &&",
                             "wire push = cancel && order_symbol(incoming) != 1 &&", contention_case),
    "return_launched": ("order_queue", "!(empty && launch_o)", "!(empty && launch_o && !TRACK_RESERVATIONS)", stop_case),
    "forget_void": ("order_queue", "TRACK_RESERVATIONS && dead_head;",
                    "TRACK_RESERVATIONS && dead_head && stop_i;", lane_loss_case),
    "forget_ask": ("net_snoop_v2", "(!both || second_leg_q)", "(!both || second_leg_q || retire_valid_i)",
                   lambda: stop_case(maker=True)),
    "lane_stop_all": (TOP, "hw_feed_fault_o | hw_loss_latched_o",
                      "hw_feed_fault_o | {N{|hw_loss_latched_o}}", lane_loss_case),
    "public_fill": ("net_snoop_v2", "md_type == MSG_TRADE;",
                    "md_type == MSG_TRADE || md_type == MSG_FILL_REPORT;", private_case),
    "public_done": ("net_snoop_v2", "md_type == MSG_TRADE;",
                    "md_type == MSG_TRADE || md_type == MSG_ORDER_DONE;", private_case),
    "exec_replay": ("net_snoop_v2", "step != 0 && !step[31]", "step != 88 && !step[31]", private_case),
    "ignore_fee": ("net_snoop_v2", "snoop_o = exec_i;", "snoop_o = exec_i; snoop_o[191:160] = 0;", private_case),
    "serial_collision": ("net_snoop_v2", "last_exec[i] <= next_exec[i];",
                         "last_exec[i] <= last_exec[i] + 32'(source_o == EXTERNAL);",
                         contention_case),
    "exec_starvation": ("net_snoop_v2", "first_q <= EXTERNAL;\n                default:",
                        "first_q <= MARKET;\n                default:", contention_case),
    "shared_market_seq": ("net_snoop_v2", "next_md[i] = last_md_i[i]", "next_md[i] = last_md_i[0]",
                          itch_case),
    "partial_itch_seed": ("net_snoop_v2", "partial_book && mid_i[i] == 0",
                          "partial_book && mid_i[i] == 1", itch_case),
    "lose_gap": ("line_merge", "take && !ended_o && ahead;", "take && !ended_o && ahead && gaps_o != 0;",
                 gap_case),
    "unmapped_alias": ("net_snoop_v2", "venue == VENUE_IDS[i]", "venue == VENUE_IDS[i] || (i == 0 && venue == 1)",
                       private_case),
    "cancel_mapping": (TOP, "launch_data_o[111:96] = VENUE_IDS[i];",
                       "launch_data_o[111:96] = order_action(queue_head) == ACT_CANCEL_ALL ? 16'(i+1) : VENUE_IDS[i];",
                       debt_case),
    "ignore_clock_lock": (TOP, "clock_valid = time_synced_i &&", "clock_valid = (time_synced_i || !itch_q) &&",
                          lambda: time_case("unlocked")),
    "relock_with_old_book": ("net_snoop_v2", "time_fault_i ? '0 : missed_while_unlocked",
                             "time_fault_i ? '0 : missed_while_unlocked & pending", relock_case),
    "stale_one_late": (TOP, ".now_ns_i(guard_time), .kill_switch_i(global_stop)",
                       ".now_ns_i(guard_time - 1'b1), .kill_switch_i(global_stop)", stale_case),
    "wrong_clear": (TOP, ".kill_switch_i(global_stop), .clear_loss_i,",
                    ".kill_switch_i(global_stop), .clear_loss_i(~clear_loss_i),", loss_case),
    "halt_not_invalidated": ("net_snoop_v2", "halted_i & ~previous_halt", "halted_i & ~previous_halt & pending",
                             halt_case),
}


@pytest.mark.parametrize("name", MUTANTS)
def test_integration_mutant(tmp_path, name):
    module, old, new, scenario = MUTANTS[name]
    net = tmp_path / "net"
    shutil.copytree(NET, net)
    path = net / f"{module}.sv"
    source = path.read_text()
    assert source.count(old) == 1
    path.write_text(source.replace(old, new))
    maker = name == "forget_ask"
    s = scenario()
    exe = build(tmp_path / "obj", net, maker=maker, stub=s.stub, saturate=s.saturate)
    with pytest.raises(Mismatch) as diff:
        verify(exe, s, maker=maker)
    print(f"mutant {name} caught: {str(diff.value).split(':')[0]}")
