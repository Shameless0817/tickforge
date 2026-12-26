"""U50 self-test controller (Python 3.8 stdlib). Only --execute can start XRT."""

import argparse
import json
import math
import os
import re
import signal
import sys
import time
from pathlib import Path

from . import bus, image, layout as r, preflight


def clock_read(ip):
    # Reading LO latches HI. Keep the pair in one IPC round trip.
    lo, hi = ip.batch([(2, r.CLOCK_LO, 0, 0), (2, r.CLOCK_HI, 0, 0)])
    return lo | (hi << 32)


def measure(ip, period_ns, monotonic=time.monotonic_ns, delay=time.sleep):
    samples = []
    for _ in range(3):
        t0 = monotonic()
        first = clock_read(ip)
        t1 = monotonic()
        delay(0.5)
        t2 = monotonic()
        last = clock_read(ip)
        t3 = monotonic()
        dt_ns = ((t2-t0) + (t3-t1)) // 2
        if dt_ns <= 0 or t1-t0 + t3-t2 > dt_ns // 1000 or last <= first:
            raise RuntimeError("unreliable cycle-counter measurement")
        samples.append(dict(cycles=last-first, elapsed_ns=dt_ns))
    return dict(counted_hz=image.validate_clock(samples, period_ns), samples=samples)


def sensors(ip):
    result = {}
    for key, label in enumerate(("thermal", "electrical"), 1):
        data = ip.info(key)
        result[label] = json.loads(data) if data else None
    return result


def verify_image(args, manifest, verbose=False):
    if not args.xclbin:
        raise ValueError("a linked xclbin and its signoff JSON are required")
    meta = json.loads(args.xclbin.with_suffix(".json").read_text())
    actual = image.inspect(args.xclbin)
    image.check_linked(meta["routed"])
    for key, value in actual.items():
        if meta.get(key) != value:
            raise ValueError("image.%s: found %s, signoff says %s" % (key, value, meta.get(key)))
    if meta.get("timing_met") is not True:
        raise ValueError("missing passing timing signoff")
    if (not re.fullmatch("[0-9a-f]{64}", meta["rtl_sha256"]) or
            (manifest is not None and meta["rtl_sha256"] != manifest["rtl_sha256"])):
        raise ValueError("wrong image source hash")
    if args.image_uuid and image.as_uuid(args.image_uuid) != actual["uuid"]:
        raise ValueError("unapproved xclbin UUID: " + actual["uuid"])
    if args.image_sha256 and args.image_sha256.lower() != actual["xclbin_sha256"]:
        raise ValueError("unapproved xclbin SHA-256: " + actual["xclbin_sha256"])
    actual.update(routed=meta["routed"], rtl_sha256=meta["rtl_sha256"])
    if verbose:
        for key in ("platform", "uuid", "xclbin_sha256", "rtl_sha256", "routed", "requested_hz",
                    "cu_base", "shell_clocks_mhz"):
            print("OK image.%s: %s" % (key, actual[key]))
    return actual


def checks(args, manifest, sysfs):
    """Shared file-only checks. In particular, no helper is started here."""
    if args.execute or args.bridge:
        if not args.bridge or not args.bridge.is_file() or not os.access(args.bridge, os.X_OK):
            raise ValueError("need an executable --bridge, found %s" % args.bridge)
        print("OK bridge: %s" % args.bridge.resolve())
    if manifest is not None:
        print("OK vectors: %d scenarios, source %s" % (len(manifest["scenarios"]), manifest["rtl_sha256"]))
    if not args.xclbin and (args.image_uuid or args.image_sha256):
        raise ValueError("image approval requires --xclbin")
    meta = verify_image(args, manifest, verbose=True) if args.xclbin else None
    initial = preflight.inspect(args.preflight or args.execute, current=args.current_uuid, image=meta, root=sysfs)
    if meta is None:
        print("PENDING image compatibility and timing: supply --xclbin with signoff JSON")
    if manifest is None:
        print("PENDING vector and source match: supply --vectors")
    return meta, initial


