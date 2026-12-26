"""Profit figures in the README and reports must match the code and data in this repository."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tickforge.autopilot.runner import evaluate_strategy_once

REPO = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "README_zh.md", "REPORT.md", "REPORT_zh.md")


def _rows(doc: str) -> dict[str, list[str]]:
    rows = {}
    for line in (REPO / doc).read_text(encoding="utf-8").splitlines():
        if m := re.match(r"\| \*\*`(\w+)`\*\* \|", line):
            rows[m[1]] = [cell.strip() for cell in line.strip("| ").split(" | ")]
    return rows


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    """Held-out result of each strategy on the board its own table row names."""
    out = {}
    for name, cells in _rows("README.md").items():
        board = "u280" if cells[2].startswith("**U280") else "u50"
        _, card, _ = evaluate_strategy_once(
            repo_root=REPO,
            strategy_dir=REPO / "hardware/strategies" / name,
            board_yaml=REPO / f"configs/boards/alveo_{board}_hft.yaml",
            risk_yaml=REPO / "configs/risk_limits.yaml",
            work_dir=tmp_path_factory.mktemp(name),
        )
        held_out = card.heldout_metrics
        out[name] = f"`{held_out['net_pnl_ticks']:+,.1f}` (`{held_out['sharpe_ratio']:.2f}`)"
    return out


@pytest.mark.parametrize("doc", DOCS)
def test_strategy_table_matches_results(doc, synthetic):
    comparison = REPO / "data/head_to_head/real_binance_comparison.json"
    sessions = json.loads(comparison.read_text(encoding="utf-8"))["sessions"]
    btc, eth = ({s["strategy_id"]: s["net_pnl_usd"] for s in x["strategies"]} for x in sessions[:2])
    rows = _rows(doc)
    assert set(rows) == set(btc) == set(synthetic)
    for name, cells in rows.items():
        assert cells[-3] == synthetic[name], (doc, name)
        assert [cells[-2], cells[-1]] == [f"`-${-pnl[name]:,.2f}`" for pnl in (btc, eth)], (doc, name)
