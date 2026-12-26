"""Offline cycle oracle. The only inputs are MAC traffic and external controls."""

from __future__ import annotations

import struct
from collections import defaultdict, deque
from dataclasses import dataclass, field

from hardware.net.reference import ADMIN, LOCATES, Book, Itch, addressed, decode_rx
from hardware.strategies.autopilot_crypto_v3.golden import OfiMmV0Golden as Strategy
from tickforge.protocol.wire import ACT_CANCEL_ALL, ACT_NO_ACTION, RISK_KILL_SWITCH, OrderMsg, TickMsg
from tickforge.risk.guard import HardRiskGuard

RX_COUNTERS = "received admitted filtered fcs malformed overflow".split()
COUNTERS = [line + name for line in ("a_", "b_") for name in RX_COUNTERS] + (
    "expected missing accepted duplicates gaps heartbeats ends after_end ignored ticks tx_frames "
    "gap ended fault book_errors position mid rejects a_warning b_warning halted skipped "
    "high_water no_action throttled voided stalls cycles"
).split()
GAP_WAIT = 512
ORDER_DEPTH = 64


@dataclass
class Rx:
    line: int
    start: int
    raw: bytes
    fcs_beat: int | None = None
    bad_keep: tuple[int, int] | None = None
    bubble: int | None = None  # one invalid cycle before this beat

    def cycle(self, beat: int) -> int:
        return self.start + beat + int(self.bubble is not None and beat >= self.bubble)

    @property
    def last(self) -> int:
        return self.cycle((len(self.raw) - 1) // 8)


@dataclass
class Trace:
    ticks: list[tuple[int, TickMsg]] = field(default_factory=list)
    frames: list[tuple[int, int, int, OrderMsg]] = field(default_factory=list)
    aborted: list[tuple[int, int]] = field(default_factory=list)
    warnings: list[tuple[int, int]] = field(default_factory=list)
    halts: list[tuple[int, int]] = field(default_factory=list)
    fault_cycle: int | None = None
    end_cycle: int | None = None
    stats: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNTERS, 0))


@dataclass
class Packet:
    rx: Rx
    status: str
    first: int = 0
    count: int = 0
    messages: list[Itch | TickMsg] = field(default_factory=list)


