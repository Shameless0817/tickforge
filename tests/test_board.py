"""Exercise the complete user-managed CU over AXI4-Lite. No XRT or hardware."""

import json
import re
import shutil
import struct

import pytest

from hardware.board import bus, check, layout as r, prepare, run_card, sim
from hardware.board.gen_config import BOARD, WRAPPER, configuration


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    return sim.build(tmp_path_factory.mktemp("cu"))


@pytest.fixture(scope="session")
def vectors(tmp_path_factory):
    out = tmp_path_factory.mktemp("input") / "vectors"
    return out, {s["name"]: s for s in prepare.prepare(out)["scenarios"]}


def run(ip, item, raw, repeat=1):
    bus.reset(ip)
    bus.load(ip, item, raw, repeat)
    ip.write_register(r.CMD, r.GO)
    bus.wait(ip, 5)
    return bus.capture(ip)


def test_kernel_isolation(binary):
    header = (BOARD / "tickforge_selftest.sv").read_text().split("module tickforge_selftest (")[1].split(");", 1)[0]
    header = re.sub(r"\(\*.*?\*\)|/\*.*?\*/", "", header, flags=re.S)
    ports = {decl.split()[-1] for decl in header.split(",")}
    channels = ("awaddr awvalid awready awprot wdata wstrb wvalid wready bresp bvalid bready "
                "araddr arvalid arready arprot rdata rresp rvalid rready").split()
    assert ports == {"ap_clk", "ap_rst_n", *("s_axi_control_" + name for name in channels)}
    assert not re.search(r"m_axi|HBM|qsfp|\bgt_|interrupt|inout", header, re.I)
    with bus.Sim(binary) as ip:
        assert bus.identify(ip) == configuration()[2]
        assert ip.read_register(r.STATUS) == r.HELD
        assert ip.read_register(r.DEPTH) == 4096 and ip.read_register(r.CAP_DEPTH) == 2048


def test_axi_split_strobes_busy_stop_and_abort(binary, vectors):
    root, items = vectors
    item = items["native"]
    with bus.Sim(binary) as ip:
        # Together, AW first, W first. Independently hold B and R stalled.
        ops = [(1, r.START_LO, 0x11223344, 15 | 9 << 24),
               (1, r.START_LO, 0xAABBCCDD, 5 | 7 << 16),
               (1, r.START_LO, 0x55667788, 2 | 11 << 8 | 5 << 24),
               (1, r.START_LO, 0xDEADBEEF, 0),
               (2, r.START_LO, 0, 13 << 24)]
        assert ip.raw(ops) == [(0, 0)]*4 + [(0, 0x11BB77DD)]
        for op in (1, 2):
            for addr in (3, 0xFFFF, 0x2A0, 0xFFFC):
                assert ip.raw([(op, addr, 0, 15)])[0][0] == 3
        assert ip.raw([(1, r.ID, 0, 15), (1, r.CMD, 1, 1)]) == [(3, 0), (2, 0)]
        assert ip.raw([(1, r.PUSH, 1, 15)]) == [(2, 0)]
        assert ip.read_register(r.FLAGS) == 2
        before = run_card.clock_read(ip)
        bus.reset(ip)
        assert run_card.clock_read(ip) > before
        bus.load(ip, item, (root / "native.stim").read_bytes(), 0)
        ip.write_register(r.CMD, r.GO)
        for addr in (r.PUSH, r.STAGE, r.STEP, r.REPEAT, r.CAP_ADDR, r.CMD):
            assert ip.raw([(1, addr, 1, 15)]) == [(2, 0)]
        for addr in (r.CAP_DATA, r.STATE):
            assert ip.raw([(2, addr, 0, 7 << 24)])[0][0] == 2
        ip.advance(9000)
        assert ip.read_register(r.PASSES) >= 3
        assert bus.wait(ip, 3, lambda: True)
        a = bus.capture(ip)
        ip.advance(4000)
        assert a == bus.capture(ip) and not a[0]["flags"] and a[0]["passes"] >= 4
        bus.reset(ip)
        bus.load(ip, item, (root / "native.stim").read_bytes(), 1)
        ip.write_register(r.CMD, r.GO)
        ip.advance(88)
        while not ip.read_register(r.CAPTURED):
            ip.advance(8)
        # Beats are already stored, but nothing may be read out before the run ends.
        assert ip.read_register(r.STATUS) & r.BUSY
        assert ip.raw([(2, r.CAP_DATA, 0, 0), (2, r.STATE, 0, 0)]) == [(2, 0), (2, 0)]
        bus.reset(ip)
        assert not ip.read_register(r.PASSES)
        assert ip.raw([(2, r.CAP_DATA, 0, 0)]) == [(2, 0)]


