"""Point-in-time market-making simulation on Binance BTCUSDT perp quotes and trades.

One small post-only order per side at the best price. Queue position starts behind everything
displayed when the order arrives; cancels by others are assumed to happen ahead of us, which is
the optimistic bound. Parameters are chosen on TRAIN days, frozen, then run on TEST days.
Public best-quote history ends 2024-03-30, so the last ten days are used.

    /path/to/python research/market_making_walkforward.py /tmp/tf_mm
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

TRAIN = [21, 22, 23, 24, 25]
TEST = [26, 27, 28, 29, 30]
LATENCY_MS = [1, 5, 20, 100]
IMBALANCE = [1.01, 0.5, 0.0, -0.4]  # quote a side only when book pressure against it is below this
MAX_INV = [1, 5]
FEES = [2.0, 1.0, 0.0, -0.5]  # maker fee in bps; negative is a rebate


def read(path: Path, cols: list[int]) -> pl.DataFrame:
    with zipfile.ZipFile(path) as z:
        raw = z.read(z.namelist()[0])
    df = pl.read_csv(io.BytesIO(raw), has_header=not raw[:1].isdigit())
    return df.select([pl.nth(c).alias(f"c{i}") for i, c in enumerate(cols)])


def load(root: Path, day: int):
    b = read(root / f"book-{day}.zip", [1, 2, 3, 4, 5])
    t = read(root / f"trade-{day}.zip", [1, 2, 5, 6])
    bt = b["c4"].to_numpy().astype(np.int64)
    tt = t["c2"].to_numpy().astype(np.int64)
    # Trades first within a millisecond: the quote update reports the book after the trade.
    key = np.concatenate([tt * 2, bt * 2 + 1])
    order = np.argsort(key, kind="stable")
    n = len(tt)
    is_trade = np.concatenate([np.ones(n, np.bool_), np.zeros(len(bt), np.bool_)])[order]
    pad_t, pad_b = np.zeros(n), np.zeros(len(bt))
    sold = t["c3"].cast(pl.String).str.to_lowercase().to_numpy() == "true"  # buyer was maker
    a = np.concatenate([t["c0"].to_numpy().astype(np.float64), b["c0"].to_numpy().astype(np.float64)])[order]
    q = np.concatenate([t["c1"].to_numpy().astype(np.float64), b["c1"].to_numpy().astype(np.float64)])[order]
    c = np.concatenate([pad_t, b["c2"].to_numpy().astype(np.float64)])[order]
    d = np.concatenate([np.where(sold, 1.0, 0.0), b["c3"].to_numpy().astype(np.float64)])[order]
    del pad_b
    return key[order] // 2, is_trade, a, q, c, d


@njit(cache=False, nogil=True)
def simulate(ts, is_trade, a, q, c, d, lat, imb_limit, max_inv):
    """Returns gross PnL (quote currency per 1 BTC order), traded notional, fills, markout sums."""
    bid = ask = bq = aq = 0.0
    # per side: 0 = buy, 1 = sell. state 0 none, 1 travelling in, 2 resting
    state = np.zeros(2, np.int64)
    price = np.zeros(2)
    ahead = np.zeros(2)
    due = np.zeros(2, np.int64)
    cancel_due = np.zeros(2, np.int64)
    inv, cash, notional, fills = 0, 0.0, 0.0, 0
    fill_t = np.empty(2_000_000, np.int64)
    fill_s = np.empty(2_000_000)
    fill_p = np.empty(2_000_000)
    mids_t, mids = np.empty(len(ts), np.int64), np.empty(len(ts))
    m = 0
    for i in range(len(ts)):
        now = ts[i]
        for s in range(2):
            if state[s] == 1 and now >= due[s] and bid > 0:
                crosses = price[s] >= ask if s == 0 else price[s] <= bid
                if crosses:  # post-only order rejected
                    state[s] = 0
                else:
                    state[s] = 2
                    cancel_due[s] = 0
                    top = bid if s == 0 else ask
                    ahead[s] = (bq if s == 0 else aq) if price[s] == top else 0.0
            if state[s] == 2 and cancel_due[s] and now >= cancel_due[s]:
                state[s] = 0
        if is_trade[i]:
            s = 0 if d[i] > 0 else 1  # aggressive sell hits resting bids
            if state[s] == 2:
                through = a[i] < price[s] if s == 0 else a[i] > price[s]
                if a[i] == price[s]:
                    ahead[s] -= q[i]
                if through or (a[i] == price[s] and ahead[s] < 0):
                    side = 1 if s == 0 else -1
                    inv += side
                    cash -= side * price[s]
                    notional += price[s]
                    fill_t[fills], fill_s[fills], fill_p[fills] = now, side, price[s]
                    fills += 1
                    state[s] = 0
                    if fills == len(fill_t):
                        break
            continue
        bid, bq, ask, aq = a[i], q[i], c[i], d[i]
        if not (0 < bid < ask):
            continue
        mids_t[m], mids[m] = now, 0.5 * (bid + ask)
        m += 1
        press = (bq - aq) / (bq + aq)
        for s in range(2):
            top, size = (bid, bq) if s == 0 else (ask, aq)
            if state[s] == 2 and price[s] == top:
                ahead[s] = min(ahead[s], size)
            against = -press if s == 0 else press
            want = against < imb_limit and ((inv < max_inv) if s == 0 else (inv > -max_inv))
            if state[s] == 0 and want:
                state[s], price[s], due[s] = 1, top, now + lat
            elif state[s] == 2 and cancel_due[s] == 0 and (not want or price[s] != top):
                cancel_due[s] = now + lat
    mid = mids[m - 1]
    pnl = cash + inv * mid
    mark = np.zeros(4)
    for h, horizon in enumerate((0, 1000, 10000, 60000)):
        idx = np.searchsorted(mids_t[:m], fill_t[:fills] + horizon, side="right") - 1
        for k in range(fills):
            mark[h] += fill_s[k] * (mids[max(idx[k], 0)] - fill_p[k]) / fill_p[k] * 1e4
    return pnl, notional, fills, mark


def main(root: Path) -> None:
    grid = list(itertools.product(LATENCY_MS, IMBALANCE, MAX_INV))
    res = {}
    for day in TRAIN + TEST:
        data = load(root, day)
        with ThreadPoolExecutor(6) as pool:
            for g, r in zip(grid, pool.map(lambda g: simulate(*data, *g), grid), strict=True):
                res[day, g] = r
        print(f"2024-03-{day}: {len(data[0]):,} events", flush=True)

    def bps(days, g, fee):
        p, n, f = (sum(res[d, g][k] for d in days) for k in range(3))
        return (p / n * 1e4 - fee if n else 0.0), n, f

    print("\nEdge per fill before fees, always quoting, 1 ms latency, test days (bps of price):")
    g = (1, 1.01, 5)
    f = sum(res[d, g][2] for d in TEST)
    print("  " + ", ".join(f"after {h}: {sum(res[d, g][3][i] for d in TEST) / f:+.3f}" for i, h in enumerate(("0s", "1s", "10s", "60s"))), f"({f:,} fills)")
    for lat in LATENCY_MS:
        print(f"\nlatency {lat} ms")
        for fee in FEES:
            cand = [g for g in grid if g[0] == lat and bps(TRAIN, g, fee)[2] >= 100]
            best = max(cand, key=lambda g: bps(TRAIN, g, fee)[0] * bps(TRAIN, g, fee)[1])
            tr = bps(TRAIN, best, fee)
            if tr[0] <= 0:
                print(f"  maker fee {fee:+.1f} bps: nothing profitable on the first 5 days (best {tr[0]:+.2f} bps per fill), stay out")
                continue
            te = bps(TEST, best, fee)
            daily = [bps([d], best, fee) for d in TEST]
            print(f"  maker fee {fee:+.1f} bps, imbalance<{best[1]}, inventory<={best[2]}: train {tr[0]:+.3f} | TEST {te[0]:+.3f} bps per fill x {te[2]:,}, "
                  f"by day {[round(x[0], 2) for x in daily]}")
        top = max((bps(TEST, g, 0.0)[0], g) for g in grid if g[0] == lat and bps(TEST, g, 0.0)[2] >= 100)
        print(f"  best break-even maker fee on TEST with hindsight: {top[0]:+.3f} bps {top[1]}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
