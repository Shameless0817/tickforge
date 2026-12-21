"""Multi-venue market data adapters -> unified 256-bit TickMsg stream.

Supports:
1. Crypto L2/L3 (Binance / OKX JSON bookTicker / depthUpdate / aggTrade records + live REST snapshot)
2. NASDAQ ITCH 5.0 binary messages ('A' Add Order, 'E' Executed, 'D' Delete, 'U' Replace)
3. FI-2010 benchmark Limit Order Book CSV rows (10-level LOB -> L1..L4 TickMsg)
4. Realistic synthetic HFT microstructure generator (benign noise + informed toxic sweeps
   with precursor OFI bursts, strict Train / Val / Sealed Held-out temporal regimes)
"""

from __future__ import annotations

import csv
import json
import random
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from tickforge.protocol.wire import (
    MSG_BOOK_DELTA,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_TRADE,
    SIDE_ASK,
    SIDE_BID,
    VENUE_BINANCE,
    VENUE_FI2010,
    VENUE_NASDAQ_ITCH,
    VENUE_OKX,
    VENUE_SIM,
    TickMsg,
)


# ---------------------------------------------------------------------------
# 1. Crypto Adapter (Binance / OKX JSON lines or dict events)
# ---------------------------------------------------------------------------

def parse_binance_events(
    events: Iterable[dict[str, Any]],
    *,
    tick_size: float = 0.01,
    lot_size: float = 0.001,
    symbol_id: int = 1,
) -> list[TickMsg]:
    """Convert Binance WebSocket JSON events (bookTicker / depthUpdate / aggTrade) into TickMsg."""
    out: list[TickMsg] = []
    seq = 1
    for ev in events:
        etype = str(ev.get("e") or "")
        # Event time in ms -> ns
        ts_ms = int(ev.get("E") or ev.get("T") or 0)
        ts_ns = ts_ms * 1_000_000 if ts_ms < 10**14 else ts_ms

        if etype == "bookTicker" or ("b" in ev and "a" in ev and "B" in ev and "A" in ev):
            bpx = max(1, int(round(float(ev["b"]) / tick_size)))
            apx = max(bpx + 1, int(round(float(ev["a"]) / tick_size)))
            bqty = max(1, int(round(float(ev["B"]) / lot_size)))
            aqty = max(1, int(round(float(ev["A"]) / lot_size)))
            out.append(
                TickMsg(
                    ts_ns=ts_ns,
                    seq_num=seq,
                    symbol_id=symbol_id,
                    msg_type=MSG_BOOK_SNAPSHOT_L1,
                    side=SIDE_BID,
                    level_idx=0,
                    venue_id=VENUE_BINANCE,
                    bid_px=bpx,
                    ask_px=apx,
                    bid_qty=bqty,
                    ask_qty=aqty,
                )
            )
            seq += 1
        elif etype in {"aggTrade", "trade"}:
            px = max(1, int(round(float(ev["p"]) / tick_size)))
            qty = max(1, int(round(float(ev["q"]) / lot_size)))
            # Binance `m` == True means buyer is market maker -> seller-initiated aggressor (SIDE_ASK)
            aggressor_side = SIDE_ASK if bool(ev.get("m", False)) else SIDE_BID
            out.append(
                TickMsg(
                    ts_ns=ts_ns,
                    seq_num=seq,
                    symbol_id=symbol_id,
                    msg_type=MSG_TRADE,
                    side=aggressor_side,
                    level_idx=0,
                    venue_id=VENUE_BINANCE,
                    bid_px=px,
                    ask_px=0,
                    bid_qty=qty,
                    ask_qty=0,
                )
            )
            seq += 1
        elif etype == "depthUpdate" or ("bids" in ev and "asks" in ev):
            bids = ev.get("b") or ev.get("bids") or []
            asks = ev.get("a") or ev.get("asks") or []
            if bids and asks:
                bpx = max(1, int(round(float(bids[0][0]) / tick_size)))
                apx = max(bpx + 1, int(round(float(asks[0][0]) / tick_size)))
                bqty = max(0, int(round(float(bids[0][1]) / lot_size)))
                aqty = max(0, int(round(float(asks[0][1]) / lot_size)))
                out.append(
                    TickMsg(
                        ts_ns=ts_ns,
                        seq_num=seq,
                        symbol_id=symbol_id,
                        msg_type=MSG_BOOK_SNAPSHOT_L1,
                        side=SIDE_BID,
                        level_idx=0,
                        venue_id=VENUE_BINANCE,
                        bid_px=bpx,
                        ask_px=apx,
                        bid_qty=bqty,
                        ask_qty=aqty,
                    )
                )
                seq += 1
            for lvl in range(1, min(4, len(bids))):
                out.append(
                    TickMsg(
                        ts_ns=ts_ns + lvl,
                        seq_num=seq,
                        symbol_id=symbol_id,
                        msg_type=MSG_BOOK_DELTA,
                        side=SIDE_BID,
                        level_idx=lvl,
                        venue_id=VENUE_BINANCE,
                        bid_px=max(1, int(round(float(bids[lvl][0]) / tick_size))),
                        bid_qty=max(0, int(round(float(bids[lvl][1]) / lot_size))),
                    )
                )
                seq += 1
            for lvl in range(1, min(4, len(asks))):
                out.append(
                    TickMsg(
                        ts_ns=ts_ns + 4 + lvl,
                        seq_num=seq,
                        symbol_id=symbol_id,
                        msg_type=MSG_BOOK_DELTA,
                        side=SIDE_ASK,
                        level_idx=lvl,
                        venue_id=VENUE_BINANCE,
                        bid_px=max(1, int(round(float(asks[lvl][0]) / tick_size))),
                        bid_qty=max(0, int(round(float(asks[lvl][1]) / lot_size))),
                    )
                )
                seq += 1
    return out