def run_all(ip, args, manifest, log, interrupted, idle=lambda: None):
    # Never send a write to an IP whose control ABI is not ours.
    if ip.read_register(r.ID) != r.MAGIC or ip.read_register(r.VERSION) != r.ABI:
        raise RuntimeError("unknown IP ABI; not writing to it")
    try:
        bus.reset(ip)
        log["rtl_sha256"] = bus.identify(ip)
        if log["rtl_sha256"] != manifest["rtl_sha256"]:
            raise RuntimeError("wrong kernel source hash")
        if ip.read_register(r.DEPTH) != r.MAX_ROWS or ip.read_register(r.CAP_DEPTH) != r.MAX_BEATS:
            raise RuntimeError("wrong RAM capacity")
        if log["backend"] != "verilator":
            meta = log["image"]
            log["clock"] = measure(ip, meta["routed"]["period_ns"])
            print("Clock: requested %d Hz; counted %.1f Hz" % (meta["requested_hz"], log["clock"]["counted_hz"]))
        for item in manifest["scenarios"]:
            if interrupted():
                raise InterruptedError("operator stop")
            name = item["name"]
            result = log["scenarios"][name]
            result["status"] = "running"
            r.write_json(args.out / "run.json", log)
            bus.reset(ip)
            data = (args.vectors / (name + ".stim")).read_bytes()
            bus.load(ip, item, data, args.iterations)
            idle()
            if interrupted():
                raise InterruptedError("operator stop during upload")
            ip.write_register(r.CMD, r.GO)
            stopped = bus.wait(ip, args.timeout, interrupted)
            detail, tx, state = bus.capture(ip)
            result.update(detail)
            for ext, raw in (("tx", tx), ("state", state)):
                (args.out / (name+"."+ext)).write_bytes(raw)
                result[ext+"_sha256"] = r.sha(raw)
            result["status"] = "failed"
            if stopped or interrupted():
                raise InterruptedError("clean stop after current iteration")
            if (detail["flags"] or detail["failures"] or detail["first_bad"] or
                    detail["passes"] != args.iterations or detail["beats"] != item["beats"] or
                    detail["signature"] != item["signature"] or r.signature(tx, state) != item["signature"] or
                    any(result[k] != item[k] for k in ("tx_sha256", "state_sha256"))):
                raise RuntimeError("self-test mismatch: %s" % name)
            result["status"] = "passed"
            print("%s: %d iterations, %d accepted beats" % (name, detail["passes"], detail["beats"]))
    finally:
        # Don't reuse a desynchronised pipe. The child also resets at EOF
        # and on exceptions but we cannot attest to that over a lost link.
        if not ip.broken:
            bus.reset(ip)
            log["reset_verified"] = True


def on_card(args, manifest, log, interrupted, sysfs):
    address = args.execute
    if not (args.exclusive and args.current_uuid and args.image_uuid and args.image_sha256):
        raise ValueError("real execution needs exclusive owner approval, both UUIDs and image SHA-256")
    meta, log["initial"] = checks(args, manifest, sysfs)
    log["image"] = meta
    old = log["initial"]["current_uuid"]
    with preflight.lease(sysfs, address):
        def idle(current=meta["uuid"], pid=None):
            return preflight.inspect(address, current=current, image=meta, helper_pid=pid,
                                     root=sysfs, verbose=False)

        idle(old)
        if interrupted():
            raise InterruptedError("operator stop before open")
        with bus.Card(args.bridge, address, args.xclbin, old, meta["uuid"], manifest["rtl_sha256"]) as ip:
            ip.open()  # constructs the XRT image and device; no programming
            log["rom_name"] = ip.info(0)  # base VBNV is diagnostic only
            log["before"] = sensors(ip)
            # Re-check after XRT has read the file and opened the user PF.
            # The only allowed kdsstat PID now belongs to the helper.
            if verify_image(args, manifest) != meta or r.load_vectors(args.vectors) != manifest:
                raise RuntimeError("local files changed after OPEN")
            r.write_json(args.out / "run.json", log)
            log["before_load"] = idle(old, ip.p.pid)
            if interrupted():
                raise InterruptedError("operator stop before LOAD")
            ip.program()  # sole image-changing command; no device reset
            log["loaded"] = idle(pid=ip.p.pid)
            run_all(ip, args, manifest, log, interrupted, lambda: idle(pid=ip.p.pid))
            log["after"] = sensors(ip)
            idle(pid=ip.p.pid)


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--vectors", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--xclbin", type=Path)
    p.add_argument("--bridge", type=Path, help="compiled C++ XRT helper (only for --execute)")
    p.add_argument("--current-uuid")
    p.add_argument("--image-uuid")
    p.add_argument("--image-sha256")
    p.add_argument("--exclusive", action="store_true", help="owner approved; exclusive allocation held")
    p.add_argument("--iterations", type=int, default=1)
    p.add_argument("--timeout", type=float, default=30.0, help="seconds per scenario after GO")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--execute", metavar="BDF", type=preflight.bdf, help="REPLACE user logic on this exact device")
    mode.add_argument("--preflight", metavar="BDF", type=preflight.bdf, help="read only sysfs and local files")
    mode.add_argument("--preview-bdf", type=preflight.bdf)
    mode.add_argument("--sim", type=Path, help="run the local Verilator transactor, no XRT")
    return p


