"""Tests for TickForge static interactive showcase portal builder."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tickforge.visualizer.site_builder import export_static_site

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_export_static_site_generates_valid_html_and_real_data(tmp_path: Path) -> None:
    html_p, data_p, payload = export_static_site(
        repo_root=REPO_ROOT,
        out_dir=tmp_path / "site",
        work_dir=tmp_path / "eval_work",
    )
    assert html_p.is_file() and data_p.is_file()
    html = html_p.read_text(encoding="utf-8")
    assert "TickForge" in html
    assert "ofi_mm_v1_fast" in html
    assert "ofi_mm_v0" in html
    assert "hard_risk_guard.sv" in html

    # Offline single file: nothing is fetched at load time and every template marker was filled
    assert not re.search(r"<(?:script|img|link|iframe)[^>]+(?:src|href)=", html)
    assert not re.search(r"\bfetch\(|@import|url\(", html)
    assert not re.search(r"__(?:CSS|DATA|MODELS|SCRIPT)__", html)
    embedded = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S)
    assert embedded is not None
    page = json.loads(embedded.group(1))

    data = json.loads(data_p.read_text(encoding="utf-8"))
    assert len(data["strategies"]) >= 2
    assert len(data["boards"]) == 3
    assert len(data["evaluations"]) == len(data["strategies"]) * len(data["boards"])
    assert all(ev["scorecard"]["valid"] for ev in data["evaluations"])
    assert len(payload["frozen_contract"]["files"]) == 4
    u50 = page["u50_theater"]
    assert u50["card"]["passed"] and u50["card"]["total_beats"] == 5632
    assert len(u50["card"]["scenarios"]) == 15 and len(u50["traces"]) == 5
    assert u50["timing_history"][1]["wns_ns"] == -0.679 and u50["timing_history"][-1]["met"]

    prov = data["provenance"]
    assert prov["vivado_met"] + prov["vivado_missed"] == prov["vivado_builds"] == len(data["vivado_receipts"])
    assert 0 < prov["verilator_audited_ticks"] < prov["recorded_ticks"]

    if data["replay"] is None:
        pytest.skip("recorded Binance sessions are not available")
    published = {s["session_label"]: s for s in data["head_to_head"]["sessions"]}
    for session in page["replay"]["sessions"]:
        reference = next(v for k, v in published.items() if session["symbol"] in k)
        by_id = {s["strategy_id"]: s for s in reference["strategies"]}
        for row in session["strategies"]:
            assert row["net_pnl_usd"] == pytest.approx(by_id[row["id"]]["net_pnl_usd"], abs=0.01)
            assert len(row["gross"]) == len(row["traded"]) == len(session["dt_s"])
            assert row["gross"][-1] == pytest.approx(row["before_fees_usd"], abs=2.0)
