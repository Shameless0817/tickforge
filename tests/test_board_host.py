"""No card access. Server fixtures, compiled XRT stub and pin-level AXI CU."""

import ast
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from hardware.board import build, bus, check, image, layout as r, preflight, run_card
from hardware.board.gen_config import BOARD, configuration
from tests.test_board import binary, vectors

BDF, MGMT = "0000:01:00.1", "0000:01:00.0"
IFACE = "16e2362f82d2feab35529da27134b76d"
ROM = "xilinx_u50_gen3x16_xdma_base_5"
EMPTY = "00000000-0000-0000-0000-000000000000"
OLD = "aaaa1111-0000-0000-0000-000000000000"
NEW = "bbbb2222-1111-2222-3333-444444444444"
KDS = ("xclbin:\t\t\t00000000-0000-0000-0000-000000000000\n"
       "outstanding execs:\t0\n"
       "total execs:\t\t0\n"
       "contexts:\t\t0\n"
       "client pid:\n")
ROUTED = dict(period_ns=6.4, wns_ns=0.1, whs_ns=0.05, kernel_wns_ns=0.2, kernel_whs_ns=0.06, reference_period_ns=10.0,
              reference_driver="level0_i/blp/blp_i/freerun_clk/bufg_div/U0/BUFGCE_DIV2_I/O")
OOC = dict(period_ns=6.4, wns_ns=0.1, whs_ns=0.05)
# Header and sections 2, 8, 11 and 20 of the image linked on 25 December 2026. An
# earlier version of these tests invented them, and the real image was then refused.
REAL = (Path(__file__).parent / "data/u50_selftest_xclbin_metadata.bin").read_bytes()
REAL_UUID = "ed4556fd-ba3c-6ade-2c25-5c3f80e79417"


def real_sections():
    at, sections = 456, {}
    while at < len(REAL):
        kind, size = struct.unpack_from("<IQ", REAL, at)
        sections[kind] = REAL[at+12:at+12+size]
        at += 12 + size
    return sections


def make_image(path, *, identity=NEW, platform=r.PLATFORM, change={}):
    """The real metadata around no bitstream. `change` maps a section to new bytes, None or an edit."""
    sections = real_sections()
    for kind, edit in change.items():
        sections[kind] = edit(sections[kind]) if callable(edit) else edit
    # Include a decoy in another section. The AXLF header's interface is zero.
    sections = [(14, IFACE.encode())] + [(k, v) for k, v in sections.items() if v is not None]
    data = bytearray(REAL[:456]) + bytes(40*len(sections))
    assert data[352:416].rstrip(b"\0").decode() == r.PLATFORM and not any(data[336:352])
    data[352:416] = platform.encode().ljust(64, b"\0")
    data[416:432] = uuid.UUID(identity).bytes
    struct.pack_into("<I", data, 448, len(sections))
    for i, (kind, contents) in enumerate(sections):
        struct.pack_into("<I20xQQ", data, 456+40*i, kind, len(data), len(contents))
        data.extend(contents)
    struct.pack_into("<Q", data, 304, len(data))
    path.write_bytes(data)


def test_metadata_of_the_real_image_is_accepted(tmp_path):
    path = tmp_path / "test.xclbin"
    make_image(path, identity=REAL_UUID)
    assert uuid.UUID(bytes=REAL[416:432]) == uuid.UUID(REAL_UUID)
    info = image.inspect(path)
    assert (info["uuid"], info["platform"], info["interface_uuids"]) == (REAL_UUID, r.PLATFORM, [IFACE])
    assert (info["requested_hz"], info["cu_base"]) == (156250000, 0x1400000)
    # None of these is the kernel's clock, whatever DATA_CLK may suggest.
    assert info["shell_clocks_mhz"] == {"hbm_aclk": 450, "KERNEL_CLK": 500, "DATA_CLK": 300}


def swap(old, new):
    def edit(data):
        assert data.count(old) == 1
        return data.replace(old, new)
    return edit


