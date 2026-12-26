"""Real, cycle-by-cycle Verilator differential tests. No generated RTL in the repo."""

from __future__ import annotations

import json
import random
import shutil
import struct
import subprocess
from collections import deque
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
    ACT_NO_ACTION,
    ACT_QUOTE_BOTH,
    MSG_BOOK_DELTA,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    MSG_ORDER_DONE,
    MSG_TRADE,
    RISK_FEED_FAULT,
    RISK_KILL_SWITCH,
    RISK_LOSS_LIMIT,
    RISK_MAX_POS,
    RISK_MAX_QTY,
    RISK_PRICE_COLLAR,
    RISK_RATE_LIMIT,
    RISK_SELF_CROSS,
    SIDE_ASK,
    SIDE_BID,
    OrderMsg,
    TickMsg,
    decode_fill_fee,
    decode_risk_flags,
    encode_fill_fee,
)
from tickforge.risk import (
    FrozenContractError,
    HardRiskGuardV2,
    RiskLimitsV2,
    generate_frozen_manifest_v2,
    verify_frozen_contract,
    verify_frozen_contract_v2,
)
from tickforge.risk.guard_v2 import GuardCycle

ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "hardware/frozen_v2"
CONFIG = ROOT / "configs/risk_limits_v2.yaml"
LIMITS = RiskLimitsV2.from_yaml(CONFIG)
GUARD = "hard_risk_guard_v2"
PKG = "tickforge_wire_pkg.sv"
SHELL_SOURCES = (
    FROZEN / PKG, FROZEN / f"{GUARD}.sv",
    ROOT / "hardware/strategies/ofi_mm_v0/rtl/strategy_core.sv", FROZEN / "t2t_shell_wrap_v2.sv",
)
MID = 10_000
U32, U64 = (1 << 32) - 1, (1 << 64) - 1
I32_MIN, I32_MAX = -(1 << 31), (1 << 31) - 1
ZERO = bytes(32)


def test_contract_config_and_wire(tmp_path: Path) -> None:
    verify_frozen_contract(ROOT / "hardware/frozen")
    verified = verify_frozen_contract_v2(FROZEN)
    assert LIMITS == RiskLimitsV2()
    assert (MSG_ORDER_DONE, RISK_LOSS_LIMIT, RISK_FEED_FAULT) == (6, 64, 128)
    assert decode_risk_flags(192) == ["LOSS_LIMIT", "FEED_FAULT"]
    for fee in (I32_MIN, -1, 0, 1, I32_MAX):
        raw = encode_fill_fee(fee)
        assert raw == fee & U32 and decode_fill_fee(raw) == fee
        report = _report(1, SIDE_ASK, 10, fee=fee)
        assert report.pack()[20:24] == struct.pack("<i", fee)
        assert TickMsg.unpack(report.pack()).fill_fee_ticks == fee
        assert replace(report, msg_type=MSG_ORDER_DONE).fill_fee_ticks == 0
    for fee in (I32_MIN - 1, I32_MAX + 1, 1.5, True):
        with pytest.raises(ValueError):
            encode_fill_fee(fee)
    with pytest.raises(ValueError):
        replace(LIMITS, max_net_pos=1 << 31)
    with pytest.raises(ValueError):
        RiskLimitsV2.from_yaml(ROOT / "configs/risk_limits.yaml")

    copy = tmp_path / "copy"
    shutil.copytree(FROZEN, copy)
    manifest = generate_frozen_manifest_v2(copy)
    assert manifest["files"] == verified
    path = copy / "frozen_manifest.json"
    path.write_text(json.dumps({"schema_version": 2, "files": {PKG: verified[PKG]}}))
    with pytest.raises(FrozenContractError, match="TAMPERED"):
        verify_frozen_contract_v2(copy)
    path.write_text(json.dumps(manifest))
    for name in verified:
        file = copy / name
        file.write_bytes(file.read_bytes() + b"\n")
        with pytest.raises(FrozenContractError, match="TAMPERED"):
            verify_frozen_contract_v2(copy)
        file.unlink()
        with pytest.raises(FrozenContractError, match="missing"):
            verify_frozen_contract_v2(copy)
        shutil.copyfile(FROZEN / name, file)


def test_limits_validation(tmp_path: Path) -> None:
    raw = yaml.safe_load(CONFIG.read_text())
    filename = tmp_path / "bad.yaml"
    for name, low, high in (
        ("max_order_qty", 1, U32),
        ("max_net_pos", 1, I32_MAX),
        ("price_collar_ticks", 0, U32),
        ("max_orders_per_window", 1, U32),
        ("rate_window_ns", 1, U64),
        ("loss_limit_ticks", 1, U64 >> 1),
        ("stale_ns", 1, U64),
    ):
        valid = [low, high, low, high]
        assert getattr(replace(LIMITS, **{name: valid}), name) == tuple(valid)
        for bad in (valid[:-1], valid + [low], low, *([low, low, x, high] for x in (low - 1, high + 1, True, 1.5))):
            filename.write_text(yaml.safe_dump({**raw, name: bad}))
            with pytest.raises(ValueError, match=name):
                RiskLimitsV2.from_yaml(filename)
    for n in (0, 65536, True):
        with pytest.raises(ValueError):
            RiskLimitsV2(num_instruments=n)


@pytest.mark.parametrize("n", [1, 3, 4])
def test_shell_lint(n: int) -> None:
    verify_frozen_contract_v2(FROZEN)
    subprocess.run(
        [
            "verilator", "--lint-only", "-Wall", "--top-module", "t2t_shell_wrap_v2",
            f"-GNUM_INSTRUMENTS={n}", *SHELL_SOURCES,
        ],
        check=True,
    )


