"""Latency-Aware Limit Order Book Exchange & Queue Priority Matching Simulator.

Directly injects physical FPGA Tick-to-Trade latency (T2T_ns = cycles * 1000 / Post-PnR Fmax)
into exchange order arrival timestamps, modeling:
- Price-time queue priority (faster reaction lands closer to front of queue)
- Race-to-cancel adverse selection (cancels arriving before an informed sweep save toxic fills)
- Maker rebates vs taker fees, inventory mark-to-market, Sharpe ratio & max drawdown
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
    ACT_NO_ACTION,
    ACT_QUOTE_BOTH,
    MSG_BOOK_DELTA,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    MSG_TRADE,
    SIDE_ASK,
    SIDE_BID,
    OrderMsg,
    TickMsg,
)
from tickforge.risk.guard import HardRiskGuard, RiskLimits


class StrategyProtocol(Protocol):
    def reset(self) -> None: ...
    def on_tick(self, tick: TickMsg) -> OrderMsg | None: ...


@dataclass(frozen=True)
class ExchangeSimConfig:
    compute_latency_ns: float = 16.0          # FPGA T2T_ns (e.g. 4 cycles @ 250 MHz = 16 ns)
    link_oneway_ns: float = 120.0             # Co-lo wire + PHY/MAC one-way propagation
    maker_rebate_ticks: float = 0.08          # Maker rebate per filled lot (in price ticks)
    taker_fee_ticks: float = 0.30             # Taker fee per filled lot (in price ticks)
    queue_competitor_latency_ns: float = 400.0
    adverse_horizon_events: int = 4           # Horizon to label post-fill adverse selection
    pnl_bucket_events: int = 50               # Bucket size for Sharpe computation

    @property
    def total_reaction_ns(self) -> int:
        return int(round(2.0 * self.link_oneway_ns + self.compute_latency_ns))


@dataclass
class _RestingOrder:
    price: int
    qty: int
    queue_ahead: int
    placed_ts_ns: int


@dataclass
class _FillRecord:
    event_idx: int
    side: int
    price: int
    qty: int
    mid_at_fill: float


@dataclass(frozen=True)
class ExchangeSimResult:
    compute_latency_ns: float
    total_reaction_ns: int
    events_processed: int
    orders_submitted: int
    risk_rejections: int
    maker_fills: int
    taker_fills: int
    total_volume: int
    toxic_fills: int
    toxic_fill_rate: float
    cancels_sent: int
    cancels_won: int
    cancels_lost: int
    cancel_win_rate: float
    final_inventory: int
    max_abs_inventory: int
    gross_trading_pnl_ticks: float
    fee_rebate_pnl_ticks: float
    net_pnl_ticks: float
    max_drawdown_ticks: float
    sharpe_ratio: float
    pnl_per_lot_ticks: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "compute_latency_ns": round(self.compute_latency_ns, 2),
            "total_reaction_ns": self.total_reaction_ns,
            "events_processed": self.events_processed,
            "orders_submitted": self.orders_submitted,
            "risk_rejections": self.risk_rejections,
            "maker_fills": self.maker_fills,
            "taker_fills": self.taker_fills,
            "total_volume": self.total_volume,
            "toxic_fills": self.toxic_fills,
            "toxic_fill_rate": round(self.toxic_fill_rate, 4),
            "cancels_sent": self.cancels_sent,
            "cancels_won": self.cancels_won,
            "cancels_lost": self.cancels_lost,
            "cancel_win_rate": round(self.cancel_win_rate, 4),
            "final_inventory": self.final_inventory,
            "max_abs_inventory": self.max_abs_inventory,
            "gross_trading_pnl_ticks": round(self.gross_trading_pnl_ticks, 3),
            "fee_rebate_pnl_ticks": round(self.fee_rebate_pnl_ticks, 3),
            "net_pnl_ticks": round(self.net_pnl_ticks, 3),
            "max_drawdown_ticks": round(self.max_drawdown_ticks, 3),
            "sharpe_ratio": round(self.sharpe_ratio, 3),
            "pnl_per_lot_ticks": round(self.pnl_per_lot_ticks, 4),
        }


@dataclass(frozen=True)
class LatencySweepPoint:
    label: str
    compute_latency_ns: float
    total_reaction_ns: int
    net_pnl_ticks: float
    sharpe_ratio: float
    toxic_fill_rate: float
    cancel_win_rate: float
    maker_fills: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "compute_latency_ns": round(self.compute_latency_ns, 2),
            "total_reaction_ns": self.total_reaction_ns,
            "net_pnl_ticks": round(self.net_pnl_ticks, 3),
            "sharpe_ratio": round(self.sharpe_ratio, 3),
            "toxic_fill_rate": round(self.toxic_fill_rate, 4),
            "cancel_win_rate": round(self.cancel_win_rate, 4),
            "maker_fills": self.maker_fills,
        }


def run_latency_aware_simulation(
    ticks: list[TickMsg],
    strategy: StrategyProtocol,
    *,
    sim_cfg: ExchangeSimConfig | None = None,
    risk_limits: RiskLimits | None = None,
) -> ExchangeSimResult:
    """Replay market ticks through Strategy + Frozen HardRiskGuard + Latency-Aware Matching Engine."""
    cfg = sim_cfg or ExchangeSimConfig()
    guard = HardRiskGuard(risk_limits or RiskLimits())
    strategy.reset()
    guard.reset()

    total_reaction_ns = cfg.total_reaction_ns
    fill_return_ns = int(round(cfg.link_oneway_ns))

    # Pending outbound orders arriving at exchange: (arrival_ts_ns, OrderMsg)
    pending_orders: deque[tuple[int, OrderMsg]] = deque()
    # Pending fill reports returning to FPGA: (rx_ts_ns, TickMsg)
    pending_fills: deque[tuple[int, TickMsg]] = deque()

    resting_bid: _RestingOrder | None = None
    resting_ask: _RestingOrder | None = None

    mkt_bid_px = 0
    mkt_ask_px = 0
    mkt_bid_qty = 0
    mkt_ask_qty = 0
    mkt_mid_history: list[float] = []

    cash_ticks = 0.0
    fee_rebate_ticks = 0.0
    inventory = 0
    max_abs_inv = 0

    orders_submitted = 0
    maker_fills = 0
    taker_fills = 0
    total_volume = 0
    cancels_sent = 0
    cancels_won = 0
    cancels_lost = 0
    fill_seq = 1_000_000_000
    fill_records: list[_FillRecord] = []

    equity_curve: list[float] = []
    peak_equity = 0.0
    max_drawdown = 0.0

    # Queue priority fraction based on reaction speed relative to competing market makers
    # Fast FPGA (256 ns vs 400 ns) -> ~0.12 ahead; Slow CPU (15,000 ns) -> ~0.88 ahead.
    ratio = total_reaction_ns / max(1.0, total_reaction_ns + cfg.queue_competitor_latency_ns)
    queue_ahead_frac = min(0.92, max(0.05, 0.05 + 0.90 * ratio))

    def _record_fill(ev_idx: int, t_ns: int, sym: int, side: int, px: int, qty: int, is_maker: bool) -> None:
        nonlocal cash_ticks, fee_rebate_ticks, inventory, max_abs_inv
        nonlocal maker_fills, taker_fills, total_volume, fill_seq
        if qty <= 0:
            return
        if side == SIDE_BID:
            cash_ticks -= float(px * qty)
            inventory += qty
        else:
            cash_ticks += float(px * qty)
            inventory -= qty
        max_abs_inv = max(max_abs_inv, abs(inventory))
        total_volume += qty
        if is_maker:
            maker_fills += 1
            fee_rebate_ticks += cfg.maker_rebate_ticks * qty
        else:
            taker_fills += 1
            fee_rebate_ticks -= cfg.taker_fee_ticks * qty

        mid_now = 0.5 * (mkt_bid_px + mkt_ask_px) if (mkt_bid_px > 0 and mkt_ask_px > 0) else float(px)
        fill_records.append(_FillRecord(ev_idx, side, px, qty, mid_now))

        fill_seq += 1
        pending_fills.append(
            (
                t_ns + fill_return_ns,
                TickMsg(
                    ts_ns=t_ns + fill_return_ns,
                    seq_num=fill_seq,
                    symbol_id=sym,
                    msg_type=MSG_FILL_REPORT,
                    side=side,
                    bid_px=px,
                    bid_qty=qty,
                ),
            )
        )

    def _place_bid(ev_idx: int, arr_ts: int, sym: int, px: int, qty: int, *, post_only: bool = False) -> None:
        nonlocal resting_bid
        if px <= 0 or qty <= 0:
            return
        # Aggressive cross: Post-Only (GTX/BOC) market-making quotes reject crossing leg; taker orders cross
        if mkt_ask_px > 0 and px >= mkt_ask_px:
            if post_only:
                return
            _record_fill(ev_idx, arr_ts, sym, SIDE_BID, mkt_ask_px, qty, is_maker=False)
            resting_bid = None
            return
        # Preserve queue priority if re-quoting identical price & qty
        if resting_bid is not None and resting_bid.price == px and resting_bid.qty == qty:
            return
        ahead = int(round((mkt_bid_qty if px == mkt_bid_px else 0) * queue_ahead_frac))
        resting_bid = _RestingOrder(price=px, qty=qty, queue_ahead=ahead, placed_ts_ns=arr_ts)

    def _place_ask(ev_idx: int, arr_ts: int, sym: int, px: int, qty: int, *, post_only: bool = False) -> None:
        nonlocal resting_ask
        if px <= 0 or qty <= 0:
            return
        if mkt_bid_px > 0 and px <= mkt_bid_px:
            if post_only:
                return
            _record_fill(ev_idx, arr_ts, sym, SIDE_ASK, mkt_bid_px, qty, is_maker=False)
            resting_ask = None
            return
        if resting_ask is not None and resting_ask.price == px and resting_ask.qty == qty:
            return
        ahead = int(round((mkt_ask_qty if px == mkt_ask_px else 0) * queue_ahead_frac))
        resting_ask = _RestingOrder(price=px, qty=qty, queue_ahead=ahead, placed_ts_ns=arr_ts)

    def _flush_pending_orders_up_to(ev_idx: int, t_now: int) -> bool:
        nonlocal resting_bid, resting_ask
        canceled_before_now = False
        while pending_orders and pending_orders[0][0] <= t_now:
            arr_ts, order = pending_orders.popleft()
            act = order.action
            if act == ACT_CANCEL_ALL:
                if resting_bid is not None or resting_ask is not None:
                    canceled_before_now = True
                resting_bid = None
                resting_ask = None
            elif act == ACT_QUOTE_BOTH:
                _place_bid(ev_idx, arr_ts, order.symbol_id, order.bid_px, order.bid_qty, post_only=True)
                _place_ask(ev_idx, arr_ts, order.symbol_id, order.ask_px, order.ask_qty, post_only=True)
            elif act == ACT_NEW_BID:
                _place_bid(ev_idx, arr_ts, order.symbol_id, order.bid_px, order.bid_qty, post_only=False)
                resting_ask = None
            elif act == ACT_NEW_ASK:
                _place_ask(ev_idx, arr_ts, order.symbol_id, order.ask_px, order.ask_qty, post_only=False)
                resting_bid = None
        return canceled_before_now

    def _deliver_pending_fills_up_to(t_now: int) -> None:
        while pending_fills and pending_fills[0][0] <= t_now:
            _, fmsg = pending_fills.popleft()
            guard.snoop_tick(fmsg)
            strategy.on_tick(fmsg)

    for ev_idx, tick in enumerate(ticks):
        t_mkt = tick.ts_ns

        # 1) Process all outbound FPGA orders that physically reached the exchange <= t_mkt
        had_cancel_in_time = _flush_pending_orders_up_to(ev_idx, t_mkt)

        # 2) Deliver any fill notifications that arrived back at FPGA <= t_mkt
        _deliver_pending_fills_up_to(t_mkt)

        # Check if a CANCEL_ALL is currently STILL IN FLIGHT (too slow!) when a trade/jump hits!
        cancel_still_inflight = any(o.action == ACT_CANCEL_ALL for _, o in pending_orders)

        # 3) Apply market event & match against our resting quotes
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and tick.bid_px > 0 and tick.ask_px > tick.bid_px:
            mkt_bid_px = tick.bid_px
            mkt_ask_px = tick.ask_px
            mkt_bid_qty = tick.bid_qty
            mkt_ask_qty = tick.ask_qty

            # Market moved through our stale resting quote!
            if resting_bid is not None and mkt_ask_px <= resting_bid.price:
                if cancel_still_inflight:
                    cancels_lost += 1
                _record_fill(ev_idx, t_mkt, tick.symbol_id, SIDE_BID, resting_bid.price, resting_bid.qty, is_maker=True)
                resting_bid = None
            if resting_ask is not None and mkt_bid_px >= resting_ask.price:
                if cancel_still_inflight:
                    cancels_lost += 1
                _record_fill(ev_idx, t_mkt, tick.symbol_id, SIDE_ASK, resting_ask.price, resting_ask.qty, is_maker=True)
                resting_ask = None

        elif tick.msg_type == MSG_BOOK_DELTA and tick.level_idx == 0:
            if tick.side == SIDE_BID and tick.bid_px > 0:
                mkt_bid_px = tick.bid_px
                mkt_bid_qty = tick.bid_qty
            elif tick.side == SIDE_ASK and tick.bid_px > 0:
                mkt_ask_px = tick.bid_px
                mkt_ask_qty = tick.bid_qty

        elif tick.msg_type == MSG_TRADE:
            t_px = tick.bid_px
            t_qty = tick.bid_qty
            if had_cancel_in_time and t_qty >= 20:
                cancels_won += 1

            # Seller aggressor (SIDE_ASK) hits resting bids
            if tick.side == SIDE_ASK and resting_bid is not None and resting_bid.price >= t_px:
                if cancel_still_inflight:
                    cancels_lost += 1
                if resting_bid.price > t_px:
                    fill_q = min(resting_bid.qty, t_qty)
                    _record_fill(ev_idx, t_mkt, tick.symbol_id, SIDE_BID, resting_bid.price, fill_q, is_maker=True)
                    resting_bid.qty -= fill_q
                else:
                    if t_qty > resting_bid.queue_ahead:
                        rem_vol = t_qty - resting_bid.queue_ahead
                        resting_bid.queue_ahead = 0
                        fill_q = min(resting_bid.qty, rem_vol)
                        _record_fill(ev_idx, t_mkt, tick.symbol_id, SIDE_BID, resting_bid.price, fill_q, is_maker=True)
                        resting_bid.qty -= fill_q
                    else:
                        resting_bid.queue_ahead -= t_qty
                if resting_bid.qty <= 0:
                    resting_bid = None

            # Buyer aggressor (SIDE_BID) lifts resting asks
            elif tick.side == SIDE_BID and resting_ask is not None and resting_ask.price <= t_px:
                if cancel_still_inflight:
                    cancels_lost += 1
                if resting_ask.price < t_px:
                    fill_q = min(resting_ask.qty, t_qty)
                    _record_fill(ev_idx, t_mkt, tick.symbol_id, SIDE_ASK, resting_ask.price, fill_q, is_maker=True)
                    resting_ask.qty -= fill_q
                else:
                    if t_qty > resting_ask.queue_ahead:
                        rem_vol = t_qty - resting_ask.queue_ahead
                        resting_ask.queue_ahead = 0
                        fill_q = min(resting_ask.qty, rem_vol)
                        _record_fill(ev_idx, t_mkt, tick.symbol_id, SIDE_ASK, resting_ask.price, fill_q, is_maker=True)
                        resting_ask.qty -= fill_q
                    else:
                        resting_ask.queue_ahead -= t_qty
                if resting_ask.qty <= 0:
                    resting_ask = None

        mid_now = 0.5 * (mkt_bid_px + mkt_ask_px) if (mkt_bid_px > 0 and mkt_ask_px > 0) else 0.0
        mkt_mid_history.append(mid_now)

        # 4) Run FPGA Strategy + Frozen HardRiskGuard on incoming tick
        guard.snoop_tick(tick)
        raw_order = strategy.on_tick(tick)
        if raw_order is not None:
            checked = guard.check_order(raw_order)
            if checked.action != ACT_NO_ACTION:
                orders_submitted += 1
                if checked.action == ACT_CANCEL_ALL:
                    cancels_sent += 1
                pending_orders.append((t_mkt + total_reaction_ns, checked))

        # 5) Track mark-to-market equity & drawdown
        if mid_now > 0.0:
            eq = cash_ticks + inventory * mid_now + fee_rebate_ticks
            equity_curve.append(eq)
            if eq > peak_equity:
                peak_equity = eq
            dd = peak_equity - eq
            if dd > max_drawdown:
                max_drawdown = dd

    # Post-episode analytics
    final_mid = mkt_mid_history[-1] if mkt_mid_history else 0.0
    gross_pnl = cash_ticks + inventory * final_mid
    net_pnl = gross_pnl + fee_rebate_ticks

    # Count toxic fills: fills where market mid moved strictly against us by >= 2 ticks within horizon
    toxic_fills = 0
    for fr in fill_records:
        fut_idx = min(len(mkt_mid_history) - 1, fr.event_idx + cfg.adverse_horizon_events)
        fut_mid = mkt_mid_history[fut_idx]
        if fr.side == SIDE_BID and (fut_mid - fr.mid_at_fill) <= -2.0:
            toxic_fills += 1
        elif fr.side == SIDE_ASK and (fut_mid - fr.mid_at_fill) >= 2.0:
            toxic_fills += 1

    total_fills = maker_fills + taker_fills
    toxic_rate = (toxic_fills / total_fills) if total_fills > 0 else 0.0
    cancel_races = cancels_won + cancels_lost
    cancel_win_rate = (cancels_won / cancel_races) if cancel_races > 0 else 1.0

    # Bucketed Sharpe ratio (annualization-neutral episode Sharpe scaled by sqrt(N_buckets))
    sharpe = 0.0
    step = max(1, cfg.pnl_bucket_events)
    if len(equity_curve) >= step * 2:
        sampled = equity_curve[::step]
        if sampled[-1] != equity_curve[-1]:
            sampled.append(equity_curve[-1])
        rets = [sampled[i] - sampled[i - 1] for i in range(1, len(sampled))]
        if len(rets) >= 2:
            mean_r = sum(rets) / len(rets)
            var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
            std_r = math.sqrt(var_r)
            if std_r > 1e-9:
                sharpe = (mean_r / std_r) * math.sqrt(len(rets))

    pnl_per_lot = (net_pnl / total_volume) if total_volume > 0 else 0.0

    return ExchangeSimResult(
        compute_latency_ns=cfg.compute_latency_ns,
        total_reaction_ns=total_reaction_ns,
        events_processed=len(ticks),
        orders_submitted=orders_submitted,
        risk_rejections=guard.reject_count,
        maker_fills=maker_fills,
        taker_fills=taker_fills,
        total_volume=total_volume,
        toxic_fills=toxic_fills,
        toxic_fill_rate=toxic_rate,
        cancels_sent=cancels_sent,
        cancels_won=cancels_won,
        cancels_lost=cancels_lost,
        cancel_win_rate=cancel_win_rate,
        final_inventory=inventory,
        max_abs_inventory=max_abs_inv,
        gross_trading_pnl_ticks=gross_pnl,
        fee_rebate_pnl_ticks=fee_rebate_ticks,
        net_pnl_ticks=net_pnl,
        max_drawdown_ticks=max_drawdown,
        sharpe_ratio=sharpe,
        pnl_per_lot_ticks=pnl_per_lot,
    )


def run_latency_sweep(
    ticks: list[TickMsg],
    strategy: StrategyProtocol,
    *,
    fpga_t2t_ns: float,
    link_oneway_ns: float = 120.0,
    risk_limits: RiskLimits | None = None,
) -> list[LatencySweepPoint]:
    """Compare the EXACT same strategy at FPGA T2T_ns vs slower hardware / CPU software latencies."""
    points_spec = [
        ("FPGA (Verified RTL)", fpga_t2t_ns),
        ("FPGA (2x Slower)", max(fpga_t2t_ns * 2.0, fpga_t2t_ns + 40.0)),
        ("Kernel-Bypass C++ (1.5 us)", 1_500.0),
        ("Standard CPU Stack (25 us)", 25_000.0),
    ]
    out: list[LatencySweepPoint] = []
    for label, lat_ns in points_spec:
        res = run_latency_aware_simulation(
            ticks,
            strategy,
            sim_cfg=ExchangeSimConfig(
                compute_latency_ns=lat_ns,
                link_oneway_ns=link_oneway_ns,
            ),
            risk_limits=risk_limits,
        )
        out.append(
            LatencySweepPoint(
                label=label,
                compute_latency_ns=lat_ns,
                total_reaction_ns=res.total_reaction_ns,
                net_pnl_ticks=res.net_pnl_ticks,
                sharpe_ratio=res.sharpe_ratio,
                toxic_fill_rate=res.toxic_fill_rate,
                cancel_win_rate=res.cancel_win_rate,
                maker_fills=res.maker_fills,
            )
        )
    return out
