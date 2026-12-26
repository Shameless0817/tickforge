"""Offline cycle oracle for the v2 network. No inputs from Verilator.

Reuse the independent byte/dictionary models, strategy goldens and the
locked guard's Python specification. All scheduling is from stimulus.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, replace

from hardware.net.reference import ADMIN, Book, Itch
from hardware.net.scoreboard import GAP_WAIT, RX_COUNTERS, Rx, _reservations
from hardware.strategies.autopilot_crypto_v3.golden import OfiMmV0Golden as Momentum
from hardware.strategies.ofi_mm_v0.golden import OfiMmV0Golden as Maker
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL, ACT_NEW_ASK, ACT_NO_ACTION, ACT_QUOTE_BOTH,
    MSG_BOOK_DELTA, MSG_BOOK_SNAPSHOT_L1, MSG_FILL_REPORT, MSG_ORDER_DONE, MSG_TRADE,
    OrderMsg, TickMsg,
)
from tickforge.risk.guard_v2 import HardRiskGuardV2, RiskLimitsV2

VENUES = (11, 42, 77, 99)
IDLE, HOST, LOCAL, MARKET, INVALIDATE = range(5)
U32 = (1 << 32) - 1
COUNTERS = [line + name for line in ("a_", "b_") for name in RX_COUNTERS] + (
    "expected missing accepted duplicates gaps heartbeats ends after_end ignored skipped md_dropped "
    "exec_ignored refused pressure_refused coalesced high_water no_action voided local_done tx_frames "
    "book_errors a_warning b_warning rejects"
).split()


class Feed:
    """Atomic packet queues with arrival deadlines and an ordered ITCH pipeline."""

    def __init__(self, inputs: list[Rx], itch: bool, venues: tuple[int, ...], stats: Counter):
        self.jobs = _reservations(inputs, itch, market_only=True)
        self.itch, self.venues, self.stats = itch, venues, stats
        self.lines = (deque(), deque())
        self.deadline = self.merged = self.lookup = None
        self.book = Book(venues)
        self.tree = deque([] for _ in range(5))
        self.halted = (1 << len(venues)) - 1 if itch else 0
        self.jump = self.ended = self.sum_error = False

    @property
    def failed(self):
        return self.itch and bool(self.stats["gaps"] or self.stats["after_end"] or self.stats["book_errors"])

    @property
    def tick(self):
        if not self.itch:
            return None if self.merged is None else self.merged[1]
        slot = self.tree[-1]
        return slot[0] if isinstance(slot, list) and slot else None

    def _decode(self, ready):
        if not self.itch:
            if ready:
                self.merged = None
            return
        slot = self.tree[-1]
        if isinstance(slot, Itch):
            bit = 1 << self.venues.index(slot.locate)
            self.halted = self.halted & ~bit if slot.state == b"T" else self.halted | bit
        elif slot is None:
            self.sum_error = True
            self.tree = deque([] for _ in range(5))
        elif slot and ready:
            slot.pop(0)
        free = self.lookup is None
        if not isinstance(slot, list) or not slot:
            self.tree.pop()
            result = []
            if self.lookup is not None:
                m = self.lookup[1]
                result = m if m.op == "H" else self.book.apply(*self.lookup)
                if self.book.error & 8:
                    result = None
                self.lookup = None
            self.tree.appendleft(result)
        if free and self.merged:
            _, event, tainted = self.merged
            if tainted or event.op in ADMIN or event.locate not in self.venues or self.book.error:
                self.book.apply(*self.merged)
            else:
                self.lookup = self.merged
            self.merged = None
        self.stats["book_errors"] = (self.book.error & ~8) | (8 if self.sum_error else 0)
        self.stats["skipped"], self.stats["ignored"] = self.book.skipped, self.book.ignored

    def step(self, t, ready):
        self._decode(ready)
        st = self.stats
        self.jump = False
        for p, idx in self.jobs.get(t, ()):
            line = self.lines[p.rx.line]
            free_head = bool(line and line[0][0] <= t)
            if p.status == "admitted" and len(line) - free_head + idx >= 256:
                p.status = "overflow"
            if p.rx.last != t:
                continue
            prefix = ("a_", "b_")[p.rx.line]
            st[prefix + "received"] += 1
            st[prefix + p.status] += 1
            if p.status == "admitted":
                for j, item in enumerate(p.messages or [None]):
                    line.append((t+3, p.first+j, p.count, item))
            elif p.status != "filtered":
                st[prefix + "warning"] = 1
        heads = [q for q in self.lines if q and q[0][0] <= t]
        expected = st["expected"]
        ahead = [] if self.ended else [q for q in heads if q[0][1] > expected]
        if not ahead:
            self.deadline = None
        elif self.deadline is None:
            self.deadline = t + GAP_WAIT
        if not heads or self.merged:
            return
        if len(ahead) == 2:
            line = min(ahead, key=lambda q: (q[0][1], q[0][0]))
        elif ahead:
            other = next((q for q in heads if q is not ahead[0]), None)
            if t >= self.deadline and not (other and other[0][1] == expected and other[0][2]):
                line = ahead[0]
            elif other:
                line = other
            else:
                return
        else:
            line = min(heads, key=lambda q: q[0][0])
        _, seq, count, obj = line.popleft()
        if obj is None:
            st["ends" if count else "heartbeats"] += 1
        if seq < expected:
            st["duplicates"] += int(obj is not None)
        elif self.ended:
            st["after_end"] += int(obj is not None)
        else:
            if seq > expected or count:
                self.deadline = None
            if seq > expected:
                self.jump = True
                st["gaps"] += 1
                st["missing"] += seq - expected
            st["expected"] = seq + int(obj is not None)
            if obj is not None:
                st["accepted"] += 1
                self.merged = (seq, obj, bool(st["gaps"]))
            elif count:
                self.ended = True


@dataclass(slots=True)
class Edge:
    exec_ready: bool
    source: int
    tick: TickMsg | None
    checked: OrderMsg | None
    ready: bool
    automatic: bool
    launch: OrderMsg | None
    remaining: int
    flags: tuple
    lanes: tuple


@dataclass(slots=True)
class Entry:
    order: OrderMsg
    void: bool = False
    second: bool = False
    marked: bool = False  # void since an earlier edge, so its reservation may go back


class Model:
    def __init__(self, inputs, itch, limits: RiskLimitsV2, *, maker=False, stub=False, saturate=False):
        self.stats = Counter(expected=1)
        self.guard = HardRiskGuardV2(limits)
        self.limits = limits
        self.venues = VENUES[:limits.num_instruments]
        self.mapping = {v: i+1 for i, v in enumerate(self.venues)}
        self.feed = Feed(inputs, itch, self.venues, self.stats)
        self.cores = {s: (Maker() if maker else Momentum()) for s in self.mapping.values()}
        self.stub = stub
        self.saturate = saturate
        self.strategy_fault = self.bad_response = False
        self.primed = set()
        self.pipeline = deque([None] * (3 if maker else 1))
        self.cancels = deque()
        self.orders = deque()
        self.inflight = None
        self.completed = None
        self.remaining = self.high = 0
        self.blocked = self.book_failed = False
        self.prev_halt = (1 << len(self.venues)) - 1
        self.notify = set()
        self.clock_missed = set()
        self.last_notified = 0
        self.turn = HOST
        self.gateway_serial = {}
        self.exec_serial = Counter()

    def _snoop(self, now, report, clock_fault):
        f = self.feed
        market = f.tick
        symbol = self.mapping.get(market.symbol_id) if market else None
        partial = bool(f.itch and market and market.msg_type == MSG_BOOK_SNAPSHOT_L1
                       and not 0 < market.bid_px < market.ask_px)
        eligible = (symbol and market.msg_type in (MSG_BOOK_SNAPSHOT_L1, MSG_BOOK_DELTA, MSG_TRADE)
                    and not f.halted & (1 << (symbol-1)) and not f.jump and not f.failed and not clock_fault
                    and (not partial or self.guard.instruments[symbol-1].ref_mid))
        void = self.orders and self.orders[0].marked
        requests = {HOST: report, LOCAL: void, MARKET: self.notify or eligible}
        grant = next((1 + (self.turn-1+j) % 3 for j in range(3)
                      if requests[1 + (self.turn-1+j) % 3]), IDLE)
        if grant:
            self.turn = grant % 3 + 1
        if not self.notify:
            self.last_notified = 0
        ready = not eligible or (grant == MARKET and not self.notify)
        if market and not eligible:
            self.stats["md_dropped"] += 1
        source, tick = IDLE, None
        if grant == HOST:
            lane = self.mapping.get(report.symbol_id)
            prev = self.gateway_serial.get(lane)
            if (lane and report.msg_type in (MSG_FILL_REPORT, MSG_ORDER_DONE) and report.side in (0, 1)
                    and report.bid_qty and (prev is None or 0 < ((report.seq_num - prev) & U32) < 2**31)):
                self.gateway_serial[lane] = report.seq_num
                source, tick = HOST, replace(report, symbol_id=lane)
            else:
                self.stats["exec_ignored"] += 1
        elif grant == LOCAL:
            head = self.orders[0]
            o = head.order
            sell = head.second or o.action == ACT_NEW_ASK
            source = LOCAL
            tick = TickMsg(o.ts_ns, 0, o.symbol_id, MSG_ORDER_DONE, side=int(sell),
                           bid_px=o.ask_px if sell else o.bid_px,
                           bid_qty=o.ask_qty if sell else o.bid_qty, ask_qty=o.seq_num)
            if o.action != ACT_QUOTE_BOTH or head.second:
                self.orders.popleft()
                self.stats["voided"] += 1
            else:
                head.second = True
            self.stats["local_done"] += 1
        elif grant == MARKET:
            if self.notify:
                lane = min(self.notify, key=lambda i: (i <= self.last_notified, i))
                self.last_notified = lane
                self.notify.remove(lane)
                source, tick = INVALIDATE, TickMsg(now, 0, lane, MSG_BOOK_DELTA)
            else:
                source, tick = MARKET, replace(market, symbol_id=symbol)
        if tick:
            lane = tick.symbol_id
            if source in (HOST, LOCAL):
                self.exec_serial[lane] += 1
                serial = self.exec_serial[lane]
            else:
                serial = (self.guard.instruments[lane-1].last_md_seq or 0) + 1
            tick = replace(tick, seq_num=serial & U32)
        strategy = (source == MARKET and not partial) or (source == HOST and tick.msg_type == MSG_FILL_REPORT)
        return grant == HOST, ready, source, tick, strategy

    def step(self, t, ctl, now, synced, clear, report):
        f, g, st = self.feed, self.guard, self.stats
        clock_valid = synced and (not f.itch or now < 86_400_000_000_000)
        clock_fault = not clock_valid or now < self.high
        now = now if clock_valid else self.high
        self.high = max(now, self.high)
        global_stop = bool(ctl & 4 or f.ended or clock_fault or self.strategy_fault)
        if clock_fault:
            if f.tick and f.tick.msg_type in (MSG_BOOK_SNAPSHOT_L1, MSG_BOOK_DELTA, MSG_TRADE):
                lane = self.mapping.get(f.tick.symbol_id)
                if lane and g.instruments[lane-1].ref_mid:
                    self.clock_missed.add(lane)
        else:
            self.notify.update(self.clock_missed)
            self.clock_missed.clear()
        if f.jump or (f.failed and not self.book_failed):
            self.notify.update(self.mapping.values())
        self.notify.update(i+1 for i in range(len(self.venues)) if f.halted & ~self.prev_halt & (1 << i))
        self.book_failed, self.prev_halt = f.failed, f.halted

        masks = [0] * 5
        lanes = []
        stopped = set(self.notify)
        for i, state in enumerate(g.instruments):
            stale = state.stale(now, self.limits.stale_ns[i])
            bad = stale or state.gap or state.fatal
            for k, bit in enumerate((state.loss_latched, state.gap, stale, bad, state.fatal)):
                masks[k] |= int(bit) << i
            if global_stop or f.failed or (f.halted >> i) & 1 or state.loss_latched or bad:
                stopped.add(i+1)
            lanes.append((state.net_pos, state.open_buy, state.open_sell, state.ref_mid, state.pnl,
                          state.last_md_seq or 0, state.last_md_ns, state.pending_cancels))
        flags = (*masks, f.halted, int(clock_fault), int(self.strategy_fault))
        checked, automatic = g.output, g.automatic
        remaining = self.remaining
        self.completed = None
        if self.remaining and ctl & 2:
            self.remaining -= 1
            if not self.remaining:
                self.completed, self.inflight = self.inflight, None
                st["tx_frames"] += 1

        # Track ownership, not just FIFO depth. A revoked entry stays here
        # through its last local leg. The serializer is never in this set.
        size = len(self.orders)
        for entry in self.orders:
            entry.marked = entry.void
            entry.void |= entry.order.action != ACT_CANCEL_ALL and entry.order.symbol_id in stopped
        can_send = size and not self.orders[0].void and not self.remaining
        exec_ready, md_ready, source, tick, deliver = self._snoop(now, report, clock_fault)
        launch = self.orders.popleft().order if can_send else None
        ready = checked is None or checked.action == ACT_NO_ACTION or size < 8
        if checked is not None:
            self.blocked |= checked.symbol_id in stopped
            if ready:
                dead = self.blocked and checked.action != ACT_CANCEL_ALL
                if checked.action == ACT_NO_ACTION:
                    st["no_action"] += 1
                elif not size and not self.remaining and not dead:
                    launch = checked
                else:
                    self.orders.append(Entry(checked, dead))
                    st["high_water"] = max(st["high_water"], len(self.orders))
                self.blocked = False
        if launch:
            launch = replace(launch, symbol_id=self.venues[launch.symbol_id-1])
            self.inflight, self.remaining = launch, 11

        strat = self.pipeline.popleft()
        if self.stub:
            snapshot = deliver and tick.msg_type == MSG_BOOK_SNAPSHOT_L1
            px = tick.bid_px if snapshot else 0
            if self.bad_response or px == 50003:
                self.strategy_fault = True
                strat = None
            self.bad_response = px in (50001, 50006) or (px == 50002 and len(self.primed) >= 2)
            new = None
            if deliver and px != 50003:
                self.primed.add(tick.symbol_id)
                if snapshot:
                    cancel = px in (50004, 50006)
                    bid, ask = (0, 0) if cancel else (7, 3) if px % 2 else (3, 7)
                    if px == 50005:
                        bid = ask = 2_000_000_000
                    new = OrderMsg(tick.ts_ns, tick.seq_num, tick.symbol_id,
                                   ACT_CANCEL_ALL if cancel else ACT_QUOTE_BOTH,
                                   bid_px=px, ask_px=tick.ask_px, bid_qty=bid, ask_qty=ask)
            self.pipeline.append(new)
        else:
            self.pipeline.append(self.cores[tick.symbol_id].on_tick(tick) if deliver else None)
        pressure = size >= 6 and not self.saturate
        offer = self.cancels[0] if self.cancels else None
        if strat:
            if strat.action == ACT_CANCEL_ALL:
                if any(c.symbol_id == strat.symbol_id for c in self.cancels):
                    st["coalesced"] += 1
                else:
                    self.cancels.append(strat)
            elif offer or pressure or not ready or any(x.pending_cancels for x in g.instruments):
                st["refused"] += 1
                st["pressure_refused"] += int(pressure)
            else:
                offer = strat
        result = g.step(now, tick=tick, order=offer, out_ready=ready, kill_switch=global_stop, clear_loss=clear)
        if offer and offer.action == ACT_CANCEL_ALL and result.ready:
            self.cancels.popleft()
        st["rejects"] = g.reject_count
        f.step(t, md_ready)
        return Edge(exec_ready, source, tick, checked, ready, automatic, launch, remaining, flags, tuple(lanes))