def test_shell_with_unmodified_strategy(tmp_path: Path) -> None:
    verify_frozen_contract_v2(FROZEN)
    result = subprocess.run(
        [
            "verilator", "--binary", "--timing", "-j", "4", "-Wall", "--Mdir", tmp_path,
            "--top-module", "tb_t2t_shell_v2", *SHELL_SOURCES, ROOT / "hardware/sim/tb_t2t_shell_v2.sv",
        ],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    subprocess.run([tmp_path / "Vtb_t2t_shell_v2"], check=True, timeout=10, cwd=tmp_path)


def _build(out: Path, source: Path = FROZEN, limits: RiskLimitsV2 | None = None) -> Path:
    verify_frozen_contract_v2(source)
    # Exercise bare defaults as well as the production YAML -> SV generator.
    overrides = [] if limits is None else limits.verilator_overrides()
    lanes = (limits or LIMITS).num_instruments
    result = subprocess.run(
        [
            "verilator", "--cc", "--exe", "--build", "-j", "4", "-Wall",
            "--top-module", GUARD, "--Mdir", out, *overrides, "-CFLAGS",
            f"-std=c++17 -DTF_LANES={lanes}",
            source / PKG, source / f"{GUARD}.sv", ROOT / "hardware/sim/tb_risk_guard_v2.cpp",
        ],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return out / f"V{GUARD}"


@pytest.fixture(scope="module")
def simulator(tmp_path_factory: pytest.TempPathFactory) -> Path:
    verify_frozen_contract_v2(FROZEN)
    return _build(tmp_path_factory.mktemp("risk_v2"))


def _book(seq=1, sym=1, mid=MID, ts=0) -> TickMsg:
    return TickMsg(ts, seq, sym, MSG_BOOK_SNAPSHOT_L1, bid_px=mid - 1, ask_px=mid + 1)


def _report(seq, side, qty, px=MID, *, sym=1, done=False, fee=0) -> TickMsg:
    kind = MSG_ORDER_DONE if done else MSG_FILL_REPORT
    return TickMsg(0, seq, sym, kind, side, bid_px=px, ask_px=encode_fill_fee(fee), bid_qty=qty)


def _order(act=ACT_NEW_BID, *, sym=1, qty=1, px=MID, ts=0, seq=42) -> OrderMsg:
    buy = act in (ACT_NEW_BID, ACT_QUOTE_BOTH)
    sell = act in (ACT_NEW_ASK, ACT_QUOTE_BOTH)
    return OrderMsg(
        ts, seq, sym, act, 0xFF, px if buy else 0, px + (act == ACT_QUOTE_BOTH) if sell else 0,
        qty if buy else 0, qty if sell else 0,
    )


class Trace:
    """Frame ABI: sampled inputs, combinational ready, then post-edge DUT state."""

    header = struct.Struct("<QII32s32s7I4x32s")
    lane = struct.Struct("<iIIIqQII")

    def __init__(self, limits=LIMITS):
        self.g = HardRiskGuardV2(limits)
        self.now = self.inputs = self.cycles = self.ticks = self.passed = 0
        self.autos: list[int] = []
        self.data = bytearray()
        for i in range(limits.num_instruments):
            self.data.extend(struct.pack(
                "<IIQ", limits.max_net_pos[i], limits.max_orders_per_window[i], limits.rate_window_ns[i],
            ))
        self.cycle(rst_n=False)

    def cycle(self, tick=None, order=None, *, out_ready=True, kill=False, clear=0, rst_n=True) -> GuardCycle:
        g = self.g
        if rst_n and g.automatic and out_ready:
            self.autos.append(g.output.symbol_id)
        r = g.step(
            self.now, tick=tick, order=order, out_ready=out_ready,
            kill_switch=kill, clear_loss=clear, rst_n=rst_n,
        )
        self.cycles += 1
        self.ticks += rst_n and tick is not None
        if order is not None and r.ready:
            self.inputs += 1
            self.passed += r.output.action in (ACT_NEW_BID, ACT_NEW_ASK, ACT_QUOTE_BOTH)
        ctrl = rst_n | (kill << 1) | ((tick is not None) << 2) | ((order is not None) << 3) | (out_ready << 4)
        signals = r.ready | ((r.output is not None) << 1) | (r.automatic << 2)
        loss = gap = stale = fault = fatal = 0
        for i, s in enumerate(g.instruments):
            loss |= s.loss_latched << i
            gap |= s.gap << i
            stale |= s.stale(self.now, g.limits.stale_ns[i]) << i
            fault |= s.feed_fault(self.now, g.limits.stale_ns[i]) << i
            fatal |= s.fatal << i
        self.data.extend(self.header.pack(
            self.now, ctrl, clear, tick.pack() if tick else ZERO, order.pack() if order else ZERO,
            signals, g.reject_count, loss, gap, stale, fault, fatal, r.output.pack() if r.output else ZERO,
        ))
        for s in g.instruments:
            self.data.extend(self.lane.pack(
                s.net_pos, s.open_buy, s.open_sell, s.ref_mid, s.pnl, s.last_md_ns,
                s.last_md_seq or 0, s.pending_cancels,
            ))
        return r

    def send(self, order, flags=0, *, kill=False):
        # Hold valid and payload during arbitration. A one-cycle stage
        # must materialize exactly this result at the accepting edge.
        for _ in range(100):
            r = self.cycle(order=order, kill=kill)
            if r.ready:
                expected = replace(order, risk_flags=0)
                if flags:
                    expected = replace(order, action=ACT_NO_ACTION, risk_flags=flags, bid_qty=0, ask_qty=0)
                assert not r.automatic and r.output == expected
                return
        pytest.fail("candidate starved")

    def drain(self):
        # Allow the last PnL event, incident detection and final transfer.
        for n in range(256):
            r = self.cycle()
            if n >= 9 and r.output is None and not any(s.pending_cancels for s in self.g.instruments):
                return
        pytest.fail("guard did not drain")

    def run(self, binary: Path, *, mutant=False) -> str:
        result = subprocess.run([binary], input=self.data, capture_output=True, timeout=60)
        err = result.stderr.decode()
        if mutant:
            # Neither compilation errors, truncated vectors nor crashes count.
            assert result.returncode == 1 and err.startswith("cycle "), (result.returncode, err)
            return err.strip()
        assert result.returncode == 0, (result.returncode, err)
        stats = result.stdout.decode().strip()
        assert stats.startswith(f"cycles={self.cycles} inputs={self.inputs} ")
        return stats


def _gates(t: Trace):
    t.send(_order(), RISK_FEED_FAULT)  # no valid book
    t.cycle(_book())
    t.cycle(_book(sym=4, mid=200))
    t.send(_order(sym=4, px=200))
    t.send(_order(ACT_NO_ACTION))
    t.send(_order(255), RISK_FEED_FAULT)
    for sym in (0, 5, 0x8001, 65535):
        t.cycle(_book(2, sym, 300))
        t.cycle(_report(1, SIDE_BID, 90, sym=sym))
        t.send(_order(sym=sym), RISK_FEED_FAULT)
        t.send(_order(ACT_CANCEL_ALL, sym=sym))
    s = t.g.instruments[0]
    assert (s.net_pos, s.ref_mid, s.open_buy) == (0, MID, 0)
    for side in (ACT_NEW_BID, ACT_NEW_ASK):
        for qty in (0, 1, 20, 21, U32):
            flags = RISK_MAX_QTY if qty in (0, 21, U32) else 0
            t.send(_order(side, qty=qty), flags | (RISK_MAX_POS if qty == U32 else 0))
        for px in (0, MID - 51, MID - 50, MID + 50, MID + 51, U32):
            t.send(_order(side, px=px), RISK_PRICE_COLLAR if abs(px - MID) > 50 else 0)
    q = _order(ACT_QUOTE_BOTH)
    t.send(q)
    t.send(replace(q, ask_px=MID), RISK_SELF_CROSS)
    t.send(replace(q, ask_px=MID - 1), RISK_SELF_CROSS)
    t.send(replace(q, ask_qty=0), RISK_MAX_QTY)
    t.send(replace(q, bid_qty=21, ask_px=MID - 51), RISK_MAX_QTY | RISK_PRICE_COLLAR | RISK_SELF_CROSS)
    assert (s.open_buy, s.open_sell) == (24, 24)
    # 33-bit mid and clipped collar bands at both ends of the price range.
    t.cycle(TickMsg(0, 2, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=1, ask_px=2))
    t.send(_order(px=0), RISK_PRICE_COLLAR)
    t.send(_order(px=51))
    t.cycle(_book(3, mid=U32 - 1))
    t.send(_order(px=U32))
    assert not t.autos


def _exposure(t: Trace):
    t.cycle(_book())
    s = t.g.instruments[0]
    for _ in range(5):
        t.send(_order(ACT_QUOTE_BOTH, qty=20))
    assert (s.open_buy, s.open_sell) == (100, 100)
    t.send(_order(), RISK_MAX_POS)
    t.send(_order(ACT_NEW_ASK), RISK_MAX_POS)
    t.send(_order(ACT_CANCEL_ALL))
    t.send(_order(ACT_QUOTE_BOTH), RISK_MAX_POS)
    assert (s.open_buy, s.open_sell) == (100, 100)
    t.cycle(_report(U32 - 1, SIDE_ASK, 99))
    assert (s.net_pos, s.open_sell) == (-99, 1)
    t.send(_order(ACT_NEW_ASK), RISK_MAX_POS)  # replay regression: -99 - 1 - 1 = -101
    # No credit on the edge of a confirmation. The following cycle sees it.
    r = t.cycle(_report(U32, SIDE_ASK, 1, done=True), _order(ACT_NEW_ASK))
    assert r.ready and r.output.risk_flags == RISK_MAX_POS and s.open_sell == 0
    t.send(_order(ACT_NEW_ASK))
    t.cycle(_report(U32, SIDE_ASK, 1, done=True))  # duplicate
    t.cycle(_report(U32 - 1, SIDE_BID, 88))  # old
    assert (s.net_pos, s.open_sell) == (-99, 1)
    t.cycle(_report(0, SIDE_BID, 98), _order(qty=15))
    assert (s.net_pos, s.open_buy, s.open_sell) == (-1, 17, 1)
    t.cycle(_report(1, SIDE_BID, U32, done=True), _order(qty=7))
    assert (s.net_pos, s.open_buy) == (-1, 7)  # clamp old first, preserve concurrent reserve
    t.cycle(_report(2, 3, U32, done=True))  # invalid side; do not advance the execution watermark
    t.cycle(_report(2, SIDE_BID, 0))
    t.cycle(_report(2, SIDE_BID, 3, done=True))
    assert s.open_buy == 4
    r = t.cycle(_report(3, SIDE_BID, 5), _order())
    assert r.output.risk_flags == RISK_MAX_POS and (s.net_pos, s.open_buy) == (4, 0)
    for qty in (20, 20, 20, 20, 16):
        t.send(_order(qty=qty))
    t.send(_order(ACT_QUOTE_BOTH), RISK_MAX_POS)
    assert s.net_pos + s.open_buy == 100 and s.open_sell == 1
    # An exactly covered sell fill can coincide with a new sell. One
    # unreserved lot must inhibit it even well away from the short cap.
    r = t.cycle(_report(4, SIDE_ASK, 1), _order(ACT_NEW_ASK))
    assert r.ready and r.output.action == ACT_NEW_ASK and (s.net_pos, s.open_sell) == (3, 1)
    r = t.cycle(_report(5, SIDE_ASK, 2), _order(ACT_NEW_ASK))
    assert r.ready and r.output.risk_flags == RISK_MAX_POS and (s.net_pos, s.open_sell) == (1, 0)


def _rate(t: Trace):
    rng = random.Random(904)
    for mode in ("future", "backwards", "constant", "random", "honest"):
        t.cycle(rst_n=False)
        t.now = 10_000
        t.cycle(_book())
        before = t.passed
        for i in range(400):
            t.now = 10_000 + i
            ts = {
                "future": (1 << 63) + 5_000 * i, "backwards": 10_000 - i,
                "constant": 42, "random": rng.getrandbits(64), "honest": t.now,
            }[mode]
            # Confirm prior orders so the position cap cannot mask a rate bug.
            done = _report(i, SIDE_BID, 1, done=True) if 2 <= i < 66 else None
            r = t.cycle(done, _order(ts=ts, seq=i))
            assert r.ready and r.output.ts_ns == ts
            assert r.output.risk_flags == (0 if i < 64 else RISK_RATE_LIMIT)
            if i == 31:
                t.send(_order(ACT_CANCEL_ALL, ts=U64))
                t.send(_order(qty=0, ts=U64), RISK_MAX_QTY)
        s = t.g.instruments[0]
        assert (t.passed - before, s.win_orders, s.win_start_ts) == (64, 64, 10_000), mode
        t.now = 10_999
        t.send(_order(ts=U64), RISK_RATE_LIMIT)
        t.send(_order(ACT_CANCEL_ALL))
        t.now = 11_000
        t.send(_order(ts=0))
        assert (s.win_start_ts, s.win_orders) == (11_000, 1)
        t.cycle()

    # Backsteps before the start, within a window, and even after a
    # deadline cannot grant credit. Include idle and output-stalled peaks.
    t.cycle(rst_n=False)
    t.now = 1000
    t.cycle(_book())
    t.cycle(_book(sym=2))
    t.send(_order())
    t.now = 1999
    t.cycle()
    for t.now in (1500, 900):
        t.send(_order(), RISK_RATE_LIMIT)
        t.send(_order(sym=2), RISK_RATE_LIMIT)
        t.send(_order(ACT_CANCEL_ALL))
    t.now = 1999
    t.send(_order())
    s = t.g.instruments[0]
    assert (s.win_start_ts, s.win_orders) == (1000, 2)
    t.now = 5000
    held = _order(ts=U64)
    assert not t.cycle(order=held, out_ready=False).ready
    t.now = 3500
    t.send(held, RISK_RATE_LIMIT)
    assert (s.win_start_ts, s.win_orders) == (1000, 2)
    t.now = 5000
    t.send(_order())
    assert (s.win_start_ts, s.win_orders) == (5000, 1)
    t.cycle()

    # 65-bit deadline: not even UINT64_MAX can reach this window's end.
    t.cycle(rst_n=False)
    t.now = U64 - 999
    t.cycle(_book(ts=t.now))
    for _ in range(64):
        t.send(_order())
    t.now = U64
    t.send(_order(ts=U64), RISK_RATE_LIMIT)
    t.now = 0
    t.send(_order(), RISK_RATE_LIMIT | RISK_FEED_FAULT)


def _feed(t: Trace):
    t.now = 100
    t.cycle(_book(U32 - 1, ts=99))
    t.cycle(_book(10, sym=2, ts=99))
    s = t.g.instruments[0]
    t.cycle(TickMsg(100, U32, 1, MSG_BOOK_DELTA, SIDE_BID, bid_px=MID - 5))
    assert s.ref_mid == MID - 2
    t.cycle(_report(5, SIDE_BID, 1))
    t.cycle(_report(1_000_000, SIDE_ASK, 1, done=True))
    t.cycle(TickMsg(100, 0, 1, MSG_BOOK_DELTA, SIDE_ASK, bid_px=MID + 5))
    t.cycle(TickMsg(100, 1, 1, MSG_TRADE, bid_px=MID, bid_qty=2))
    t.cycle(TickMsg(100, 456, 1, 5))
    assert s.ref_mid == MID and not s.gap and s.last_md_seq == 1
    t.now = 101
    for seq in (1, 0, U32, 0x80000001):  # duplicate, old and ambiguous half-range
        t.cycle(_book(seq, mid=100, ts=101))
    assert (s.ref_mid, s.last_md_ns, s.last_md_seq, s.gap) == (MID, 100, 1, False)
    t.cycle(_book(3, mid=20, ts=101))
    assert s.gap and s.ref_mid == MID
    t.send(_order(), RISK_FEED_FAULT)
    t.send(_order(ACT_CANCEL_ALL))
    t.send(_order(sym=2))
    t.cycle(TickMsg(101, 4, 1, MSG_TRADE, bid_px=99, bid_qty=1))
    t.cycle(_book(3, ts=101))
    assert s.gap and s.last_md_ns == 100
    t.cycle(_book(5, ts=101))
    t.send(_order())
    assert not s.gap and t.autos == [1]
    # Crossed quotes and backwards/future timestamps also require resync.
    for seq, bad in ((6, replace(_book(6, ts=101), ask_px=4)), (8, _book(8, ts=100)), (10, _book(10, ts=102))):
        t.cycle(bad)
        t.send(_order(), RISK_FEED_FAULT)
        t.cycle(_book(seq + 1, ts=101))
        t.send(_order())
    assert t.autos == [1] * 4


def _stale(t: Trace):
    t.now = 1000
    t.cycle(_book(ts=100))  # measure age from wire timestamp, not receive time
    t.now = 100 + 999_999
    t.cycle(_book(ts=t.now, sym=2))
    t.cycle(_book(ts=t.now))  # duplicate cannot freshen symbol 1
    t.cycle(_report(11, SIDE_BID, 1, done=True))
    t.send(_order())
    t.now += 1
    t.send(_order(), RISK_FEED_FAULT)
    t.send(_order(ACT_CANCEL_ALL))
    t.send(_order(sym=2))
    t.now += 1
    t.send(_order(), RISK_FEED_FAULT)
    assert t.autos == [1]
    t.cycle(TickMsg(t.now, 2, 1, MSG_TRADE, bid_px=MID, bid_qty=1))
    t.send(_order())
    t.now -= 1
    t.send(_order(), RISK_FEED_FAULT | RISK_RATE_LIMIT)  # PTP before last update
    t.now += 1
    t.send(_order())
    assert t.autos == [1, 1]
    t.cycle()
    t.cycle(rst_n=False)
    t.now = U64
    t.cycle(_book(ts=U64 - 100))
    t.send(_order())  # deadline must not wrap


def _kill_and_stalls(t: Trace):
    for sym in range(1, 5):
        t.cycle(_book(sym=sym))
    t.send(_order(ACT_QUOTE_BOTH, qty=20))
    held = _order(ACT_CANCEL_ALL, seq=77)
    for kill in (True, True, False, True, True):
        r = t.cycle(order=held, out_ready=False, kill=kill)
        assert not r.ready and r.output.action == ACT_QUOTE_BOTH
    assert [s.pending_cancels for s in t.g.instruments] == [2] * 4
    r = t.cycle(order=held, kill=True)
    assert r.automatic and not r.ready and r.output.symbol_id == 1
    for _ in range(8):
        t.now += 1
        assert t.cycle(order=held, out_ready=False, kill=True) == r
    t.send(held, kill=True)
    for i in range(3):
        t.send(replace(held, seq_num=78 + i), kill=True)
    t.send(_order(), RISK_KILL_SWITCH, kill=True)
    t.send(held, kill=True)
    assert t.autos == [1, 2, 3, 4] * 2
    s = t.g.instruments[0]
    assert (s.open_buy, s.open_sell) == (20, 20)
    t.send(_order())
    t.send(_order(ACT_NEW_ASK), RISK_KILL_SWITCH, kill=True)
    t.drain()
    assert t.autos == [1, 2, 3, 4] * 3
    # Abort an occupied slot, a held input, pending incidents and PnL work.
    t.send(_order())
    t.cycle(_report(1, SIDE_BID, 20, MID + 100), held, out_ready=False, kill=True)
    t.cycle(rst_n=False, out_ready=False)
    t.drain()
    assert not t.g.output and not t.g.reject_count and not t.g.instruments[0].pnl
    t.send(_order(), RISK_FEED_FAULT)


def _loss(t: Trace):
    t.cycle(_book())
    t.send(_order(qty=1))
    t.cycle(_report(1, SIDE_BID, 1))
    s = t.g.instruments[0]
    t.cycle(_book(2, mid=MID - 999))
    t.drain()
    assert s.pnl == -999 and not s.loss_latched
    t.cycle(_book(3, mid=MID - 1000))
    for _ in range(4):
        t.cycle()
        assert s.pnl == -999 and not s.loss_latched
    t.cycle()
    assert s.pnl == -1000 and not s.loss_latched
    t.send(_order(px=MID - 1000))  # E+6 decision still sees prior latch
    assert s.loss_latched
    t.send(_order(px=MID - 1000), RISK_LOSS_LIMIT)
    t.cycle(clear=1)
    assert s.loss_latched  # breach dominates clear
    t.send(_order(ACT_CANCEL_ALL))
    t.cycle(_book(4))
    t.drain()
    assert s.pnl == 0 and s.loss_latched and t.autos == [1]
    t.cycle(clear=2)
    t.send(_order(), RISK_LOSS_LIMIT)
    t.cycle(clear=1)
    t.send(_order())
    t.cycle(_book(5, mid=MID - 1001))
    t.cycle(_book(6))  # one-clock crossing must not disappear in the multiplier
    t.drain()
    assert s.pnl == 0 and s.loss_latched and t.autos == [1, 1]
    # Sell-first round trip realizes the loss. A flat book cannot mark it away.
    t.cycle(_book(sym=2))
    t.send(_order(ACT_QUOTE_BOTH, sym=2, qty=20))
    t.cycle(_report(77, SIDE_ASK, 20, sym=2))
    t.cycle(_report(78, SIDE_BID, 20, MID + 50, sym=2))
    t.cycle(_book(2, sym=2, mid=MID + 500))
    t.drain()
    s2 = t.g.instruments[1]
    assert s2.net_pos == 0 and s2.pnl == -1000 and s2.loss_latched
    assert t.autos == [1, 1, 2]
    t.send(_order(ACT_NEW_ASK, sym=2, px=MID + 500), RISK_LOSS_LIMIT)
    t.send(_order(ACT_CANCEL_ALL, sym=2))


def _fees(t: Trace):
    # 200 back-to-back one-lot executions at mid, 10 bps per execution.
    mid = 450_000
    t.cycle(_book(mid=mid))
    for _ in range(5):
        t.send(_order(ACT_QUOTE_BOTH, px=mid, qty=20))
    s = t.g.instruments[0]
    for i in range(200):
        t.cycle(_report(i, i % 2, 1, mid, fee=450))
        assert s.pnl == -450 * max(0, i - 4)  # E+5, even during cancel issue
        assert s.loss_latched == (i >= 8)  # third fee breaches; E+6
    t.drain()
    assert (s.net_pos, s.open_buy, s.open_sell, s.pnl) == (0, 0, 0, -90_000)
    assert s.loss_latched and t.autos == [1]
    t.send(_order(px=mid), RISK_LOSS_LIMIT)
    t.cycle()

    # Before the first mark, the fee is already part of cash. A poisoned
    # DONE field must not enter that pipeline. Fees are totals, not per lot.
    t.cycle(rst_n=False)
    s = t.g.instruments[0]
    t.cycle(_report(1, SIDE_BID, 2, fee=7))
    t.cycle(_report(2, SIDE_ASK, 3, done=True, fee=I32_MAX))
    t.drain()
    assert s.pnl == -2 * MID - 7 and not s.loss_latched
    t.cycle(_book())
    t.cycle(_report(3, SIDE_ASK, 2, fee=-12))
    t.drain()
    assert s.pnl == 5 and s.net_pos == 0
    t.cycle(_report(4, SIDE_BID, 1, fee=I32_MIN))
    t.cycle(_report(5, SIDE_ASK, 1, fee=I32_MAX))
    t.drain()
    assert s.pnl == 6 and not s.loss_latched

    t.cycle(rst_n=False)
    t.cycle(_book())
    t.send(_order(qty=10))
    t.cycle(_report(1, SIDE_BID, 10, MID + 30, fee=400))
    t.drain()
    s = t.g.instruments[0]
    assert s.pnl == -700 and not s.loss_latched
    # Even the risk-reducing ask is inhibited by kill, then by loss.
    t.send(_order(ACT_NEW_ASK), RISK_KILL_SWITCH, kill=True)
    t.drain()
    t.cycle(_book(2, mid=MID - 30))
    t.drain()
    assert s.net_pos == 10 and s.pnl == -1000 and s.loss_latched
    t.send(_order(ACT_NEW_ASK, px=MID - 30), RISK_LOSS_LIMIT)
    t.send(_order(ACT_CANCEL_ALL))


def _fee_saturation(t: Trace):
    # Land exactly on each signed 64-bit rail without overflowing net.
    # A final one-tick-lot cost/rebate alone must then set fatal and clamp.
    for mid, px, fees, target, extra in (
        (U32 - 1, 1, (I32_MAX, I32_MAX, I32_MAX, 3), -(1 << 63), 1),
        (2, U32, (I32_MIN, I32_MIN, I32_MIN + 1), (1 << 63) - 1, -1),
    ):
        t.cycle(rst_n=False)
        t.cycle(_book(mid=mid))
        t.cycle(_report(1, SIDE_ASK, 1 << 31, px, fee=fees[0]))
        for seq, fee in enumerate(fees[1:], 2):
            t.cycle(_report(seq, SIDE_BID, 1, mid, fee=fee))
        t.drain()
        s = t.g.instruments[0]
        assert s.pnl == target and not s.fatal
        t.cycle(_report(10, SIDE_BID, 1, mid, fee=extra))
        t.drain()
        assert s.pnl == target and s.fatal


def _overlap(t: Trace):
    t.now = LIMITS.stale_ns[0] - 1
    t.cycle(_book())
    for _ in range(62):
        t.send(_order())
    t.send(_order(qty=20))
    t.cycle(_report(1, SIDE_BID, 20, MID + 50))
    t.send(_order(ACT_NEW_ASK))  # 64 accepted in one guard-clock window
    t.now += 1
    held = replace(_order(ACT_QUOTE_BOTH, qty=U32), bid_px=MID + 100)
    # Stale + kill in one sample coalesce. Loss arrives later, independently.
    for _ in range(10):
        r = t.cycle(order=held, kill=True, out_ready=False)
        assert not r.ready and r.output.action == ACT_NEW_ASK
    assert [s.pending_cancels for s in t.g.instruments] == [2, 1, 1, 1]
    t.send(held, 0xFF, kill=True)
    t.send(_order(ACT_CANCEL_ALL), kill=True)
    assert t.autos == [1, 2, 3, 4, 1]


def _arithmetic(t: Trace):
    # Before a mark only cash is known. Avoid a spurious loss latch.
    t.cycle(_report(1, SIDE_BID, 1))
    t.drain()
    s = t.g.instruments[0]
    assert s.pnl == -MID and not s.loss_latched
    t.cycle(_book())
    t.drain()
    assert s.pnl == 0 and not s.loss_latched
    # Exercise both signed high halves of the split DSP multiplication.
    t.cycle(_report(2, SIDE_ASK, 0x12345678, U32))
    t.cycle(_book(2, mid=U32 - 1))
    t.drain()
    assert s.pnl == U32 - 1 - MID + 0x12345678
    for side, net, pnl in ((SIDE_BID, 2**31 - 1, -(2**63)), (SIDE_ASK, -(2**31), 2**63 - 1)):
        t.cycle(rst_n=False)
        t.cycle(_book(mid=2))
        t.cycle(_report(1, side, U32, U32))
        t.drain()
        s = t.g.instruments[0]
        assert (s.net_pos, s.open_buy, s.open_sell, s.pnl, s.fatal) == (net, 0, 0, pnl, True)
        t.send(_order(ACT_CANCEL_ALL))
        t.cycle()
    t.cycle(rst_n=False)
    t.cycle(_report(1, SIDE_ASK, U32, U32))
    t.drain()
    assert t.g.instruments[0].fatal and not t.g.instruments[0].loss_latched


@pytest.mark.parametrize(
    "scenario", [
        _gates, _exposure, _rate, _feed, _stale, _kill_and_stalls, _loss, _fees, _fee_saturation,
        _overlap, _arithmetic,
    ],
)
def test_directed(simulator: Path, scenario) -> None:
    t = Trace()
    scenario(t)
    t.drain()
    print(scenario.__name__, t.run(simulator))


def test_non_power_of_two_and_custom_limits(tmp_path: Path) -> None:
    limits = RiskLimitsV2(
        num_instruments=3, max_order_qty=3, max_net_pos=6, price_collar_ticks=2,
        max_orders_per_window=2, rate_window_ns=5, loss_limit_ticks=3, stale_ns=16,
    )
    t = Trace(limits)
    t.cycle(_book(sym=3))
    t.send(_order(sym=3, qty=4), RISK_MAX_QTY)
    t.send(_order(sym=3, px=MID + 3), RISK_PRICE_COLLAR)
    t.send(_order(sym=3, qty=3, px=MID + 2))
    t.send(_order(sym=3, qty=3))
    t.send(_order(sym=3), RISK_MAX_POS | RISK_RATE_LIMIT)
    t.now = 4
    t.send(_order(ACT_NEW_ASK, sym=3, ts=U64), RISK_RATE_LIMIT)
    t.now = 5
    t.send(_order(ACT_NEW_ASK, sym=3, ts=0))
    t.send(_order(sym=7), RISK_FEED_FAULT)
    t.send(_order(ACT_CANCEL_ALL), kill=True)
    t.drain()
    assert t.autos == [1, 2, 3]
    t.cycle(_report(13, SIDE_BID, 1, MID + 3, sym=3))
    t.drain()
    t.now = 11
    t.send(_order(ACT_NEW_ASK, sym=3, ts=11), RISK_LOSS_LIMIT)
    t.now = 16
    t.send(_order(ACT_NEW_ASK, sym=3, ts=11), RISK_LOSS_LIMIT | RISK_FEED_FAULT)
    t.drain()
    assert t.autos == [1, 2, 3, 3, 3]
    t.run(_build(tmp_path, limits=limits))


def test_full_width_exposure_and_zero_collar(tmp_path: Path) -> None:
    cap = U32 >> 1
    limits = RiskLimitsV2(num_instruments=1, max_order_qty=U32, max_net_pos=cap, price_collar_ticks=0)
    t = Trace(limits)
    t.cycle(_book())
    t.send(_order(px=MID - 1), RISK_PRICE_COLLAR)
    t.send(_order(qty=U32), RISK_MAX_POS)
    t.send(_order(ACT_NEW_ASK, qty=cap))
    t.cycle(_report(1, SIDE_ASK, cap))
    t.send(_order(qty=U32 - 1))  # from -cap to +cap
    t.send(_order(qty=U32), RISK_MAX_POS)  # sum needs all 33 unsigned bits
    t.cycle(_report(2, SIDE_BID, U32 - 1))
    t.send(_order(ACT_NEW_ASK, qty=U32 - 1))
    t.send(_order(ACT_NEW_ASK), RISK_MAX_POS)
    t.drain()
    s = t.g.instruments[0]
    assert (s.net_pos, s.open_buy, s.open_sell, s.pnl, s.fatal) == (cap, 0, U32 - 1, 0, False)
    t.run(_build(tmp_path, limits=limits))


@pytest.fixture(scope="module")
def lane_build(tmp_path_factory: pytest.TempPathFactory) -> tuple[RiskLimitsV2, Path]:
    root = tmp_path_factory.mktemp("mixed_limits")
    # All seven parameters differ by lane. Exercise high words of all
    # three 64-bit columns, including a non-power-of-two lane count.
    config = {
        "schema_version": 2,
        "num_instruments": 3,
        "max_order_qty": [2, 3, 5],
        "max_net_pos": [4, 6, 10],
        "price_collar_ticks": [1, 5, 11],
        "max_orders_per_window": [3, 4, 5],
        "rate_window_ns": [11, 29, (1 << 32) + 31],
        "loss_limit_ticks": [17, 31, (1 << 32) + 43],
        "stale_ns": [(1 << 32) + 500, (1 << 32) + 8000, (1 << 33) + 900],
    }
    path = root / "limits.yaml"
    path.write_text(yaml.safe_dump(config))
    limits = RiskLimitsV2.from_yaml(path)
    params = limits.rtl_parameters()
    assert len(params) == 8 and params["NUM_INSTRUMENTS"] == "3"
    for name, values in config.items():
        if isinstance(values, list):
            width = 64 if name.endswith("_ns") or name == "loss_limit_ticks" else 32
            bits, packed = params[name.upper()].split("'h")
            assert int(bits) == 3 * width
            assert int(packed, 16) == sum(v << (i * width) for i, v in enumerate(values))
    subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", "t2t_shell_wrap_v2",
         *limits.verilator_overrides(), *SHELL_SOURCES], check=True,
    )
    return limits, _build(root / "obj", limits=limits)


