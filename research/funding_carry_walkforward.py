"""Point-in-time simulation of funding-rate carry: long spot, short the same notional of perp.

Decision at each funding timestamp uses only funding rates already published at that moment.
The entry rule (lookback, threshold) is re-chosen every January from earlier years only, then
frozen for that year. PnL includes the change in the spot/perp gap, not just the funding.

    uv run --no-project --python 3.12 --with numpy --with polars \
        python research/funding_carry_walkforward.py /tmp/tf_funding
"""

from __future__ import annotations

import io
import itertools
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import polars as pl

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
LOOKBACKS = [1, 3, 9, 21, 63]  # funding periods (8 h each)
THRESHOLDS = [0.0, 0.25, 0.5, 1.0, 2.0, 3.0]  # bps per 8 h
FEE_CASES = {"base tier taker (spot 10, perp 5 bps)": 15.0, "half of that": 7.5, "zero fee (ceiling)": 0.0}
PERIODS_PER_YEAR = 3 * 365
CAPITAL = 1.5  # dollars tied up per dollar of position: full spot plus 50% margin on the perp


def read_zip(path: Path, columns: list[int], names: list[str]) -> pl.DataFrame:
    with zipfile.ZipFile(path) as z:
        raw = z.read(z.namelist()[0])
    header = not raw[:1].isdigit()
    df = pl.read_csv(io.BytesIO(raw), has_header=header)
    return df.select([pl.nth(c).alias(n) for c, n in zip(columns, names, strict=True)])


def series(root: Path, kind: str, sym: str, columns: list[int]) -> dict[int, float]:
    out: dict[int, float] = {}
    for p in sorted(root.glob(f"{kind}-{sym}-*.zip")):
        df = read_zip(p, columns, ["t", "v"])
        for t, v in zip(df["t"].to_list(), df["v"].to_list(), strict=True):
            t = t // 1000 if t > 10**14 else t  # spot switched to microseconds in 2025
            out[round(t / 3_600_000)] = float(v)  # key: hour since epoch
    return out


def simulate(sig: np.ndarray, carry: np.ndarray, th: float, cost_bps: float) -> np.ndarray:
    """Per-period PnL in bps of notional. sig[i] is known at i; carry[i] is earned from i to i+1."""
    pos, out = 0, np.zeros(len(sig))
    for i, s in enumerate(sig):
        want = int(s > th) if not np.isnan(s) else 0
        out[i] = want * carry[i] - cost_bps * abs(want - pos)
        pos = want
    return out


def describe(x: np.ndarray, held: np.ndarray) -> str:
    eq = np.cumsum(x)
    dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq])))
    ann = x.sum() / 100 / (len(x) / PERIODS_PER_YEAR) / CAPITAL
    sd = x.std() * np.sqrt(PERIODS_PER_YEAR)
    sharpe = x.mean() * PERIODS_PER_YEAR / sd if sd else float("nan")
    return f"{ann:+6.2f}%/yr on capital, max drawdown {dd / 100 / CAPITAL:5.2f}%, Sharpe {sharpe:5.2f}, invested {100 * held.mean():3.0f}%"


def main(root: Path) -> None:
    for sym in SYMBOLS:
        fund, spot, perp = (series(root, k, sym, c) for k, c in (("fund", [0, 2]), ("spot", [0, 1]), ("perp", [0, 1])))
        hours = np.array(sorted(set(fund) & set(spot) & set(perp)))
        gaps = int((np.diff(hours) != 8).sum())
        f = np.array([fund[h] for h in hours]) * 1e4
        s, p = np.array([spot[h] for h in hours]), np.array([perp[h] for h in hours])
        # Earned from i to i+1: funding paid at i+1, plus spot return minus perp return
        carry = np.append(f[1:] + (s[1:] / s[:-1] - p[1:] / p[:-1]) * 1e4, 0.0)
        year = np.array([datetime.fromtimestamp(h * 3600, tz=timezone.utc).year for h in hours])
        cs = np.concatenate([[0.0], np.cumsum(f)])
        sig = {n: np.array([np.nan if i + 1 < n else (cs[i + 1] - cs[i + 1 - n]) / n for i in range(len(f))]) for n in LOOKBACKS}
        print(f"\n=== {sym}: {len(hours)} funding periods, {datetime.fromtimestamp(hours[0] * 3600, tz=timezone.utc):%Y-%m-%d} to "
              f"{datetime.fromtimestamp(hours[-1] * 3600, tz=timezone.utc):%Y-%m-%d}, irregular steps: {gaps}")
        print("  mean funding by year, annualised % of notional:",
              {int(y): round(float(f[year == y].mean() * PERIODS_PER_YEAR / 100), 1) for y in np.unique(year)})
        for label, cost in FEE_CASES.items():
            total, held_all, rows = [], [], []
            for y in [int(v) for v in np.unique(year) if v > year[0]]:
                past = year < y
                best = max(itertools.product(LOOKBACKS, THRESHOLDS), key=lambda c: simulate(sig[c[0]][past], carry[past], c[1], cost).sum())
                now = year == y
                x = simulate(sig[best[0]][now], carry[now], best[1], cost)
                held = np.nan_to_num(sig[best[0]][now], nan=-1e9) > best[1]
                rows.append(f"{y}: {x.sum() / 100 / CAPITAL:+.1f}% (n={best[0]},th={best[1]})")
                total.append(x)
                held_all.append(held)
            x, held = np.concatenate(total), np.concatenate(held_all)
            print(f"  {label}\n    walk-forward {describe(x, held)}\n    " + "  ".join(rows))
            live = year > year[0]
            always = carry[live].copy()
            always[0] -= cost
            always[-1] -= cost
            print(f"    always on    {describe(always, np.ones(live.sum()))}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
