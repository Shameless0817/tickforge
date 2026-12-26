"""Python 3.11+: compile deterministic MAC stimuli and an independent oracle."""

import argparse
import struct
from collections import deque
from pathlib import Path

from hardware.board import layout as reg
from hardware.board.gen_config import LIMITS, configuration
from hardware.net.reference import checksum, decode_tx, frame, udp_check
from hardware.net.scoreboard_v2 import COUNTERS, Model
from tests import test_net_datapath_v2 as tb

STEP = round(6.4 * 65536)  # scenario time only, never a statement about the card clock
DRAIN = 800


def order_frame(seq, order):
    src, dst = 0xC0000201, 0xC0000202
    udp = struct.pack("!HHHHQ", 19000, 19001, 48, 0, seq) + order.pack()
    udp = udp[:6] + struct.pack("!H", udp_check(src, dst, udp) or 0xFFFF) + udp[8:]
    ip = struct.pack("!BBHHHBBHII", 0x45, 0, 68, 0, 0x4000, 64, 17, 0, src, dst)
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    raw = bytes.fromhex("0200000000020200000000010800") + ip + udp
    assert decode_tx(raw) == (seq, order)
    return raw


def probes(itch=False, vlan=False, stalls=False):
    s = tb.Traffic(itch=itch)
    if itch:
        s.send([tb.trading("T"), tb.msg("A", 1, ts=tb.BASE),
                tb.msg("F", 2, side=b"S", px=1250031, ts=tb.BASE)])
    else:
        s.send([tb.l1(10000)])
    marks = []
    for i in range(1, 5):
        s.now += 50
        payload = (tb.msg("A", i+2, px=1250019+i, ts=tb.BASE+i) if itch
                   else tb.l1(10000+i, ts=tb.BASE+i))
        p = s.send([payload], line=i % 2, vlan=vlan)
        marks.append((p, i+1, tb.BASE+i))
        if stalls:
            s.pause.update(range(p.last+7, p.last+7+i*2))
            s.pause.update(range(p.last+19, p.last+24))
    return s, marks


def scenarios():
    yield "native", *probes(), STEP
    yield "itch", *probes(itch=True), STEP
    yield "vlan", *probes(vlan=True), STEP
    yield "backpressure", *probes(stalls=True), STEP
    s = tb.Traffic()
    s.send([tb.l1(10000)])
    raw = frame(0, 2, [tb.l1(10001)])
    s.put(raw[:52])
    s.put(raw, fcs_beat=11)
    s.put(raw[:24] + bytes([raw[24] ^ 1]) + raw[25:])
    s.put(frame(1, 2, [tb.l1(10001)], port=99), 1)
    s.send([tb.l1(10001)], line=1)
    yield "bad_frames", s, [], STEP
    s = tb.Traffic()
    for i in range(1, 20):
        at = 4+45*i
        if i != 10:
            s.put(frame(0, i, [tb.l1(10000+i)]), at=at)
        s.put(frame(1, i, [tb.l1(10000+i)]), 1, at=at+400)
    yield "ab_skew", s, [], STEP
    yield "gap", tb.gap_case(), [], STEP
    # Advance emulated time so the 1 ms watchdog expires at pin sample
    # 100, without changing a single guard parameter or pausing the clock.
    yield "silence", tb.seeded(), [], 10000 << 16
    yield "queued_kill", tb.stop_case(), [], STEP
    yield "loss_fee", tb.loss_case(), [], STEP
    yield "exec_contention", tb.contention_case(), [], STEP
    for itch, seed in ((False, 61231), (False, 61232), (True, 55011), (True, 55012)):
        s = tb.random_traffic(seed, itch)
        # A complete-packet prefix ending before the fixture's first time
        # discontinuity. Keep the original 4 ns replay time and random fills.
        cutoff = min(2200, min(s.time_steps))
        s.inputs = [p for p in s.inputs if p.last < cutoff]
        s.now = max(p.last for p in s.inputs) + 1
        s.time_steps.clear()
        s.pause = {t for t in s.pause if t < s.now}
        s.kill = {t for t in s.kill if t < s.now}
        s.clear = {t: m for t, m in s.clear.items() if t < s.now}
        s.drain = 1000
        yield f"random_{seed}", s, [], 4 << 16


def release_schedule(s):
    if s.seed is None:
        # Up to one new report is posted per row. Backlogs do not repeat
        # the head in memory, even when it remains valid at the DUT pins.
        events, cursor = {}, 4
        for t, report in sorted(s.exec, key=lambda r: r[0]):
            cursor = max(t, cursor)
            events[cursor] = report
            cursor += 1
        return events
    wave, expected, _, _ = tb.stimulus(s)
    events, held = {}, False
    for t, edge in expected.items():
        valid = bool(wave[t*64+21] & 2)
        if valid and not held:
            events[t] = tb.TickMsg.unpack(wave[t*64+32:t*64+64])
        held = valid and not edge.exec_ready
    return events