def parse_okx_books_events(
    events: Iterable[dict[str, Any]],
    *,
    tick_size: float = 0.1,
    lot_size: float = 0.001,
    symbol_id: int = 2,
) -> list[TickMsg]:
    """Convert OKX books5/bbo-tbt/trades JSON records into unified TickMsg."""
    out: list[TickMsg] = []
    seq = 1
    for ev in events:
        ts_ms = int(ev.get("ts") or 0)
        ts_ns = ts_ms * 1_000_000 if ts_ms < 10**14 else ts_ms
        # OKX trades item: {"px": "...", "sz": "...", "side": "buy"|"sell", "ts": "..."}
        if "px" in ev and "sz" in ev and "side" in ev and "bids" not in ev:
            px = max(1, int(round(float(ev["px"]) / tick_size)))
            qty = max(1, int(round(float(ev["sz"]) / lot_size)))
            side = SIDE_BID if str(ev["side"]).lower() == "buy" else SIDE_ASK
            out.append(
                TickMsg(
                    ts_ns=ts_ns,
                    seq_num=seq,
                    symbol_id=symbol_id,
                    msg_type=MSG_TRADE,
                    side=side,
                    level_idx=0,
                    venue_id=VENUE_OKX,
                    bid_px=px,
                    bid_qty=qty,
                )
            )
            seq += 1
            continue
        bids = ev.get("bids") or []
        asks = ev.get("asks") or []
        if bids and asks:
            bpx = max(1, int(round(float(bids[0][0]) / tick_size)))
            apx = max(bpx + 1, int(round(float(asks[0][0]) / tick_size)))
            bqty = max(1, int(round(float(bids[0][1]) / lot_size)))
            aqty = max(1, int(round(float(asks[0][1]) / lot_size)))
            out.append(
                TickMsg(
                    ts_ns=ts_ns,
                    seq_num=seq,
                    symbol_id=symbol_id,
                    msg_type=MSG_BOOK_SNAPSHOT_L1,
                    side=SIDE_BID,
                    level_idx=0,
                    venue_id=VENUE_OKX,
                    bid_px=bpx,
                    ask_px=apx,
                    bid_qty=bqty,
                    ask_qty=aqty,
                )
            )
            seq += 1
            for lvl in range(1, min(4, len(bids))):
                out.append(
                    TickMsg(
                        ts_ns=ts_ns + lvl,
                        seq_num=seq,
                        symbol_id=symbol_id,
                        msg_type=MSG_BOOK_DELTA,
                        side=SIDE_BID,
                        level_idx=lvl,
                        venue_id=VENUE_OKX,
                        bid_px=max(1, int(round(float(bids[lvl][0]) / tick_size))),
                        bid_qty=max(0, int(round(float(bids[lvl][1]) / lot_size))),
                    )
                )
                seq += 1
            for lvl in range(1, min(4, len(asks))):
                out.append(
                    TickMsg(
                        ts_ns=ts_ns + 4 + lvl,
                        seq_num=seq,
                        symbol_id=symbol_id,
                        msg_type=MSG_BOOK_DELTA,
                        side=SIDE_ASK,
                        level_idx=lvl,
                        venue_id=VENUE_OKX,
                        bid_px=max(1, int(round(float(asks[lvl][0]) / tick_size))),
                        bid_qty=max(0, int(round(float(asks[lvl][1]) / lot_size))),
                    )
                )
                seq += 1
    return out