def unit(**fields):
    """Change the compute unit's entry in the driver's IP table."""
    def edit(data):
        at = 8 + 80*next(i for i in range(33) if struct.unpack_from("<I", data, 8+80*i)[0] == 1)
        kind, properties, base, name = struct.unpack_from("<IIQ64s", data, at)
        entry = dict(dict(kind=kind, properties=properties, base=base, name=name), **fields)
        return data[:at] + struct.pack("<IIQ64s", *entry.values()) + data[at+80:]
    return edit


PORT = b'<port name="s_axi_control" mode="slave"'


@pytest.mark.parametrize("change,reason", [
    ({2: swap(b'hwControlProtocol="ap_ctrl_none"', b'hwControlProtocol="ap_ctrl_hs"')}, "AP_CTRL_NONE"),
    ({2: swap(PORT, b'<port name="m_axi" mode="master"/>' + PORT)}, "AP_CTRL_NONE"),
    ({2: swap(PORT, PORT.replace(b"slave", b"master"))}, "AP_CTRL_NONE"),
    ({2: swap(b'range="0x10000" dataWidth', b'range="0x1000" dataWidth')}, "AP_CTRL_NONE"),
    ({2: swap(b'<kernel name="tickforge_selftest"', b'<kernel name="other"')}, "kernels"),
    ({8: unit(properties=0)}, "start protocol"), ({8: unit(properties=2 << 8 | 1)}, "interrupt"),
    ({8: unit(base=2**64-1)}, "address"), ({8: unit(kind=0)}, "one compute unit"),
    ({8: unit(name=b"other:other_1")}, "one compute unit"),
    ({8: lambda d: struct.pack("<i", 34) + d[4:] + d[8:88]}, "one compute unit"),
    ({8: lambda d: d[:-1]}, "IP layout"), ({8: None}, "section 8"), ({11: None}, "section 11"),
    ({11: lambda d: d[:-1]}, "clock topology"), ({20: None}, "20"), ({20: b"not-a-uuid"}, "20"),
])
def test_altered_metadata_is_refused(tmp_path, change, reason):
    path = tmp_path / "test.xclbin"
    make_image(path, change=change)
    with pytest.raises(ValueError, match=reason):
        image.inspect(path)


def test_wrong_platform_is_refused(tmp_path):
    make_image(tmp_path / "test.xclbin", platform=ROM)
    with pytest.raises(ValueError, match="platform"):
        image.inspect(tmp_path / "test.xclbin")


@pytest.mark.parametrize("change", [
    dict(period_ns=6.41), dict(period_ns=6.39), dict(wns_ns=-0.001), dict(whs_ns=-0.001), dict(wns_ns=float("nan")),
    dict(kernel_wns_ns=-0.001), dict(kernel_whs_ns=-0.001),
    dict(reference_period_ns=3.333), dict(reference_driver="level0_i/ulp/ulp_ucs/inst/aclk_kernel_00/O")])
def test_build_clock_and_timing_fail_closed(tmp_path, change):
    path = tmp_path / (r.KERNEL+".xclbin")
    make_image(path)
    (tmp_path / "signoff").mkdir()
    (tmp_path / "signoff/timing.json").write_text(json.dumps(dict(ROUTED, **change)))
    with pytest.raises(RuntimeError, match="timing|kernel clock"):
        build.certify(tmp_path, configuration()[2])
    assert not path.with_suffix(".json").exists()


def test_out_of_context_evidence_cannot_certify_an_image(tmp_path):
    make_image(tmp_path / (r.KERNEL+".xclbin"))
    (tmp_path / "signoff").mkdir()
    r.write_json(tmp_path / "signoff/timing.json", OOC)
    with pytest.raises(KeyError):
        build.certify(tmp_path, configuration()[2])


