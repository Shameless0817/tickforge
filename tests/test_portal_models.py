"""The portal's in-browser hardware models must agree with the Python golden models."""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
    ACT_QUOTE_BOTH,
    MSG_BOOK_SNAPSHOT_L1,
    OrderMsg,
    TickMsg,
)
from tickforge.risk.guard import HardRiskGuard, RiskLimits
from tickforge.visualizer.portal_template import ASSETS
from tickforge.visualizer.replay_trace import NEURAL_ID, THERMOMETER_ID, build_replay, neural_hidden

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to run the portal models")


def _run_js(body: str, payload: Any) -> Any:
    script = (
        f"const M = require({json.dumps(str(ASSETS / 'models.js'))});"
        "const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        f"const run = (d) => {{ {body} }};"
        "process.stdout.write(JSON.stringify(run(input)));"
    )
    done = subprocess.run([str(NODE), "-e", script], input=json.dumps(payload), capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def window() -> dict[str, Any]:
    replay = build_replay(REPO_ROOT)
    if replay is None:
        pytest.skip("recorded Binance sessions are not available")
    return replay["window"]


def test_packets_decode_like_python(window: dict[str, Any]) -> None:
    got = _run_js(
        "return d.map((h) => { const t = M.decodeTick(h);"
        " return [String(t.ts), t.seq, t.symbol, t.type, t.side, t.level, t.venue, t.bid, t.ask, t.bidQty, t.askQty]; });",
        window["packets"],
    )
    for raw, row in zip(window["packets"], got, strict=True):
        t = TickMsg.unpack(bytes.fromhex(raw))
        assert row == [
            str(t.ts_ns), t.seq_num, t.symbol_id, t.msg_type, t.side, t.level_idx, t.venue_id,
            t.bid_px, t.ask_px, t.bid_qty, t.ask_qty,
        ]  # fmt: skip


def test_register_model_matches_recorded_golden_states(window: dict[str, Any]) -> None:
    trace = window["strategies"][THERMOMETER_ID]
    got = _run_js(
        """
        const out = []; let s = null;
        d.packets.map(M.decodeTick).forEach((t, i) => {
          if (t.type !== M.MSG.SNAPSHOT) { out.push(null); return; }
          if (!s) { s = { score: d.after[i], lastBid: t.bid, active: !!d.active[i], pending: !!d.pending[i] }; out.push(null); return; }
          const r = M.thermoStep(s, t.bid, t.ask, d.seen[i]); s = r.state;
          out.push([s.score, Number(s.active), Number(s.pending), r.action]);
        });
        return out;
        """,
        {"packets": window["packets"], **{k: trace[k] for k in ("after", "active", "pending", "seen")}},
    )
    compared = 0
    for i, row in enumerate(got):
        if row is None:
            continue
        compared += 1
        assert row[:3] == [trace["after"][i], trace["active"][i], trace["pending"][i]], i
        if trace["flags"][i] == 0:
            assert row[3] == trace["act"][i], i
    assert compared > 500


def test_neural_model_matches_python_and_golden_alarm(window: dict[str, Any]) -> None:
    trace = window["strategies"][NEURAL_ID]
    recorded = [(f, trace["act"][i]) for i, f in enumerate(trace["f"]) if f is not None]
    rng = random.Random(7)
    manual = [[rng.randint(-64, 63) for _ in range(6)] for _ in range(500)]
    for f in manual:
        f[3] = abs(f[3]) % 64
    features = [f for f, _ in recorded] + manual
    got = _run_js("return d.map((f) => { const r = M.neural(f); return [r.hidden, r.toxic]; });", features)
    for f, (hidden, toxic) in zip(features, got, strict=True):
        assert hidden == neural_hidden(f)
        assert toxic == (hidden[7] >= 24)
    # Cancels are never blocked by the guard, so the emitted action must equal the alarm.
    assert [t for _, t in got[: len(recorded)]] == [act == ACT_CANCEL_ALL for _, act in recorded]


def test_guard_model_matches_python_guard() -> None:
    limits = RiskLimits.from_yaml(REPO_ROOT / "configs" / "risk_limits.yaml")
    rng = random.Random(11)
    mid, cases, expected = 450_700, [], []
    for _ in range(4000):
        env = {
            "kill": rng.random() < 0.15,
            "netPos": rng.randint(-105, 105),
            "refMid": mid,
            "windowOrders": rng.choice([0, 1, 63, 64, 70]),
        }
        order = {
            "action": rng.choice([ACT_NEW_BID, ACT_NEW_ASK, ACT_QUOTE_BOTH, ACT_CANCEL_ALL]),
            "bidPx": rng.choice([0, mid + rng.randint(-60, 60)]) if rng.random() < 0.1 else mid + rng.randint(-60, 60),
            "askPx": mid + rng.randint(-60, 60),
            "bidQty": rng.randint(0, 25),
            "askQty": rng.randint(0, 25),
        }
        guard = HardRiskGuard(limits, kill_switch=env["kill"])
        guard.snoop_tick(TickMsg(ts_ns=1, seq_num=1, symbol_id=1, msg_type=MSG_BOOK_SNAPSHOT_L1, bid_px=mid, ask_px=mid + 1))
        guard.net_pos = env["netPos"]
        guard.win_active, guard.win_start_ts, guard.win_orders = True, 1000, env["windowOrders"]
        out = guard.check_order(
            OrderMsg(
                ts_ns=1001, seq_num=2, symbol_id=1, action=order["action"],
                bid_px=order["bidPx"], ask_px=order["askPx"], bid_qty=order["bidQty"], ask_qty=order["askQty"],
            )  # fmt: skip
        )
        cases.append([env, order])
        expected.append([out.risk_flags, out.action])
    got = _run_js(
        "return d.cases.map(([env, order]) => { const r = M.guard(d.limits, env, order); return [r.flags, r.action]; });",
        {
            "cases": cases,
            "limits": {
                "max_order_qty": limits.max_order_qty,
                "max_net_pos": limits.max_net_pos,
                "price_collar_ticks": limits.price_collar_ticks,
                "max_orders_per_window": limits.max_orders_per_window,
            },
        },
    )
    assert got == expected
    assert {bit for flags, _ in expected for bit in range(6) if flags & (1 << bit)} == set(range(6))