def parse_binance_ws_frame(
    frame: dict[str, Any],
    *,
    seq_start: int,
    local_rx_ns: int,
    tick_size: float,
    lot_size: float,
    symbol_id: int = 1,
) -> list[TickMsg]:
    """Decode a single raw Binance WebSocket frame (single or combined stream envelope) into TickMsg(s)."""
    payload = frame.get("data") if ("stream" in frame and isinstance(frame.get("data"), dict)) else frame
    if not isinstance(payload, dict):
        return []
    # Binance spot @bookTicker omits event timestamp `E` -> stamp with authoritative local_rx_ns
    if "E" not in payload and "T" not in payload:
        payload = dict(payload)
        payload["E"] = local_rx_ns
    raw_ticks = parse_binance_events(
        [payload], tick_size=tick_size, lot_size=lot_size, symbol_id=symbol_id
    )
    out: list[TickMsg] = []
    for idx, t in enumerate(raw_ticks):
        ts = t.ts_ns if t.ts_ns > 0 else (local_rx_ns + idx)
        out.append(
            TickMsg(
                ts_ns=ts,
                seq_num=seq_start + idx,
                symbol_id=t.symbol_id,
                msg_type=t.msg_type,
                side=t.side,
                level_idx=t.level_idx,
                venue_id=VENUE_BINANCE,
                bid_px=min(0x3FFFFFFF, t.bid_px),
                ask_px=min(0x3FFFFFFF, t.ask_px),
                bid_qty=min(10_000_000, t.bid_qty),
                ask_qty=min(10_000_000, t.ask_qty),
            )
        )
    return out


def parse_okx_ws_frame(
    frame: dict[str, Any],
    *,
    seq_start: int,
    local_rx_ns: int,
    tick_size: float,
    lot_size: float,
    symbol_id: int = 2,
) -> list[TickMsg]:
    """Decode a single raw OKX v5 public WebSocket frame (books5 / bbo-tbt / trades) into TickMsg(s)."""
    if not isinstance(frame, dict) or "data" not in frame or not isinstance(frame["data"], list):
        return []
    data_list = frame["data"]
    raw_ticks = parse_okx_books_events(
        data_list, tick_size=tick_size, lot_size=lot_size, symbol_id=symbol_id
    )
    out: list[TickMsg] = []
    for idx, t in enumerate(raw_ticks):
        ts = t.ts_ns if t.ts_ns > 0 else (local_rx_ns + idx)
        out.append(
            TickMsg(
                ts_ns=ts,
                seq_num=seq_start + idx,
                symbol_id=t.symbol_id,
                msg_type=t.msg_type,
                side=t.side,
                level_idx=t.level_idx,
                venue_id=VENUE_OKX,
                bid_px=min(0x3FFFFFFF, t.bid_px),
                ask_px=min(0x3FFFFFFF, t.ask_px),
                bid_qty=min(10_000_000, t.bid_qty),
                ask_qty=min(10_000_000, t.ask_qty),
            )
        )
    return out


