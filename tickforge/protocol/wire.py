"""Exact 256-bit (32-byte) little-endian wire codec shared by the v1 and v2 shells."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

# TickMsg.msg_type constants
MSG_NOP = 0
MSG_BOOK_SNAPSHOT_L1 = 1
MSG_BOOK_DELTA = 2
MSG_TRADE = 3
MSG_FILL_REPORT = 4
MSG_ORDER_DONE = 6  # v2: non-fill retirement of bid_qty lots on side

# Side constants
SIDE_BID = 0
SIDE_ASK = 1

# Venue ID constants (4-bit)
VENUE_SIM = 0
VENUE_BINANCE = 1
VENUE_OKX = 2
VENUE_NASDAQ_ITCH = 3
VENUE_FI2010 = 4

# OrderMsg.action constants
ACT_NO_ACTION = 0
ACT_NEW_BID = 1
ACT_NEW_ASK = 2
ACT_CANCEL_ALL = 3
ACT_QUOTE_BOTH = 4

# HardRiskGuard risk_flags bitmasks
RISK_KILL_SWITCH = 1 << 0
RISK_MAX_QTY = 1 << 1
RISK_MAX_POS = 1 << 2
RISK_PRICE_COLLAR = 1 << 3
RISK_RATE_LIMIT = 1 << 4
RISK_SELF_CROSS = 1 << 5
RISK_LOSS_LIMIT = 1 << 6
RISK_FEED_FAULT = 1 << 7

_TICK_STRUCT = struct.Struct("<QIHBBIIII")
_ORDER_STRUCT = struct.Struct("<QIHBBIIII")


def encode_fill_fee(cost_tick_lots: int) -> int:
    """Encode a v2 total fill cost (gateway rounds toward +infinity) in ask_px."""
    if type(cost_tick_lots) is not int or not -(1 << 31) <= cost_tick_lots < (1 << 31):
        raise ValueError("fill cost must be a signed 32-bit integer in whole tick-lots")
    return cost_tick_lots & 0xFFFFFFFF


def decode_fill_fee(ask_px: int) -> int:
    """Interpret a FILL_REPORT's raw ask_px as two's complement; rebates are negative."""
    word = ask_px & 0xFFFFFFFF
    return word - (1 << 32) if word & (1 << 31) else word


def decode_risk_flags(flags: int) -> list[str]:
    names: list[str] = []
    if flags & RISK_KILL_SWITCH:
        names.append("KILL_SWITCH_ACTIVE")
    if flags & RISK_MAX_QTY:
        names.append("MAX_ORDER_QTY_VIOLATION")
    if flags & RISK_MAX_POS:
        names.append("MAX_POS_VIOLATION")
    if flags & RISK_PRICE_COLLAR:
        names.append("PRICE_COLLAR_VIOLATION")
    if flags & RISK_RATE_LIMIT:
        names.append("RATE_LIMIT_VIOLATION")
    if flags & RISK_SELF_CROSS:
        names.append("SELF_CROSS_VIOLATION")
    if flags & RISK_LOSS_LIMIT:
        names.append("LOSS_LIMIT")
    if flags & RISK_FEED_FAULT:
        names.append("FEED_FAULT")
    return names


@dataclass(frozen=True)
class TickMsg:
    """Canonical 256-bit inbound tick/fill message matching tickforge_wire_pkg.sv bit-for-bit."""

    ts_ns: int
    seq_num: int
    symbol_id: int
    msg_type: int
    side: int = SIDE_BID
    level_idx: int = 0
    venue_id: int = VENUE_SIM
    bid_px: int = 0
    ask_px: int = 0
    bid_qty: int = 0
    ask_qty: int = 0

    @property
    def fill_fee_ticks(self) -> int:
        """V2 fee in tick-lots for this whole fill, zero on all other messages."""
        return decode_fill_fee(self.ask_px) if self.msg_type == MSG_FILL_REPORT else 0

    def pack(self) -> bytes:
        meta = (
            (self.side & 0x3)
            | ((self.level_idx & 0x3) << 2)
            | ((self.venue_id & 0xF) << 4)
        )
        return _TICK_STRUCT.pack(
            self.ts_ns & 0xFFFFFFFFFFFFFFFF,
            self.seq_num & 0xFFFFFFFF,
            self.symbol_id & 0xFFFF,
            self.msg_type & 0xFF,
            meta & 0xFF,
            self.bid_px & 0xFFFFFFFF,
            self.ask_px & 0xFFFFFFFF,
            self.bid_qty & 0xFFFFFFFF,
            self.ask_qty & 0xFFFFFFFF,
        )

    @classmethod
    def unpack(cls, raw: bytes) -> "TickMsg":
        if len(raw) != 32:
            raise ValueError(f"TickMsg must be 32 bytes, got {len(raw)}")
        ts_ns, seq, sym, mtype, meta, bpx, apx, bqty, aqty = _TICK_STRUCT.unpack(raw)
        return cls(
            ts_ns=ts_ns,
            seq_num=seq,
            symbol_id=sym,
            msg_type=mtype,
            side=meta & 0x3,
            level_idx=(meta >> 2) & 0x3,
            venue_id=(meta >> 4) & 0xF,
            bid_px=bpx,
            ask_px=apx,
            bid_qty=bqty,
            ask_qty=aqty,
        )


@dataclass(frozen=True)
class OrderMsg:
    """Canonical 256-bit outbound risk-checked order matching tickforge_wire_pkg.sv bit-for-bit."""

    ts_ns: int
    seq_num: int
    symbol_id: int
    action: int
    risk_flags: int = 0
    bid_px: int = 0
    ask_px: int = 0
    bid_qty: int = 0
    ask_qty: int = 0

    def pack(self) -> bytes:
        return _ORDER_STRUCT.pack(
            self.ts_ns & 0xFFFFFFFFFFFFFFFF,
            self.seq_num & 0xFFFFFFFF,
            self.symbol_id & 0xFFFF,
            self.action & 0xFF,
            self.risk_flags & 0xFF,
            self.bid_px & 0xFFFFFFFF,
            self.ask_px & 0xFFFFFFFF,
            self.bid_qty & 0xFFFFFFFF,
            self.ask_qty & 0xFFFFFFFF,
        )

    @classmethod
    def unpack(cls, raw: bytes) -> "OrderMsg":
        if len(raw) != 32:
            raise ValueError(f"OrderMsg must be 32 bytes, got {len(raw)}")
        ts_ns, seq, sym, action, flags, bpx, apx, bqty, aqty = _ORDER_STRUCT.unpack(raw)
        return cls(
            ts_ns=ts_ns,
            seq_num=seq,
            symbol_id=sym,
            action=action,
            risk_flags=flags,
            bid_px=bpx,
            ask_px=apx,
            bid_qty=bqty,
            ask_qty=aqty,
        )


def write_ticks_bin(path: Path, ticks: Iterable[TickMsg]) -> int:
    items = list(ticks)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.write(struct.pack("<I", len(items)))
        for t in items:
            f.write(t.pack())
    return len(items)


def read_ticks_bin(path: Path) -> list[TickMsg]:
    data = path.read_bytes()
    if len(data) < 4:
        raise ValueError(f"truncated tick binary: {path}")
    (count,) = struct.unpack_from("<I", data, 0)
    expected = 4 + count * 32
    if len(data) != expected:
        raise ValueError(f"tick binary size mismatch: expected {expected}, got {len(data)}")
    return [TickMsg.unpack(data[4 + i * 32 : 4 + (i + 1) * 32]) for i in range(count)]


def write_orders_bin(path: Path, orders: Iterable[OrderMsg]) -> int:
    items = list(orders)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.write(struct.pack("<I", len(items)))
        for o in items:
            f.write(o.pack())
    return len(items)


def read_orders_bin(path: Path) -> list[OrderMsg]:
    data = path.read_bytes()
    if len(data) < 4:
        raise ValueError(f"truncated order binary: {path}")
    (count,) = struct.unpack_from("<I", data, 0)
    expected = 4 + count * 32
    if len(data) != expected:
        raise ValueError(f"order binary size mismatch: expected {expected}, got {len(data)}")
    return [OrderMsg.unpack(data[4 + i * 32 : 4 + (i + 1) * 32]) for i in range(count)]
