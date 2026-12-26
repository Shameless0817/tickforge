"""Point-in-time simulation of BTC spot/perp lead-lag on Binance's public trade archive.

Parameters are chosen on TRAIN days only, frozen, then replayed forward on TEST days.
No quotes are published for these dates, so fills use real prints: a buy pays the price of the
next aggressive buy after our order arrives, a sell receives the next aggressive sell.
Orders are assumed small enough to have no market impact.

    uv run --no-project --python 3.12 --with numpy --with numba --with polars \
        python research/lead_lag_walkforward.py /tmp/tf_hist
"""

from __future__ import annotations

import io
import itertools
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import polars as pl
from numba import njit

TRAIN = [12, 13, 14, 15, 16]
TEST = [17, 18, 19, 20, 21]
LOOKBACK_MS = [50, 200, 1000]
THRESH_BPS = [1.0, 2.0, 3.0, 5.0, 8.0]
HOLD_MS = [100, 500, 2000, 10000, 60000]
LATENCY_MS = [1, 5, 20, 100]
FEES = [0.0, 0.5, 1.0, 2.0, 5.0, 10.0]  # bps per side
MAX_WAIT_US = 2_000_000
HOUR_US = 3_600_000_000


def load(root: Path, market: str, day: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (time_us, price, aggressor_is_buyer), sorted by time."""
    with zipfile.ZipFile(root / f"{market}-{day}.zip") as z:
        raw = z.read(z.namelist()[0])
    has_header = raw[:3] == b"agg"
    df = pl.read_csv(io.BytesIO(raw), has_header=has_header)
    df = df.select(pl.nth(1).alias("px"), pl.nth(5).alias("ts"), pl.nth(6).alias("bm"))
    ts = df["ts"].to_numpy().astype(np.int64)
    if ts[0] < 10**14:  # perp stamps are whole milliseconds
        ts = ts * 1000
    maker = df["bm"].cast(pl.String).str.to_lowercase().to_numpy() == "true"
    order = np.argsort(ts, kind="stable")
    return ts[order], df["px"].to_numpy().astype(np.float64)[order], ~maker[order]


@njit(cache=False, nogil=True)
def simulate(lt, lp, ft, fp, fbuy, lead_known_us, look_us, thresh, hold_us, lat_us, fol_round_us):
    """One position at a time. Returns gross bps per trade and entry times."""
    out, when = [], []
    n, m = len(lt), len(ft)
    i0 = 0  # last leader print at or before now - lookback
    f_now = f_old = 0
    busy_until = 0
    for i in range(n):
        if i + 1 < n and lt[i + 1] == lt[i]:
            continue  # act once per timestamp, on its last print
        now = lt[i] + lead_known_us
        if now < busy_until:
            continue
        while i0 + 1 < n and lt[i0 + 1] <= lt[i] - look_us:
            i0 += 1
        # follower prints strictly known by `now` (perp stamps are floored, so wait them out)
        while f_now + 1 < m and ft[f_now + 1] + fol_round_us <= now:
            f_now += 1
        while f_old + 1 < m and ft[f_old + 1] + fol_round_us <= now - look_us:
            f_old += 1
        if lt[i0] > lt[i] - look_us or ft[f_old] + fol_round_us > now - look_us:
            continue
        gap = (np.log(lp[i] / lp[i0]) - np.log(fp[f_now] / fp[f_old])) * 1e4
        if abs(gap) < thresh:
            continue
        long = gap > 0
        arrive = now + lat_us
        j = f_now
        while j < m and (ft[j] <= arrive or fbuy[j] != long):
            j += 1
        if j >= m or ft[j] - arrive > MAX_WAIT_US:
            busy_until = arrive
            continue
        leave = ft[j] + hold_us + lat_us
        k = j
        while k < m and (ft[k] <= leave or fbuy[k] == long):
            k += 1
        if k >= m:
            break
        r = np.log(fp[k] / fp[j]) * 1e4
        out.append(r if long else -r)
        when.append(ft[j])
        busy_until = ft[k] + fol_round_us
    return np.array(out), np.array(when)


def run(leader, follower, leader_is_perp, look, th, hold, lat, shift_us=0):
    lt, lp, _ = leader
    ft, fp, fb = follower
    known = 1000 if leader_is_perp else 0
    return simulate(lt + shift_us, lp, ft, fp, fb, known, look * 1000, th, hold * 1000, lat * 1000, 0 if leader_is_perp else 1000)[0]


def grid_prices(ts, px, start, step_us, count):
    idx = np.searchsorted(ts, start + step_us * np.arange(count), side="right") - 1
    return np.log(px[np.maximum(idx, 0)])


def main(root: Path) -> None:
    data = {(m, d): load(root, m, d) for m in ("perp", "spot") for d in TRAIN + TEST}
    print("prints:", {m: sum(len(data[m, d][0]) for d in TRAIN + TEST) for m in ("perp", "spot")})

    print("\n== Who moves first? correlation of 100 ms returns, perp shifted against spot (all days)")
    acc = np.zeros(11)
    for d in TRAIN + TEST:
        start = max(data["perp", d][0][0], data["spot", d][0][0])
        n = 860_000
        p = np.diff(grid_prices(*data["perp", d][:2], start, 100_000, n))
        s = np.diff(grid_prices(*data["spot", d][:2], start, 100_000, n))
        for q, lag in enumerate(range(-5, 6)):  # lag > 0: perp earlier than spot
            a, b = (p[: len(p) - lag], s[lag:]) if lag >= 0 else (p[-lag:], s[:lag])
            acc[q] += np.corrcoef(a, b)[0, 1]
    for lag, c in zip(range(-5, 6), acc / len(TRAIN + TEST), strict=True):
        print(f"  {'perp leads' if lag > 0 else 'spot leads' if lag < 0 else 'same time '} {abs(lag) * 100:4d} ms  {c:+.3f}")

    params = list(itertools.product(LOOKBACK_MS, THRESH_BPS, HOLD_MS))
    for name, lead, fol in (("perp leads, trade SPOT", "perp", "spot"), ("spot leads, trade PERP", "spot", "perp")):
        print(f"\n== {name}")
        for lat in LATENCY_MS:
            jobs = [(d, c) for d in TRAIN + TEST for c in params]
            with ThreadPoolExecutor(6) as pool:
                res = dict(
                    zip(
                        jobs,
                        pool.map(lambda j: run(data[lead, j[0]], data[fol, j[0]], lead == "perp", *j[1], lat), jobs),
                        strict=True,
                    )
                )
            for fee in FEES:
                def net(days, c):
                    x = np.concatenate([res[d, c] for d in days])
                    return x - 2 * fee

                best = max(params, key=lambda c: net(TRAIN, c).sum())
                tr = net(TRAIN, best)
                if tr.sum() <= 0 or len(tr) < 50:
                    print(f"  latency {lat:3d} ms  fee {fee:4.1f} bps/side: nothing profitable on the first 5 days, stay out")
                    continue
                te = net(TEST, best)
                daily = [net([d], best).sum() for d in TEST]
                t = te.mean() / (te.std(ddof=1) / np.sqrt(len(te))) if len(te) > 2 else float("nan")
                print(
                    f"  latency {lat:3d} ms  fee {fee:4.1f} bps/side  look/th/hold {best}: "
                    f"train {tr.mean():+.2f} bps x {len(tr)} | TEST {te.mean():+.2f} bps x {len(te)} (t={t:+.1f}), "
                    f"$10k per trade => ${te.sum():+,.0f}, by day {[round(float(v)) for v in daily]}"
                )
            shifted = [run(data[lead, d], data[fol, d], lead == "perp", 200, 3.0, 2000, lat, HOUR_US) for d in TEST]
            real = [res[d, (200, 3.0, 2000)] for d in TEST]
            sh, re_ = np.concatenate(shifted), np.concatenate(real)
            print(f"    control (200,3,2000): real {re_.mean():+.2f} bps x {len(re_)} vs leader shifted 1h {sh.mean():+.2f} bps x {len(sh)}")
        top = sorted(((float(np.concatenate([res[d, c] for d in TEST]).mean()), len(np.concatenate([res[d, c] for d in TEST])), c) for c in params if sum(len(res[d, c]) for d in TEST) >= 30), reverse=True)[:3]
        print("  best gross per trade on TEST with hindsight (100 ms latency):", [(round(a, 2), n, c) for a, n, c in top])


if __name__ == "__main__":
    main(Path(sys.argv[1]))
