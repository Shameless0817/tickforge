"""Fixed-point reference for the L1 momentum core."""
from __future__ import annotations

from dataclasses import dataclass

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    SIDE_BID,
    OrderMsg,
    TickMsg,
)


def _i32(val: int) -> int:
    val &= 0xFFFFFFFF
    return val - 0x100000000 if val & 0x80000000 else val


@dataclass(frozen=True)
class OfiMmParams:
    base_quote_qty: int = 16
    soft_pos_limit: int = 16


class OfiMmV0Golden:
    def __init__(self, params: OfiMmParams | None = None) -> None:
        self.p = params or OfiMmParams()
        self.reset()

    def reset(self) -> None:
        self.pending = False
        self.active = False
        self.bid = 0
        self.score = 1
        self.inventory = 0

    def on_tick(self, tick: TickMsg) -> OrderMsg | None:
        if tick.msg_type == MSG_FILL_REPORT:
            change = tick.bid_qty if tick.side == SIDE_BID else -tick.bid_qty
            self.inventory = _i32(self.inventory + change)
            return None
        if tick.msg_type != MSG_BOOK_SNAPSHOT_L1 or not 0 < tick.bid_px < tick.ask_px:
            return None

        if self.bid and tick.bid_px != self.bid:
            step = 1 if tick.bid_px > self.bid else -1
            self.score = min(3, max(0, self.score + step))
        self.bid = tick.bid_px
        score = self.score
        self.active |= score != 1

        qty = self.p.base_quote_qty
        room = self.p.soft_pos_limit - qty
        fields = dict(ts_ns=tick.ts_ns, seq_num=tick.seq_num, symbol_id=tick.symbol_id)
        if score >= 2 and self.inventory <= room:
            self.pending = True
            return OrderMsg(**fields, action=ACT_NEW_BID, bid_px=tick.ask_px, bid_qty=qty)
        if self.active and score <= 1 and self.inventory >= -room:
            self.pending = True
            return OrderMsg(**fields, action=ACT_NEW_ASK, ask_px=tick.bid_px, ask_qty=qty)
        if self.pending:
            self.pending = False
            return OrderMsg(**fields, action=ACT_CANCEL_ALL)
        return None
