"""The run on a real U50 on 26 December 2026, checked again with the current reference model."""

import json
import shutil
from pathlib import Path

from hardware.board import check
from tests.test_board import vectors  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
RUN = REPO / "data/u50_card_run"


def test_card_captures_match_the_current_model(vectors, tmp_path):  # noqa: F811
    assert check.check(vectors[0], RUN / "raw", tmp_path / "again.json")
    again, receipt = (json.loads(p.read_text()) for p in (tmp_path / "again.json", RUN / "receipt.json"))
    assert again == receipt and receipt["passed"] and receipt["simulated"] is None
    measured = receipt["measured"]
    assert measured["backend"] == "card" and measured["reset_verified"] and len(measured["scenarios"]) == 15
    link = json.loads((REPO / "data/vivado_receipts_net/selftest_u50_shell_link/receipt.json").read_text())
    assert measured["loaded"]["current_uuid"] == link["xclbin_uuid"]
    assert measured["image"]["xclbin_sha256"] == link["xclbin_sha256"]


def test_published_card_numbers_match_the_receipt():
    measured = json.loads((RUN / "receipt.json").read_text())["measured"]
    text = (REPO / "docs/BOARD_TEST.md").read_text(encoding="utf-8")
    by_name = {s["name"]: s for s in measured["scenarios"]}
    for name in ("native", "itch"):
        cycles, ns = by_name[name]["observed_cycles"], by_name[name]["logic_ns"]
        for edge in ("first", "last"):
            assert cycles[edge+"_min"] == cycles[edge+"_max"]
            assert f"{cycles[edge+'_min']} cycles, " in text and f"{ns[edge+'_min']:.1f} ns" in text
    assert f"{sum(s['captured'] for s in measured['scenarios']):,} captured output" in " ".join(text.split())
    assert f"{measured['clock']['counted_hz']/1e6:.3f} MHz" in text


def test_a_changed_byte_is_noticed(vectors, tmp_path):  # noqa: F811
    shutil.copytree(RUN / "raw", tmp_path / "raw")
    path = tmp_path / "raw/native.tx"
    data = bytearray(path.read_bytes())
    data[100] ^= 1
    path.write_bytes(data)
    assert not check.check(vectors[0], tmp_path / "raw", tmp_path / "bad.json")
