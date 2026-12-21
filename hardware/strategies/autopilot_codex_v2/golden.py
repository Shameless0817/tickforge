"""Bit-exact reference for the registered L1 market maker."""

from __future__ import annotations

from dataclasses import dataclass

from tickforge.protocol.wire import (
    ACT_QUOTE_BOTH,
    MSG_BOOK_DELTA,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    MSG_TRADE,
    SIDE_BID,
    OrderMsg,
    TickMsg,
)


def _i32(val: int) -> int:
    val &= 0xFFFFFFFF
    return val - 0x100000000 if val & 0x80000000 else val


@dataclass(frozen=True)
class OfiMmParams:
    base_quote_qty: int = 8
    backoff_ticks: int = 8


class OfiMmV0Golden:
    def __init__(self, params: OfiMmParams | None = None) -> None:
        self.p = params or OfiMmParams()
        self.reset()

    def reset(self) -> None:
        self.bid = self.ask = self.inventory = 0
        self.bqty = self.aqty = 0
        self.initialized = False

    def on_tick(self, tick: TickMsg) -> OrderMsg | None:
        if tick.msg_type == MSG_FILL_REPORT:
            change = tick.bid_qty if tick.side == SIDE_BID else -tick.bid_qty
            self.inventory = _i32(self.inventory + change)
            return None
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1:
            if not 0 < tick.bid_px < tick.ask_px:
                return None
            self.bid, self.ask = tick.bid_px, tick.ask_px
            self.bqty, self.aqty = tick.bid_qty, tick.ask_qty
            self.initialized = True
        elif tick.msg_type == MSG_BOOK_DELTA and (tick.level_idx & 3) == 0:
            if tick.side == SIDE_BID:
                self.bid, self.bqty = tick.bid_px, tick.bid_qty
            else:
                self.ask, self.aqty = tick.bid_px, tick.bid_qty
        elif tick.msg_type != MSG_TRADE:
            return None

        if not self.initialized or not 0 < self.bid < self.ask:
            return None
        bid, ask = self.bid, self.ask
        base_size = self.p.base_quote_qty
        if 0 < abs(self.inventory) <= 3:
            base_size = 5
        if self.inventory >= 2 or self.bqty <= (self.aqty >> 1):
            bid = max(1, bid - self.p.backoff_ticks)
        if self.inventory <= -2 or self.aqty <= (self.bqty >> 1):
            ask = min(0xFFFFFFFF, ask + self.p.backoff_ticks)
        return OrderMsg(
            ts_ns=tick.ts_ns,
            seq_num=tick.seq_num,
            symbol_id=tick.symbol_id,
            action=ACT_QUOTE_BOTH,
            bid_px=bid,
            ask_px=ask,
            bid_qty=1 if self.inventory > 0 else base_size,
            ask_qty=1 if self.inventory < 0 else base_size,
        )