@pytest.mark.parametrize("stage,minimum", [("ooc", 4), ("package", 4), ("link", 20)])
def test_shared_server_resource_limits(tmp_path, monkeypatch, stage, minimum):
    disk = SimpleNamespace(free=minimum*build.GIB)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: disk)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(12)), raising=False)
    file = tmp_path / "meminfo"
    file.write_text(f"MemAvailable: {20*2**20-1} kB\n")
    with pytest.raises(RuntimeError, match="RAM"):
        build.resources(tmp_path, stage, file)
    file.write_text(f"MemAvailable: {20*2**20} kB\n")
    assert build.resources(tmp_path, stage, file) == [
        "nice", "-n", "15", "ionice", "-c", "3", "taskset", "-c", "0,1,2,3"]
    disk.free -= 1
    with pytest.raises(RuntimeError, match="disk"):
        build.resources(tmp_path, stage, file)


def test_watchdog_targets_only_the_private_group(tmp_path, monkeypatch):
    # A real local child, not v++. It ignores TERM to exercise escalation.
    script = ("import os, signal\nfrom pathlib import Path\n"
              "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
              "Path('ready').write_text(f'{os.getpid()} {os.getpgrp()}')\n"
              "signal.alarm(5)\nsignal.pause()")
    ready = tmp_path / "ready"
    sent = []
    real_killpg = os.killpg

    def killpg(group, sig):
        pid, pg = map(int, ready.read_text().split())
        assert group == pg == pid and group != os.getpgrp()
        sent.append(sig)
        real_killpg(group, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(shutil, "disk_usage", lambda cwd: SimpleNamespace(
        free=10*build.GIB - int(ready.exists() and bool(ready.read_text()))))
    with pytest.raises(RuntimeError, match="disk watchdog"):
        build.watched_link([sys.executable, "-B", "-c", script], cwd=tmp_path, env=os.environ,
                           stdout=subprocess.DEVNULL, interval=0.02, grace=0.05)
    assert sent == [signal.SIGTERM, signal.SIGKILL]


def test_link_uses_watchdog_and_routed_evidence(tmp_path, monkeypatch):
    digest = configuration()[2]
    ooc = tmp_path / "ooc"
    (ooc / "generated").mkdir(parents=True)
    (ooc / "generated/source.sha256").write_text(digest)
    (ooc / "signoff").mkdir()
    r.write_json(ooc / "signoff/timing.json", OOC)
    xo = tmp_path / "package" / (r.KERNEL + ".xo")
    xo.parent.mkdir()
    xo.write_bytes(b"stub XO")
    r.write_json(xo.with_suffix(".json"), dict(rtl_sha256=digest, xo_sha256=r.file_sha(xo)))
    seen = []

    def invoke(argv, *, cwd, env, stdout):
        assert "PYTHONHOME" not in env and "PYTHONPATH" not in env
        assert env["TICKFORGE_PYTHON"] == sys.executable
        assert argv[0] in ("link", "certify")
        seen.append(argv[2])
        if argv[2] == "--version":
            stdout.write("v++ 2022.2\n")
        elif argv[2] == "--link":
            assert argv[argv.index("--clock.freqHz")+1] == "156250000:tickforge_selftest_1.ap_clk"
            make_image(cwd / (r.KERNEL+".xclbin"))
            assert "run.impl_1.STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED=true" in argv
            (cwd / "temp/impl_1").mkdir(parents=True)
            # The routed checkpoint is older than the image: signing it off would prove nothing.
            for stage in ("routed", "postroute_physopt"):
                (cwd / f"temp/impl_1/kernel_{stage}.dcp").touch()
        else:
            assert argv[1] == "vivado" and argv[-1].name == "kernel_postroute_physopt.dcp"
            (cwd / "signoff").mkdir(exist_ok=True)
            assert not (cwd / "signoff/timing.json").exists()
            r.write_json(cwd / "signoff/timing.json", ROUTED)

    monkeypatch.setenv("PYTHONHOME", "vendor")
    monkeypatch.setenv("PYTHONPATH", "vendor")
    monkeypatch.setattr(build, "resources", lambda directory, stage: [stage])
    monkeypatch.setattr(build, "watched_link", invoke)
    build.build("link", tmp_path)
    meta = json.loads((tmp_path / "link/tickforge_selftest.json").read_text())
    assert seen == ["--version", "--link", "-mode"]
    assert meta["routed"] == ROUTED and meta["rtl_sha256"] == digest
    # Reading a finished link again must not link again or trust the old report.
    before = r.file_sha(tmp_path / "link/tickforge_selftest.xclbin")
    build.build("certify", tmp_path)
    assert seen[3:] == ["-mode"] and r.file_sha(tmp_path / "link/tickforge_selftest.xclbin") == before
    assert json.loads((tmp_path / "link/tickforge_selftest.json").read_text()) == meta
    xo.write_bytes(b"another XO")
    with pytest.raises(RuntimeError, match="XO source"):
        build.build("certify", tmp_path)
    assert not (tmp_path / "link/tickforge_selftest.json").exists()


def test_final_checkpoint_must_exist_once(tmp_path):
    (tmp_path / "impl_1").mkdir()
    (tmp_path / "impl_1/kernel_routed.dcp").touch()
    with pytest.raises(RuntimeError, match="one final shell checkpoint"):
        build.final_checkpoint(tmp_path)


def test_host_is_python38():
    for name in ("__init__", "layout", "image", "bus", "preflight", "run_card"):
        ast.parse((BOARD / (name+".py")).read_text(), feature_version=(3, 8))


def deterministic_measure(ip, period, measure=run_card.measure):
    clock = [0]

    def delay(seconds):
        clock[0] += round(seconds*1e9)

    return measure(ip, period, lambda: clock[0], delay)


def test_counted_clock_limits_and_receipt_recomputation():
    def samples(*rates):
        return [dict(cycles=hz, elapsed_ns=10**9) for hz in rates]

    for rate in (156093750, 156250000, 156406250):
        raw = samples(rate, rate, rate)
        assert image.validate_clock(raw, 6.4) == rate
    for rates in ((100000000,)*3, (156000000,)*3, (156093749,)*3, (156406251,)*3, (300000000,)*3,
                  (156100000, 156400000, 156100000), (156250000,)):
        with pytest.raises(ValueError):
            image.validate_clock(samples(*rates), 6.4)
    log = dict(image=dict(routed=ROUTED, requested_hz=156250000),
               clock=dict(samples=samples(156250000, 156250010, 156250020), counted_hz=156250010))
    assert check.counted_hz(log) == 156250010
    log["clock"]["counted_hz"] = 156250000
    with pytest.raises(ValueError, match="disagrees"):
        check.counted_hz(log)


@pytest.fixture
def sysfs(tmp_path):
    root = tmp_path / "pci"
    for address, device, ready in ((BDF, "0x5021", "0x1"), (MGMT, "0x5020", "1")):
        pci = root / address
        pci.mkdir(parents=True)
        for name, value in dict(device=device, ready=ready, dev_offline="0", xclbinuuid=EMPTY,
                                interface_uuids=IFACE).items():
            (pci / name).write_text(value+"\n")
        (pci / "kdsstat").write_text(KDS)
    return root


def resident(root, current):
    (root / BDF / "xclbinuuid").write_text(current + "\n")
    (root / BDF / "kdsstat").write_text(KDS.replace(EMPTY, current))


def events(root):
    trace = root / BDF / "events"
    return trace.read_text().splitlines() if trace.exists() else []


def test_file_only_preflight(sysfs, monkeypatch, capsys):
    def forbid(*a, **kw):
        pytest.fail("no XRT process, device node or lock in preflight")

    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(preflight, "lease", forbid)
    monkeypatch.setattr(os, "open", forbid)
    args = run_card.parser().parse_args(["--preflight", BDF])
    run_card.run(args, sysfs=sysfs)
    output = capsys.readouterr().out
    for field in (BDF, "device: 0x5021", "ready: 0x1", "dev_offline: 0", IFACE,
                  EMPTY+" (empty)", "outstanding execs: 0", "total execs (historical): 0",
                  "contexts / client PIDs: 0 / []", "PENDING image"):
        assert field in output
    assert (sysfs / BDF / "kdsstat").read_text() == KDS
    args.preflight = MGMT
    with pytest.raises(RuntimeError, match="management function"):
        run_card.run(args, sysfs=sysfs)


def test_kdsstat_must_attribute_all_clients_to_helper(sysfs):
    pci = sysfs / BDF
    (pci / "ready").write_text("1\n")
    (pci / "kdsstat").write_text(KDS.replace("total execs:\t\t0", "total execs:\t\t968"))
    assert preflight.inspect(BDF, root=sysfs)["kdsstat"]["total execs"] == 968
    (pci / "kdsstat").write_text(KDS.replace("contexts:\t\t0", "contexts:\t\t1")+"123\n")
    assert preflight.inspect(BDF, root=sysfs, helper_pid=123)["kdsstat"]["pids"] == [123]
    with pytest.raises(RuntimeError, match="busy"):
        preflight.inspect(BDF, root=sysfs)
    (pci / "kdsstat").write_text(KDS+"123\n124\n")
    with pytest.raises(RuntimeError, match="busy"):
        preflight.inspect(BDF, root=sysfs, helper_pid=123)
    for bad in ("", "garbage", KDS.replace("0\ncontexts", "-1\ncontexts"), KDS+"pid 123\n",
                KDS+"123 other\n", KDS+"0\n", KDS+"123\n\n", KDS.replace("client pid:", "client pid: 1")):
        with pytest.raises(ValueError):
            preflight.parse_kdsstat(bad)
    resident(sysfs, OLD)
    with pytest.raises(RuntimeError, match="already loaded"):
        preflight.inspect(BDF, root=sysfs)
    assert preflight.inspect(BDF, current=OLD, root=sysfs)["current_uuid"] == OLD


@pytest.fixture(scope="session")
def bridge(tmp_path_factory):
    exe = tmp_path_factory.mktemp("stub") / "xrt_bridge"
    subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-O1",
                    "-I", Path(__file__).parent/"xrt_stub", BOARD/"xrt_bridge.cpp", "-o", exe],
                   check=True, timeout=90)
    return exe


