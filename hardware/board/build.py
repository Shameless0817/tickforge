"""Low-priority server build driver. No device management or deployment."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from hardware.board import image, layout as r
from hardware.board.gen_config import BOARD, configuration

GIB = 2**30
DISK_GIB = {"ooc": 4, "package": 4, "link": 20, "certify": 4}
# The shell takes part of the clock region the kernel had to itself out of context.
EFFORT = ("PLACE_DESIGN.ARGS.DIRECTIVE=ExtraTimingOpt", "PHYS_OPT_DESIGN.IS_ENABLED=true",
          "PHYS_OPT_DESIGN.ARGS.DIRECTIVE=AggressiveExplore", "ROUTE_DESIGN.ARGS.DIRECTIVE=Explore",
          "POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED=true")


def resources(directory, stage, meminfo=Path("/proc/meminfo")):
    mem = re.search(r"^MemAvailable:\s*(\d+) kB", meminfo.read_text(), flags=re.M)
    disk = shutil.disk_usage(directory).free
    if not mem or int(mem[1])*1024 < 20*GIB:
        raise RuntimeError("require 20 GiB available RAM (MemAvailable)")
    if disk < DISK_GIB[stage]*GIB:
        raise RuntimeError(f"{stage}: need {DISK_GIB[stage]} GiB free disk, have {disk/GIB:.2f}")
    cpus = sorted(os.sched_getaffinity(0))[:4]
    return ["nice", "-n", "15", "ionice", "-c", "3", "taskset", "-c", ",".join(map(str, cpus))]


def watched_link(argv, *, cwd, env, stdout, interval=1.0, grace=2.0):
    """Supervise just our session, never signal the shell or other builds."""
    stopped = []

    def check():
        if stopped:
            raise InterruptedError(f"link interrupted (signal {stopped[0]})")
        free = shutil.disk_usage(cwd).free
        if free < 10*GIB:
            raise RuntimeError(f"disk watchdog: {free/GIB:.2f} GiB free, below 10 GiB")

    handlers = {s: signal.signal(s, lambda signum, frame: stopped.append(signum))
                for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        check()
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stdout, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        try:
            while True:
                check()
                try:
                    code = child.wait(timeout=interval)
                    break
                except subprocess.TimeoutExpired:
                    pass
            if code:
                raise subprocess.CalledProcessError(code, argv)
            check()
        except BaseException:
            if child.returncode is None:
                # Keep the leader unreaped until the last signal, reserving
                # this PGID even if v++ exits before a Vivado descendant.
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    time.sleep(grace)
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    child.wait(timeout=10)
            raise
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def signoff(path):
    metrics = json.loads((path / "signoff/timing.json").read_text())
    image.check_timing(metrics)
    return metrics


def final_checkpoint(temp):
    """The checkpoint the image was written from, after post-route optimization."""
    dcps = [p for p in temp.rglob("*_postroute_physopt.dcp") if p.parent.name.startswith("impl_")]
    if len(dcps) != 1:
        raise RuntimeError(f"expected one final shell checkpoint, got {dcps}")
    return dcps[0]


def certify(path, digest):
    # The routed checkpoint is authoritative for the kernel's clock, not linker
    # messages about rounding or the image's table of shell clocks.
    metrics = signoff(path)
    image.check_linked(metrics)
    binary = path / f"{r.KERNEL}.xclbin"
    data = image.inspect(binary)
    data.update(timing_met=True, routed=metrics, rtl_sha256=digest)
    r.write_json(binary.with_suffix(".json"), data)
    print(f"Verified {binary} UUID {data['uuid']}, {metrics}")


def build(stage, directory):
    root = directory.resolve()
    root.mkdir(parents=True, exist_ok=True)
    prefix = resources(root, stage)
    _, _, digest = configuration()
    work = root / ("link" if stage == "certify" else stage)
    if stage == "certify":
        # Read a finished link again. Its image and checkpoint stay as they are.
        (work / "signoff/timing.json").unlink(missing_ok=True)
        (work / (r.KERNEL + ".json")).unlink(missing_ok=True)
    else:
        work.mkdir()  # never overwrite, reuse a stale report or mix failed runs
    env = dict(os.environ, TICKFORGE_PYTHON=sys.executable)
    for k in ("PYTHONHOME", "PYTHONPATH"):
        env.pop(k, None)

    def run(name, *cmd):
        logfile = work / (name + ".log")
        print(" ".join(map(str, [*prefix, *cmd])), "log:", logfile, flush=True)
        with logfile.open("w") as stream:
            if stage in ("link", "certify"):
                watched_link([*prefix, *cmd], cwd=work, env=env, stdout=stream)
            else:
                subprocess.run([*prefix, *cmd], cwd=work, env=env, stdout=stream,
                               stderr=subprocess.STDOUT, check=True)
        return logfile

    def vivado(script, *args):
        run(script, "vivado", "-mode", "batch", "-nojournal", "-nolog", "-source",
            BOARD / (script+".tcl"), *args)

    xo = root / "package" / (r.KERNEL + ".xo")
    if stage in ("ooc", "package"):
        vivado(stage)
        if (work / "generated/source.sha256").read_text().strip() != digest:
            raise RuntimeError("source identity changed during build")
        if stage == "ooc":
            print(signoff(work))
        else:
            r.write_json(xo.with_suffix(".json"), dict(rtl_sha256=digest, xo_sha256=r.file_sha(xo)))
        return
    signoff(root / "ooc")
    if (root / "ooc/generated/source.sha256").read_text().strip() != digest:
        raise RuntimeError("OOC result does not cover current sources")
    if json.loads(xo.with_suffix(".json").read_text()) != dict(rtl_sha256=digest, xo_sha256=r.file_sha(xo)):
        raise RuntimeError("XO source or file checksum mismatch")
    if stage == "certify":
        vivado("reports", "-tclargs", final_checkpoint(work / "temp"))
        certify(work, digest)
        return
    if "2022.2" not in run("version", "v++", "--version").read_text(errors="replace"):
        raise RuntimeError("expected Vitis 2022.2")
    run("link", "v++", "--link", "--target", "hw", "--platform", r.PLATFORM,
        "--connectivity.nk", f"{r.KERNEL}:1:{r.KERNEL}_1",
        "--clock.freqHz", f"{image.TARGET_HZ}:{r.KERNEL}_1.ap_clk",
        "--vivado.synth.jobs", "2", "--vivado.impl.jobs", "2",
        *(arg for step in EFFORT for arg in ("--vivado.prop", "run.impl_1.STEPS."+step)),
        "--save-temps", "--temp_dir", "temp", "--report_dir", "reports",
        "--log_dir", "logs", "-o", r.KERNEL+".xclbin", xo)
    vivado("reports", "-tclargs", final_checkpoint(work / "temp"))
    certify(work, digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("ooc", "package", "link", "certify"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    build(args.stage, args.directory)
