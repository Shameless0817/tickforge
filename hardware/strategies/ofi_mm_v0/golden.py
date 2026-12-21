"""Bit-accurate fixed-point Golden Strategy Model matching ofi_mm_v0/rtl/strategy_core.sv."""

from __future__ import annotations

from dataclasses import dataclass

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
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
    ofi_shift: int = 4
    max_skew_ticks: int = 4
    inv_gamma_num: int = 1
    inv_gamma_shift: int = 4
    half_spread_ticks: int = 1
    min_spread_ticks: int = 1
    base_quote_qty: int = 5
    toxic_ofi_thresh: int = 65
    soft_pos_limit: int = 80


class OfiMmV0Golden:
    """Exact bit-accurate fixed-point reference of hardware/strategies/ofi_mm_v0/rtl/strategy_core.sv."""

    def __init__(self, params: OfiMmParams | None = None) -> None:
        self.p = params or OfiMmParams()
        self.reset()

    def reset(self) -> None:
        self.lob_bid_px = [0, 0, 0, 0]
        self.lob_bid_qty = [0, 0, 0, 0]
        self.lob_ask_px = [0, 0, 0, 0]
        self.lob_ask_qty = [0, 0, 0, 0]
        self.book_valid = False
        self.inventory = 0
        self.ofi_ema = 0

    def on_tick(self, tick: TickMsg) -> OrderMsg | None:
        p = self.p
        eval_quote = False
        ofi_ema_next = self.ofi_ema
        next_best_bid = self.lob_bid_px[0]
        next_best_ask = self.lob_ask_px[0]
        next_book_valid = self.book_valid
        inv_snapshot = self.inventory

        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1:
            if tick.bid_px > 0 and tick.ask_px > tick.bid_px:
                next_best_bid = tick.bid_px
                next_best_ask = tick.ask_px
                next_book_valid = True
                eval_quote = True
                if self.book_valid:
                    if tick.bid_px > self.lob_bid_px[0]:
                        delta_bid = _i32(tick.bid_qty)
                    elif tick.bid_px == self.lob_bid_px[0]:
                        delta_bid = _i32(tick.bid_qty - self.lob_bid_qty[0])
                    else:
                        delta_bid = _i32(-self.lob_bid_qty[0])

                    if tick.ask_px < self.lob_ask_px[0]:
                        delta_ask = _i32(tick.ask_qty)
                    elif tick.ask_px == self.lob_ask_px[0]:
                        delta_ask = _i32(tick.ask_qty - self.lob_ask_qty[0])
                    else:
                        delta_ask = _i32(-self.lob_ask_qty[0])

                    ofi_inst = _i32(delta_bid - delta_ask)
                    ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 3) + ofi_inst)
                else:
                    ofi_ema_next = 0

                self.lob_bid_px[0] = tick.bid_px
                self.lob_bid_qty[0] = tick.bid_qty
                self.lob_ask_px[0] = tick.ask_px
                self.lob_ask_qty[0] = tick.ask_qty
                self.book_valid = True

        elif tick.msg_type == MSG_BOOK_DELTA:
            lvl = tick.level_idx & 0x3
            if lvl == 0:
                if tick.side == SIDE_BID:
                    next_best_bid = tick.bid_px
                    if self.book_valid:
                        if tick.bid_px > self.lob_bid_px[0]:
                            delta_bid = _i32(tick.bid_qty)
                        elif tick.bid_px == self.lob_bid_px[0]:
                            delta_bid = _i32(tick.bid_qty - self.lob_bid_qty[0])
                        else:
                            delta_bid = _i32(-self.lob_bid_qty[0])
                        ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 3) + delta_bid)
                    self.lob_bid_px[0] = tick.bid_px
                    self.lob_bid_qty[0] = tick.bid_qty
                else:
                    next_best_ask = tick.bid_px
                    if self.book_valid:
                        if tick.bid_px < self.lob_ask_px[0]:
                            delta_ask = _i32(tick.bid_qty)
                        elif tick.bid_px == self.lob_ask_px[0]:
                            delta_ask = _i32(tick.bid_qty - self.lob_ask_qty[0])
                        else:
                            delta_ask = _i32(-self.lob_ask_qty[0])
                        ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 3) - delta_ask)
                    self.lob_ask_px[0] = tick.bid_px
                    self.lob_ask_qty[0] = tick.bid_qty

                if next_book_valid and next_best_bid > 0 and next_best_ask > next_best_bid:
                    eval_quote = True
            else:
                if self.book_valid:
                    if tick.side == SIDE_BID:
                        ofi_inst = _i32(tick.bid_qty - self.lob_bid_qty[lvl]) >> 2
                    else:
                        ofi_inst = _i32(-(tick.bid_qty - self.lob_ask_qty[lvl])) >> 2
                    ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 3) + ofi_inst)
                if tick.side == SIDE_BID:
                    self.lob_bid_px[lvl] = tick.bid_px
                    self.lob_bid_qty[lvl] = tick.bid_qty
                else:
                    self.lob_ask_px[lvl] = tick.bid_px
                    self.lob_ask_qty[lvl] = tick.bid_qty

        elif tick.msg_type == MSG_TRADE:
            ofi_inst = _i32(tick.bid_qty) if tick.side == SIDE_BID else _i32(-tick.bid_qty)
            ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 3) + ofi_inst)
            if self.book_valid and self.lob_bid_px[0] > 0 and self.lob_ask_px[0] > self.lob_bid_px[0]:
                eval_quote = True

        elif tick.msg_type == MSG_FILL_REPORT:
            if tick.side == SIDE_BID:
                self.inventory = _i32(self.inventory + tick.bid_qty)
            else:
                self.inventory = _i32(self.inventory - tick.bid_qty)

        self.ofi_ema = ofi_ema_next

        if not eval_quote:
            return None

        # Stage 2: Mid, spread, toxic check, reservation skew
        mid_px = (next_best_bid + next_best_ask) >> 1
        spread = next_best_ask - next_best_bid
        abs_ofi = -ofi_ema_next if ofi_ema_next < 0 else ofi_ema_next
        toxic = abs_ofi >= p.toxic_ofi_thresh

        raw_alpha = ofi_ema_next >> p.ofi_shift
        if raw_alpha > p.max_skew_ticks:
            alpha_skew = p.max_skew_ticks
        elif raw_alpha < -p.max_skew_ticks:
            alpha_skew = -p.max_skew_ticks
        else:
            alpha_skew = raw_alpha

        inv_skew = _i32(inv_snapshot * p.inv_gamma_num) >> p.inv_gamma_shift
        fair_px = _i32(mid_px + alpha_skew - inv_skew)

        # Stage 3: Passive maker quote clamping & soft position gating
        if toxic:
            return OrderMsg(
                ts_ns=tick.ts_ns,
                seq_num=tick.seq_num,
                symbol_id=tick.symbol_id,
                action=ACT_CANCEL_ALL,
            )

        if spread < p.min_spread_ticks:
            return None

        cand_bid = _i32(fair_px - p.half_spread_ticks)
        cand_ask = _i32(fair_px + p.half_spread_ticks)
        clamped_bid = next_best_bid if cand_bid > next_best_bid else cand_bid
        clamped_ask = next_best_ask if cand_ask < next_best_ask else cand_ask
        if clamped_bid < 1:
            clamped_bid = 1
        if clamped_ask <= clamped_bid:
            clamped_ask = clamped_bid + 1

        allow_bid = (inv_snapshot + p.base_quote_qty) <= p.soft_pos_limit
        allow_ask = (inv_snapshot - p.base_quote_qty) >= -p.soft_pos_limit

        if allow_bid and allow_ask:
            return OrderMsg(
                ts_ns=tick.ts_ns,
                seq_num=tick.seq_num,
                symbol_id=tick.symbol_id,
                action=ACT_QUOTE_BOTH,
                bid_px=clamped_bid,
                ask_px=clamped_ask,
                bid_qty=p.base_quote_qty,
                ask_qty=p.base_quote_qty,
            )
        if allow_bid:
            return OrderMsg(
                ts_ns=tick.ts_ns,
                seq_num=tick.seq_num,
                symbol_id=tick.symbol_id,
                action=ACT_NEW_BID,
                bid_px=clamped_bid,
                bid_qty=p.base_quote_qty,
            )
        if allow_ask:
            return OrderMsg(
                ts_ns=tick.ts_ns,
                seq_num=tick.seq_num,
                symbol_id=tick.symbol_id,
                action=ACT_NEW_ASK,
                ask_px=clamped_ask,
                ask_qty=p.base_quote_qty,
            )
        return OrderMsg(
            ts_ns=tick.ts_ns,
            seq_num=tick.seq_num,
            symbol_id=tick.symbol_id,
            action=ACT_CANCEL_ALL,
        )
