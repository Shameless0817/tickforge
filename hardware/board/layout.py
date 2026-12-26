"""The file and AXI-Lite ABI. Keep this module usable on system Python 3.8."""

import hashlib
import json
import struct
import zlib
from pathlib import Path

KERNEL = "tickforge_selftest"
PLATFORM = "xilinx_u50_gen3x16_xdma_5_202210_1"
MAGIC, ABI = 0x54465354, 0x00010000
ID, VERSION, STATUS, FLAGS, CMD, ROWS, START_LO, START_HI = range(0, 32, 4)
STEP, REPEAT, WANT_CRC, WANT_SUM, WANT_BEATS, CAPTURED, PASSES, FAILURES = range(32, 64, 4)
FIRST_BAD, CRC, STAMP_SUM, CLOCK_LO, CLOCK_HI, REPORTS, DEPTH, CAP_DEPTH = range(64, 96, 4)
HASH, STAGE, PUSH, CAP_ADDR, CAP_DATA, STATE = 0x60, 0x80, 0xB8, 0xC0, 0xC4, 0x100
GO, STOP, RESET = 1, 2, 4
BUSY, DONE, HELD = 1, 2, 4
MAX_ROWS, MAX_BEATS = 4096, 2048
ROW = struct.Struct("<14I")
BEAT = struct.Struct("<IQI")
SNAPSHOT = struct.Struct("<100I")
LATENCY = ("count", "first_min", "first_max", "first_sum", "last_min", "last_max", "last_sum")
MASK = 0xFFFFFFFF


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def signature(capture, state):
    """CRC over bytes as stored plus independent accepted-cycle sum."""
    assert len(state) == SNAPSHOT.size
    return [zlib.crc32(state, zlib.crc32(capture)) & MASK,
            sum(t for t, _, _ in BEAT.iter_unpack(capture)) & MASK]


def write_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n")
    tmp.replace(path)


def load_vectors(directory):
    root = Path(directory)
    path = root / "vectors.json"
    if file_sha(path) != (root / "vectors.sha256").read_text().strip():
        raise ValueError("vector manifest checksum")
    manifest = json.loads(path.read_text())
    if manifest["abi"] != ABI or not manifest["scenarios"]:
        raise ValueError("unsupported or empty vector file")
    names = set()
    for item in manifest["scenarios"]:
        name = item["name"]
        if not name.replace("_", "").isalnum() or name in names:
            raise ValueError("invalid or duplicate scenario")
        names.add(name)
        for ext in ("stim", "tx", "state"):
            if file_sha(root / (name + "." + ext)) != item[ext + "_sha256"]:
                raise ValueError(name + " " + ext + " checksum")
        if not (5 <= item["rows"] <= MAX_ROWS and 0 <= item["beats"] <= MAX_BEATS and
                0 < item["step"] <= MASK and 0 <= item["start"] < 2**64):
            raise ValueError(name + " configuration out of range")
        if (root / (name + ".stim")).stat().st_size != ROW.size * item["rows"]:
            raise ValueError(name + " stimulus length")
        state = (root / (name + ".state")).read_bytes()
        tx = (root / (name + ".tx")).read_bytes()
        if len(tx) != item["beats"] * BEAT.size or len(state) != SNAPSHOT.size or signature(tx, state) != item["signature"]:
            raise ValueError(name + " expected result integrity")
    return manifest
