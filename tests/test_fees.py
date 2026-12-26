"""Fees are charged on traded value, and a losing strategy earns no financial score."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from tickforge.autopilot import runner
from tickforge.cli import _fees, build_parser
from tickforge.exchange.fees import CRYPTO_PERP_BASE, CRYPTO_SPOT_BASE, SYNTHETIC_FLAT, ZERO, custom, for_market
from tickforge.exchange.simulator import ExchangeSimConfig
from tickforge.scoring.codesign_score import evaluate_codesign_candidate
from tickforge.live.paper_trader import PaperSessionConfig, run_paper_trading_session
from tickforge.visualizer import replay_trace, site_builder

REPO = Path(__file__).resolve().parents[1]


def test_bps_fee_scales_with_price_and_quantity():
    # 10 bps of 450,000 ticks is 450 ticks per lot.
    assert CRYPTO_SPOT_BASE.cost_ticks(450_000, 1, is_maker=False) == pytest.approx(450.0)
    assert CRYPTO_SPOT_BASE.cost_ticks(450_000, 4, is_maker=True) == pytest.approx(1800.0)
    assert CRYPTO_PERP_BASE.cost_ticks(450_000, 1, is_maker=True) == pytest.approx(90.0)
    assert CRYPTO_PERP_BASE.cost_ticks(450_000, 1, is_maker=False) == pytest.approx(225.0)


def test_flat_schedule_ignores_price_and_zero_is_free():
    assert SYNTHETIC_FLAT.cost_ticks(1, 2, is_maker=False) == pytest.approx(0.60)
    assert SYNTHETIC_FLAT.cost_ticks(900_000, 2, is_maker=True) == pytest.approx(-0.16)
    assert ZERO.cost_ticks(450_000, 10, is_maker=False) == 0.0


def test_real_fees_are_the_default():
    assert ExchangeSimConfig().fees == CRYPTO_SPOT_BASE
    assert for_market("binance-vision", "BTCUSDT").taker_bps > 0


def test_published_comparison_records_its_fees():
    data = json.loads((REPO / "data/head_to_head/real_binance_comparison.json").read_text(encoding="utf-8"))
    for session in data["sessions"]:
        assert session["fees"]["taker_bps"] == CRYPTO_SPOT_BASE.taker_bps
        assert all(s["net_pnl_usd"] <= 0 for s in session["strategies"])


def test_replay_falls_back_to_committed_trace_without_recordings(tmp_path):
    target = tmp_path / "data" / "head_to_head"
    target.mkdir(parents=True)
    for name in ("real_binance_comparison.json", "replay.json"):
        (target / name).write_bytes((REPO / "data/head_to_head" / name).read_bytes())
    replay = replay_trace.build_replay(tmp_path)
    assert replay is not None and replay["window"]
    (target / "replay.json").unlink()
    assert replay_trace.build_replay(tmp_path) is None


def test_financial_score_requires_profit_on_the_scored_split(tmp_path, monkeypatch):
    seen = {}

    def capture(**kwargs):
        seen.update(kwargs)
        return evaluate_codesign_candidate(**kwargs)

    monkeypatch.setattr(runner, "evaluate_codesign_candidate", capture)
    runner.evaluate_strategy_once(
        repo_root=REPO,
        strategy_dir=REPO / "hardware" / "strategies" / "ofi_mm_v1_fast",
        board_yaml=REPO / "configs/boards/alveo_u280_hft.yaml",
        risk_yaml=REPO / "configs/risk_limits.yaml",
        work_dir=tmp_path,
    )

    def score(pnl):
        sim = replace(seen["val_sim"], net_pnl_ticks=pnl, sharpe_ratio=2.0)
        card = evaluate_codesign_candidate(**{**seen, "heldout_sim": sim})
        assert card.valid, card.gate_failures
        return card.financial_score

    assert score(500.0) > 0.0
    assert score(0.0) == score(-1.0) == 0.0


def test_account_fees_can_be_set_and_mistakes_are_refused():
    assert custom(-0.5, 2.5).cost_ticks(100_000, 2, is_maker=True) == pytest.approx(-10.0)
    with pytest.raises(ValueError, match="basis points"):
        custom(0.1, 1000)
    parser = build_parser()
    for command in ("evaluate", "paper", "latency-sweep", "autopilot"):
        assert _fees(parser.parse_args([command])) is None
        assert _fees(parser.parse_args([command, "--maker-bps", "1", "--taker-bps", "4"])) == custom(1, 4)
        with pytest.raises(SystemExit):
            _fees(parser.parse_args([command, "--taker-bps", "4"]))


def _paper(tmp_path, name, fees):
    return run_paper_trading_session(PaperSessionConfig(
        repo_root=REPO,
        strategy_dir=REPO / "hardware/strategies/autopilot_crypto_v3",
        board_yaml=REPO / "configs/boards/alveo_u280_hft.yaml",
        risk_yaml=REPO / "configs/risk_limits.yaml",
        out_dir=tmp_path / "data/live_sessions" / name,
        replay_ticks_bin=REPO / "data/live_sessions/binance_btcusdt/ticks.tfbin",
        verify_rtl=False,
        fees=fees,
    ))


def test_paper_session_uses_records_and_never_double_charges_fees(tmp_path):
    cheap, dear, default = (_paper(tmp_path, n, f) for n, f in
                            (("cheap", custom(0, 0)), ("dear", custom(20, 20)), ("default", None)))
    assert cheap.maker_fills + cheap.taker_fills > 0
    assert cheap.net_pnl_usd > default.net_pnl_usd > dear.net_pnl_usd
    recorded = json.loads((tmp_path / "data/live_sessions/default/paper_summary.json").read_text())
    assert recorded["fees"]["taker_bps"] == CRYPTO_SPOT_BASE.taker_bps
    shown = {s["session_id"]: s["summary"]["net_pnl_usd"] for s in site_builder._collect_live_sessions(tmp_path)}
    assert shown["default"] == pytest.approx(default.net_pnl_usd, abs=1e-3)


def test_autopilot_score_never_depends_on_sealed_data(tmp_path, monkeypatch):
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)
        return evaluate_codesign_candidate(**kwargs)

    monkeypatch.setattr(runner, "evaluate_codesign_candidate", capture)
    runner.run_autopilot_iteration(
        runner.AutopilotConfig(
            repo_root=REPO,
            strategy_dir=REPO / "hardware/strategies/ofi_mm_v1_fast",
            board_yaml=REPO / "configs/boards/alveo_u280_hft.yaml",
            risk_yaml=REPO / "configs/risk_limits.yaml",
            run_dir=tmp_path,
        ),
        iteration=0,
        invoke_agent=False,
    )
    (seen,) = calls
    scores = []
    for pnl, sharpe in ((-1e6, -9.0), (1e6, 9.0)):
        sealed = replace(seen["heldout_sim"], net_pnl_ticks=pnl, sharpe_ratio=sharpe)
        card = evaluate_codesign_candidate(**{**seen, "heldout_sim": sealed})
        scores.append((card.financial_score, card.composite_score))
    assert scores[0] == scores[1]
