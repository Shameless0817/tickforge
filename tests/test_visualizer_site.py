"""Tests for TickForge static interactive showcase portal builder."""

from __future__ import annotations

import json
from pathlib import Path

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

    data = json.loads(data_p.read_text(encoding="utf-8"))
    assert len(data["strategies"]) >= 2
    assert len(data["boards"]) == 3
    assert len(data["evaluations"]) == len(data["strategies"]) * len(data["boards"])
    assert all(ev["scorecard"]["valid"] for ev in data["evaluations"])
    assert len(payload["frozen_contract"]["files"]) == 4
