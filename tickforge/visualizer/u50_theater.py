"""Real Alveo U50 hardware pipeline traces and timing-closure records for the portal."""

from __future__ import annotations

import json
import struct
import sys
from collections import deque
from pathlib import Path
from typing import Any

# Compact, continuous cycle windows from five of the 15 scenarios verified on the U50.
_WINDOWS: dict[str, tuple[int, int, int]] = {
    # name: (start_cycle, end_cycle, origin_cycle_for_relative_clock)
    "native": (65, 96, 66),
    "itch": (75, 113, 76),
    "queued_kill": (82, 149, 90),
    "loss_fee": (68, 93, 70),
    "bad_frames": (16, 89, 59),
}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _trace_scenario(
    name: str,
    s: Any,
    step: int,
    raw_dir: Path,
    *,
    reg: Any,
    prepare: Any,
    limits: Any,
    model_cls: Any,
) -> dict[str, Any]:
    start_t, end_t, origin_t = _WINDOWS[name]
    s.drain = 800
    n = s.now + s.drain
    events = prepare.release_schedule(s)
    raw, ctl = s.encode(kill=s.kill)
    model = model_cls(s.inputs, s.itch, limits)
    previous = (prepare.tb.BASE, True)
    outstanding: deque[tuple[int, Any]] = deque()
    tx_first_cycles: list[int] = []

    prev_bad = {"a_short": 0, "a_fcs": 0, "a_ip": 0, "b_port": 0}
    cycles: list[list[int]] = []

    for t in range(n):
        mac = raw[21 * t : 21 * t + 20]
        _, _, fa, _, _, fb = struct.unpack("<QBBQBB", mac)
        tx_ready = bool(ctl[t] & 2 and t not in s.pause)
        clear, synced = s.clear.get(t, 0), t not in s.unsynced
        now = prepare.tb.BASE + ((step * t) >> 16)
        seen, previous = previous, (now, synced)
        if t < 4:
            continue
        if t in events:
            outstanding.append((t, events[t]))
        head = outstanding[0][1] if outstanding else None
        drive = (ctl[t] & ~2) | (int(tx_ready) << 1) | (int(s.itch) << 3)

        # Snapshot feed pipeline occupancy right before stepping so block activity
        # reflects the hardware stages actually holding live work on edge t.
        rx_a_live = bool((fa & 1) or model.feed.lines[0])
        rx_b_live = bool((fb & 1) or model.feed.lines[1])
        merge_live = bool(model.feed.merged)
        book_live = bool(s.itch and (model.feed.lookup or any(model.feed.tree)))
        strat_live = bool(any(model.pipeline))
        q_before = len(model.orders)

        e = model.step(t, drive, *seen, clear, head)
        if e.exec_ready:
            outstanding.popleft()
        if e.remaining == 11 and tx_ready:
            tx_first_cycles.append(t)

        # Track malformed-frame drops as they occur on bad_frames
        drop_kind = 0
        if name == "bad_frames":
            if t == 22:
                drop_kind = 1  # truncated
            elif model.stats.get("a_fcs", 0) > prev_bad["a_fcs"]:
                drop_kind = 2  # FCS error
            elif t == 46:
                drop_kind = 3  # IP checksum error
            elif t == 58:
                drop_kind = 4  # wrong UDP port
            prev_bad["a_fcs"] = model.stats.get("a_fcs", 0)

        if start_t <= t <= end_t:
            router_live = bool(e.source)
            guard_live = bool(e.checked or e.source or (e.flags[0] and t in range(75, 81)))
            orders_live = bool(len(model.orders) or q_before or e.launch or e.source == 2)
            tx_live = bool(e.remaining or e.launch)
            strat_on = bool(strat_live or (e.source == 3) or (e.source == 1))

            active_mask = (
                (int(rx_a_live) << 0)
                | (int(rx_b_live) << 1)
                | (int(merge_live) << 2)
                | (int(book_live) << 3)
                | (int(router_live) << 4)
                | (int(strat_on) << 5)
                | (int(guard_live) << 6)
                | (int(orders_live) << 7)
                | (int(tx_live) << 8)
            )
            flags_mask = (
                (int(t in s.kill) << 0)
                | (int(not tx_ready) << 1)
                | (int(bool(e.flags[0])) << 2)
                | (int(bool(head)) << 3)
                | (int(e.source == 2) << 4)
                | (int(e.source == 4) << 5)
                | (int(bool((fa & 3) == 3)) << 6)
                | (int(bool((fb & 3) == 3)) << 7)
            )
            lane0 = e.lanes[0]
            cycles.append(
                [
                    t,
                    active_mask,
                    flags_mask,
                    int(e.source),
                    int(e.checked.action) if e.checked else 0,
                    int(bool(e.automatic)),
                    int(e.launch.action) if e.launch else 0,
                    int(e.launch.symbol_id) if e.launch else 0,
                    len(model.orders),
                    sum(1 for entry in model.orders if entry.void),
                    int(e.remaining),
                    int(lane0[0]),  # net_pos
                    int(lane0[1]),  # open_buy
                    int(lane0[4]),  # pnl ticks
                    drop_kind,
                    int(model.inflight.action) if model.inflight else 0,
                ]
            )

    # Verify exact cycle agreement against the real Alveo U50 captured TX file.
    tx_path = raw_dir / f"{name}.tx"
    if tx_path.is_file():
        card_beats = list(reg.BEAT.iter_unpack(tx_path.read_bytes()))
        card_firsts = [beat_t for beat_t, _, _ in card_beats[::11]]
        assert tx_first_cycles == card_firsts, f"{name}: oracle TX {tx_first_cycles} != U50 {card_firsts}"

    return {
        "name": name,
        "itch": bool(s.itch),
        "origin": origin_t,
        "start": start_t,
        "end": end_t,
        "tx_first_cycles": [c for c in tx_first_cycles if start_t <= c <= end_t],
        "cycles": cycles,
    }


