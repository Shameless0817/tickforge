"""The runbook and alert rules must keep matching the code they describe."""

from __future__ import annotations

import re
import shlex
import shutil
import time
from pathlib import Path

import pytest
import yaml

from tickforge.cli import build_parser, main
from tickforge.execution import Gateway
from tickforge.protocol.wire import MSG_BOOK_SNAPSHOT_L1, TickMsg
from tickforge.risk import FrozenContractError

REPO = Path(__file__).resolve().parents[1]
RUNBOOK = (REPO / "docs/RUNBOOK.md").read_text(encoding="utf-8")
RULES = [r for g in yaml.safe_load((REPO / "ops/prometheus_alerts.yml").read_text())["groups"] for r in g["rules"]]


def _metrics(gateway) -> dict[str, float]:
    return {k: float(v) for k, v in (line.split() for line in gateway.telemetry.render().decode().splitlines())}


def test_every_alert_uses_real_metrics_and_is_in_the_runbook(tmp_path):
    with Gateway(tmp_path) as g:
        assert g.start(background=False)
        g.on_market_tick(TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=9999999, ask_px=10000001))
        g.poll()
        exported = set(_metrics(g))
    for rule in RULES:
        assert set(re.findall(r"tickforge_\w+", rule["expr"])) <= exported, rule["alert"]
        assert f"| `{rule['alert']}` |" in RUNBOOK


def test_every_alert_has_a_firing_and_a_quiet_case():
    """CI runs these cases with promtool; here only that none was forgotten."""
    cases = [a for t in yaml.safe_load((REPO / "ops/prometheus_alerts_test.yml").read_text())["tests"]
             for a in t["alert_rule_test"]]
    names = {rule["alert"] for rule in RULES}
    assert {c["alertname"] for c in cases if c.get("exp_alerts")} == names
    assert {c["alertname"] for c in cases if not c.get("exp_alerts")} == names


def test_every_alert_code_is_in_the_runbook():
    source = (REPO / "tickforge/execution/gateway.py").read_text(encoding="utf-8")
    codes = set(re.findall(r'(?:alert|_halt)\("([a-z_]+)"', source))
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", RUNBOOK, re.M))
    assert len(codes) > 10 and codes == documented


def test_runbook_commands_parse():
    commands = re.findall(r"^tickforge .+$", RUNBOOK, re.M)
    assert len(commands) >= 8
    for command in commands:
        build_parser().parse_args(shlex.split(command)[1:])


def test_day_loss_gauge_includes_fees(tmp_path):
    with Gateway(tmp_path) as g:
        assert g.start(background=False)
        g.on_market_tick(TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=9999999, ask_px=10000001))
        g.ledger.fees += 60
        for _ in range(3):
            g.poll()  # Gauges must be replaced, not accumulated.
        metrics = _metrics(g)
    assert metrics["tickforge_day_loss_usdt"] == 60 and metrics["tickforge_daily_loss_limit_usdt"] == 100
    assert 0 <= metrics["tickforge_market_age_seconds"] < 5


@pytest.mark.parametrize("changed", ["frozen/hard_risk_guard.sv", "frozen_v2/hard_risk_guard_v2.sv"])
def test_start_of_day_check_covers_both_guards(tmp_path, changed):
    for name in ("frozen", "frozen_v2"):
        shutil.copytree(REPO / "hardware" / name, tmp_path / name)
    args = ["verify-frozen", "--frozen-dir", str(tmp_path / "frozen")]
    assert main(args) == 0
    with (tmp_path / changed).open("a") as f:
        f.write("\n")
    with pytest.raises(FrozenContractError):
        main(args)