@pytest.fixture
def args(tmp_path, vectors, sysfs, bridge, monkeypatch):
    path = tmp_path / (r.KERNEL + ".xclbin")
    make_image(path)
    (tmp_path / "signoff").mkdir()
    r.write_json(tmp_path / "signoff/timing.json", ROUTED)
    build.certify(tmp_path, configuration()[2])
    monkeypatch.setenv("TF_STUB_PCI", str(sysfs / BDF))
    monkeypatch.setenv("TF_STUB_FAULT", "none")
    monkeypatch.setattr(run_card, "measure", deterministic_measure)
    return run_card.parser().parse_args([
        "--vectors", str(vectors[0]), "--out", str(tmp_path/"raw"), "--xclbin", str(path),
        "--exclusive", "--current-uuid", EMPTY, "--image-uuid", NEW, "--image-sha256", r.file_sha(path),
        "--bridge", str(bridge), "--execute", BDF])


def test_full_preflight_and_dry_run_have_no_side_effects(args, sysfs, tmp_path, capsys):
    args.execute, args.preflight = None, BDF
    run_card.run(args, sysfs=sysfs)
    output = capsys.readouterr().out
    for field in (IFACE, "PARTITION_METADATA[20]", r.PLATFORM, "requested_hz: 156250000", NEW,
                  args.image_sha256, configuration()[2]):
        assert field in output
    args.preflight, args.preview_bdf = None, BDF
    run_card.run(args, sysfs=sysfs)
    output = capsys.readouterr().out
    assert "DRY RUN" in output and "REPLACE" in output and BDF in output
    assert not args.out.exists() and not events(sysfs)
    damaged = tmp_path / "vectors"
    shutil.copytree(args.vectors, damaged)
    (damaged / "native.stim").write_bytes(b"x")
    args.vectors, args.execute = damaged, BDF
    with pytest.raises(ValueError, match="checksum"):
        run_card.run(args, sysfs=sysfs)
    assert not events(sysfs)


