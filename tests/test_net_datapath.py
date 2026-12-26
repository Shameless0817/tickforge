"""Real, offline Verilator regression for the 64-bit TickForge MAC boundary."""

from __future__ import annotations

import random
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from hardware.net.reference import decode_tx, frame, udp_check
from hardware.net.scoreboard import COUNTERS, GAP_WAIT, ORDER_DEPTH, RX_COUNTERS, Rx, Trace, predict
from tickforge.protocol.adapters import (
    encode_itch5_add_order,
    encode_itch5_order_delete,
    encode_itch5_order_executed,
)
from tickforge.protocol.wire import OrderMsg, TickMsg
from tickforge.risk.guard import verify_frozen_contract

HW = Path(__file__).resolve().parents[1] / "hardware"
NET = HW / "net"
FROZEN = HW / "frozen"
RTL = "net_pkg mold_rx line_merge itch_book order_queue order_tx tickforge_net_top".split()


def build(directory: Path, net: Path = NET, *, fifo: bool = False, gap_wait=None) -> Path:
    if fifo:
        top = "net_async_fifo"
        files = [net / "net_async_fifo.sv"]
        bench = HW / "sim/tb_net_async_fifo.cpp"
    else:
        top = "tickforge_net_top"
        files = [
            FROZEN / "tickforge_wire_pkg.sv", FROZEN / "hard_risk_guard.sv",
            HW / "strategies/autopilot_crypto_v3/rtl/strategy_core.sv", FROZEN / "t2t_shell_wrap.sv",
            *(net / f"{name}.sv" for name in RTL),
        ]
        bench = HW / "sim/tb_net_verilator.cpp"
    args = ["-Wall", "--top-module", top, *files]
    if gap_wait is not None:
        args.append(f"-GGAP_WAIT_CYCLES={gap_wait}")
    lint = subprocess.run(["verilator", "--lint-only", *args], capture_output=True, text=True, timeout=30)
    assert lint.returncode == 0, lint.stderr
    proc = subprocess.run(
        ["verilator", "--cc", "--exe", "--build", "-j", "4", "-CFLAGS", "-std=c++17",
         "--Mdir", directory, *args, bench],
        capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    return directory / f"V{top}"


@pytest.fixture(scope="module")
def sim(tmp_path_factory) -> Path:
    verify_frozen_contract(FROZEN)
    return build(tmp_path_factory.mktemp("net"))


def test_async_fifo(tmp_path: Path) -> None:
    exe = build(tmp_path, fifo=True)
    subprocess.run([exe], check=True, timeout=20)


class Stimulus:
    def __init__(self, *, itch=False):
        self.itch = itch
        self.inputs: list[Rx] = []
        self.now = 4

    def put(self, raw: bytes, line=0, *, at=None, **kw) -> Rx:
        rx = Rx(line, self.now if at is None else at, raw, **kw)
        self.inputs.append(rx)
        self.now = max(self.now, rx.last + 1)
        return rx

    def encode(self, seed=None, *, hold_until=0, kill=()) -> tuple[bytes, bytearray]:
        # Control: reset_n, TX ready, external kill, payload mode. Bound drain
        # even for two entirely full lines. Inactive data lanes are poisoned.
        ctl = bytearray([3]) * (self.now + 8192)
        if seed is not None:
            rng = random.Random(seed)
            for i in range(self.now):
                if rng.randrange(5) == 0:
                    ctl[i] = 1
        ctl[:hold_until] = b"\1" * hold_until
        for i in kill:
            ctl[i] |= 4
        ctl[:4] = bytes([8 if self.itch else 0]) * 4
        wave = bytearray(21 * len(ctl))
        wave[20::21] = ctl
        for rx in self.inputs:
            for i, offset in enumerate(range(0, len(rx.raw), 8)):
                addr = 21 * rx.cycle(i) + 10 * rx.line
                block = rx.raw[offset:offset + 8]
                keep = (1 << len(block)) - 1
                if rx.bad_keep and rx.bad_keep[0] == i:
                    keep = rx.bad_keep[1]
                flags = 1 | (2 if offset + 8 >= len(rx.raw) else 0) | (4 if i == rx.fcs_beat else 0)
                assert not wave[addr + 9], "overlap on a physical MAC"
                struct.pack_into("<8sBB", wave, addr, block.ljust(8, b"\xa5"), keep, flags)
        return bytes(wave), ctl


def run(exe: Path, wave: bytes) -> Trace:
    trace = Trace()
    proc = subprocess.run([exe], input=wave, capture_output=True, timeout=90)
    assert proc.returncode == 0, proc.stderr.decode()
    for row in proc.stdout.decode().splitlines():
        kind, *v = row.split()
        if kind == "T":
            trace.ticks.append((int(v[0]), TickMsg.unpack(bytes.fromhex(v[1]))))
        elif kind == "X":
            trace.frames.append((int(v[0]), int(v[1]), *decode_tx(bytes.fromhex(v[2]))))
        elif kind == "R":
            trace.aborted.append((int(v[0]), int(v[1])))
        elif kind == "W":
            trace.warnings.append((int(v[0]), int(v[1])))
        elif kind == "H":
            trace.halts.append((int(v[0]), int(v[1])))
        elif kind == "F":
            trace.fault_cycle = int(v[0])
        elif kind == "E":
            trace.end_cycle = int(v[0])
        else:
            assert kind == "S"
            trace.stats = dict(zip(COUNTERS, map(int, v), strict=True))
    assert trace.stats["cycles"] * 21 == len(wave)
    return trace


class Mismatch(AssertionError):
    """Only observable differences (not compiler errors/timeouts) kill mutants."""


def compare(actual: Trace, expected: Trace) -> None:
    for name in ("ticks", "frames"):
        got, want = getattr(actual, name), getattr(expected, name)
        for i, (g, w) in enumerate(zip(got, want)):
            if g != w:
                raise Mismatch(f"{name}[{i}]: {g} != {w}")
        if len(got) != len(want):
            raise Mismatch(f"{name} count: {len(got)} != {len(want)}")
    for key, val in expected.stats.items():
        if actual.stats[key] != val:
            raise Mismatch(f"{key}: {actual.stats[key]} != {val}")
    for attr in ("fault_cycle", "end_cycle", "aborted", "warnings", "halts"):
        if getattr(actual, attr) != getattr(expected, attr):
            raise Mismatch(f"{attr}: {getattr(actual, attr)} != {getattr(expected, attr)}")
    for line in ("a_", "b_"):
        assert actual.stats[line + "received"] == sum(actual.stats[line + k] for k in RX_COUNTERS[1:])


def verify(exe: Path, stim: Stimulus, *, gap_wait=GAP_WAIT, **kw) -> Trace:
    wave, ctl = stim.encode(**kw)
    actual = run(exe, wave)
    compare(actual, predict(stim.inputs, ctl, gap_wait=gap_wait))
    assert all(order.action != 0 for *_, order in actual.frames)
    return actual


def native(seq: int, bid: int | None = None) -> bytes:
    px = bid if bid is not None else 10000 + seq % 23
    return TickMsg(0x1020304050000 + seq * 2000, seq, 11, 1, bid_px=px, ask_px=px + 3,
                   bid_qty=55 + seq % 37, ask_qty=32 + seq % 13).pack()


def trading(state: str, loc: int = 11) -> bytes:
    return struct.pack("!cHH6s8scc4s", b"H", loc, 7, bytes(6), b"NVDA    ", state.encode(), b" ", b"T1  ")


def msg(op: str, ref: int, *, loc=11, side=b"B", qty=10, px=1250019,
        new=0, printable=b"Y", ts=0x123456789ABC) -> bytes:
    b = struct.pack("!cHH", op.encode(), loc, 0) + ts.to_bytes(6, "big") + struct.pack("!Q", ref)
    if op in ("A", "F", "P"):
        b += struct.pack("!cI8sI", side, qty, b"NVDA    ", px)
        return b + {"A": b"", "F": b"ABCD", "P": struct.pack("!Q", 987)}[op]
    if op == "U":
        return b + struct.pack("!QII", new, qty, px)
    if op == "D":
        return b
    b += struct.pack("!I", qty)
    if op == "X":
        return b
    b += struct.pack("!Q", 1)
    return b if op == "E" else b + struct.pack("!cI", printable, px)


@pytest.mark.parametrize("itch", [False, True])
@pytest.mark.parametrize("vlan", [False, True])
def test_latency(sim, itch, vlan):
    s = Stimulus(itch=itch)
    # The momentum strategy needs a baseline and then a price change.
    if itch:
        s.put(frame(0, 1, [trading("T"), msg("A", 1), msg("F", 2, side=b"S", px=1250031)]))
        trigger = frame(1, 4, [msg("A", 3, px=1250020)], vlan=vlan)
    else:
        s.put(frame(0, 1, [native(1)]))
        trigger = frame(1, 2, [native(2)], vlan=vlan)
    s.now += 64
    rx = s.put(trigger, 1)
    tr = verify(sim, s)
    assert len(tr.frames) == 1 and tr.frames[0][3].action == 1
    first = tr.frames[0][0]
    assert first - rx.last == (13 if itch else 7)
    assert first - rx.start == (25 if itch else 18 + int(vlan))
    print(f"latency itch={itch} vlan={vlan} bytes={len(trigger)} "
          f"RX.first->TX.first={first-rx.start} RX.last->TX.first={first-rx.last} cycles")


def flip(b: bytes, pos: int) -> bytes:
    v = bytearray(b)
    v[pos] ^= 1
    return bytes(v)


def rejection_vectors() -> Stimulus:
    s = Stimulus()
    s.put(frame(0, 1, [native(1)]))
    s.put(frame(0, 2, [native(2, 20000)]), fcs_beat=11)
    s.put(flip(frame(0, 2, [native(2, 20001)]), 24))
    s.put(frame(0, 2, [native(2, 20002)], port=18002))
    s.put(frame(0, 2, [native(2, 20003)], count=2))
    # A tie with distinguishable payloads, then a partial overlap.
    p = s.put(frame(0, 2, [native(2), native(3)]))
    s.put(frame(1, 2, [native(2, 29999), native(3, 29998)]), 1, at=p.start)
    s.put(frame(1, 3, [native(3), native(4), native(5)], vlan=True), 1)
    s.put(frame(0, 6, [native(6)]))
    return s


def test_native_atomic_reject_and_overlap(sim):
    tr = verify(sim, rejection_vectors(), seed=77)
    assert len(tr.ticks) == 6 and tr.stats["duplicates"] == 3
    assert tr.stats["a_fcs"] == 1 and tr.stats["a_malformed"] == 2 and tr.stats["a_filtered"] == 1
    assert tr.stats["a_warning"] and not tr.stats["fault"] and len(tr.frames) == 5


def foreign_traffic():
    s = Stimulus()
    for i in range(1, 60):
        s.put(frame(0, i, [native(i)]))
        if i != 10:
            continue
        # Even if the rest of the header is corrupt or tuser asserted, an
        # absent/mismatched tuple is not evidence of damage to this feed.
        for vlan in (False, True):
            good = frame(0, 11, [native(11)], vlan=vlan)
            eth = 18 if vlan else 14
            for size in range(1, eth + 24):
                s.put(good[:size])
            for proto in (1, 6):
                s.put(good[:eth+9] + bytes([proto]) + good[eth+10:])
            for dst in (0xEF010204, 0xEE010203):
                s.put(frame(0, 11, [b"bad block"], vlan=vlan, group=dst), fcs_beat=1)
            for opt in (0, 4, 40):
                s.put(frame(0, 11, [b""], port=3333, vlan=vlan, options=bytes(opt)))
            s.put(flip(good, 2) + bytes(2000))
            for typ in ("0806", "88cc", "86dd"):
                s.put(good[:eth-2] + bytes.fromhex(typ) + bytes(46))
        for dst, typ in (("ffffffffffff", "0806"), ("0180c200000e", "88cc"), ("333300000001", "86dd")):
            s.put(bytes.fromhex(dst + "020000000099" + typ) + bytes(46))
    return s


def test_foreign_traffic_filtered_before_errors(sim):
    s = foreign_traffic()
    tr = verify(sim, s)
    assert tr.stats["a_filtered"] == len(s.inputs) - 59
    assert not tr.warnings and not tr.stats["fault"] and len(tr.frames) == 58


def line_damage(bad_line=1):
    s = Stimulus()
    other = 1 - bad_line
    s.put(frame(other, 1, [native(1)]), other)
    pkt = frame(bad_line, 2, [native(2)])
    s.put(pkt, bad_line, fcs_beat=11)
    s.put(pkt[:38], bad_line)  # complete routing tuple, no Mold payload
    s.put(frame(bad_line, 2, [native(2)], session=b"NOTOURS   "), bad_line)
    s.put(flip(pkt, 24), bad_line)
    s.put(frame(bad_line, 3, [native(3)]), bad_line)
    s.now += 80
    s.put(frame(other, 2, [native(2)]), other)
    return s


@pytest.mark.parametrize("line", [0, 1])
def test_single_line_damage_with_recovery(sim, line):
    s = line_damage(line)
    tr = verify(sim, s)
    assert tr.warnings == [(s.inputs[1].last + 2, 1 << line)]
    assert tr.stats[("a_", "b_")[line] + "malformed"] == 3
    assert not tr.stats["fault"] and not tr.stats["gap"] and len(tr.frames) == 2


def test_udp_negative_zero(sim):
    # Force a computed checksum of zero by choosing the first timestamp
    # word. decode_tx also requires a NONZERO transmitted checksum (ffff).
    prefix = struct.pack("!HHHHQ", 19000, 19001, 48, 0, 1)
    zero_ts = OrderMsg(0, 2, 11, 1, bid_px=10005, bid_qty=16).pack()
    word = udp_check(0xC0000201, 0xC0000202, prefix + zero_ts)
    trigger = struct.pack("!H", word) + bytes(6) + native(2)[8:]
    s = Stimulus()
    s.put(frame(0, 1, [native(1), trigger]))
    tr = verify(sim, s)
    assert udp_check(0xC0000201, 0xC0000202, prefix + tr.frames[0][3].pack()) == 0


def test_native_headers_controls_and_sequence_width(sim):
    s = Stimulus()
    tagged = frame(0, 1, [native(1)], vlan=True)
    for raw in (
        tagged[:12] + bytes.fromhex("81000000") + tagged[12:],  # stacked VLAN
        frame(0, 0, [native(1)]), frame(0, (1 << 64) - 1, [native(1)]),
        frame(0, 1, [], count=1), frame(0, 1, [], trailer=b"x"),
        frame(0, 1, [native(1)], count=0xFFFF), frame(0, 1, [native(1)], options=b"\x01" * 4),
        frame(0, 1, [native(1)], flags=1), frame(0, 1, [native(1)], flags=0x2000),
        frame(0, 1, [native(1)], flags=0x8000), frame(0, 1, [native(1)], session=b"DIFFERENT!"),
        frame(0, 1, [native(1), native(2)[:-1]]), frame(0, 1, [native(1), bytes(32)], count=1),
        frame(0, 1, [native(1), TickMsg(8, 3, 11, 8).pack()]),
        frame(0, 1, [b"", native(1)]), frame(0, 1, [TickMsg(0, 1, 11, 4).pack()]),
        frame(0, 1, [native(1), native(2)], checked=False)[:-1],
        flip(frame(0, 1, [native(1)]), 39), flip(frame(0, 1, [native(1)]), -1),
        frame(0, 1, [native(1)]) + bytes(4200),
    ):
        s.put(raw)
    s.put(frame(0, 1, [TickMsg(0, 1, 11, 1).pack(), native(2)]), bubble=12)
    s.put(frame(0, 1, [native(1)]), bad_keep=(11, 0))
    s.put(frame(0, 1, [native(1)]), bad_keep=(11, 0xF7))
    s.put(frame(0, 1, [native(1)]), fcs_beat=3)
    s.put(frame(0, 1, [], checked=False))
    s.put(frame(0, 1, [native(1)], flags=0, checked=False), bubble=8)
    s.put(frame(0, 2, [], vlan=True))
    big = (1 << 63) + 7
    s.put(frame(1, big, [], vlan=True), 1)  # heartbeat reveals a gap, does not consume a sequence
    s.put(frame(1, big, [native(2)]), 1)
    s.put(frame(0, 1, [native(1)]))  # stale
    s.put(frame(0, big + 1, [], count=0xFFFF))
    s.put(frame(1, big + 1, [], count=0xFFFF), 1)
    s.put(frame(0, big + 1, [native(4)]))
    tr = verify(sim, s)
    assert len(tr.ticks) == 2 and tr.stats["missing"] == big - 2 and tr.stats["gaps"] == 1
    assert tr.stats["heartbeats"] == 3 and tr.stats["ends"] == 2 and tr.stats["after_end"] == 1


def itch_vectors() -> Stimulus:
    s = Stimulus(itch=True)
    ref = 0x1011121314151617
    messages = [
        trading("T"),
        msg("A", ref, qty=100), msg("F", 2, qty=80, side=b"S", px=1250061),
        msg("A", 3, qty=13), msg("A", 4, px=1250005), msg("A", 5, loc=42, px=830000),
        msg("F", 6, loc=42, px=830077, side=b"S"), msg("X", ref, qty=50),
        msg("E", 2, qty=20), msg("C", 2, qty=11, printable=b"N", px=1250053),
        msg("C", 2, qty=17, px=1250051), msg("U", ref, new=7, px=1250034, qty=35),
        msg("E", 7, qty=31), msg("D", 7), msg("X", 3, qty=13),
        msg("P", 0, px=1250031), msg("D", 123, loc=77), msg("D", 4),
        msg("D", 2), msg("E", 6, qty=10, loc=42),
    ]
    s.put(frame(0, 1, messages, vlan=True))
    s.put(frame(1, 1, messages), 1, at=8, bubble=13)
    return s


def test_itch_reference_offsets_and_book(sim):
    args = dict(stock_locate=11, timestamp_ns=0x123456789ABC, order_ref=7)
    assert msg("A", 7) == encode_itch5_add_order(
        **args, side_buy=True, shares=10, stock="NVDA", price_x10000=1250019)[2:]
    assert msg("E", 7) == encode_itch5_order_executed(**args, executed_shares=10)[2:]
    assert msg("D", 7) == encode_itch5_order_delete(**args)[2:]
    tr = verify(sim, itch_vectors(), seed=311)
    ticks = [t for _, t in tr.ticks]
    assert tr.stats["ignored"] == 1 and tr.stats["duplicates"] == 20
    assert not tr.stats["fault"] and ticks[2].bid_qty == 113
    assert [(t.bid_px, t.side) for t in ticks if t.msg_type == 3] == [
        (1250061, 0), (1250051, 0), (1250034, 1), (1250031, 0), (830077, 0)]
    assert all(o.symbol_id == 11 for *_, o in tr.frames)
    assert any(t.bid_px == 1250005 for t in ticks)


def test_all_itch_lengths_mixed_and_malformed(sim):
    # Exact contiguous field-table sizes from Nasdaq TotalView-ITCH 5.0.
    admin = {"S": 12, "R": 39, "Y": 20, "L": 26, "V": 35, "W": 12, "K": 28,
             "J": 35, "h": 21, "Q": 40, "B": 19, "I": 50, "N": 20, "O": 48}
    blocks = [struct.pack("!cHH6s", k.encode(), 0 if k in "SVWK" else 11, 42, bytes(6))
              + b"Q".ljust(size-11, b" ") for k, size in admin.items()]
    blocks += [trading("T"), msg("A", 1, qty=100), msg("F", 2, side=b"S", px=1250040),
               msg("E", 1), msg("C", 1), msg("X", 1), msg("D", 1), msg("U", 2, new=3), msg("P", 0)]
    assert len({b[0] for b in blocks}) == 23
    s = Stimulus(itch=True)
    for b in blocks:
        for wrong in (b[:-1], b + b"\0"):
            s.put(frame(0, 1, [msg("A", 99), wrong]))
    s.put(frame(0, 1, [b"Z" + bytes(38)]))
    s.put(frame(0, 1, [msg("P", 0, px=2_000_000_001)]))
    s.put(frame(0, 1, blocks, vlan=True))
    seq = 24
    # Cover every possible lane for S,W,I,O and their length prefixes.
    for pad in range(8):
        batch = [msg("D", 1, loc=77)] * pad + [b for b in blocks if b[0] in b"SWIO"] + [msg("P", 0)]
        s.put(frame(0, seq, batch), bubble=9)
        seq += len(batch)
    tr = verify(sim, s)
    assert tr.stats["a_malformed"] == 48 and tr.stats["accepted"] == seq - 1
    assert tr.stats["skipped"] == 14 + 8*4 and tr.stats["ignored"] == 14 + 8*4 + sum(range(8))
    assert not tr.stats["fault"] and not tr.stats["book_errors"]


def trading_vectors():
    s = Stimulus(itch=True)
    s.put(frame(0, 1, [msg("A", 1, px=10000), msg("F", 2, side=b"S", px=10050)]))
    # Absent from the spin -> halted. Actions for 42 and 77 must not change
    # trading eligibility on 11. The reason is not the state (offset 19).
    seq, ref = 3, 1
    for state, loc in [("", 0), ("T", 42), ("T", 11), ("H", 42), ("H", 77),
                       ("H", 11), ("T", 11), ("P", 11), ("T", 11), ("Q", 11),
                       ("T", 11), ("?", 11), ("T", 11)]:
        block = [trading(state, loc)] if state else []
        block.append(msg("U", ref, new=ref + 2, px=10000 + ref))
        ref += 2
        s.put(frame(0, seq, block, vlan=bool(seq % 2)))
        seq += len(block)
    return s


def test_stock_trading_action(sim):
    tr = verify(sim, trading_vectors())
    assert [o.seq_num for *_, o in tr.frames] == [7, 9, 11, 15, 19, 23, 27]
    assert tr.stats["halted"] == 2 and tr.stats["no_action"] == 6
    assert not tr.stats["fault"] and tr.stats["ignored"] == 1


def test_halt_invalidates_queued_quotes_even_after_resume(sim):
    s = Stimulus(itch=True)
    b = [trading("T"), msg("A", 1, px=10000), msg("F", 2, side=b"S", px=10050)]
    b += [msg("A", i, px=10000 + i) for i in range(3, 13)]
    b += [trading("P"), msg("A", 13, px=10013), trading("T"), msg("A", 14, px=10014)]
    s.put(frame(0, 1, b))
    tr = verify(sim, s, hold_until=s.now + 100)
    assert [o.seq_num for *_, o in tr.frames] == [4, len(b)]  # already launched, then fresh
    assert tr.stats["voided"] == 9 and tr.stats["no_action"] == 1


@pytest.mark.parametrize(("blocks", "error"), [
    ([msg("D", 1)], 1),
    ([msg("A", 1), msg("F", 1)], 1),
    ([msg("A", 1), msg("D", 1, loc=42)], 1),
    ([msg("A", 1), msg("A", 2), msg("U", 1, new=2)], 1),
    ([msg("A", 1), msg("X", 1, qty=11)], 4),
    ([msg("A", 1), msg("E", 1, qty=11)], 4),
    ([msg("A", i + 1) for i in range(17)], 2),
    ([msg("A", 1, qty=0xFFFFFFFF), msg("A", 2, qty=1)], 8),
])
def test_itch_fault_stops_book(sim, blocks, error):
    s = Stimulus(itch=True)
    s.put(frame(0, 1, blocks + [msg("P", 0)]))
    s.put(frame(0, len(blocks) + 2, [msg("A", 100)]))
    tr = verify(sim, s)
    assert tr.stats["book_errors"] == error and len(tr.ticks) == len(blocks) - 1
    assert tr.stats["fault"] and not tr.frames


def test_itch_malformed_then_gap(sim):
    s = Stimulus(itch=True)
    for bad in (msg("F", 1)[:-4], msg("C", 1, printable=b"?"), msg("A", 1, side=b"?"),
                msg("E", 1)[:23], msg("P", 0, qty=0), msg("P", 0, ts=86_400_000_000_000),
                b"Z" + bytes(18)):
        s.put(frame(0, 1, [msg("A", 7), bad]))
    s.put(frame(1, 1, [msg("A", 7)]), 1)  # intact B copy, no missing sequence
    s.put(frame(0, 4, []))
    s.put(frame(0, 4, [msg("A", 9), msg("P", 0)]))
    tr = verify(sim, s)
    assert tr.stats["a_malformed"] == 7 and tr.stats["book_errors"] == 16
    assert tr.stats["missing"] == 2 and len(tr.ticks) == 1


def test_itch_late_fcs_and_full_table_reuse(sim):
    s = Stimulus(itch=True)
    bodies = [msg("A", i, px=10000 + i) for i in range(1, 17)]
    bad = frame(0, 1, bodies + [msg("D", 99)])
    s.put(bad, fcs_beat=(len(bad) - 1) // 8)
    s.put(frame(1, 1, bodies), 1)
    s.put(frame(0, 17, [msg("U", 16, new=17, px=10004), msg("D", 15),
                         msg("F", 18, side=b"S", px=10020)]))
    tr = verify(sim, s)
    assert not tr.stats["book_errors"] and not tr.stats["fault"] and tr.stats["a_fcs"] == 1
    assert tr.stats["a_warning"]
    assert len(tr.ticks) == 19 and tr.ticks[-1][1].bid_px == 10014


def skewed(lag, line=0):
    s = Stimulus()
    s.put(frame(line, 1, [native(1)]), line)
    held = s.put(frame(line, 3, [native(3)]), line)
    s.put(frame(1-line, 2, [native(2)]), 1-line, at=held.start + lag)
    return s


@pytest.mark.parametrize("line", [0, 1])
@pytest.mark.parametrize("lag", [GAP_WAIT-1, GAP_WAIT, GAP_WAIT+1])
def test_gap_deadline(sim, lag, line):
    s = skewed(lag, line)
    tr = verify(sim, s)
    if lag <= GAP_WAIT:
        assert not tr.stats["gap"] and len(tr.frames) == 2
        assert [tick.seq_num for _, tick in tr.ticks] == [1, 2, 3]
    else:
        assert tr.stats["gap"] == tr.stats["missing"] == tr.stats["duplicates"] == 1
        assert tr.fault_cycle == s.inputs[1].last + 4 + GAP_WAIT
        assert not tr.frames and tr.stats["no_action"] == 1


def test_nondefault_gap_parameter(tmp_path):
    exe = build(tmp_path, gap_wait=9)
    for lag in (8, 9, 10):
        tr = verify(exe, skewed(lag), gap_wait=9)
        assert tr.stats["gap"] == int(lag > 9)


def test_drop_on_a_with_b_lagging_400(sim):
    s = Stimulus()
    for i in range(1, 60):
        start = 4 + 60*i
        if i != 10:
            s.put(frame(0, i, [native(i)]), at=start)
        s.put(frame(1, i, [native(i)]), 1, at=start + 400)
    tr = verify(sim, s)
    assert not tr.stats["fault"] and not tr.warnings
    assert len(tr.ticks) == 59 and len(tr.frames) == 58 and tr.stats["duplicates"] == 58


def test_both_heads_ahead_choose_nearest(sim):
    s = Stimulus()
    s.put(frame(0, 1, [native(1)]))
    s.put(frame(0, 6, [native(6)]))
    near = s.put(frame(1, 4, [native(4), native(5)]), 1)
    tr = verify(sim, s)
    assert [t.seq_num for _, t in tr.ticks] == [1, 4, 5, 6]
    assert tr.fault_cycle == near.last + 4 and tr.stats["missing"] == 2
    assert tr.stats["no_action"] == 3 and not tr.frames


def test_both_lines_silent_until_heartbeat(sim):
    s = Stimulus()
    s.put(frame(0, 1, [native(1), native(2)]))
    # Without a new sequence observation neither silence nor damaged final
    # copies can prove a gap. Liveness/staleness needs an independent guard.
    s.now += 4 * GAP_WAIT
    tr = verify(sim, s)
    assert not tr.warnings and not tr.stats["fault"] and tr.stats["expected"] == 3
    for line in (0, 1):
        s.put(frame(line, 3, [native(3)]), line, fcs_beat=11)
    s.now += 4 * GAP_WAIT
    tr = verify(sim, s)
    assert tr.warnings[-1][1] == 3 and not tr.stats["fault"] and tr.stats["expected"] == 3
    hb = s.put(frame(0, 4, []))
    tr = verify(sim, s)
    assert tr.fault_cycle == hb.last + GAP_WAIT + 4 and tr.stats["missing"] == 1
    # Same evidence, but B repairs the gap exactly on the deadline.
    s.put(frame(1, 3, [native(3)]), 1, at=hb.last + GAP_WAIT - 11)
    tr = verify(sim, s)
    assert not tr.stats["fault"] and tr.stats["heartbeats"] == 1 and len(tr.frames) == 2


def eos_race():
    s = Stimulus()
    s.put(frame(0, 1, [native(1)]))
    trigger = s.put(frame(0, 2, [native(2)]))
    # EOS becomes visible exactly as the guard evaluates the candidate.
    s.put(frame(1, 3, [], count=0xFFFF), 1, at=trigger.last + 1 - 7)
    return s


def test_end_session_stops_candidate_and_backlog(sim):
    tr = verify(sim, eos_race())
    assert tr.stats["ended"] and not tr.stats["fault"] and not tr.frames
    assert tr.stats["no_action"] == tr.stats["rejects"] == 1
    s = Stimulus()
    s.put(frame(0, 1, [native(i) for i in range(1, 31)]))
    s.put(frame(0, 31, [], count=0xFFFF))
    tr = verify(sim, s)
    assert tr.stats["ended"] and tr.stats["voided"] > 0 and tr.frames
    assert all(first <= tr.end_cycle for first, *_ in tr.frames)


def test_duplicates_do_not_extend_the_gap_wait(sim):
    # A shows a hole at sequence 2. B keeps repeating sequence 1, which can never
    # fill it, so the deadline must still expire on time and stop trading.
    s = Stimulus()
    s.put(frame(0, 1, [native(1)]), at=4)
    s.put(frame(1, 1, [native(1)]), 1, at=4)
    hole = s.put(frame(0, 3, [native(3)]), at=60)
    for i in range(12):
        s.put(frame(1, 1, [native(1)]), 1, at=100 + 100 * i)
    tr = verify(sim, s)
    assert tr.stats["gaps"] == 1 and tr.stats["missing"] == 1 and tr.stats["duplicates"] == 13
    assert 512 <= tr.fault_cycle - hole.last < 530


def test_gap_size_is_counted_once_while_the_book_is_busy(sim):
    # The book takes a message every other cycle. A alone supplies them, so the
    # jump waits at the head of both lines behind a full output register.
    s = Stimulus(itch=True)
    s.put(frame(0, 1, [trading("T")] + [msg("A", i, px=1250000 + i) for i in range(1, 16)]))
    start = s.now
    for line in (0, 1):
        s.put(frame(line, 24, [msg("D", 1), msg("D", 2)]), line, at=start)
    tr = verify(sim, s)
    assert tr.stats["gaps"] == 1 and tr.stats["missing"] == 7


def test_data_after_the_session_end_is_not_a_gap(sim):
    s = Stimulus()
    s.put(frame(0, 1, [native(1)]))
    s.put(frame(0, 2, [], count=0xFFFF))
    s.now += 20
    s.put(frame(0, 9, [native(9)]))
    tr = verify(sim, s)
    assert tr.stats["after_end"] == 1 and tr.stats["gaps"] == tr.stats["missing"] == 0


def test_both_lines_at_wire_rate(sim):
    s = Stimulus()
    # Both ports continuously valid. B leads A by three cycles and wins
    # even though A and B intentionally disagree on the body.
    for i in range(1200):
        s.put(frame(1, i + 1, [native(i + 1)]), 1, at=4 + 12*i)
        s.put(frame(0, i + 1, [native(i + 1, 70000)]), at=7 + 12*i)
    tr = verify(sim, s)
    assert len(tr.frames) == 1199 and tr.stats["duplicates"] == 1200
    assert not tr.stats["fault"] and all(t.bid_px < 70000 for _, t in tr.ticks)


def burst(width, spacing_ns=5, limit=4000):
    s = Stimulus()
    for first in range(1, limit, width):
        blocks = [struct.pack("<Q", 10**9 + i * spacing_ns) + native(i)[8:]
                  for i in range(first, first + width)]
        s.put(frame(0, first, blocks))
    return s


@pytest.mark.parametrize("width", [1, 2, 4, 8, 42])
@pytest.mark.parametrize("spacing_ns", [5, 10, 2000])
def test_wire_rate_bursts(sim, width, spacing_ns):
    s = burst(width, spacing_ns)
    tr = verify(sim, s)
    st = tr.stats
    assert not tr.warnings and not st["fault"] and st["a_overflow"] == 0
    assert len(tr.ticks) == width * len(s.inputs)
    assert len(tr.frames) + st["no_action"] == len(tr.ticks) - 1
    assert st["no_action"] == st["rejects"] and st["high_water"] <= ORDER_DEPTH
    if spacing_ns == 5:
        # 200 ticks per 1000 ns; the first price seeds the strategy.
        windows, tail = divmod(len(tr.ticks) - 1, 200)
        assert len(tr.frames) == windows * 64 + min(64, tail) and st["throttled"] == 0
    elif spacing_ns == 10:
        # Even at the limiter's 64/100 fraction, k >= 4 needs more
        # serializer bandwidth than we have.
        assert bool(st["throttled"]) == (width >= 4)
    else:
        # At 2 us/tick the limiter admits every candidate. Two or more
        # per datagram permanently exceed the 11-cycle serializer rate.
        assert st["no_action"] == st["throttled"]
        assert bool(st["throttled"]) == (width > 1)
    print(f"burst k={width} dt={spacing_ns} ticks={len(tr.ticks)} TX={len(tr.frames)} "
          f"NO_ACTION={st['no_action']} pressure={st['throttled']} HWM={st['high_water']}")


def test_cancel_through_full_order_fifo_and_kill(sim):
    s = burst(42, 2000, limit=85)
    fill = TickMsg(1_000_170_000, 85, 11, 4, side=0, bid_qty=1).pack()
    unwind = TickMsg(1_000_174_000, 87, 11, 4, side=1, bid_qty=1).pack()
    s.put(frame(0, 85, [fill, native(86), unwind]))
    # The credit reserved for the cancel prevents it blocking hundreds of
    # new candidates behind it. They must retire locally with TX still down.
    for seq in range(88, 760, 42):
        s.put(frame(0, seq, [native(i) for i in range(seq, seq+42)]))
    tr = verify(sim, s, hold_until=s.now + 400)
    assert tr.stats["high_water"] == ORDER_DEPTH and tr.stats["throttled"]
    assert len(tr.ticks) == 759 and not tr.warnings and tr.ticks[-1][0] < s.now + 400
    assert not tr.stats["fault"] and tr.frames[-1][3].action == 3
    tr = verify(sim, s, kill=range(4, s.now + 100))
    assert len(tr.frames) == 1 and tr.frames[0][3].action == 3


def overflow_recovery():
    s = Stimulus(itch=True)
    event = b"S" + bytes(10) + b"Q"
    # Hold seq 2 while 257 blocks fill A's register + 256 slots. B's seq 1
    # is merged on the edge of A's failed first reservation. A starts draining
    # next edge: there is room at tlast but the frame must still roll back.
    for start, count in ((2, 103), (105, 103), (208, 51)):
        s.put(frame(0, start, [event] * count))
    failed = s.put(frame(0, 259, [event] * 8))
    s.put(frame(1, 1, [event]), 1, at=failed.start - 3)
    s.put(frame(1, 259, [event] * 8), 1)
    s.put(frame(0, 267, [trading("T"), msg("A", 1), msg("A", 2, side=b"S", px=1250080),
                         msg("A", 3, px=1250020)]))
    return s


def test_held_fifo_atomic_overflow_and_recovery(sim):
    tr = verify(sim, overflow_recovery())
    assert tr.stats["a_overflow"] == 1 and tr.stats["a_warning"]
    assert tr.stats["skipped"] == 266 and tr.stats["accepted"] == 270
    assert not tr.stats["fault"] and not tr.stats["duplicates"] and len(tr.frames) == 1


def test_maximum_batches_and_external_kill(sim):
    s = Stimulus()
    s.put(frame(0, 1, [native(i) for i in range(1, 43)], vlan=True))
    s.put(frame(0, 43, [native(i) for i in range(43, 85)]))
    tr = verify(sim, s, seed=98, kill=range(330, 550))
    assert tr.stats["no_action"] == tr.stats["rejects"] > 0 and not tr.stats["fault"]
    assert tr.stats["voided"] > 0 and tr.frames
    s = Stimulus(itch=True)
    # D has stride 21, exercising every byte alignment including a split length.
    s.put(frame(0, 1, [msg("D", i, loc=77) for i in range(68)] + [msg("P", 0)], vlan=True))
    s.put(frame(0, 1, [msg("D", i, loc=77) for i in range(69)], vlan=True))
    mtu = frame(0, 70, [msg("D", 1, loc=77)]*66 + [msg("E", 2, loc=77)]*2, vlan=True)
    assert len(mtu) == 1518
    s.put(mtu)
    s.put(frame(0, 138, [msg("P", 0)], checked=False))
    tr = verify(sim, s)
    assert tr.stats["a_malformed"] == 1 and tr.stats["ignored"] == 137 and len(tr.ticks) == 1


def test_mid_frame_reset(sim):
    # Reset the MAC and top together with a TX frame in flight, and A and B
    # both inside frames containing already-complete speculative blocks.
    before = Stimulus()
    before.put(frame(0, 1, [native(i) for i in range(1, 8)]))
    for line in (0, 1):
        before.put(frame(line, 8, [native(i) for i in range(8, 40)]), line, at=before.inputs[0].last + 1)
    prefix, ctl = before.encode()
    pre = predict(before.inputs, ctl)
    first_tx = pre.frames[0][0]
    cut = first_tx + 7
    assert all(p.start + 11 < cut < p.last for p in before.inputs[1:])
    after = Stimulus()
    after.put(frame(1, 1, [native(1, 8888), native(2, 8889)], vlan=True), 1)
    suffix, ctl = after.encode()
    tr = run(sim, prefix[:cut * 21] + suffix)
    assert tr.aborted == [(cut, 56)]
    assert [(c, tick) for c, tick in tr.ticks if c < cut] == [(c, tick) for c, tick in pre.ticks if c < cut]
    tr.aborted.clear()
    tr.ticks = [(t-cut, tick) for t, tick in tr.ticks if t >= cut]
    tr.frames = [(a-cut, b-cut, seq, order) for a, b, seq, order in tr.frames]
    tr.stats["cycles"] -= cut
    compare(tr, predict(after.inputs, ctl))


def test_random_itch_book(sim):
    rng = random.Random(503)
    s = Stimulus(itch=True)
    live = {}
    s.put(frame(0, 1, [trading("T")]))
    seq = 2
    for _ in range(750):
        line = rng.randrange(2)
        batch = []
        for i in range(rng.randint(1, 12)):
            key = (seq + i) << 32 | rng.randrange(256)
            px = 1250000 + rng.randrange(15)
            ts = 0x123400000000 + 173 * (seq + i)
            if not live or (len(live) < 14 and rng.random() < 0.34):
                loc, side, qty = rng.choice((11, 42)), rng.choice((b"B", b"S")), rng.randint(1, 1000)
                live[key] = loc, side, qty
                b = msg(rng.choice("AF"), key, loc=loc, side=side, qty=qty,
                        px=px + 30 * (side == b"S"), ts=ts)
            else:
                ref = rng.choice(list(live))
                loc, side, left = live[ref]
                op = rng.choice("ECXDUP")
                qty = rng.randint(1, left)
                if op == "U":
                    del live[ref]
                    live[key] = loc, side, qty
                elif op != "P":
                    if op == "D" or qty == left:
                        del live[ref]
                    else:
                        live[ref] = loc, side, left - qty
                b = msg(op, 0 if op == "P" else ref, loc=loc, qty=qty, new=key, ts=ts,
                        px=px + 30 * (side == b"S"), printable=rng.choice((b"Y", b"N")))
            batch.append(b)
        start = s.now
        s.put(frame(line, seq, batch, vlan=bool(rng.getrandbits(1))), line)
        if rng.randrange(3) == 0:
            s.put(frame(1-line, seq, batch), 1-line, at=start + rng.randrange(9))
        seq += len(batch)
        s.now += rng.randrange(12)
    tr = verify(sim, s, seed=503)
    assert not tr.stats["fault"] and tr.stats["accepted"] == seq - 1
    assert len(tr.frames) > 500 and tr.stats["stalls"] > 500
    print(f"ITCH seed=503 frames={len(s.inputs)} messages={seq-1} ticks={len(tr.ticks)} TX={len(tr.frames)}")


def random_body(rng: random.Random, seq: int) -> bytes:
    kind = rng.choice((1, 1, 1, 1, 1, 1, 1, 2, 3, 4))
    if kind == 1:
        return native(seq, 10000 + rng.randrange(200))
    return TickMsg(0x1010203000000 + seq * 173, seq, 11, kind, side=rng.randrange(2),
                   level_idx=rng.randrange(4), venue_id=3, bid_px=10000 + rng.randrange(200),
                   bid_qty=rng.randint(1, 4)).pack()


@pytest.mark.parametrize("seed", [20261220, 20261221, 20261222])
def test_random_network(sim, seed):
    rng = random.Random(seed)
    s = Stimulus()
    seq = 1
    faults = ("trunc oversized fcs ip udp port mac group fragment options short length count "
              "session keep heartbeat gap duplicate").split()
    for i in range(18000):
        # First run a clean epoch so random TX includes many approved orders
        # before sticky feed kill. Remaining frames stress the fail-closed path.
        clean = i < 2048
        op = "good" if clean or rng.random() < 0.44 else rng.choice(faults)
        line, vlan = rng.randrange(2), bool(rng.getrandbits(1))
        if op == "gap":
            seq += rng.randint(1, 18)
        first = seq - 1 if op == "duplicate" else seq
        n = 1 if clean or op == "duplicate" else rng.choice((1, 1, 1, 2, 3, 4, 7))
        bodies = [random_body(rng, first + j) for j in range(n)]
        if op == "heartbeat":
            bodies = []
        if op == "oversized":
            bodies = [bodies[0]] * 43  # IP length 1510, correct checksums
        if op == "short":
            bodies[-1] = bodies[-1][:-1]
        args = {}
        if op == "port":
            args["port"] = 33333
        if op == "group":
            args["group"] = 0xEF810203
        if op == "fragment":
            args["flags"] = rng.choice((1, 0x2000, 0x0132))
        if op == "options":
            args["options"] = b"\x01" * 4
        if op == "count":
            args["count"] = n + 1
        if op == "session":
            args["session"] = b"FOREIGN   "
        checked = op == "udp" or (op != "length" and rng.randrange(4) != 0)
        raw = frame(line, first, bodies, vlan=vlan, checked=checked, **args)
        if op == "trunc":
            raw = raw[:rng.randrange(1, len(raw))]
        elif op in ("ip", "udp", "mac", "length"):
            raw = flip(raw, {"ip": 24 + 4 * vlan, "udp": -1, "mac": 2, "length": -33}[op])
        kw = {}
        if op == "fcs":
            kw["fcs_beat"] = (len(raw) - 1) // 8
        if op == "keep":
            kw["bad_keep"] = (rng.randrange(len(raw) // 8), 0x5F)
        if rng.randrange(12) == 0:
            kw["bubble"] = rng.randrange((len(raw) + 7) // 8)
        rx = s.put(raw, line, **kw)
        if op in ("good", "gap"):
            seq += n
            if rng.randrange(3) == 0:
                s.put(frame(1-line, first, bodies, vlan=not vlan), 1-line, at=rx.start + rng.randrange(9))
        elif op in ("fcs", "ip", "udp") and rng.randrange(2):
            s.put(frame(1-line, first, bodies), 1-line, at=rx.start + rng.randrange(6))
            seq += n
        if rng.random() < 0.2:
            s.now += rng.randint(1, 3)
    s.put(frame(0, seq, [], count=0xFFFF))
    tr = verify(sim, s, seed=seed)
    st = tr.stats
    assert len(s.inputs) == st["a_received"] + st["b_received"]
    assert st["ends"] == 1 and st["gaps"] and st["duplicates"] and st["stalls"]
    assert sum(o.action in (1, 2) for *_, o in tr.frames) > 200
    counts = {k: st["a_" + k] + st["b_" + k] for k in RX_COUNTERS}
    print(f"native seed={seed} {counts} ticks={len(tr.ticks)} TX={len(tr.frames)} "
          f"duplicates={st['duplicates']} gaps={st['gaps']} stalls={st['stalls']}")


@pytest.mark.parametrize("itch", [False, True])
def test_random_bytes_and_bit_flips(sim, itch):
    seed = 7001 + int(itch)
    rng = random.Random(seed)
    s = Stimulus(itch=itch)
    for i in range(2048):
        lane = rng.randrange(2)
        s.put(rng.randbytes(rng.randint(1, 512)), lane)
        sentinel = frame(lane, i + 1, [msg("P", 0) if itch else native(i + 1)], vlan=bool(i % 2))
        s.put(flip(sentinel, rng.randrange(len(sentinel))), lane)
        s.put(sentinel, lane)
    tr = verify(sim, s, seed=seed)
    assert len(tr.ticks) == 2048
    print(f"fuzz seed={seed}: 2048 random, 2048 one-bit flips, 2048 sentinels")


# Every mutant is separately linted, compiled and run against the SAME
# byte/cycle oracle and corpus as the original. No exceptions for build errors.
MUTANTS = {
    "fcs": ("mold_rx", "if (finish_q.fcs)", "if (finish_q.fcs && finish_q.filtered)"),
    "ip_checksum": ("mold_rx", "fold(ip_sum) != 16'hffff", "fold(ip_sum) == 16'h1234"),
    "port": ("mold_rx", "port == DST_PORT", "port >= DST_PORT"),
    "count": ("mold_rx", "!= hdr.blocks", "> hdr.blocks"),
    "duplicate": ("line_merge", ": b_i.seqno < expected_o;", ": b_i.seqno + 64'd1 < expected_o;"),
    "tie": ("line_merge", "a_i.arrival <= b_i.arrival", "a_i.arrival < b_i.arrival"),
    "replace": ("itch_book", "updated.px = cmd_q.px;", "updated.px = prior.px;"),
    "tx_sequence": ("order_tx", "next_seq_q + 1'b1", "next_seq_q + 2"),
    "overflow_partial": ("mold_rx", "overflow_q || (reserve && full)",
                         "(overflow_q && 1'b0) || (reserve && full)"),
    "eos_not_killing": ("tickforge_net_top", "feed_fault_o || ended_o || trading_halted_o[0]",
                        "feed_fault_o || trading_halted_o[0]"),
    "b_warning_ignored": ("tickforge_net_top", "line_b_warning_o = b_warning;",
                          "line_b_warning_o = b_warning && a_warning;"),
    "filter_priority": ("mold_rx", "if (finish_q.filtered)", "if (finish_q.filtered && !finish_q.bad)"),
    "gap_deadline": ("line_merge", "waited_q == WAIT_BITS'(GAP_WAIT_CYCLES)",
                     "waited_q == WAIT_BITS'(GAP_WAIT_CYCLES - 1)"),
    "no_action_on_wire": ("order_queue", "order_action(order_i) == ACT_NO_ACTION",
                          "order_action(order_i) == 8'hff"),
    "trading_halt": ("net_pkg", 'b[19*8 +: 8] == "T"', 'b[19*8 +: 8] != "H"'),
}


@pytest.mark.parametrize("name", MUTANTS)
def test_rtl_mutant(tmp_path, name):
    module, old, new = MUTANTS[name]
    net = tmp_path / "mutated"
    shutil.copytree(NET, net)
    file = net / f"{module}.sv"
    source = file.read_text()
    assert source.count(old) == 1
    file.write_text(source.replace(old, new))
    exe = build(tmp_path / "obj", net)
    scenario = {
        "replace": itch_vectors,
        "overflow_partial": overflow_recovery,
        "eos_not_killing": eos_race,
        "b_warning_ignored": line_damage,
        "filter_priority": foreign_traffic,
        "gap_deadline": lambda: skewed(GAP_WAIT),
        "no_action_on_wire": lambda: burst(4, limit=150),
        "trading_halt": trading_vectors,
    }.get(name, rejection_vectors)
    s = scenario()
    seed = 311 if scenario is itch_vectors else 77 if scenario is rejection_vectors else None
    wave, ctl = s.encode(seed=seed)
    actual, expected = run(exe, wave), predict(s.inputs, ctl)
    with pytest.raises(Mismatch) as diff:
        compare(actual, expected)
    print(f"mutant {name}: caught by {str(diff.value).split(':')[0]}")
