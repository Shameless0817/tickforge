"""Read-only checks for the U50 user PF. No XRT import or device node."""

import argparse
import contextlib
import fcntl
import re
from pathlib import Path

from .image import ZERO_UUID, as_uuid

SYSFS = Path("/sys/bus/pci/devices")
USER_ID, MANAGEMENT_ID = 0x5021, 0x5020


def bdf(value):
    if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[01][0-9a-fA-F]\.[0-7]", value):
        raise argparse.ArgumentTypeError("use the full user-function PCI BDF, never an ordinal")
    return value.lower()


def parse_kdsstat(text):
    """Consume the complete 2.14 kdsstat; don't silently skip an unknown line."""
    lines = text.splitlines()
    names = ("xclbin", "outstanding execs", "total execs", "contexts", "client pid")
    if len(lines) < len(names):
        raise ValueError("incomplete kdsstat")
    values = {}
    for i, name in enumerate(names):
        key, colon, raw = lines[i].partition(":")
        raw = raw.strip(" \t")
        if not colon or key != name:
            raise ValueError("invalid kdsstat field %r" % lines[i])
        if name == "xclbin":
            values[name] = as_uuid(raw)
        elif name == "client pid":
            if raw:
                raise ValueError("unexpected text after client pid:")
        elif re.fullmatch("[0-9]+", raw):
            values[name] = int(raw)
        else:
            raise ValueError("invalid kdsstat count %r" % lines[i])
    pids = []
    for line in lines[len(names):]:
        if not re.fullmatch(r"[ \t]*[1-9][0-9]*[ \t]*", line):
            raise ValueError("invalid client pid line %r" % line)
        pids.append(int(line))
    values["pids"] = pids
    return values


def inspect(address, *, current=None, image=None, helper_pid=None, root=SYSFS, verbose=True):
    address = bdf(address)
    pci = root / address

    def require(key, actual, ok, reason):
        if verbose:
            print("%s %s: %s" % ("OK" if ok else "FAIL", key, actual), flush=True)
        if not ok:
            raise RuntimeError("%s: %s (found %s)" % (key, reason, actual))

    def read(key):
        path = pci / key
        try:
            if not path.is_file():
                raise FileNotFoundError(str(path))
            return path.read_text(encoding="ascii")
        except (OSError, UnicodeError) as exc:
            raise RuntimeError("missing or unreadable %s: %s" % (key, exc)) from exc

    require("BDF", address, address.endswith(".1"), "refuse management function .0; use the user function .1")
    for key, expected in (("device", USER_ID), ("ready", 1), ("dev_offline", 0)):
        raw = read(key).strip()
        if not re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)", raw):
            raise ValueError("invalid %s: %r" % (key, raw))
        value = int(raw, 16 if raw.lower().startswith("0x") else 10)
        reason = "unexpected value; expected %#x" % expected
        if key == "device" and value == MANAGEMENT_ID:
            reason = "refuse management function 0x5020"
        require(key, raw, value == expected, reason)
    interface = as_uuid(read("interface_uuids").strip()).replace("-", "")
    require("interface_uuids", interface, int(interface, 16) != 0, "zero interface")
    if image is not None:
        require("PARTITION_METADATA[20]", image["interface_uuids"], interface in image["interface_uuids"],
                "image does not contain card interface UUID")
    loaded = as_uuid(read("xclbinuuid").strip())
    expected = ZERO_UUID if current is None else as_uuid(current)
    require("xclbinuuid", loaded + (" (empty)" if loaded == ZERO_UUID else ""), loaded == expected,
            "image already loaded or changed; expected " + expected)
    kds = parse_kdsstat(read("kdsstat"))
    require("kdsstat.xclbin", kds["xclbin"], kds["xclbin"] == loaded, "inconsistent xclbin UUID")
    require("outstanding execs", kds["outstanding execs"], kds["outstanding execs"] == 0, "busy")
    require("total execs (historical)", kds["total execs"], True, "")
    pids = kds["pids"]
    require("contexts / client PIDs", "%d / %s" % (kds["contexts"], pids),
            (not kds["contexts"] or bool(pids)) and all(pid == helper_pid for pid in pids),
            "busy or unattributed context")
    return dict(bdf=address, interface_uuid=interface, current_uuid=loaded, kdsstat=kds)


@contextlib.contextmanager
def lease(root, address):
    # Cooperating runners serialize on this BDF. Scheduler exclusivity is
    # still required: kdsstat is a point-in-time observation, not a lease.
    with (root / bdf(address) / "kdsstat").open("rb") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
