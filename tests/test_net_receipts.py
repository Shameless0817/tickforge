"""The routed network path must be the one in this repository, and its published numbers must match."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from hardware.board.gen_config import configuration

REPO = Path(__file__).resolve().parents[1]
RECEIPTS = REPO / "data/vivado_receipts_net"


def _receipt(name: str) -> dict:
    return json.loads((RECEIPTS / name / "receipt.json").read_text(encoding="utf-8"))


def test_passing_build_used_the_current_rtl():
    receipt = _receipt("net_v2_u50_156")
    assert receipt["timing_met"] and receipt["wns_ns"] >= 0 and receipt["whs_ns"] >= 0
    assert receipt["failing_setup_endpoints"] == receipt["routing_errors"] == 0
    for file, digest in receipt["rtl_sha256"].items():
        assert hashlib.sha256((REPO / file).read_bytes()).hexdigest() == digest, (
            f"{file} changed after place and route; run hardware/net/ooc_synth_v2.tcl again and update the receipt"
        )
    script = (REPO / "hardware/net/ooc_synth_v2.tcl").read_text(encoding="utf-8")
    for file in receipt["rtl_sha256"]:
        assert Path(file).stem.removeprefix("u50_") in script or file.endswith((".xdc", ".yaml")), file


def test_shell_link_is_of_the_current_self_test():
    receipt = _receipt("selftest_u50_shell_link")
    assert receipt["timing_met"] and min(receipt[k] for k in ("wns_ns", "whs_ns", "kernel_wns_ns", "kernel_whs_ns")) >= 0
    assert receipt["rtl_sha256"] == configuration()[2], "sources changed after the link; link again"
    clock = receipt["kernel_clock"]
    assert 100 * clock["multiply"] / clock["divide"] == receipt["target_clock_mhz"] == 156.25
    assert not _receipt("selftest_u50_shell_first_link")["timing_met"]
    text = (REPO / "docs/BOARD_TEST.md").read_text(encoding="utf-8")
    assert receipt["xclbin_uuid"] in text and f"+{receipt['wns_ns']:.3f}" in text


def test_missed_build_is_kept():
    receipt = _receipt("net_v2_u50_156_first_try")
    assert not receipt["timing_met"] and receipt["latency_ns_at_target_clock"] is None


def test_published_network_numbers_match_the_receipt():
    receipt = _receipt("net_v2_u50_156")
    first, last = (receipt["latency_ns_at_target_clock"][k] for k in ("native_first_beat", "native_last_beat"))
    assert (first, last) == (round(18 * 6.4, 1), round(7 * 6.4, 1))
    for doc in ("README.md", "README_zh.md", "REPORT.md", "REPORT_zh.md", "docs/VIVADO_PNR_REPORT.md", "docs/NET_DATAPATH_V2.md"):
        text = (REPO / doc).read_text(encoding="utf-8")
        assert f"{first} ns" in text and "156.25 MHz" in text, doc