def compile_scenario(name, s, marks, step):
    assert not s.time_steps and not s.stub and not s.saturate
    if s.seed is None:
        s.drain = 1300 if name == "gap" else DRAIN
    n = s.now + s.drain
    assert n <= reg.MAX_ROWS
    events = release_schedule(s)
    raw, ctl = s.encode(kill=s.kill)
    model = Model(s.inputs, s.itch, LIMITS)
    rows, capture, pins = bytearray(), bytearray(), bytearray()
    outstanding = deque()
    markers = {p.start: 1 << p.line for p, _, _ in marks}
    trigger = deque(marks)
    first, last, ack = [], [], [0]*9
    waits = []
    order = None
    seq = 0
    previous = tb.BASE, True
    quiet = 0
    for t in range(n):
        mac = raw[21*t:21*t+20]
        a, ka, fa, b, kb, fb = struct.unpack("<QBBQBB", mac)
        tx_ready = bool(ctl[t] & 2 and t not in s.pause)
        clear, synced = s.clear.get(t, 0), t not in s.unsynced
        flags = (int(tx_ready) | (int(t in s.kill) << 1) | (int(synced) << 2) |
                 (int(s.itch) << 3) | (clear << 4) | (int(t in events) << 8) | (markers.get(t, 0) << 9))
        report = events[t].pack() if t in events else bytes(32)
        rows += struct.pack("<QQII32s", a, b, ka | fa << 8 | kb << 16 | fb << 24, flags, report)
        now = tb.BASE + ((step*t) >> 16)
        seen, previous = previous, (now, synced)
        if t < 4:
            continue
        if t in events:
            outstanding.append((t, events[t]))
        head = outstanding[0][1] if outstanding else None
        drive = (ctl[t] & ~2) | (int(tx_ready) << 1) | (int(s.itch) << 3)
        e = model.step(t, drive, *seen, clear, head)
        activity = (fa & 1 or fb & 1 or head or e.remaining or not tx_ready or e.checked or
                    e.source or t in s.kill or not synced or clear)
        quiet = 0 if activity else quiet + 1
        host = int(synced) | (int(bool(head)) << 1) | (int(e.exec_ready) << 2)
        pins += mac + struct.pack("<BBBxQ32s", drive, host, clear, now, head.pack() if head else bytes(32))
        if e.exec_ready:
            release, r = outstanding.popleft()
            waits.append(t-release)
            for i, val in enumerate((*struct.unpack("<8I", r.pack()), t)):
                ack[i] = ((ack[i] << 1) & reg.MASK) ^ (ack[i] >> 31) ^ val
        if e.remaining and tx_ready:
            k = 11-e.remaining
            if not k and marks:
                p, serial, stamp = trigger.popleft()
                assert p.last < t and (order.seq_num, order.ts_ns, order.symbol_id) == (serial, stamp, 11)
                first.append(t-p.start)
                last.append(t-p.last)
            data = int.from_bytes(packet[8*k:8*k+8], "little")
            capture += reg.BEAT.pack(t, data, 0x103 if k == 10 else 0xFF)
        if e.launch:
            seq += 1
            order = e.launch
            packet = order_frame(seq, order)
    assert quiet >= 544 and not outstanding and not trigger and len(waits) == len(events)
    assert not any(model.feed.lines) and not model.feed.merged and not model.feed.lookup
    assert not any(model.feed.tree) and not any(model.pipeline) and not model.notify
    assert not model.orders and not model.guard.output and not model.remaining and not model.cancels
    assert all(not x.pending_cancels for x in model.guard.instruments)
    assert len(capture) == seq*11*reg.BEAT.size and seq*11 <= reg.MAX_BEATS
    counts = model.stats.copy()
    final = model.step(n, 3, *previous, 0, None)  # pre-reset sample after the last replay edge
    assert not model.guard.output and all(not x.pending_cancels for x in model.guard.instruments)
    loss, gap, stale, feed, fatal, halted, clock, strategy = final.flags
    state = []
    for key in COUNTERS:
        state.append(counts[key] & reg.MASK)
        if key in ("expected", "missing"):
            state.append(counts[key] >> 32)
    state.append(int(bool(counts["gaps"])) | (int(model.feed.ended) << 1) | (clock << 2) | (strategy << 3)
                 | (halted << 4) | (loss << 8) | (gap << 12) | (stale << 16) | (feed << 20) | (fatal << 24))
    state.append(len(waits))
    for values in final.lanes:
        state.extend(struct.unpack("<10I", tb.LANE.pack(*values)))
    metrics = [len(first)]
    for samples in (first, last):
        metrics += [min(samples, default=0), max(samples, default=0), sum(samples)]
    state += metrics + [seq*11, len(events), n, 0] + ack
    files = {"stim": bytes(rows), "tx": bytes(capture), "state": reg.SNAPSHOT.pack(*state)}
    info = dict(name=name, rows=n, start=tb.BASE, step=step, itch=s.itch, beats=seq*11,
                reports=len(events), max_report_wait=max(waits, default=0),
                latency=dict(zip(reg.LATENCY, metrics)), signature=reg.signature(capture, files["state"]))
    info.update({ext + "_sha256": reg.sha(data) for ext, data in files.items()})
    return info, files, bytes(pins)


def prepare(directory):
    out = Path(directory)
    out.mkdir(parents=True, exist_ok=False)
    _, params, digest = configuration()
    manifest = dict(abi=reg.ABI, rtl_sha256=digest, guard_parameters=params, scenarios=[])
    for name, s, marks, step in scenarios():
        info, files, _ = compile_scenario(name, s, marks, step)
        for ext, data in files.items():
            (out / f"{name}.{ext}").write_bytes(data)
        manifest["scenarios"].append(info)
    reg.write_json(out / "vectors.json", manifest)
    (out / "vectors.sha256").write_text(reg.file_sha(out / "vectors.json") + "\n")
    return reg.load_vectors(out)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    result = prepare(p.parse_args().directory)
    print(f"{len(result['scenarios'])} scenarios, source {result['rtl_sha256']}")
