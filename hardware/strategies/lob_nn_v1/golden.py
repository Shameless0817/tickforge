"""Bit-accurate fixed-point Golden Model matching lob_nn_v1/rtl/strategy_core.sv."""

from __future__ import annotations

from dataclasses import dataclass

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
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


def _clamp(val: int, lo: int, hi: int) -> int:
    return lo if val < lo else (hi if val > hi else val)


def _relu(val: int) -> int:
    return 0 if val < 0 else val


@dataclass(frozen=True)
class LobNnParams:
    base_quote_qty: int = 6
    backoff_ticks: int = 8
    toxic_neuron_thresh: int = 24


class LobNnV1Golden:
    """Exact bit-accurate fixed-point reference of hardware/strategies/lob_nn_v1/rtl/strategy_core.sv."""

    def __init__(self, params: LobNnParams | None = None) -> None:
        self.p = params or LobNnParams()
        self.reset()

    def reset(self) -> None:
        self.bid_px = 0
        self.ask_px = 0
        self.bid_qty = 0
        self.ask_qty = 0
        self.prev_mid = 0
        self.book_valid = False
        self.inventory = 0

    def on_tick(self, tick: TickMsg) -> OrderMsg | None:
        p = self.p
        next_bpx = self.bid_px
        next_apx = self.ask_px
        next_bqty = self.bid_qty
        next_aqty = self.ask_qty
        next_valid = self.book_valid
        eval_q = False
        ofi_inst = 0
        trade_imp = 0
        inv_snap = self.inventory

        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and tick.bid_px > 0 and tick.ask_px > tick.bid_px:
            next_bpx = tick.bid_px
            next_apx = tick.ask_px
            next_bqty = tick.bid_qty
            next_aqty = tick.ask_qty
            next_valid = True
            eval_q = True
            if self.book_valid:
                db = (
                    _i32(tick.bid_qty)
                    if tick.bid_px > self.bid_px
                    else (_i32(tick.bid_qty - self.bid_qty) if tick.bid_px == self.bid_px else _i32(-self.bid_qty))
                )
                da = (
                    _i32(tick.ask_qty)
                    if tick.ask_px < self.ask_px
                    else (_i32(tick.ask_qty - self.ask_qty) if tick.ask_px == self.ask_px else _i32(-self.ask_qty))
                )
                ofi_inst = _i32(db - da)
        elif tick.msg_type == MSG_BOOK_DELTA and (tick.level_idx & 0x3) == 0:
            if tick.side == SIDE_BID:
                next_bpx = tick.bid_px
                next_bqty = tick.bid_qty
                if self.book_valid:
                    ofi_inst = (
                        _i32(tick.bid_qty)
                        if tick.bid_px > self.bid_px
                        else (_i32(tick.bid_qty - self.bid_qty) if tick.bid_px == self.bid_px else _i32(-self.bid_qty))
                    )
            else:
                next_apx = tick.bid_px
                next_aqty = tick.bid_qty
                if self.book_valid:
                    da = (
                        _i32(tick.bid_qty)
                        if tick.bid_px < self.ask_px
                        else (_i32(tick.bid_qty - self.ask_qty) if tick.bid_px == self.ask_px else _i32(-self.ask_qty))
                    )
                    ofi_inst = _i32(-da)
            if next_valid and next_bpx > 0 and next_apx > next_bpx:
                eval_q = True
        elif tick.msg_type == MSG_TRADE:
            trade_imp = _i32(tick.bid_qty) if tick.side == SIDE_BID else _i32(-tick.bid_qty)
            ofi_inst = trade_imp
            if self.book_valid and self.bid_px > 0 and self.ask_px > self.bid_px:
                eval_q = True

        mid_px = (next_bpx + next_apx) >> 1
        spread = (next_apx - next_bpx) if next_apx > next_bpx else 0
        mom = _i32(mid_px - self.prev_mid) if (self.book_valid and self.prev_mid > 0) else 0

        f0 = _clamp(_i32(next_bqty - next_aqty) >> 2, -64, 63)
        f1 = _clamp(ofi_inst >> 2, -64, 63)
        f2 = _clamp(_i32(mom << 3), -64, 63)
        f3 = _clamp(_i32(spread << 2), 0, 63)
        f4 = _clamp(trade_imp >> 1, -64, 63)
        f5 = _clamp(_i32(inv_snap << 1), -64, 63)

        # Commit Stage 1 sequential state
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and tick.bid_px > 0 and tick.ask_px > tick.bid_px:
            self.bid_px = tick.bid_px
            self.ask_px = tick.ask_px
            self.bid_qty = tick.bid_qty
            self.ask_qty = tick.ask_qty
            self.prev_mid = mid_px
            self.book_valid = True
        elif tick.msg_type == MSG_BOOK_DELTA and (tick.level_idx & 0x3) == 0:
            if tick.side == SIDE_BID:
                self.bid_px = tick.bid_px
                self.bid_qty = tick.bid_qty
            else:
                self.ask_px = tick.bid_px
                self.ask_qty = tick.bid_qty
            if next_valid:
                self.prev_mid = mid_px
        elif tick.msg_type == MSG_FILL_REPORT:
            if tick.side == SIDE_BID:
                self.inventory = _i32(self.inventory + tick.bid_qty)
            else:
                self.inventory = _i32(self.inventory - tick.bid_qty)

        if not eval_q:
            return None

        # Stage 2: Layer 1 (6 -> 8 ReLU)
        a0, a1, a2 = abs(f0), abs(f1), abs(f2)
        h0 = _relu((f0 << 1) + (f1 << 1) + f4 - 16)
        h1 = _relu(-(f0 << 1) - (f1 << 1) - f4 - 16)
        h2 = _relu((f0 << 1) + f2 + f4 - 8)
        h3 = _relu(-(f0 << 1) - f2 - f4 - 8)
        h4 = _relu((f5 << 1) + f1 - 4)
        h5 = _relu(-(f5 << 1) - f1 - 4)
        h6 = _relu(f3 - a1 + 12)
        h7 = _relu((a0 << 1) + (a1 << 1) + a2 - 48)

        # Stage 3: Layer 2 (8 -> 3 Logits) + Asymmetric Policy Head
        logit_up = 2 * h0 + 2 * h2 - h4 + h5
        logit_dn = 2 * h1 + 2 * h3 + h4 - h5
        logit_fl = 2 * h6 - 2 * h7 + 16

        toxic_fire = h7 >= p.toxic_neuron_thresh
        pred_up = (logit_up > logit_fl) and (logit_up >= logit_dn)
        pred_dn = (logit_dn > logit_fl) and (logit_dn > logit_up)

        if toxic_fire:
            return OrderMsg(
                ts_ns=tick.ts_ns,
                seq_num=tick.seq_num,
                symbol_id=tick.symbol_id,
                action=ACT_CANCEL_ALL,
            )

        retreat_bid = pred_dn or (inv_snap >= 2)
        retreat_ask = pred_up or (inv_snap <= -2)

        q_bpx = (next_bpx - p.backoff_ticks if next_bpx > p.backoff_ticks else 1) if retreat_bid else next_bpx
        q_apx = (
            (next_apx + p.backoff_ticks if next_apx <= 0xFFFFFFFF - p.backoff_ticks else 0xFFFFFFFF)
            if retreat_ask
            else next_apx
        )
        q_bqty = 1 if (inv_snap > 0 or retreat_bid) else p.base_quote_qty
        q_aqty = 1 if (inv_snap < 0 or retreat_ask) else p.base_quote_qty

        return OrderMsg(
            ts_ns=tick.ts_ns,
            seq_num=tick.seq_num,
            symbol_id=tick.symbol_id,
            action=ACT_QUOTE_BOTH,
            bid_px=q_bpx,
            ask_px=q_apx,
            bid_qty=q_bqty,
            ask_qty=q_aqty,
        )
