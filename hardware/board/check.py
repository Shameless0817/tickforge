"""Compare every raw beat and final word; fail closed on absent captures."""

import argparse
import json
from pathlib import Path

from hardware.board import image, layout as r
from hardware.board.gen_config import configuration
from hardware.net.reference import decode_tx


def compare(directory, vectors, item, record, iterations):
    name = item["name"]
    result = dict(name=name, passed=False, run=record, expected_cycles=item["latency"])
    try:
        tx = (directory / (name + ".tx")).read_bytes()
        state = (directory / (name + ".state")).read_bytes()
        if len(state) != r.SNAPSHOT.size or len(tx) % r.BEAT.size:
            raise ValueError("truncated capture")
        words = r.SNAPSHOT.unpack(state)
        result.update(observed_cycles=dict(zip(r.LATENCY, words[80:87])),
                      captured=len(tx)//r.BEAT.size, reports=words[39], flags=words[90])
        if record["flags"] or words[90] or record["failures"] or record["first_bad"]:
            raise ValueError("hardware failure or incomplete capture")
        if record["status"] != "passed" or record["passes"] != iterations or not iterations:
            raise ValueError("incomplete run")
        if not (len(tx) == item["beats"]*r.BEAT.size == record["beats"]*r.BEAT.size
                and words[87] == item["beats"] and words[89] == item["rows"]
                and words[39] == words[88] == item["reports"]):
            raise ValueError("count mismatch")
        for ext, data in (("tx", tx), ("state", state)):
            golden = (vectors / (name+"."+ext)).read_bytes()
            if data != golden:
                bad = next((j for j, pair in enumerate(zip(data, golden)) if pair[0] != pair[1]), len(data))
                raise ValueError(f"{ext} differs at byte {bad}")
            if record[ext+"_sha256"] != r.sha(data):
                raise ValueError(f"{ext} readback checksum")
        if r.signature(tx, state) != item["signature"] or record["signature"] != item["signature"]:
            raise ValueError("signature mismatch")
        frame = bytearray()
        seq, previous = 0, -1
        for t, data, aux in r.BEAT.iter_unpack(tx):
            if not previous < t < item["rows"] or aux not in (0xff, 0x103):
                raise ValueError("bad stamp or TX sideband")
            previous = t
            frame.extend(data.to_bytes(8, "little")[:2 if aux == 0x103 else 8])
            if aux == 0x103:
                seq += 1
                n, order = decode_tx(bytes(frame))
                if n != seq or order.action == 0:
                    raise ValueError("TX sequence/action")
                frame.clear()
        if frame or seq != words[33]:
            raise ValueError("incomplete Ethernet frame")
        result["passed"] = True
    except (OSError, ValueError, AssertionError, KeyError, TypeError) as exc:
        result["error"] = str(exc) or "invalid packet"
    return result


def counted_hz(log):
    """Recompute the counter measurement, never infer nanoseconds from the request."""
    meta, clock = log["image"], log["clock"]
    image.check_linked(meta["routed"])
    if meta["requested_hz"] != image.TARGET_HZ:
        raise ValueError("invalid requested clock")
    hz = image.validate_clock(clock["samples"], meta["routed"]["period_ns"])
    if hz != clock["counted_hz"]:
        raise ValueError("reported rate disagrees with counter samples")
    return hz


def card_latencies(log, results):
    hz = counted_hz(log)
    meta = log["image"]
    if (meta["platform"] != r.PLATFORM or meta["rtl_sha256"] != log["rtl_sha256"]
            or log["loaded"]["current_uuid"] != meta["uuid"]
            or log["loaded"]["interface_uuid"] not in meta["interface_uuids"]):
        raise ValueError("image or interface identity mismatch")
    print(f"Clock: requested {meta['requested_hz']} Hz; counted {hz:.1f} Hz")
    for entry in results:
        if entry["passed"] and entry["observed_cycles"]["count"]:
            entry["logic_ns"] = {k: v*1e9/hz for k, v in entry["observed_cycles"].items()
                                 if k.endswith(("_min", "_max"))}


def check(vectors: Path, directory: Path, receipt: Path):
    try:
        manifest = r.load_vectors(vectors)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # Never use paths or expected values from an unverified manifest.
        r.write_json(receipt, dict(passed=False, measured=None, simulated=None,
                                   errors=[f"untrusted vector hand-over: {exc}"]))
        print(f"FAIL: untrusted vector hand-over: {exc}")
        return False
    try:
        log = json.loads((directory / "run.json").read_text())
    except (OSError, ValueError) as exc:
        log = {"error": str(exc)}
    mode = log.get("backend")
    errors = []
    if mode not in ("card", "verilator") or log.get("error"):
        errors.append(log.get("error", "unrecognized run provenance"))
    if (log.get("rtl_sha256") != manifest["rtl_sha256"] or configuration()[2] != manifest["rtl_sha256"]
            or log.get("vectors_sha256") != r.file_sha(vectors / "vectors.json")):
        errors.append("source or vector manifest mismatch")
    if not log.get("reset_verified"):
        errors.append("kernel reset not confirmed")
    results = [compare(directory, vectors, item, log.get("scenarios", {}).get(item["name"], {}),
                       log.get("iterations")) for item in manifest["scenarios"]]
    print(f"{'scenario':22s} {'beats':>6} {'runs':>8}  {'first min/max':>14}  {'last min/max':>13}  result")
    for entry in results:
        m = entry.get("observed_cycles", {})
        first = last = "-"
        if m.get("count"):
            first = f"{m['first_min']}/{m['first_max']}"
            last = f"{m['last_min']}/{m['last_max']}"
        verdict = "PASS" if entry["passed"] else "FAIL " + entry["error"]
        print(f"{entry['name']:22s} {entry.get('captured', 0):6d} {entry['run'].get('passes', 0):8d}  "
              f"{first:>14}  {last:>13}  {verdict}")
    details = {k: v for k, v in log.items() if k != "scenarios"}
    details["scenarios"] = results
    if mode == "card":
        try:
            card_latencies(log, results)
        except (KeyError, RuntimeError, ValueError, TypeError, OverflowError) as exc:
            errors.append(f"invalid card evidence: {exc}")
    passed = not errors and all(e["passed"] for e in results)
    print(f"{mode}: {'PASS' if passed else 'FAIL'}", *errors)
    r.write_json(receipt, dict(passed=passed, errors=errors, boundary="MAC-side logic only",
                               measured=details if mode == "card" else None,
                               simulated=details if mode == "verilator" else None,
                               incomplete=details if mode not in ("card", "verilator") else None))
    return passed


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("vectors", type=Path)
    p.add_argument("directory", type=Path)
    p.add_argument("receipt", type=Path)
    args = p.parse_args()
    raise SystemExit(0 if check(args.vectors, args.directory, args.receipt) else 1)