@pytest.mark.parametrize("filename,value,reason", [
    ("device", "0x5020", "management"), ("device", "0x1234", "device"),
    ("dev_offline", "1", "dev_offline"), ("ready", "0x0", "ready"), ("ready", "ready!", "ready"),
    ("kdsstat", None, "unreadable"), ("kdsstat", "garbage", "kdsstat"), ("kdsstat", KDS+"123\n", "busy"),
    ("kdsstat", KDS.replace("contexts:\t\t0", "contexts:\t\t1"), "busy"),
    ("kdsstat", KDS.replace("outstanding execs:\t0", "outstanding execs:\t1"), "busy"),
    ("kdsstat", KDS.replace(EMPTY, OLD), "inconsistent"), ("interface_uuids", "b"*32, "interface"),
    ("interface_uuids", None, "unreadable"), ("xclbinuuid", OLD, "already loaded"),
])
def test_preflight_and_execute_refuse_same_server_state(args, sysfs, filename, value, reason):
    file = sysfs / BDF / filename
    if value is None:
        file.unlink()
    else:
        file.write_text(value)
    for args.preflight, args.execute in ((BDF, None), (None, BDF)):
        with pytest.raises((RuntimeError, ValueError), match=reason):
            run_card.run(args, sysfs=sysfs)
    assert not events(sysfs)