def test_host_pipeline_and_failure_receipt(tmp_path, binary, vectors):
    root, items = vectors
    out = tmp_path / "raw"
    args = run_card.parser().parse_args(["--vectors", str(root), "--out", str(out),
                                         "--sim", str(binary), "--iterations", "3"])
    run_card.run(args)
    receipt = tmp_path / "receipt.json"
    assert check.check(root, out, receipt)
    record = json.loads(receipt.read_text())
    assert record["measured"] is None and record["simulated"]["reset_verified"]
    assert len(record["simulated"]["scenarios"]) == len(items) == 15
    assert all(v["run"]["passes"] == 3 for v in record["simulated"]["scenarios"])
    # A successful status alone must never validate a truncated capture.
    tx = out / "native.tx"
    tx.write_bytes(tx.read_bytes()[:-1])
    assert not check.check(root, out, receipt)
    records = json.loads(receipt.read_text())["simulated"]["scenarios"]
    assert len(records) == 15 and [x["name"] for x in records if not x["passed"]] == ["native"]


def test_every_dut_edge_execution_and_latency(tmp_path, binary):
    # This trace is sampled by a simulation-only bind at the *network* top,
    # with no access to RAM addresses or the hardware's latency counters.
    for name, s, marks, step in prepare.scenarios():
        item, data, pins = prepare.compile_scenario(name, s, marks, step)
        trace = tmp_path / name
        with bus.Sim(binary, trace) as ip:
            result, tx, state = run(ip, item, data["stim"])
        assert not result["flags"] and (tx, state) == (data["tx"], data["state"])
        edges = trace.read_bytes()
        assert len(edges) == 74 * (item["rows"]-4)
        accepted = []
        capture = bytearray()
        frames = []
        held = tx_held = None
        at_sop = True
        for i in range(item["rows"]-4):
            sample = edges[74*i:74*i+64]
            assert sample == pins[64*i:64*(i+1)], (name, i+4)
            if held is not None:
                assert sample[21] & 2 and sample[32:] == held
            if sample[21] & 2:
                if sample[21] & 4:
                    accepted.append(sample[32:])
                    held = None
                else:
                    held = sample[32:]
            payload, keep, flags = struct.unpack_from("<QBB", edges, 74*i+64)
            if tx_held:
                assert (payload, keep, flags) == tx_held
            if flags & 1:
                if not sample[20] & 2:
                    tx_held = payload, keep, flags
                    continue
                tx_held = None
                if at_sop:
                    frames.append(i+4)
                at_sop = bool(flags & 2)
                capture.extend(r.BEAT.pack(i+4, payload, keep | ((flags >> 1) << 8)))
        posted = [struct.pack("<8I", *row[6:]) for row in r.ROW.iter_unpack(data["stim"]) if row[5] & 256]
        assert accepted == posted and held is None and tx_held is None and capture == tx
        if marks:
            # Derive SOP/EOP from valid/last in the observed pins themselves.
            firsts, lasts = [], []
            for (rx, _, _), first_tx in zip(marks, frames, strict=True):
                lanes = pins[9+10*rx.line::64]
                last = next(t for t in range(rx.start, first_tx) if lanes[t-4] & 3 == 3)
                assert lanes[rx.start-4] & 1
                firsts.append(first_tx-rx.start)
                lasts.append(first_tx-last)
            assert r.SNAPSHOT.unpack(state)[80:87] == (
                len(firsts), min(firsts), max(firsts), sum(firsts), min(lasts), max(lasts), sum(lasts))
            print(f"{name}: port deltas {firsts}/{lasts}")
        if name == "exec_contention":
            assert item["max_report_wait"] == 25 and len(accepted) == 24
        if name == "silence":
            assert frames[-1] == 104


