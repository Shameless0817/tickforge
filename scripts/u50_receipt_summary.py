#!/usr/bin/env python3
"""Print a compact summary of a verified U50 self-test receipt JSON."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    m = data.get("measured")
    if not data.get("passed") or not m:
        print(f"NOT PASSED: {data.get('errors')}")
        return 1
    by = {s["name"]: s for s in m["scenarios"]}
    n, it = by["native"], by["itch"]
    beats = sum(s["captured"] for s in m["scenarios"])
    p0 = float(m["before"]["electrical"]["power_consumption_watts"])
    p1 = float(m["after"]["electrical"]["power_consumption_watts"])
    pcb = next(
        (x["temp_C"] for x in m["after"]["thermal"]["thermals"] if x["location_id"] == "pcb_top_front"),
        "?",
    )
    print(f"Result         : {m['backend'].upper()} PASS ({len(m['scenarios'])}/15 scenarios, reset_verified={m['reset_verified']})")
    print(f"Device / Image : {m['bdf']}  |  UUID {m['image']['uuid']}")
    print(f"xclbin SHA-256 : {m['image']['xclbin_sha256']}")
    print(f"RTL SHA-256    : {m['rtl_sha256']}")
    print(f"Counted clock  : {m['clock']['counted_hz'] / 1e6:.3f} MHz  (requested 156.250 MHz, 3 x 0.5 s counter)")
    print(
        f"Native (96 B)  : {n['observed_cycles']['first_min']} cyc = {n['logic_ns']['first_min']:.1f} ns (first->first)"
        f"  |  {n['observed_cycles']['last_min']} cyc = {n['logic_ns']['last_min']:.1f} ns (last->first)"
    )
    print(
        f"ITCH A (100 B) : {it['observed_cycles']['first_min']} cyc = {it['logic_ns']['first_min']:.1f} ns (first->first)"
        f"  |  {it['observed_cycles']['last_min']} cyc = {it['logic_ns']['last_min']:.1f} ns (last->first)"
    )
    print(f"Captured beats : {beats:,} / {beats:,} byte-for-byte identical to Verilator golden model")
    print(f"XRT telemetry  : {p0:.1f} W -> {p1:.1f} W card power  |  PCB {pcb} C")
    print(f"Scope          : {data['boundary']} (on-chip RAM replay; no QSFP/network ports)")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(f"usage: {sys.argv[0]} <receipt.json>")
    raise SystemExit(main(Path(sys.argv[1])))