@pytest.mark.parametrize("failure", ["approval", "management", "no_current", "no_bridge", "image_uuid",
                                     "image_hash", "rtl_hash", "unapproved_hash", "decoy", "iterations"])
def test_reject_before_xrt(args, sysfs, failure):
    if failure == "approval":
        args.exclusive = False
    elif failure == "management":
        args.execute = MGMT
    elif failure == "no_current":
        args.current_uuid = None
    elif failure == "no_bridge":
        args.bridge = None
    elif failure == "image_uuid":
        args.image_uuid = OLD
    elif failure == "image_hash":
        args.xclbin.write_bytes(args.xclbin.read_bytes() + b"tampered")
    elif failure == "unapproved_hash":
        args.image_sha256 = "f"*64
    elif failure == "rtl_hash":
        meta = args.xclbin.with_suffix(".json")
        r.write_json(meta, {**json.loads(meta.read_text()), "rtl_sha256": "a"*64})
    elif failure == "decoy":
        make_image(args.xclbin, change={20: swap(IFACE.encode(), b"b"*32)})
        build.certify(args.xclbin.parent, configuration()[2])
        args.image_sha256 = r.file_sha(args.xclbin)
    elif failure == "iterations":
        args.iterations = 4097
    with pytest.raises((ValueError, RuntimeError)):
        run_card.run(args, sysfs=sysfs)
    assert not events(sysfs)


def direct(args):
    return bus.Card(args.bridge, BDF, args.xclbin, EMPTY, NEW, configuration()[2])


def test_bridge_programming_requires_explicit_separate_load(args, sysfs):
    with direct(args) as ip:
        assert not events(sysfs)
        ip.open()
        assert ip.info(0) == ROM
    assert events(sysfs) == ["IMAGE", "OPEN"]
    with pytest.raises(RuntimeError), direct(args) as ip:
        ip.program()
    with pytest.raises(RuntimeError), direct(args) as ip:
        ip.open()
        ip.raw([(ip.LOAD, r.MAGIC, r.ABI, 0), (2, r.ID, 0, 0)])
    assert "LOAD" not in events(sysfs)


@pytest.mark.parametrize("failure", ["IMAGE", "image_uuid", "OPEN", "resident", "bdf", "sensor",
                                     "race", "abort", "tamper"])
def test_compiled_bridge_stops_before_load(args, sysfs, monkeypatch, failure):
    monkeypatch.setenv("TF_STUB_FAULT", failure)
    if failure == "tamper":
        original = bus.Card.open

        def change_file(ip):
            original(ip)
            make_image(args.xclbin, change={11: swap(b"DATA_CLK", b"DATA_CLX")})

        monkeypatch.setattr(bus.Card, "open", change_file)
    with pytest.raises((RuntimeError, ValueError, InterruptedError)):
        run_card.run(args, lambda: failure == "abort" and "OPEN" in events(sysfs), sysfs=sysfs)
    assert "IMAGE" in events(sysfs) and "LOAD" not in events(sysfs)
    assert (sysfs / BDF / "xclbinuuid").read_text().strip() == EMPTY