def _reservations(inputs: list[Rx], itch: bool, *, market_only=False):
    """Use protocol byte boundaries, not the RTL's rolling window or signals."""
    jobs = defaultdict(list)
    for rx in inputs:
        p = Packet(rx, "malformed")
        if not addressed(rx.line, rx.raw, rx.bad_keep):
            p.status = "filtered"
        elif rx.fcs_beat is not None:
            p.status = "fcs"
        elif rx.bad_keep is None:
            try:
                match, p.first, p.count, p.messages = decode_rx(rx.line, rx.raw, itch, market_only=market_only)
                p.status = "admitted" if match else "filtered"
            except (ValueError, struct.error):
                pass
        if p.status == "admitted" and p.messages:
            end = 66 if rx.raw[12:14] == b"\x81\x00" else 62
            for i in range(p.count):
                end += 2 + int.from_bytes(rx.raw[end:end + 2], "big")
                jobs[rx.cycle((end - 1) // 8)].append((p, i))
        else:
            jobs[rx.last].append((p, 0))
    return jobs


def predict(inputs: list[Rx], control: bytearray, *, gap_wait=GAP_WAIT) -> Trace:
    """Model one reset epoch with independently scheduled packet and order queues.

    A packet can contend for the merge three edges after its last beat
    (validate, publish, prefetch). Each line has a 256-entry store plus
    one prefetched item. The ITCH model resums price levels in dictionaries;
    five delay slots account for the resulting registered event + tree.
    """
    trace = Trace()
    stats = trace.stats
    stats["expected"] = 1
    stats["cycles"] = len(control)
    itch = bool(control[0] & 8)
    jobs = _reservations(inputs, itch)
    lines = [deque(), deque()]
    strategy, guard, book = Strategy(), HardRiskGuard(), Book()
    pipe = deque([] for _ in range(5))
    orders = deque()
    merged = pending = candidate = checked = tx = None
    deadline = None
    warn_at = [len(control) + 1] * 2
    halted = 3 if itch else 0
    prior_stop = False
    quantity_fault = False
    for t, ctl in enumerate(control):
        if not ctl & 1:  # initial reset
            continue
        if t in warn_at:
            stats["a_warning"] = int(t >= warn_at[0])
            stats["b_warning"] = int(t >= warn_at[1])
            trace.warnings.append((t, stats["a_warning"] | stats["b_warning"] << 1))
        if stats["halted"] != halted:
            trace.halts.append((t, halted))
            stats["halted"] = halted
        if stats["gap"] or stats["after_end"] or book.error & ~8 or quantity_fault:
            stats["fault"] = 1
            if trace.fault_cycle is None:
                trace.fault_cycle = t
        if stats["ended"] and trace.end_cycle is None:
            trace.end_cycle = t

        # Release slots from sink to source. No stage can move twice. The
        # guard evaluates its candidate BEFORE snooping this edge's tick.
        if tx is not None:
            if ctl & 2:
                if not beats:
                    first_tx = t
                beats += 1
                if beats == 11:
                    trace.frames.append((first_tx, t, len(trace.frames) + 1, tx))
                    tx = None
            else:
                stats["stalls"] += 1
        # A stop makes queued quotes obsolete, but not cancels. Tombstones
        # take one drain slot each and never occupy the serializer.
        stop = bool(ctl & 4 or stats["fault"] or stats["ended"] or halted & 1)
        if stop and not prior_stop:
            orders = deque(o if o is not None and o.action == ACT_CANCEL_ALL else None for o in orders)
        prior_stop = stop
        pressure = len(orders) >= ORDER_DEPTH - 2  # guard output + cancel credit
        bypass = not orders and tx is None
        if orders and orders[0] is None:
            orders.popleft()
            stats["voided"] += 1
        elif orders and tx is None:
            tx, beats = orders.popleft(), 0
        if checked is not None:
            order, checked = checked, None
            if order.action == ACT_NO_ACTION:
                stats["no_action"] += 1
            elif stop and order.action != ACT_CANCEL_ALL:
                stats["voided"] += 1
            elif bypass:
                tx, beats = order, 0
            elif len(orders) < ORDER_DEPTH:
                orders.append(order)
                stats["high_water"] = max(stats["high_water"], len(orders))
            else:
                # A cancel is never dropped, even with a stopped MAC.
                assert order.action == ACT_CANCEL_ALL
                checked = order
        if checked is None and candidate is not None:
            guard.kill_switch = stop or pressure
            checked, candidate = guard.check_order(candidate), None
            if pressure and not stop and checked.risk_flags & RISK_KILL_SWITCH:
                stats["throttled"] += 1

        if itch:
            if pipe[-1] is None:  # unrepresentable uint32 top quantity
                quantity_fault = True
                pipe[-1] = []
            if isinstance(pipe[-1], Itch):  # H retires at its place in the event stream
                action = pipe[-1]
                bit = 1 << LOCATES.index(action.locate)
                if not quantity_fault:
                    halted = halted & ~bit if action.state == b"T" else halted | bit
                pipe[-1] = []
            output = pipe[-1]
        else:
            output = [] if merged is None else [merged[1]]
        if output:
            tick = output[0]
            selected = not itch or tick.symbol_id == LOCATES[0]
            if not selected or candidate is None:
                trace.ticks.append((t, output.pop(0)))
                if selected:
                    guard.snoop_tick(tick)
                    candidate = strategy.on_tick(tick)
                if not itch:
                    merged = None
        if itch:
            can_lookup = pending is None
            if not output:
                pipe.pop()
                emitted = []
                if pending is not None:
                    emitted = pending[1] if pending[1].op == "H" else book.apply(*pending)
                    if book.error & 8:
                        emitted = None
                    pending = None
                pipe.appendleft(emitted)
            if can_lookup and merged is not None:
                _, event, tainted = merged
                if tainted or event.op in ADMIN or event.locate not in LOCATES or book.error:
                    book.apply(*merged)
                else:
                    pending = merged
                merged = None

        # Reserve before pops on this edge. No data from a rejected packet
        # ever enters the queue, even if only the final block was bad.
        for p, index in jobs.get(t, ()):
            q = lines[p.rx.line]
            resident = len(q) - int(bool(q) and q[0][0] <= t)
            if p.status == "admitted" and resident + index >= 256:
                p.status = "overflow"
            if t != p.rx.last:
                continue
            prefix = ("a_", "b_")[p.rx.line]
            stats[prefix + "received"] += 1
            stats[prefix + p.status] += 1
            if p.status == "admitted":
                for i, obj in enumerate(p.messages or [None]):
                    q.append((t + 3, p.first + i, p.count, obj))
            elif p.status != "filtered":
                warn_at[p.rx.line] = min(warn_at[p.rx.line], t + 2)

        # Deadlines are wall-clock times, not a copy of the RTL timer.
        # Only consider heads already visible after commit/prefetch.
        heads = [q for q in lines if q and q[0][0] <= t]
        future = [q for q in heads if q[0][1] > stats["expected"]] if not stats["ended"] else []
        if not future:
            deadline = None
        elif deadline is None:
            deadline = t + gap_wait
        if merged is not None:
            continue
        if not heads:
            continue
        if len(future) == 2:
            q = min(future, key=lambda line: (line[0][1], line[0][0]))
        elif future:
            other = next((line for line in heads if line is not future[0]), None)
            if t >= deadline and not (other and other[0][1] == stats["expected"] and other[0][2]):
                q = future[0]
            elif other:
                q = other
            else:
                continue
        else:
            q = min(heads, key=lambda line: line[0][0])
        _, seq, count, message = q.popleft()
        if message is None:
            stats["ends" if count else "heartbeats"] += 1
        if seq < stats["expected"]:
            stats["duplicates"] += int(message is not None)
        elif stats["ended"]:
            stats["after_end"] += int(message is not None)
        else:
            if seq > stats["expected"] or count:
                deadline = None
            if seq > stats["expected"]:
                stats["gap"] = 1
                stats["gaps"] += 1
                stats["missing"] += seq - stats["expected"]
            stats["expected"] = seq + int(message is not None)
            if message is not None:
                stats["accepted"] += 1
                merged = (seq, message, bool(stats["gap"]))
            elif count:
                stats["ended"] = 1

    assert not any(lines) and not any(pipe) and not any((merged, pending, candidate, checked, tx, orders))
    stats.update(ignored=book.ignored, skipped=book.skipped, book_errors=book.error, ticks=len(trace.ticks),
                 tx_frames=len(trace.frames), position=guard.net_pos, mid=guard.ref_mid,
                 rejects=guard.reject_count)
    return trace