def manual(rows, *, start=0, step=1 << 16, beats=0):
    data = b"".join(rows)
    return dict(rows=len(rows), stim_sha256=r.sha(data), start=start, step=step,
                signature=[0, 0], beats=beats, reports=sum(bool(row[5] & 256) for row in r.ROW.iter_unpack(data))), data


def idle(flags=5):
    return r.ROW.pack(*([0]*5 + [flags] + [0]*8))


def overflow(ip):
    # 48 kill edges x four lanes x 11 beats, with sufficient drain. Match
    # expected count to RAM depth, so only an explicit overflow flag suffices.
    rows = [idle(7 if 10 <= t < 490 and t % 10 == 0 else 5) for t in range(2700)]
    return run(ip, *manual(rows, beats=r.MAX_BEATS))


def test_overflow_and_tail_guards(binary, vectors):
    root, items = vectors
    with bus.Sim(binary) as ip:
        status, tx, state = overflow(ip)
        assert status["beats"] == r.MAX_BEATS == len(tx)//16
        assert status["flags"] & 4 and r.SNAPSHOT.unpack(state)[90] & 4
        assert status["failures"] == status["first_bad"] == 1
        assert ip.raw([(1, r.CMD, r.GO, 15)])[0][0] == 2
        ip.advance(5000)
        assert status == bus.capture(ip)[0]
        s = prepare.tb.Traffic()
        s.now = 4096-prepare.DRAIN
        item, data, _ = prepare.compile_scenario("depth", s, [], prepare.STEP)
        assert not run(ip, item, data["stim"])[0]["flags"]
        bus.reset(ip)
        bus.load(ip, item, data["stim"], 1)
        assert ip.raw([(1, r.PUSH, 1, 15)])[0][0] == 2
        assert ip.read_register(r.FLAGS) & 1
        assert ip.raw([(1, r.CMD, r.GO, 15)]) == [(2, 0)]  # a bad upload cannot be started
        assert run(ip, *manual([idle()]*16, start=(1 << 64)-2))[0]["flags"] & 64
        assert run(ip, *manual([idle()]*8 + [idle(5 | 512)]))[0]["flags"] & 32
        # A complete RX frame but no time to commit it is not a valid test.
        truncated = (root / "native.stim").read_bytes()[:16*r.ROW.size]
        rows = [truncated[i:i+r.ROW.size] for i in range(0, len(truncated), r.ROW.size)]
        assert run(ip, *manual(rows, start=prepare.tb.BASE, step=prepare.STEP))[0]["flags"] & (1 << 9)
        for name, bit in [("native", 4), ("exec_contention", 3)]:
            data = (root / (name+".stim")).read_bytes()
            if name == "exec_contention":
                # Truncate the host queue precisely while a report is held.
                first = next(i for i, row in enumerate(r.ROW.iter_unpack(data)) if row[5] & 256)
                length = first + 8
            else:
                length = r.BEAT.unpack_from((root / "native.tx").read_bytes())[0]+1
            rows = [data[i*56:i*56+56] for i in range(length)]
            assert run(ip, *manual(rows, start=items[name]["start"], step=items[name]["step"]))[0]["flags"] & (1 << bit)