@pytest.mark.parametrize("failure", ["LOAD", "loaded_uuid", "changed", "IP", "unknown_abi"])
def test_unknown_image_or_cu_never_written(args, sysfs, binary, monkeypatch, failure):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    monkeypatch.setenv("TF_STUB_FAULT", failure)
    with pytest.raises(RuntimeError):
        run_card.run(args, sysfs=sysfs)
    calls = events(sysfs)
    assert calls.count("LOAD") == 1 and "GO" not in calls and "RESET" not in calls
    assert ("IP" in calls) == (failure in ("IP", "unknown_abi"))


@pytest.mark.parametrize("failure", ["busy_loaded", "hash", "fast", "slow", "timeout", "write", "GO",
                                     "read", "interrupt", "term", "killed"])
def test_stop_and_reset_on_bridge_or_controller_failure(args, tmp_path, sysfs, binary, monkeypatch, failure):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    monkeypatch.setenv("TF_STUB_FAULT", failure)
    if failure == "timeout":
        args.timeout = 0.005
    with pytest.raises((RuntimeError, ValueError, OSError)) as err:
        run_card.run(args, lambda: failure == "interrupt" and "GO" in events(sysfs), sysfs=sysfs)
    calls = events(sysfs)
    assert calls.count("LOAD") == 1 and "IP" in calls
    assert calls.count("GO") == int(failure in ("GO", "read", "timeout", "interrupt", "term", "killed"))
    assert ("STOP" in calls) == (failure == "interrupt")
    assert calls[-1] == ("GO" if failure == "killed" else "RESET")
    log = json.loads((args.out / "run.json").read_text())
    assert log["backend"] == "mock" and log["error"]
    assert log["reset_verified"] == (failure in ("timeout", "interrupt", "fast", "slow"))
    if failure == "timeout":
        assert isinstance(err.value, TimeoutError)
    if failure in ("fast", "slow"):
        assert "counted clock" in str(err.value)
    receipt = tmp_path / "failure.json"
    assert not check.check(args.vectors, args.out, receipt)
    record = json.loads(receipt.read_text())
    assert record["measured"] is None and len(record["incomplete"]["scenarios"]) == 15


@pytest.mark.parametrize("limit", [0, 4097])
def test_bridge_never_arms_an_unbounded_run(args, sysfs, binary, monkeypatch, limit):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    with pytest.raises(RuntimeError), direct(args) as ip:
        ip.open()
        ip.program()
        ip.write_register(r.REPEAT, limit)
    assert events(sysfs)[-1] == "RESET" and "GO" not in events(sysfs)


def test_client_appearing_during_upload_prevents_go(args, sysfs, binary, monkeypatch):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    original = bus.load

    def upload(*a):
        original(*a)
        with (sysfs / BDF / "kdsstat").open("a") as fp:
            fp.write(str(os.getpid())+"\n")

    monkeypatch.setattr(bus, "load", upload)
    with pytest.raises(RuntimeError, match="busy"):
        run_card.run(args, sysfs=sysfs)
    assert events(sysfs)[-1] == "RESET" and "GO" not in events(sysfs)


def test_broken_reply_pipe_resets_cu(args, sysfs, binary, monkeypatch):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    with pytest.raises(RuntimeError), direct(args) as ip:
        ip.open()
        ip.program()
        ip.p.stdout.close()
        ip.p.stdin.write(struct.pack("<5I", 1, 2, r.ID, 0, 0))
        assert ip.p.wait(timeout=5) != 0
    assert events(sysfs)[-1] == "RESET"