def _lane_boundaries(t: Trace):
    lim = t.g.limits
    for sym in (1, 2, 3):
        t.cycle(_book(sym=sym))
    for i, qty in enumerate(lim.max_order_qty):
        sym = i + 1
        collar = lim.price_collar_ticks[i]
        t.send(_order(sym=sym, qty=qty + 1), RISK_MAX_QTY)
        t.send(_order(sym=sym, px=MID + collar + 1), RISK_PRICE_COLLAR)
        t.send(_order(sym=sym, qty=qty, px=MID + collar))
        t.send(_order(sym=sym, qty=lim.max_net_pos[i] - qty, px=MID - collar))
        t.send(_order(sym=sym), RISK_MAX_POS)
        for _ in range(lim.max_orders_per_window[i] - 2):
            t.send(_order(ACT_NEW_ASK, sym=sym))
        t.send(_order(ACT_NEW_ASK, sym=sym), RISK_RATE_LIMIT)

    for sym, end in enumerate(lim.rate_window_ns, 1):
        t.now = end - 1
        t.send(_order(ACT_NEW_ASK, sym=sym), RISK_RATE_LIMIT)
        t.now = end
        t.send(_order(ACT_NEW_ASK, sym=sym))

    for sym, loss in enumerate(lim.loss_limit_ticks, 1):
        # Two lots give exact large losses while keeping the fill price in uint32.
        t.cycle(_report(1, SIDE_BID, 2, MID + (loss - 1) // 2, sym=sym, fee=(loss - 1) % 2))
    t.drain()
    for s, limit in zip(t.g.instruments, lim.loss_limit_ticks, strict=True):
        assert s.pnl == 1 - limit and not s.loss_latched
    for sym in (1, 2, 3):
        t.cycle(_report(2, SIDE_ASK, 1, sym=sym, fee=1))
    t.drain()
    assert t.autos == [1, 2, 3]
    for sym in (1, 2, 3):
        t.send(_order(ACT_NEW_ASK, sym=sym), RISK_LOSS_LIMIT)
    t.cycle()

    t.now = 0
    t.cycle(rst_n=False)
    for sym in (1, 2, 3):
        t.cycle(_book(sym=sym))
    for sym, deadline in enumerate(lim.stale_ns, 1):
        t.now = deadline - 1
        t.send(_order(sym=sym))
        t.now = deadline
        t.send(_order(sym=sym), RISK_FEED_FAULT)
    t.drain()
    assert t.autos == [1, 2, 3] * 2


def test_generated_heterogeneous_limits(lane_build) -> None:
    limits, binary = lane_build
    t = Trace(limits)
    _lane_boundaries(t)
    print("heterogeneous", t.run(binary))


class Exchange:
    """Independent execution ledger: never report lots still in the output stage."""

    def __init__(self, rng):
        self.live = [[0, 0] for _ in range(4)]
        self.cash = [0] * 4
        self.net = [0] * 4
        self.md = [U32 - rng.randrange(32) for _ in range(4)]
        self.ex = [rng.choice((U32 - 10, 2_000_000_000)) for _ in range(4)]
        self.ex_seen = [False] * 4
        self.marks = deque([[0] * 4 for _ in range(5)])

    def tick(self, rng: random.Random, t: Trace) -> TickMsg:
        i = rng.randrange(4)
        s = t.g.instruments[i]
        base = MID + i * 1000
        mid = s.ref_mid or base
        if any(self.live[i]) and rng.random() < 0.67:
            side = rng.randrange(2)
            if not self.live[i][side]:
                side ^= 1
            qty = self.live[i][side]
            if rng.random() < 0.55:
                qty = rng.randint(1, qty)
            if self.ex_seen[i] and rng.random() < 0.04:
                # Only an established execution epoch has old/duplicate reports.
                return _report((self.ex[i] - rng.randrange(3)) & U32, side, U32, U32, sym=i + 1, fee=I32_MAX)
            self.ex_seen[i] = True
            self.ex[i] = (self.ex[i] + rng.randint(1, 3)) & U32
            self.live[i][side] -= qty
            done = rng.random() < 0.6
            sign = 1 if side == SIDE_BID else -1
            cost = rng.randint(-2, 2)
            if self.cash[i] + self.net[i] * mid < -700:
                cost = -100  # make recovery + host clears reachable
            elif rng.random() < 0.004:
                cost = 200
            px = mid + sign * cost
            fee = rng.randint(-8, 10)
            if not done:
                # Use the source integer, independent of the wire decoder.
                self.cash[i] -= sign * qty * px + fee
                self.net[i] += sign * qty
            return _report(self.ex[i], side, qty, px, sym=i + 1, done=done, fee=fee)

        if s.ref_mid and rng.random() < 0.04:
            return _book((self.md[i] - rng.randrange(4)) & U32, i + 1, 7, t.now)
        self.md[i] = (self.md[i] + (2 if s.ref_mid and rng.random() < 0.012 else 1)) & U32
        seq = self.md[i]
        if not s.ref_mid or rng.random() < 0.55:
            px = max(base - 15, min(base + 15, mid + rng.randint(-2, 2)))
            return _book(seq, i + 1, px, t.now)
        side = rng.randrange(2)
        if rng.random() < 0.5:
            return TickMsg(t.now, seq, i + 1, MSG_TRADE, side, bid_px=mid, bid_qty=2)
        px = mid + (2 if side == SIDE_ASK else -2)
        return TickMsg(t.now, seq, i + 1, MSG_BOOK_DELTA, side, rng.randrange(2), bid_px=px)

    def check(self, g: HardRiskGuardV2, delivered: OrderMsg | None):
        # Reconstruct open = on exchange + not yet transmitted. Recompute
        # PnL from cash and holdings, not the model's incremental products.
        if delivered and delivered.action in (ACT_NEW_BID, ACT_NEW_ASK, ACT_QUOTE_BOTH):
            i = delivered.symbol_id - 1
            self.live[i][SIDE_BID] += delivered.bid_qty
            self.live[i][SIDE_ASK] += delivered.ask_qty
        marked = self.marks.popleft()
        current = []
        for i, s in enumerate(g.instruments):
            buy, sell = self.live[i]
            if g.output and g.output.symbol_id == i + 1:
                buy += g.output.bid_qty
                sell += g.output.ask_qty
            assert (s.net_pos, s.open_buy, s.open_sell) == (self.net[i], buy, sell)
            cap = g.limits.max_net_pos[i]
            assert -cap <= self.net[i] - sell <= self.net[i] + buy <= cap
            assert s.pnl == marked[i]
            current.append(self.cash[i] + self.net[i] * s.ref_mid)
        self.marks.append(current)


def _candidate(rng: random.Random, t: Trace) -> OrderMsg:
    i = rng.randrange(4)
    sym = rng.choice((0, 5, 65535)) if rng.random() < 0.01 else i + 1
    mid = t.g.instruments[i].ref_mid or MID
    act = rng.choice((ACT_NEW_BID, ACT_NEW_ASK) * 4 + (ACT_QUOTE_BOTH,) * 2 + (ACT_CANCEL_ALL,))
    qty = rng.choice((0, 20, 21, U32)) if rng.random() < 0.06 else rng.randint(1, 9)
    px = mid + rng.randint(-4, 4)
    if rng.random() < 0.03:
        px = mid + rng.choice((-51, -50, 50, 51))
    ts = rng.choice((0, U64, U64 - t.cycles, rng.getrandbits(64), t.now))
    o = _order(act, sym=sym, qty=qty, px=px, ts=ts, seq=t.cycles)
    if act == ACT_QUOTE_BOTH:
        o = replace(o, ask_qty=rng.randint(1, 9), ask_px=px + rng.randint(-1, 8))
    return o


@pytest.mark.parametrize("seed", [7, 77, 0xC0FFEE, 20261222])
def test_constrained_random(simulator: Path, seed: int) -> None:
    rng = random.Random(seed)
    t = Trace()
    ex = Exchange(rng)
    held = None
    stall = kill = 0
    seen_loss = seen_gap = False
    rate_rejects = 0
    while t.inputs < 90_000:  # count actual handshakes, not attempted beats or clocks
        if t.cycles % 10_000 == 0:
            t.cycle(order=held, out_ready=False, rst_n=False)
            ex = Exchange(rng)
            held = None
        # Include high-rate bursts that exhaust actual per-symbol windows.
        increment = 1 if t.cycles % 10_000 < 1500 else rng.randrange(1, 50)
        t.now += LIMITS.stale_ns[0] if rng.random() < 0.0006 else increment
        if rng.random() < 0.01:
            stall = rng.randint(2, 13)
        if rng.random() < 0.002:
            kill = rng.randint(1, 10)
        ready = not stall and rng.random() < 0.77
        if held is None and rng.random() < 0.84:
            held = _candidate(rng, t)
        tick = ex.tick(rng, t) if rng.random() < 0.87 else None
        clear = rng.randrange(16) if rng.random() < 0.04 else 0
        delivered = t.g.output if ready else None
        r = t.cycle(tick, held, out_ready=ready, kill=bool(kill), clear=clear)
        if r.ready and held is not None:
            rate_rejects += bool(r.output.risk_flags & RISK_RATE_LIMIT)
            held = None
        ex.check(t.g, delivered)
        seen_loss |= any(s.loss_latched for s in t.g.instruments)
        seen_gap |= any(s.gap for s in t.g.instruments)
        stall, kill = max(0, stall - 1), max(0, kill - 1)
        assert t.cycles < 300_000, "starvation"
    t.drain()
    assert seen_loss and seen_gap and rate_rejects and t.ticks >= 50_000 and t.passed >= 30_000
    print(f"seed={seed} ticks={t.ticks} active_pass={t.passed} rate_rejects={rate_rejects} {t.run(simulator)}")


MUTATIONS = [
    ("exclusive_cap", _exposure, "lots_t'(bqty) > CAP", "lots_t'(bqty) >= CAP"),
    ("ignore_open_sell", _exposure, "lots_t'(old_sell) + lots_t'(aqty)", "lots_t'(aqty)"),
    ("ignore_buy_overfill", _exposure, "(fill && retire_buy && sn_qty > old_buy)", "1'b0"),
    ("ignore_sell_overfill", _exposure, "(fill && retire_sell && sn_qty > old_sell)", "1'b0"),
    ("optimistic_cancel", _exposure, "hw_open_buy_o[i] <= reserve",
     "hw_open_buy_o[i] <= take && selected[i] && act == ACT_CANCEL_ALL ? 0 : reserve"),
    ("loss_equality", _loss, "hw_pnl_o[i] <= -LOSS", "hw_pnl_o[i] < -LOSS"),
    ("drop_fee", _fees, "fee_q[0] <= tick_fill_fee(snoop_tick_tdata);", "fee_q[0] <= 32'sd0;"),
    ("invert_fee", _fees, "- 66'(fee_q[2])", "+ 66'(fee_q[2])"),
    ("wrong_lane_loss", _lane_boundaries, "$signed(LOSS_LIMIT_TICKS[i])",
     "$signed(LOSS_LIMIT_TICKS[i == 1 ? 0 : i])"),
    ("skip_one_hole", _feed, "seen_q && step != 1", "seen_q && step > 2"),
    ("stale_equality", _stale, ">= stale_at_q", "> stale_at_q"),
    ("rate_equality", _rate, ">= end_q", "> end_q"),
    ("trust_strategy_time", _rate, "{1'b0, now_ns_i} >= end_q", "{1'b0, ts} >= end_q"),
    ("allow_rollback", _rate, "rollback || (!expired", "(rollback && !win_q) || (!expired"),
    ("miss_kill_edge", _kill_and_stalls, "kill_switch_i && !killed_q", "kill_switch_i && killed_q"),
    ("overwrite_stall", _kill_and_stalls, "!m_axis_order_tvalid || m_axis_order_tready",
     "!m_axis_order_tvalid || m_axis_order_tready || kill_switch_i"),
]


@pytest.mark.parametrize("name,scenario,before,after", MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_mutant_detected(tmp_path: Path, simulator: Path, lane_build, name, scenario, before, after) -> None:
    limits, reference = lane_build if scenario is _lane_boundaries else (None, simulator)
    t = Trace(limits or LIMITS)
    scenario(t)
    t.drain()
    t.run(reference)  # the same vectors must pass the locked reference
    source = tmp_path / "mutant"
    shutil.copytree(FROZEN, source)
    sv = source / f"{GUARD}.sv"
    original = sv.read_text()
    assert original.count(before) == 1
    sv.write_text(original.replace(before, after))
    generate_frozen_manifest_v2(source)  # bypass hash detection, never behavioral checks
    binary = _build(tmp_path / "obj", source, limits)
    print(f"{name}: {t.run(binary, mutant=True)}")