def load_jsonl_crypto_file(
    path: Path,
    *,
    venue: str = "binance",
    tick_size: float = 0.01,
    lot_size: float = 0.001,
    symbol_id: int = 1,
) -> list[TickMsg]:
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if venue.lower() == "okx":
        return parse_okx_books_events(events, tick_size=tick_size, lot_size=lot_size, symbol_id=symbol_id)
    return parse_binance_events(events, tick_size=tick_size, lot_size=lot_size, symbol_id=symbol_id)


# ---------------------------------------------------------------------------
# 2. NASDAQ ITCH 5.0 Binary Stream Adapter (Standard Length-Prefixed Framing)
# ---------------------------------------------------------------------------

def encode_itch5_add_order(
    *,
    stock_locate: int,
    timestamp_ns: int,
    order_ref: int,
    side_buy: bool,
    shares: int,
    stock: str,
    price_x10000: int,
) -> bytes:
    """Encode a canonical 36-byte NASDAQ ITCH 5.0 Add Order ('A') message with 2-byte BE length prefix."""
    ts_hi = (timestamp_ns >> 32) & 0xFFFF
    ts_lo = timestamp_ns & 0xFFFFFFFF
    body = struct.pack(
        ">cHHHIQcI8sI",
        b"A",
        stock_locate & 0xFFFF,
        0,
        ts_hi,
        ts_lo,
        order_ref & 0xFFFFFFFFFFFFFFFF,
        b"B" if side_buy else b"S",
        shares & 0xFFFFFFFF,
        stock.encode("ascii")[:8].ljust(8, b" "),
        price_x10000 & 0xFFFFFFFF,
    )
    return struct.pack(">H", len(body)) + body


def encode_itch5_order_executed(
    *,
    stock_locate: int,
    timestamp_ns: int,
    order_ref: int,
    executed_shares: int,
    match_num: int = 1,
) -> bytes:
    """Encode a canonical 31-byte NASDAQ ITCH 5.0 Order Executed ('E') message with 2-byte BE length prefix."""
    ts_hi = (timestamp_ns >> 32) & 0xFFFF
    ts_lo = timestamp_ns & 0xFFFFFFFF
    body = struct.pack(
        ">cHHHIQIQ",
        b"E",
        stock_locate & 0xFFFF,
        0,
        ts_hi,
        ts_lo,
        order_ref & 0xFFFFFFFFFFFFFFFF,
        executed_shares & 0xFFFFFFFF,
        match_num & 0xFFFFFFFFFFFFFFFF,
    )
    return struct.pack(">H", len(body)) + body


def encode_itch5_order_delete(*, stock_locate: int, timestamp_ns: int, order_ref: int) -> bytes:
    """Encode a canonical 19-byte NASDAQ ITCH 5.0 Order Delete ('D') message with 2-byte BE length prefix."""
    ts_hi = (timestamp_ns >> 32) & 0xFFFF
    ts_lo = timestamp_ns & 0xFFFFFFFF
    body = struct.pack(
        ">cHHHIQ",
        b"D",
        stock_locate & 0xFFFF,
        0,
        ts_hi,
        ts_lo,
        order_ref & 0xFFFFFFFFFFFFFFFF,
    )
    return struct.pack(">H", len(body)) + body