def test_stop_signal_during_the_final_reset_does_not_interrupt_it(args, sysfs, binary, monkeypatch):
    """On Linux a killed controller's pipe closes first and its death signal comes
    while the bridge is already resetting the CU. macOS sends no such signal."""
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    monkeypatch.setenv("TF_STUB_FAULT", "term_in_reset")
    with direct(args) as ip:  # leaving closes the pipe, and a failed exit status raises
        ip.open()
        ip.program()
        assert "RESET" not in events(sysfs)
    assert events(sysfs)[-1] == "RESET"


def test_killing_controller_after_go_resets_known_cu(args, sysfs, binary, monkeypatch):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    script = """
import os, signal, sys
from pathlib import Path
from hardware.board import bus, layout as r
exe, bdf, image, old, target, digest, vectors = sys.argv[1:]
with bus.Card(Path(exe), bdf, Path(image), old, target, digest) as ip:
    ip.open()
    ip.program()
    item = r.load_vectors(vectors)['scenarios'][0]
    bus.load(ip, item, (Path(vectors)/'native.stim').read_bytes(), 4096)
    ip.write_register(r.CMD, r.GO)
    os.kill(os.getpid(), signal.SIGKILL)
"""
    proc = subprocess.run([sys.executable, "-B", "-c", script, args.bridge, BDF, args.xclbin,
                           EMPTY, NEW, configuration()[2], args.vectors], timeout=15, capture_output=True)
    assert proc.returncode == -signal.SIGKILL, proc.stderr
    # communicate() waited for the orphan's inherited stderr to close.
    assert events(sysfs)[-2:] == ["GO", "RESET"]


@pytest.mark.parametrize("current", [EMPTY, OLD])
def test_compiled_xrt_to_verilator_all_scenarios(args, sysfs, binary, monkeypatch, current, tmp_path):
    monkeypatch.setenv("TF_STUB_SIM", str(binary))
    if current != EMPTY:
        monkeypatch.setenv("TF_STUB_FAULT", "unsupported")
    resident(sysfs, current)
    args.current_uuid = current
    args.iterations = 2
    run_card.run(args, sysfs=sysfs)
    calls = events(sysfs)
    assert calls[:4] == ["IMAGE", "OPEN", "LOAD", "IP"]
    assert calls.count("LOAD") == 1 and calls.count("GO") == 15 and calls[-1] == "RESET"
    assert (sysfs / BDF / "xclbinuuid").read_text().strip() == NEW
    log = json.loads((args.out/"run.json").read_text())
    assert log["backend"] == "mock" and log["reset_verified"] and "error" not in log
    assert log["rom_name"] == ROM != log["image"]["platform"] == r.PLATFORM
    assert log["before_load"]["current_uuid"] == current and log["loaded"]["current_uuid"] == NEW
    assert log["before_load"]["kdsstat"]["pids"] == log["loaded"]["kdsstat"]["pids"]
    assert log["loaded"]["kdsstat"]["contexts"] == 1 and log["loaded"]["kdsstat"]["pids"] != [os.getpid()]
    assert check.counted_hz(log) == 156250000
    # Exercise the calculation in isolation. Don't issue a measured receipt
    # for this stub; none of the three rates in it are real measurements.
    sample = dict(passed=True, observed_cycles=dict(count=1, first_min=18, last_max=7))
    check.card_latencies(log, [sample])
    assert sample["logic_ns"] == dict(first_min=18e9/156250000, last_max=7e9/156250000)
    for key in ("before", "after"):
        assert log[key]["thermal"] == ({"degrees": 40} if current == EMPTY else None)
        assert log[key]["electrical"] == ({"watts": 24} if current == EMPTY else None)
    for name, result in log["scenarios"].items():
        assert result["passes"] == 2 and result["status"] == "passed"
        for ext in ("tx", "state"):
            assert (args.out / (name+"."+ext)).read_bytes() == (args.vectors / (name+"."+ext)).read_bytes()
    receipt = tmp_path/"mock.json"
    assert not check.check(args.vectors, args.out, receipt)
    assert json.loads(receipt.read_text())["measured"] is None