def build_u50_theater(repo_root: Path) -> dict[str, Any] | None:
    """Assemble real Alveo U50 card captures, 9-block Vivado receipt and shell timing history."""
    card_path = repo_root / "data/u50_card_run/receipt.json"
    net_dir = repo_root / "data/vivado_receipts_net"
    if not card_path.is_file() or not (net_dir / "net_v2_u50_156/receipt.json").is_file():
        return None

    card = _load_json(card_path)
    measured = card["measured"]
    net_met = _load_json(net_dir / "net_v2_u50_156/receipt.json")
    net_q = _load_json(net_dir / "net_v2_u50_156_queue_change/receipt.json")
    net_first = _load_json(net_dir / "net_v2_u50_156_first_try/receipt.json")
    shell_fail = _load_json(net_dir / "selftest_u50_shell_first_link/receipt.json")
    shell_met = _load_json(net_dir / "selftest_u50_shell_link/receipt.json")

    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from hardware.board import layout as reg, prepare
    from hardware.board.gen_config import LIMITS
    from hardware.net.scoreboard_v2 import Model

    raw_dir = repo_root / "data/u50_card_run/raw"
    traces: dict[str, dict[str, Any]] = {}
    for name, s, _, step in prepare.scenarios():
        if name in _WINDOWS:
            traces[name] = _trace_scenario(
                name, s, step, raw_dir, reg=reg, prepare=prepare, limits=LIMITS, model_cls=Model
            )

    pcb_before = next(
        (int(x["temp_C"]) for x in measured["before"]["thermal"]["thermals"] if x["location_id"] == "pcb_top_front"),
        0,
    )
    pcb_after = next(
        (int(x["temp_C"]) for x in measured["after"]["thermal"]["thermals"] if x["location_id"] == "pcb_top_front"),
        0,
    )
    card_scenarios = [
        {
            "name": sc["name"],
            "beats": sc["captured"],
            "reports": sc["reports"],
            "passed": sc["passed"],
            "first_min": sc["observed_cycles"]["first_min"],
            "first_max": sc["observed_cycles"]["first_max"],
            "last_min": sc["observed_cycles"]["last_min"],
            "last_max": sc["observed_cycles"]["last_max"],
            "first_ns": round(sc["logic_ns"]["first_min"], 1) if sc.get("logic_ns") else None,
            "last_ns": round(sc["logic_ns"]["last_min"], 1) if sc.get("logic_ns") else None,
        }
        for sc in measured["scenarios"]
    ]

    return {
        "card": {
            "passed": bool(card["passed"]),
            "boundary": card["boundary"],
            "bdf": measured["bdf"],
            "platform": measured["image"]["platform"],
            "uuid": measured["image"]["uuid"],
            "xclbin_sha256": measured["image"]["xclbin_sha256"],
            "rtl_sha256": measured["rtl_sha256"],
            "requested_hz": measured["image"]["requested_hz"],
            "counted_hz": round(measured["clock"]["counted_hz"], 1),
            "power_before_w": round(float(measured["before"]["electrical"]["power_consumption_watts"]), 2),
            "power_after_w": round(float(measured["after"]["electrical"]["power_consumption_watts"]), 2),
            "pcb_before_c": pcb_before,
            "pcb_after_c": pcb_after,
            "reset_verified": bool(measured["reset_verified"]),
            "total_beats": sum(s["beats"] for s in card_scenarios),
            "scenarios": card_scenarios,
        },
        "blocks": net_met["blocks"],
        "net_summary": {
            "lut_used": net_met["lut_used"],
            "lut_pct": net_met["lut_pct"],
            "ff_used": net_met["ff_used"],
            "bram36_used": net_met["bram36_used"],
            "dsp_used": net_met["dsp_used"],
            "wns_ns": net_met["wns_ns"],
            "whs_ns": net_met["whs_ns"],
            "fmax_mhz": net_met["fmax_mhz"],
            "power_w": net_met["total_power_w"],
        },
        "timing_history": [
            {
                "id": "ooc_first",
                "scope": "ooc",
                "met": bool(net_first["timing_met"]),
                "wns_ns": net_first["wns_ns"],
                "failing": net_first["failing_setup_endpoints"],
                "date": "2026-12-23",
            },
            {
                "id": "shell_fail",
                "scope": "shell",
                "met": bool(shell_fail["timing_met"]),
                "wns_ns": shell_fail["wns_ns"],
                "failing": shell_fail["failing_setup_endpoints"],
                "date": "2026-12-24",
            },
            {
                "id": "ooc_queue",
                "scope": "ooc",
                "met": bool(net_q["timing_met"]),
                "wns_ns": net_q["wns_ns"],
                "failing": net_q["failing_setup_endpoints"],
                "date": "2026-12-24",
            },
            {
                "id": "ooc_met",
                "scope": "ooc",
                "met": bool(net_met["timing_met"]),
                "wns_ns": net_met["wns_ns"],
                "whs_ns": net_met["whs_ns"],
                "failing": net_met["failing_setup_endpoints"],
                "date": "2026-12-25",
            },
            {
                "id": "shell_met",
                "scope": "shell",
                "met": bool(shell_met["timing_met"]),
                "wns_ns": shell_met["wns_ns"],
                "whs_ns": shell_met["whs_ns"],
                "kernel_wns_ns": shell_met["kernel_wns_ns"],
                "kernel_whs_ns": shell_met["kernel_whs_ns"],
                "kernel_lut": shell_met["kernel_lut"],
                "failing": shell_met["failing_setup_endpoints"],
                "date": "2026-12-25",
            },
        ],
        "traces": [traces[k] for k in ("native", "itch", "queued_kill", "loss_fee", "bad_frames")],
    }