def run(args, interrupted=lambda: False, *, sysfs=None):
    if not 1 <= args.iterations <= bus.Card.MAX_RUN or not math.isfinite(args.timeout) or args.timeout <= 0:
        raise ValueError("invalid iterations or timeout")
    if args.execute and not args.execute.endswith(".1"):
        raise ValueError("refuse management function .0; use the U50 user function .1")
    root = preflight.SYSFS if sysfs is None else sysfs
    manifest = r.load_vectors(args.vectors) if args.vectors else None
    if args.preflight:
        checks(args, manifest, root)
        return
    if manifest is None or not args.out:
        raise ValueError("supply --vectors and --out, or use --preflight BDF")
    if not args.execute and not args.sim:
        meta = verify_image(args, manifest) if args.xclbin else {}
        print("DRY RUN: no XRT, device open, load or writes")
        print("1. Check allocation, kdsstat, ready/online, user BDF %s, image %s, interface, current UUID %s." %
              (args.preview_bdf or "<BDF>", r.PLATFORM, args.current_uuid or "<owner-provided>"))
        print("2. OPEN, recheck, LOAD: REPLACE user logic with %s UUID %s; verify live source %s." %
              (args.xclbin or "<xclbin>", meta.get("uuid", "<verified>"), manifest["rtl_sha256"]))
        print("   Clock %d Hz from the card's fixed 100 MHz; count it before GO, refuse beyond 0.1%%." % image.TARGET_HZ)
        print("   Approved xclbin SHA-256: %s" % meta.get("xclbin_sha256", "<from image>"))
        for entry in manifest["scenarios"]:
            print("3. CU reset, upload %s: %d rows, %d reports; GO x%d, timeout %.2fs; read %d beats + state." %
                  (entry["name"], entry["rows"], entry["reports"], args.iterations, args.timeout, entry["beats"]))
        print("4. Verify CU reset, record clock/thermal/electrical and raw results in %s. Image stays loaded." % args.out)
        return
    args.out.mkdir(parents=True, exist_ok=False)
    backend = ("card" if sysfs is None else "mock") if args.execute else "verilator"
    log = dict(backend=backend, bdf=args.execute, iterations=args.iterations,
               vectors_sha256=r.file_sha(args.vectors / "vectors.json"), reset_verified=False,
               scenarios={e["name"]: {"status": "not_run"} for e in manifest["scenarios"]})
    try:
        if args.execute:
            on_card(args, manifest, log, interrupted, root)
        else:
            with bus.Sim(args.sim) as ip:
                run_all(ip, args, manifest, log, interrupted)
    except BaseException as error:
        log["error"] = "%s: %s" % (type(error).__name__, error)
        for item in log["scenarios"].values():
            if item["status"] == "running":
                item["status"] = "failed"
        raise
    finally:
        r.write_json(args.out / "run.json", log)


def main():
    args = parser().parse_args()
    stopped = []
    for code in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(code, lambda number, frame: stopped.append(number))
    try:
        run(args, interrupted=lambda: bool(stopped))
    except Exception as error:
        print("STOP: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
