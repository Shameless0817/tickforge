"""The historical simulations must not see the future.

Each script's own main() is run on small generated data. Changing only the days or years it is
tested on must leave every choice made from the past untouched; changing the past must not.
"""

from __future__ import annotations

import re
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("numba")
pytest.importorskip("polars")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research"))

import funding_carry_walkforward as carry  # noqa: E402
import lead_lag_walkforward as lead_lag  # noqa: E402
import market_making_walkforward as making  # noqa: E402

HOUR_US = 3_600_000_000


def _prints(rng, start_us, n, drift_from=None):
    """Trade prints on a random walk, optionally following another market with a delay."""
    ts = start_us + np.sort(rng.integers(0, HOUR_US // 4, n))
    if drift_from is None:
        px = 45_000 * np.exp(np.cumsum(rng.normal(0, 4e-5, n)))
    else:
        lts, lpx = drift_from
        px = lpx[np.maximum(np.searchsorted(lts, ts - 150_000, side="right") - 1, 0)]
    return ts, px * np.exp(rng.normal(0, 1e-6, n)), rng.random(n) < 0.5


def _lead_lag_lines(monkeypatch, capsys, seeds):
    cache = {}
    for day in lead_lag.TRAIN + lead_lag.TEST:
        rng = np.random.default_rng([day, seeds["train" if day in lead_lag.TRAIN else "test"]])
        start = day * 24 * HOUR_US
        perp = _prints(rng, start, 6000)
        cache["perp", day], cache["spot", day] = perp, _prints(rng, start, 6000, perp[:2])
    monkeypatch.setattr(lead_lag, "load", lambda root, market, day: cache[market, day])
    monkeypatch.setattr(lead_lag, "LATENCY_MS", [1, 20])
    warnings.filterwarnings("ignore", category=RuntimeWarning)  # the control may have no trades here
    lead_lag.main(Path("."))
    out = capsys.readouterr().out
    # Everything left of TEST is decided on the training days.
    chosen = re.findall(r"latency .*?(?=\| TEST|$)", out, re.M)
    return chosen, re.findall(r"\| TEST.*", out)


def test_lead_lag_choice_ignores_test_days(monkeypatch, capsys):
    chosen, tested = _lead_lag_lines(monkeypatch, capsys, {"train": 1, "test": 1})
    same, other = _lead_lag_lines(monkeypatch, capsys, {"train": 1, "test": 2})
    changed, _ = _lead_lag_lines(monkeypatch, capsys, {"train": 2, "test": 1})
    assert any("train" in line for line in chosen) and tested
    assert chosen == same and tested != other and chosen != changed


def test_lead_lag_finds_no_edge_without_a_lead_unless_it_peeks():
    rng = np.random.default_rng(5)
    n = 60_000
    t = np.sort(rng.integers(0, HOUR_US, n))
    walk = 45_000 * np.exp(np.cumsum(rng.normal(0, 3e-5, n)))

    def market():  # both markets print the same price at their own random moments
        ts = np.sort(rng.integers(0, HOUR_US, n))
        return ts, walk[np.maximum(np.searchsorted(t, ts, side="right") - 1, 0)], rng.random(n) < 0.5

    leader, follower = market(), market()

    def edge(known_us):
        r, _ = lead_lag.simulate(*leader[:2], *follower, known_us, 200_000, 1.0, 100_000, 1000, 0)
        return r.mean() / (r.std() / np.sqrt(len(r))), len(r)

    honest, trades = edge(0)
    peeking, _ = edge(-200_000)
    assert trades > 1000 and abs(honest) < 4 and peeking > 10


def _quotes(seed, n=40_000):
    rng = np.random.default_rng(seed)
    ts = np.cumsum(rng.integers(1, 8, n)).astype(np.int64)
    trade, sell = rng.random(n) < 0.5, rng.random(n) < 0.5
    bid = 45_000 + 0.1 * np.round(np.cumsum(rng.normal(0, 0.08, n)))
    size = rng.exponential(0.4, (2, n)) + 0.01
    price = np.where(trade & ~sell, bid + 0.1, bid)
    return ts, trade, price, size[0], np.where(trade, 0.0, bid + 0.1), np.where(trade, sell.astype(float), size[1])


def _making_lines(monkeypatch, capsys, best_inventory):
    """Real selection code; each day's market simply favours one inventory limit."""
    monkeypatch.setattr(making, "load", lambda root, day: ([0], best_inventory["train" if day in making.TRAIN else "test"]))

    def simulate(_, favoured, lat, imbalance, inventory):
        return (45.0 if inventory == favoured else 9.0) * 1000, 45_000.0 * 1000, 1000, np.zeros(4)

    monkeypatch.setattr(making, "simulate", simulate)
    making.main(Path("."))
    out = capsys.readouterr().out
    return re.findall(r"maker fee [+-].*?(?=\| TEST|$)", out, re.M), re.findall(r"\| TEST.*", out)


def test_market_making_choice_ignores_test_days(monkeypatch, capsys):
    chosen, tested = _making_lines(monkeypatch, capsys, {"train": 1, "test": 1})
    same, other = _making_lines(monkeypatch, capsys, {"train": 1, "test": 5})
    changed, _ = _making_lines(monkeypatch, capsys, {"train": 5, "test": 1})
    assert tested and all("inventory<=1" in line for line in chosen if "train" in line)
    assert chosen == same and tested != other and chosen != changed


def test_market_making_fills_ignore_later_quotes():
    day = _quotes(1)
    last_trade = int(np.flatnonzero(day[1])[-1]) + 1
    past = tuple(x[:last_trade] for x in day)
    later = _quotes(2)
    quotes = ~later[1]
    future = (later[0][quotes] + past[0][-1] + 1, *(x[quotes] for x in later[1:]))
    joined = tuple(np.concatenate(pair) for pair in zip(past, future, strict=True))
    _, notional, fills, _ = making.simulate(*past, 1, 1.01, 5)
    _, notional_after, fills_after, _ = making.simulate(*joined, 1, 1.01, 5)
    assert fills > 100 and (notional, fills) == (notional_after, fills_after)


def _carry_years(monkeypatch, capsys, changed_year):
    hours = range(int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()) // 3600,
                  int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()) // 3600, 8)

    def series(root, kind, sym, columns):
        out = {}
        for h in hours:
            # The settlement at 1 January 00:00 is already known when that year's rule is chosen.
            year = datetime.fromtimestamp((h - 8) * 3600, tz=timezone.utc).year
            rng = np.random.default_rng([h, len(kind), ord(kind[0]), int(year == changed_year)])
            # The changed year pays the other way, so a rule that had seen it would choose differently.
            mean = -2e-3 if year == changed_year else 1e-4
            out[h] = float(rng.normal(mean, 2e-4) if kind == "fund" else 100 * np.exp(rng.normal(0, 1e-5)))
        return out

    monkeypatch.setattr(carry, "series", series)
    monkeypatch.setattr(carry, "SYMBOLS", ["BTCUSDT"])
    carry.main(Path("."))
    rows = re.findall(r"(20\d\d): (\S+%) (\(n=\d+,th=[\d.]+\))", capsys.readouterr().out)
    assert len(rows) == 9  # three fee cases, three traded years
    return [(rows[i][1:], rows[i + 1][1:], rows[i + 2][1:]) for i in range(0, 9, 3)]


def test_funding_carry_choice_ignores_the_year_being_traded(monkeypatch, capsys):
    base = _carry_years(monkeypatch, capsys, None)
    last = _carry_years(monkeypatch, capsys, 2023)
    first = _carry_years(monkeypatch, capsys, 2020)
    for before, after in zip(base, last, strict=True):
        assert before[:2] == after[:2]  # results of earlier years are unaffected
        assert before[2][1] == after[2][1] and before[2][0] != after[2][0]
    assert base != first