def test_signature_rejects_corruption_and_shift(binary, vectors):
    root, items = vectors
    item = items["native"]
    raw = (root / "native.stim").read_bytes()
    tx, state = [(root / ("native."+x)).read_bytes() for x in ("tx", "state")]
    shifted = b"".join(r.BEAT.pack(t+1, data, flags) for t, data, flags in r.BEAT.iter_unpack(tx))
    assert r.signature(shifted, state)[1] == item["signature"][1]+item["beats"]
    for i in range(8*(len(tx)+len(state))):
        flipped = bytearray(tx+state)
        flipped[i//8] ^= 1 << (i % 8)
        assert r.signature(flipped[:len(tx)], flipped[len(tx):])[0] != item["signature"][0]
    with bus.Sim(binary) as ip:
        for bit in (0, 1):
            sig = item["signature"].copy()
            sig[bit] ^= 1
            result, capture, saved = run(ip, dict(item, signature=sig), raw, 100)
            assert (capture, saved) == (tx, state)
            assert result["flags"] & 128 and not result["passes"] and result["first_bad"] == 1


MUTANTS = {
    "replay": ("board_replay", "port_q <= ram_q;", "port_q <= ram_q ^ 160'd1;"),
    "exec_stall": ("board_replay", "!exec_valid || net_ready;", "!exec_valid || net_ready || active_q;"),
    "time": ("board_replay", "timer <= time_next[79:0];", "timer <= time_next[79:0] + 80'd65536;"),
    "capture": ("board_replay", "<= record;", "<= record ^ ((passes == 1 && captured == 0) ? 128'h100000000 : 0);"),
    "stamp": ("board_replay", "<= record;", "<= record + 128'd1;"),
    "first": ("board_monitor", "first_rx <= stamp_q;", "first_rx <= stamp_q + 1'b1;"),
    "last": ("board_monitor", "last_rx <= stamp_q;", "last_rx <= stamp_q + 1'b1;"),
    "signature": ("board_replay", "(~crc_q != want_crc)", "(~crc_q != want_crc && want_crc == 0)"),
    "overflow": ("board_replay", "cap_overflow <= 1;", "cap_overflow <= 0;"),
    "iteration_reset": ("board_replay", "net_rst_n = active_q;",
                        "net_rst_n = active_q || (busy && (passes != 0 || phase >= PIPE3));"),
}


@pytest.mark.parametrize("name", MUTANTS)
def test_compiled_mutation(name, tmp_path, vectors):
    root, items = vectors
    module, find, replace = MUTANTS[name]
    copy = tmp_path / "mutant"
    copy.mkdir()
    for f in WRAPPER:
        shutil.copyfile(BOARD / f, copy / f)
    path = copy / (module + ".sv")
    source = path.read_text()
    assert source.count(find) == 1
    path.write_text(source.replace(find, replace))
    # Compile and identify separately. An ID difference, a crash, a build
    # error or a timeout never counts as detecting a functional mutant.
    exe = sim.build(tmp_path / "obj", copy)
    with bus.Sim(exe) as ip:
        assert bus.identify(ip) == configuration(copy)[2]
        if name == "overflow":
            result, _, _ = overflow(ip)
            assert not result["flags"] & 4
        else:
            case = {"time": "silence", "exec_stall": "exec_contention"}.get(name, "native")
            item = items[case]
            raw = (root / (case+".stim")).read_bytes()
            if name == "signature":
                sig = item["signature"].copy()
                sig[0] ^= 1
                result, _, _ = run(ip, dict(item, signature=sig), raw)
                assert not result["flags"] and result["passes"] == 1
            else:
                result, tx, state = run(ip, item, raw, 4)
                assert result["failures"] and result["flags"]
                assert tx != (root / (case+".tx")).read_bytes() or state != (root / (case+".state")).read_bytes()
                if name in ("iteration_reset", "capture"):
                    assert result["first_bad"] == 2 and result["passes"] == 1
                    ip.advance(5000)
                    assert bus.capture(ip) == (result, tx, state)
        print(f"{name}: detected, flags={result['flags']:#x} first_bad={result['first_bad']}")
