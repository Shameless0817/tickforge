"""Bit-accurate fixed-point Golden Model matching ofi_mm_v1_fast/rtl/strategy_core.sv."""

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
class OfiMmV1Params:
    ofi_shift: int = 4
    max_skew_ticks: int = 3
    inv_gamma_shift: int = 2
    base_half_spread: int = 1
    min_spread_ticks: int = 1
    base_quote_qty: int = 4
    inst_ofi_toxic_thresh: int = 50
    ema_ofi_toxic_thresh: int = 55
    book_ratio_shift: int = 2
    cooldown_ticks: int = 3
    soft_pos_limit: int = 24


class OfiMmV1FastGolden:
    """Exact bit-accurate reference of hardware/strategies/ofi_mm_v1_fast/rtl/strategy_core.sv."""

    def __init__(self, params: OfiMmV1Params | None = None) -> None:
        self.p = params or OfiMmV1Params()
        self.reset()

    def reset(self) -> None:
        self.lob_bid_px = [0, 0, 0, 0]
        self.lob_bid_qty = [0, 0, 0, 0]
        self.lob_ask_px = [0, 0, 0, 0]
        self.lob_ask_qty = [0, 0, 0, 0]
        self.book_valid = False
        self.prev_mid = 0
        self.vol_ema = 0
        self.cooldown = 0
        self.inventory = 0
        self.ofi_ema = 0

    def on_tick(self, tick: TickMsg) -> OrderMsg | None:
        p = self.p
        eval_quote = False
        ofi_inst = 0
        ofi_ema_next = self.ofi_ema
        best_bid = self.lob_bid_px[0]
        best_ask = self.lob_ask_px[0]
        best_bqty = self.lob_bid_qty[0]
        best_aqty = self.lob_ask_qty[0]
        next_book_valid = self.book_valid
        inv_snap = self.inventory

        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1:
            if tick.bid_px > 0 and tick.ask_px > tick.bid_px:
                best_bid = tick.bid_px
                best_ask = tick.ask_px
                best_bqty = tick.bid_qty
                best_aqty = tick.ask_qty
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
                    ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 2) + ofi_inst)
                else:
                    ofi_ema_next = 0
        elif tick.msg_type == MSG_BOOK_DELTA:
            lvl = tick.level_idx & 0x3
            if lvl == 0:
                if tick.side == SIDE_BID:
                    best_bid = tick.bid_px
                    best_bqty = tick.bid_qty
                    if self.book_valid:
                        if tick.bid_px > self.lob_bid_px[0]:
                            delta_bid = _i32(tick.bid_qty)
                        elif tick.bid_px == self.lob_bid_px[0]:
                            delta_bid = _i32(tick.bid_qty - self.lob_bid_qty[0])
                        else:
                            delta_bid = _i32(-self.lob_bid_qty[0])
                        ofi_inst = delta_bid
                        ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 2) + ofi_inst)
                else:
                    best_ask = tick.bid_px
                    best_aqty = tick.bid_qty
                    if self.book_valid:
                        if tick.bid_px < self.lob_ask_px[0]:
                            delta_ask = _i32(tick.bid_qty)
                        elif tick.bid_px == self.lob_ask_px[0]:
                            delta_ask = _i32(tick.bid_qty - self.lob_ask_qty[0])
                        else:
                            delta_ask = _i32(-self.lob_ask_qty[0])
                        ofi_inst = _i32(-delta_ask)
                        ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 2) + ofi_inst)
                if next_book_valid and best_bid > 0 and best_ask > best_bid:
                    eval_quote = True
            else:
                if self.book_valid:
                    if tick.side == SIDE_BID:
                        ofi_inst = _i32(tick.bid_qty - self.lob_bid_qty[lvl]) >> 2
                    else:
                        ofi_inst = _i32(-(tick.bid_qty - self.lob_ask_qty[lvl])) >> 2
                    ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 2) + ofi_inst)
        elif tick.msg_type == MSG_TRADE:
            ofi_inst = _i32(tick.bid_qty) if tick.side == SIDE_BID else _i32(-tick.bid_qty)
            ofi_ema_next = _i32(self.ofi_ema - (self.ofi_ema >> 2) + ofi_inst)
            if self.book_valid and self.lob_bid_px[0] > 0 and self.lob_ask_px[0] > self.lob_bid_px[0]:
                eval_quote = True

        # Mid, spread, volatility EMA
        mid_px = (best_bid + best_ask) >> 1
        spread = (best_ask - best_bid) if best_ask > best_bid else 0
        if self.book_valid and self.prev_mid > 0:
            mid_diff = abs(mid_px - self.prev_mid)
            vol_ema_next = (self.vol_ema - (self.vol_ema >> 3) + (mid_diff << 2)) & 0xFFFFFFFF
        else:
            vol_ema_next = self.vol_ema

        abs_inst = -ofi_inst if ofi_inst < 0 else ofi_inst
        abs_ema = -ofi_ema_next if ofi_ema_next < 0 else ofi_ema_next
        ratio_toxic = (
            (best_bqty >= ((best_aqty << p.book_ratio_shift) & 0xFFFFFFFF) and best_bqty >= 30)
            or (best_aqty >= ((best_bqty << p.book_ratio_shift) & 0xFFFFFFFF) and best_aqty >= 30)
        )
        raw_toxic = (
            ratio_toxic
            or abs_inst >= p.inst_ofi_toxic_thresh
            or abs_ema >= p.ema_ofi_toxic_thresh
        )
        in_cooldown = self.cooldown != 0
        if raw_toxic:
            next_cooldown = p.cooldown_ticks & 0xF
        elif eval_quote and self.cooldown != 0:
            next_cooldown = (self.cooldown - 1) & 0xF
        else:
            next_cooldown = self.cooldown

        # Commit sequential state matching always_ff edge
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1:
            if tick.bid_px > 0 and tick.ask_px > tick.bid_px:
                self.lob_bid_px[0] = tick.bid_px
                self.lob_bid_qty[0] = tick.bid_qty
                self.lob_ask_px[0] = tick.ask_px
                self.lob_ask_qty[0] = tick.ask_qty
                self.book_valid = True
                self.prev_mid = mid_px
                self.vol_ema = vol_ema_next
        elif tick.msg_type == MSG_BOOK_DELTA:
            lvl = tick.level_idx & 0x3
            if tick.side == SIDE_BID:
                self.lob_bid_px[lvl] = tick.bid_px
                self.lob_bid_qty[lvl] = tick.bid_qty
            else:
                self.lob_ask_px[lvl] = tick.bid_px
                self.lob_ask_qty[lvl] = tick.bid_qty
            if lvl == 0 and next_book_valid:
                self.prev_mid = mid_px
                self.vol_ema = vol_ema_next
        elif tick.msg_type == MSG_FILL_REPORT:
            if tick.side == SIDE_BID:
                self.inventory = _i32(self.inventory + tick.bid_qty)
            else:
                self.inventory = _i32(self.inventory - tick.bid_qty)

        self.ofi_ema = ofi_ema_next
        self.cooldown = next_cooldown

        if not eval_quote:
            return None

        if raw_toxic or in_cooldown:
            return OrderMsg(
                ts_ns=tick.ts_ns,
                seq_num=tick.seq_num,
                symbol_id=tick.symbol_id,
                action=ACT_CANCEL_ALL,
            )

        if spread < p.min_spread_ticks:
            return None

        raw_alpha = ofi_ema_next >> p.ofi_shift
        if raw_alpha > p.max_skew_ticks:
            alpha_skew = p.max_skew_ticks
        elif raw_alpha < -p.max_skew_ticks:
            alpha_skew = -p.max_skew_ticks
        else:
            alpha_skew = raw_alpha

        inv_skew = inv_snap >> p.inv_gamma_shift
        fair_px = _i32(mid_px + alpha_skew - inv_skew)
        vol_add = 2 if (vol_ema_next >> 4) > 2 else (vol_ema_next >> 4)
        dyn_half_sp = p.base_half_spread + vol_add

        cand_bid = _i32(fair_px - dyn_half_sp)
        cand_ask = _i32(fair_px + dyn_half_sp)
        clamped_bid = best_bid if cand_bid > best_bid else cand_bid
        clamped_ask = best_ask if cand_ask < best_ask else cand_ask
        if clamped_bid < 1:
            clamped_bid = 1
        if clamped_ask <= clamped_bid:
            clamped_ask = clamped_bid + 1

        allow_bid = (inv_snap + p.base_quote_qty) <= p.soft_pos_limit
        allow_ask = (inv_snap - p.base_quote_qty) >= -p.soft_pos_limit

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