def parse_itch5_stream(
    raw: bytes,
    *,
    price_divisor: int = 100,  # ITCH prices are $x10000 -> /100 gives $0.01 ticks
    target_stock_locate: int | None = None,
) -> list[TickMsg]:
    """Parse length-prefixed NASDAQ ITCH 5.0 binary stream into unified TickMsg (maintaining exact L1 book)."""
    bids: dict[int, int] = {}  # price_tick -> total qty
    asks: dict[int, int] = {}
    orders: dict[int, tuple[int, int, int]] = {}  # order_ref -> (side, px_tick, shares)
    out: list[TickMsg] = []
    pos = 0
    seq = 1

    def _emit_bbo(ts_ns: int, sym: int) -> None:
        nonlocal seq
        if not bids or not asks:
            return
        best_b = max(bids.keys())
        best_a = min(asks.keys())
        if best_b < best_a:
            out.append(
                TickMsg(
                    ts_ns=ts_ns,
                    seq_num=seq,
                    symbol_id=sym,
                    msg_type=MSG_BOOK_SNAPSHOT_L1,
                    side=SIDE_BID,
                    level_idx=0,
                    venue_id=VENUE_NASDAQ_ITCH,
                    bid_px=best_b,
                    ask_px=best_a,
                    bid_qty=bids[best_b],
                    ask_qty=asks[best_a],
                )
            )
            seq += 1

    while pos + 2 <= len(raw):
        (msg_len,) = struct.unpack_from(">H", raw, pos)
        pos += 2
        if pos + msg_len > len(raw):
            break
        msg = raw[pos : pos + msg_len]
        pos += msg_len
        if msg_len < 11:
            continue

        mtype = msg[0:1]
        stock_locate, _trk, ts_hi, ts_lo = struct.unpack_from(">HHHI", msg, 1)
        if target_stock_locate is not None and stock_locate != target_stock_locate:
            continue
        ts_ns = (ts_hi << 32) | ts_lo

        if mtype in {b"A", b"F"} and msg_len >= 36:
            order_ref, side_b, shares, _stock, px_x10k = struct.unpack_from(">QcI8sI", msg, 11)
            px = max(1, px_x10k // max(1, price_divisor))
            side = SIDE_BID if side_b == b"B" else SIDE_ASK
            orders[order_ref] = (side, px, shares)
            book = bids if side == SIDE_BID else asks
            book[px] = book.get(px, 0) + shares
            _emit_bbo(ts_ns, stock_locate)
        elif mtype == b"E" and msg_len >= 23:
            order_ref, exec_shares = struct.unpack_from(">QI", msg, 11)
            if order_ref in orders:
                side, px, rem = orders[order_ref]
                filled = min(rem, exec_shares)
                new_rem = rem - filled
                book = bids if side == SIDE_BID else asks
                book[px] = max(0, book.get(px, 0) - filled)
                if book[px] == 0:
                    del book[px]
                if new_rem == 0:
                    del orders[order_ref]
                else:
                    orders[order_ref] = (side, px, new_rem)
                # Aggressor is opposite side of resting order
                agg_side = SIDE_ASK if side == SIDE_BID else SIDE_BID
                out.append(
                    TickMsg(
                        ts_ns=ts_ns,
                        seq_num=seq,
                        symbol_id=stock_locate,
                        msg_type=MSG_TRADE,
                        side=agg_side,
                        level_idx=0,
                        venue_id=VENUE_NASDAQ_ITCH,
                        bid_px=px,
                        bid_qty=filled,
                    )
                )
                seq += 1
                _emit_bbo(ts_ns + 1, stock_locate)
        elif mtype == b"D" and msg_len >= 19:
            (order_ref,) = struct.unpack_from(">Q", msg, 11)
            if order_ref in orders:
                side, px, rem = orders.pop(order_ref)
                book = bids if side == SIDE_BID else asks
                book[px] = max(0, book.get(px, 0) - rem)
                if book[px] == 0:
                    del book[px]
                _emit_bbo(ts_ns, stock_locate)
    return out


# ---------------------------------------------------------------------------
# 3. FI-2010 Benchmark Limit Order Book CSV Adapter
# ---------------------------------------------------------------------------

def parse_fi2010_lob_csv(
    path: Path,
    *,
    price_scale: float = 10000.0,
    qty_scale: float = 1.0,
    step_ns: int = 500,
    symbol_id: int = 10,
    max_rows: int | None = None,
) -> list[TickMsg]:
    """Parse FI-2010 LOB rows (ask1_p, ask1_v, bid1_p, bid1_v, ask2_p, ask2_v, bid2_p, bid2_v, ...)."""
    out: list[TickMsg] = []
    seq = 1
    ts = 1_000_000
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        for row_idx, row in enumerate(reader):
            if max_rows is not None and row_idx >= max_rows:
                break
            if not row or len(row) < 4:
                continue
            try:
                vals = [float(x) for x in row[:16]]
            except ValueError:
                continue  # skip header row
            a1_p = max(2, int(round(vals[0] * price_scale)))
            a1_v = max(1, int(round(vals[1] * qty_scale)))
            b1_p = max(1, min(a1_p - 1, int(round(vals[2] * price_scale))))
            b1_v = max(1, int(round(vals[3] * qty_scale)))
            out.append(
                TickMsg(
                    ts_ns=ts,
                    seq_num=seq,
                    symbol_id=symbol_id,
                    msg_type=MSG_BOOK_SNAPSHOT_L1,
                    side=SIDE_BID,
                    level_idx=0,
                    venue_id=VENUE_FI2010,
                    bid_px=b1_p,
                    ask_px=a1_p,
                    bid_qty=b1_v,
                    ask_qty=a1_v,
                )
            )
            seq += 1
            ts += step_ns
    return out


# ---------------------------------------------------------------------------
# 4. Realistic Synthetic HFT Microstructure Generator (Latency-Sensitive!)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MicrostructureConfig:
    num_events: int = 2500
    seed: int = 42
    initial_mid_ticks: int = 10_000
    symbol_id: int = 1
    venue_id: int = VENUE_SIM
    # Base inter-arrival spacing in ns (co-lo ~2-8 us between normal quotes)
    normal_gap_ns: int = 4_000
    # Probability of an informed toxic directional sweep regime
    toxic_sweep_prob: float = 0.055
    # Critical race-to-cancel window: delay (ns) between OFI precursor and sweeping market order!
    # An FPGA (~16-80 ns T2T + short co-lo wire) beats this window; a 20-50 us CPU gets picked off!
    precursor_to_sweep_ns: int = 350
    noise_trade_prob: float = 0.30
    spread_min_ticks: int = 2
    spread_max_ticks: int = 4


def generate_microstructure_stream(cfg: MicrostructureConfig) -> list[TickMsg]:
    """Generate realistic tick-by-tick HFT microstructure stream with:
    - Mean-reverting benign noise flow (where passive market makers capture spread + rebate)
    - Informed toxic directional sweeps preceded by measurable OFI / book-thinning bursts
      `cfg.precursor_to_sweep_ns` before the sweep clears the book (rewarding low-latency FPGA cancels!)
    """
    rng = random.Random(cfg.seed)
    ticks: list[TickMsg] = []
    ts = 1_000_000_000
    seq = 1
    mid = cfg.initial_mid_ticks
    half_sp = max(1, cfg.spread_min_ticks // 2)
    bid_qty = 25
    ask_qty = 25

    def _emit_l1(t_ns: int, bpx: int, apx: int, bq: int, aq: int) -> None:
        nonlocal seq
        ticks.append(
            TickMsg(
                ts_ns=t_ns,
                seq_num=seq,
                symbol_id=cfg.symbol_id,
                msg_type=MSG_BOOK_SNAPSHOT_L1,
                side=SIDE_BID,
                level_idx=0,
                venue_id=cfg.venue_id,
                bid_px=max(10, bpx),
                ask_px=max(bpx + 1, apx),
                bid_qty=max(1, bq),
                ask_qty=max(1, aq),
            )
        )
        seq += 1

    def _emit_trade(t_ns: int, side: int, px: int, qty: int) -> None:
        nonlocal seq
        ticks.append(
            TickMsg(
                ts_ns=t_ns,
                seq_num=seq,
                symbol_id=cfg.symbol_id,
                msg_type=MSG_TRADE,
                side=side,
                level_idx=0,
                venue_id=cfg.venue_id,
                bid_px=max(10, px),
                bid_qty=max(1, qty),
            )
        )
        seq += 1

    # Initial book snapshot
    _emit_l1(ts, mid - half_sp, mid + half_sp, bid_qty, ask_qty)

    while len(ticks) < cfg.num_events:
        # Gentle mean reversion around initial_mid_ticks so price stays realistic
        reversion = -1 if mid > cfg.initial_mid_ticks + 15 else (1 if mid < cfg.initial_mid_ticks - 15 else 0)

        if rng.random() < cfg.toxic_sweep_prob:
            # --- Informed Toxic Sweep Episode ---
            # Direction: +1 (informed buyer sweeps asks upward) or -1 (informed seller sweeps bids downward)
            direction = 1 if (rng.random() + 0.15 * reversion) >= 0.5 else -1
            jump_ticks = rng.randint(4, 7)

            # 1) Precursor signal: aggressive book stacking on informed side + thinning on victim side
            ts += rng.randint(1500, cfg.normal_gap_ns)
            if direction > 0:
                bid_qty = rng.randint(75, 115)
                ask_qty = rng.randint(2, 6)
            else:
                bid_qty = rng.randint(2, 6)
                ask_qty = rng.randint(75, 115)
            _emit_l1(ts, mid - half_sp, mid + half_sp, bid_qty, ask_qty)

            # 2) Sweeping informed market trade hits `precursor_to_sweep_ns` later!
            #    A fast FPGA cancels inside this window; a slow CPU gets picked off on stale quote!
            ts += cfg.precursor_to_sweep_ns
            sweep_side = SIDE_BID if direction > 0 else SIDE_ASK
            sweep_px = (mid + half_sp) if direction > 0 else (mid - half_sp)
            _emit_trade(ts, sweep_side, sweep_px, rng.randint(35, 65))

            # 3) Immediate post-sweep permanent price impact (adverse selection realized!)
            ts += 80
            mid += direction * jump_ticks
            bid_qty = rng.randint(20, 40)
            ask_qty = rng.randint(20, 40)
            _emit_l1(ts, mid - half_sp, mid + half_sp, bid_qty, ask_qty)

            # 4) Calm down with a few balanced ticks so OFI EMA decays back to normal
            for _ in range(4):
                if len(ticks) >= cfg.num_events:
                    break
                ts += cfg.normal_gap_ns
                bid_qty = rng.randint(20, 35)
                ask_qty = rng.randint(20, 35)
                _emit_l1(ts, mid - half_sp, mid + half_sp, bid_qty, ask_qty)
            continue

        # --- Benign Noise Flow Episode ---
        ts += rng.randint(cfg.normal_gap_ns // 2, cfg.normal_gap_ns * 2)
        if rng.random() < cfg.noise_trade_prob:
            # Small uninformed two-sided noise trade that gives passive makers spread profit
            trade_side = SIDE_BID if rng.random() < 0.5 else SIDE_ASK
            tpx = (mid + half_sp) if trade_side == SIDE_BID else (mid - half_sp)
            _emit_trade(ts, trade_side, tpx, rng.randint(2, 9))
        else:
            # Mild quote refresh with small random walk + mean reversion
            step = rng.choices([-1, 0, 1], weights=[0.18 - 0.05 * reversion, 0.64, 0.18 + 0.05 * reversion])[0]
            mid = max(500, mid + step)
            spread = rng.randint(cfg.spread_min_ticks, cfg.spread_max_ticks)
            half_sp = max(1, spread // 2)
            bid_qty = rng.randint(18, 38)
            ask_qty = rng.randint(18, 38)
            _emit_l1(ts, mid - half_sp, mid + half_sp, bid_qty, ask_qty)

    return ticks[: cfg.num_events]


def generate_dataset_splits(
    *,
    base_seed: int = 20261221,
    train_events: int = 2000,
    val_events: int = 2000,
    heldout_events: int = 3000,
    precursor_to_sweep_ns: int = 350,
) -> dict[str, list[TickMsg]]:
    """Generate distinct Train / Val / Sealed-Heldout regimes with different seeds & volatility."""
    return {
        "train": generate_microstructure_stream(
            MicrostructureConfig(
                num_events=train_events,
                seed=base_seed,
                initial_mid_ticks=10_000,
                toxic_sweep_prob=0.05,
                precursor_to_sweep_ns=precursor_to_sweep_ns,
            )
        ),
        "val": generate_microstructure_stream(
            MicrostructureConfig(
                num_events=val_events,
                seed=base_seed + 101,
                initial_mid_ticks=12_500,
                toxic_sweep_prob=0.06,
                precursor_to_sweep_ns=precursor_to_sweep_ns,
            )
        ),
        "sealed_heldout": generate_microstructure_stream(
            MicrostructureConfig(
                num_events=heldout_events,
                seed=base_seed + 9999,
                initial_mid_ticks=15_000,
                toxic_sweep_prob=0.075,  # Slightly harsher out-of-sample toxic regime!
                precursor_to_sweep_ns=precursor_to_sweep_ns,
            )
        ),
    }
