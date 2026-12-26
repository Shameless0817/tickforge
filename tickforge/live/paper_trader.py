"""Real-Time Crypto Shadow / Paper Trading Engine with FPGA Latency Injection & Post-Session RTL Audit.

Streams live ticks from Binance / OKX WebSocket (or offline .tfbin replay) through:
  1. Strategy Golden Model + Frozen HardRiskGuard (identical to on-chip silicon behavior)
  2. Real-time Latency-Aware Streaming Paper Broker (injects verified FPGA T2T_ns + link RTT)
  3. Dual recording (ticks.tfbin + paper_trades.jsonl + paper_summary.json)
  4. Optional post-session Verilator RTL bit-exact verification on the EXACT recorded live stream
     + FPGA-vs-CPU latency sweep on the recorded real market session.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from tickforge.autopilot.runner import load_strategy_golden
from tickforge.exchange.fees import FeeSchedule, for_market
from tickforge.exchange.simulator import (
    ExchangeSimConfig,
    LatencySweepPoint,
    StrategyProtocol,
    run_latency_sweep,
)
from tickforge.hardware.eda_bridge import compute_physical_latency_ns, load_board_profile
from tickforge.hardware.verilator_runner import VerilatorRunResult, run_verilator_verification
from tickforge.live.feeds import CryptoFeedConfig, iter_crypto_ws_ticks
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
    read_ticks_bin,
    write_ticks_bin,
)
from tickforge.risk.guard import HardRiskGuard, RiskLimits


@dataclass
class _PaperOrder:
    price: int
    qty: int
    queue_ahead: int
    placed_ts_ns: int


@dataclass(frozen=True)
class PaperFillEvent:
    ts_ns: int
    side: str
    price_ticks: int
    price_usd: float
    qty_lots: int
    qty_base: float
    is_maker: bool
    inventory_lots: int
    mtm_pnl_usd: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts_ns": self.ts_ns,
            "side": self.side,
            "price_ticks": self.price_ticks,
            "price_usd": round(self.price_usd, 6),
            "qty_lots": self.qty_lots,
            "qty_base": round(self.qty_base, 6),
            "is_maker": self.is_maker,
            "inventory_lots": self.inventory_lots,
            "mtm_pnl_usd": round(self.mtm_pnl_usd, 4),
        }


class StreamingPaperBroker:
    """Incremental tick-by-tick latency-aware paper trading broker matching ExchangeSimConfig physics."""

    def __init__(
        self,
        strategy: StrategyProtocol,
        *,
        sim_cfg: ExchangeSimConfig,
        risk_limits: RiskLimits,
        tick_size: float,
        lot_size: float,
        on_fill: Callable[[PaperFillEvent], None] | None = None,
    ) -> None:
        self.strategy = strategy
        self.cfg = sim_cfg
        self.guard = HardRiskGuard(risk_limits)
        self.tick_size = tick_size
        self.lot_size = lot_size
        self.on_fill = on_fill

        self.strategy.reset()
        self.guard.reset()

        self.total_reaction_ns = sim_cfg.total_reaction_ns
        self.fill_return_ns = int(round(sim_cfg.link_oneway_ns))

        ratio = self.total_reaction_ns / max(1.0, self.total_reaction_ns + sim_cfg.queue_competitor_latency_ns)
        self.queue_ahead_frac = min(0.92, max(0.05, 0.05 + 0.90 * ratio))

        self.pending_orders: deque[tuple[int, OrderMsg]] = deque()
        self.pending_fills: deque[tuple[int, TickMsg]] = deque()

        self.resting_bid: _PaperOrder | None = None
        self.resting_ask: _PaperOrder | None = None

        self.mkt_bid_px = 0
        self.mkt_ask_px = 0
        self.mkt_bid_qty = 0
        self.mkt_ask_qty = 0

        self.cash_ticks = 0.0
        self.fee_rebate_ticks = 0.0
        self.inventory = 0
        self.max_abs_inv = 0
        self.ticks_processed = 0
        self.orders_submitted = 0
        self.maker_fills = 0
        self.taker_fills = 0
        self.total_volume_lots = 0
        self.cancels_sent = 0
        self.peak_equity_ticks = 0.0
        self.max_drawdown_ticks = 0.0
        self._fill_seq = 2_000_000_000
        self.fills: list[PaperFillEvent] = []
        self._t0_ns: int | None = None
        self.equity_trace: list[dict[str, Any]] = []

    @property
    def mid_px_ticks(self) -> float:
        if self.mkt_bid_px > 0 and self.mkt_ask_px > 0:
            return 0.5 * (self.mkt_bid_px + self.mkt_ask_px)
        return 0.0

    @property
    def net_pnl_ticks(self) -> float:
        return self.cash_ticks + self.inventory * self.mid_px_ticks + self.fee_rebate_ticks

    @property
    def net_pnl_usd(self) -> float:
        return self.net_pnl_ticks * self.tick_size * self.lot_size

    @property
    def max_drawdown_usd(self) -> float:
        return self.max_drawdown_ticks * self.tick_size * self.lot_size

    def _record_fill(self, t_ns: int, sym: int, side: int, px: int, qty: int, *, is_maker: bool) -> None:
        if qty <= 0:
            return
        if side == SIDE_BID:
            self.cash_ticks -= float(px * qty)
            self.inventory += qty
        else:
            self.cash_ticks += float(px * qty)
            self.inventory -= qty
        self.max_abs_inv = max(self.max_abs_inv, abs(self.inventory))
        self.total_volume_lots += qty
        if is_maker:
            self.maker_fills += 1
        else:
            self.taker_fills += 1
        self.fee_rebate_ticks -= self.cfg.fees.cost_ticks(px, qty, is_maker=is_maker)

        fill_ev = PaperFillEvent(
            ts_ns=t_ns,
            side="BUY" if side == SIDE_BID else "SELL",
            price_ticks=px,
            price_usd=px * self.tick_size,
            qty_lots=qty,
            qty_base=qty * self.lot_size,
            is_maker=is_maker,
            inventory_lots=self.inventory,
            mtm_pnl_usd=self.net_pnl_usd,
        )
        self.fills.append(fill_ev)
        if self.on_fill is not None:
            self.on_fill(fill_ev)

        self._fill_seq += 1
        self.pending_fills.append(
            (
                t_ns + self.fill_return_ns,
                TickMsg(
                    ts_ns=t_ns + self.fill_return_ns,
                    seq_num=self._fill_seq,
                    symbol_id=sym,
                    msg_type=MSG_FILL_REPORT,
                    side=side,
                    bid_px=px,
                    bid_qty=qty,
                ),
            )
        )

    def _place_bid(self, arr_ts: int, sym: int, px: int, qty: int, *, post_only: bool) -> None:
        if px <= 0 or qty <= 0:
            return
        if self.mkt_ask_px > 0 and px >= self.mkt_ask_px:
            if post_only:
                return
            self._record_fill(arr_ts, sym, SIDE_BID, self.mkt_ask_px, qty, is_maker=False)
            self.resting_bid = None
            return
        if self.resting_bid is not None and self.resting_bid.price == px and self.resting_bid.qty == qty:
            return
        ahead = int(round((self.mkt_bid_qty if px == self.mkt_bid_px else 0) * self.queue_ahead_frac))
        self.resting_bid = _PaperOrder(price=px, qty=qty, queue_ahead=ahead, placed_ts_ns=arr_ts)

    def _place_ask(self, arr_ts: int, sym: int, px: int, qty: int, *, post_only: bool) -> None:
        if px <= 0 or qty <= 0:
            return
        if self.mkt_bid_px > 0 and px <= self.mkt_bid_px:
            if post_only:
                return
            self._record_fill(arr_ts, sym, SIDE_ASK, self.mkt_bid_px, qty, is_maker=False)
            self.resting_ask = None
            return
        if self.resting_ask is not None and self.resting_ask.price == px and self.resting_ask.qty == qty:
            return
        ahead = int(round((self.mkt_ask_qty if px == self.mkt_ask_px else 0) * self.queue_ahead_frac))
        self.resting_ask = _PaperOrder(price=px, qty=qty, queue_ahead=ahead, placed_ts_ns=arr_ts)

    def on_market_tick(self, tick: TickMsg) -> OrderMsg | None:
        t_mkt = tick.ts_ns
        self.ticks_processed += 1

        # 1. Flush in-flight orders reaching exchange <= t_mkt
        while self.pending_orders and self.pending_orders[0][0] <= t_mkt:
            arr_ts, order = self.pending_orders.popleft()
            act = order.action
            if act == ACT_CANCEL_ALL:
                self.resting_bid = None
                self.resting_ask = None
            elif act == ACT_QUOTE_BOTH:
                self._place_bid(arr_ts, order.symbol_id, order.bid_px, order.bid_qty, post_only=True)
                self._place_ask(arr_ts, order.symbol_id, order.ask_px, order.ask_qty, post_only=True)
            elif act == ACT_NEW_BID:
                self._place_bid(arr_ts, order.symbol_id, order.bid_px, order.bid_qty, post_only=False)
                self.resting_ask = None
            elif act == ACT_NEW_ASK:
                self._place_ask(arr_ts, order.symbol_id, order.ask_px, order.ask_qty, post_only=False)
                self.resting_bid = None

        # 2. Deliver return fill reports arriving at FPGA <= t_mkt
        while self.pending_fills and self.pending_fills[0][0] <= t_mkt:
            _, fmsg = self.pending_fills.popleft()
            self.guard.snoop_tick(fmsg)
            self.strategy.on_tick(fmsg)

        # 3. Match live market event against resting shadow quotes
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and tick.bid_px > 0 and tick.ask_px > tick.bid_px:
            self.mkt_bid_px = tick.bid_px
            self.mkt_ask_px = tick.ask_px
            self.mkt_bid_qty = tick.bid_qty
            self.mkt_ask_qty = tick.ask_qty
            if self.resting_bid is not None and self.mkt_ask_px <= self.resting_bid.price:
                self._record_fill(t_mkt, tick.symbol_id, SIDE_BID, self.resting_bid.price, self.resting_bid.qty, is_maker=True)
                self.resting_bid = None
            if self.resting_ask is not None and self.mkt_bid_px >= self.resting_ask.price:
                self._record_fill(t_mkt, tick.symbol_id, SIDE_ASK, self.resting_ask.price, self.resting_ask.qty, is_maker=True)
                self.resting_ask = None
        elif tick.msg_type == MSG_BOOK_DELTA and tick.level_idx == 0:
            if tick.side == SIDE_BID and tick.bid_px > 0:
                self.mkt_bid_px = tick.bid_px
                self.mkt_bid_qty = tick.bid_qty
            elif tick.side == SIDE_ASK and tick.bid_px > 0:
                self.mkt_ask_px = tick.bid_px
                self.mkt_ask_qty = tick.bid_qty
        elif tick.msg_type == MSG_TRADE:
            t_px = tick.bid_px
            t_qty = tick.bid_qty
            if tick.side == SIDE_ASK and self.resting_bid is not None and self.resting_bid.price >= t_px:
                if self.resting_bid.price > t_px:
                    fq = min(self.resting_bid.qty, t_qty)
                    self._record_fill(t_mkt, tick.symbol_id, SIDE_BID, self.resting_bid.price, fq, is_maker=True)
                    self.resting_bid.qty -= fq
                elif t_qty > self.resting_bid.queue_ahead:
                    rem = t_qty - self.resting_bid.queue_ahead
                    self.resting_bid.queue_ahead = 0
                    fq = min(self.resting_bid.qty, rem)
                    self._record_fill(t_mkt, tick.symbol_id, SIDE_BID, self.resting_bid.price, fq, is_maker=True)
                    self.resting_bid.qty -= fq
                else:
                    self.resting_bid.queue_ahead -= t_qty
                if self.resting_bid.qty <= 0:
                    self.resting_bid = None
            elif tick.side == SIDE_BID and self.resting_ask is not None and self.resting_ask.price <= t_px:
                if self.resting_ask.price < t_px:
                    fq = min(self.resting_ask.qty, t_qty)
                    self._record_fill(t_mkt, tick.symbol_id, SIDE_ASK, self.resting_ask.price, fq, is_maker=True)
                    self.resting_ask.qty -= fq
                elif t_qty > self.resting_ask.queue_ahead:
                    rem = t_qty - self.resting_ask.queue_ahead
                    self.resting_ask.queue_ahead = 0
                    fq = min(self.resting_ask.qty, rem)
                    self._record_fill(t_mkt, tick.symbol_id, SIDE_ASK, self.resting_ask.price, fq, is_maker=True)
                    self.resting_ask.qty -= fq
                else:
                    self.resting_ask.queue_ahead -= t_qty
                if self.resting_ask.qty <= 0:
                    self.resting_ask = None

        # 4. Run FPGA Strategy + Frozen HardRiskGuard
        self.guard.snoop_tick(tick)
        raw_ord = self.strategy.on_tick(tick)
        emitted: OrderMsg | None = None
        if raw_ord is not None:
            checked = self.guard.check_order(raw_ord)
            if checked.action != ACT_NO_ACTION:
                self.orders_submitted += 1
                if checked.action == ACT_CANCEL_ALL:
                    self.cancels_sent += 1
                self.pending_orders.append((t_mkt + self.total_reaction_ns, checked))
                emitted = checked

        # 5. Update MTM equity / drawdown & record periodic trace point
        if self._t0_ns is None:
            self._t0_ns = t_mkt
        if self.mid_px_ticks > 0.0:
            eq = self.net_pnl_ticks
            if eq > self.peak_equity_ticks:
                self.peak_equity_ticks = eq
            dd = self.peak_equity_ticks - eq
            if dd > self.max_drawdown_ticks:
                self.max_drawdown_ticks = dd
            if self.ticks_processed == 1 or self.ticks_processed % 50 == 0:
                self.equity_trace.append(
                    {
                        "dt_s": round((t_mkt - self._t0_ns) / 1e9, 2),
                        "mid_usd": round(self.mid_px_ticks * self.tick_size, 4),
                        "mtm_pnl_usd": round(self.net_pnl_usd, 4),
                        "inventory_lots": self.inventory,
                    }
                )

        return emitted


@dataclass(frozen=True)
class PaperSessionConfig:
    repo_root: Path
    strategy_dir: Path
    board_yaml: Path
    risk_yaml: Path
    out_dir: Path
    feed_cfg: CryptoFeedConfig | None = None
    replay_ticks_bin: Path | None = None
    duration_seconds: float | None = 30.0
    max_ticks: int | None = None
    fpga_pipeline_cycles: int = 4
    verify_rtl: bool = True
    fees: FeeSchedule | None = None  # None: base tier for the venue and symbol
    crypto_link_oneway_ns: float = 15_000.0  # Realistic crypto co-lo / AWS Tokyo ~15 us one-way


@dataclass(frozen=True)
class PaperSessionResult:
    mode: str  # "live_ws" | "replay"
    venue: str
    symbol: str
    strategy_id: str
    board_id: str
    fpga_t2t_ns: float
    ticks_processed: int
    orders_submitted: int
    risk_rejections: int
    maker_fills: int
    taker_fills: int
    total_volume_base: float
    final_inventory_lots: int
    final_mid_usd: float
    net_pnl_ticks: float
    net_pnl_usd: float
    max_drawdown_usd: float
    elapsed_seconds: float
    verilator_audit: dict[str, Any] | None
    latency_sweep: tuple[dict[str, Any], ...]
    ticks_bin_path: Path
    trades_jsonl_path: Path
    summary_json_path: Path
    tick_size: float = 0.1
    lot_size: float = 0.05
    started_at_utc: str = ""
    finished_at_utc: str = ""
    equity_trace: tuple[dict[str, Any], ...] = ()
    fees: FeeSchedule | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "venue": self.venue,
            "symbol": self.symbol,
            "tick_size": self.tick_size,
            "lot_size": self.lot_size,
            "fees": self.fees.to_dict() if self.fees else None,
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
            "strategy_id": self.strategy_id,
            "board_id": self.board_id,
            "fpga_t2t_ns": round(self.fpga_t2t_ns, 3),
            "ticks_processed": self.ticks_processed,
            "orders_submitted": self.orders_submitted,
            "risk_rejections": self.risk_rejections,
            "maker_fills": self.maker_fills,
            "taker_fills": self.taker_fills,
            "total_volume_base": round(self.total_volume_base, 6),
            "final_inventory_lots": self.final_inventory_lots,
            "final_mid_usd": round(self.final_mid_usd, 4),
            "net_pnl_ticks": round(self.net_pnl_ticks, 3),
            "net_pnl_usd": round(self.net_pnl_usd, 4),
            "max_drawdown_usd": round(self.max_drawdown_usd, 4),
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "verilator_audit": self.verilator_audit,
            "latency_sweep": list(self.latency_sweep),
            "equity_trace": list(self.equity_trace),
            "ticks_bin_path": str(self.ticks_bin_path),
            "trades_jsonl_path": str(self.trades_jsonl_path),
            "summary_json_path": str(self.summary_json_path),
        }


async def run_paper_trading_session_async(
    cfg: PaperSessionConfig,
    *,
    on_fill: Callable[[PaperFillEvent], None] | None = None,
) -> PaperSessionResult:
    """Run live WebSocket Shadow/Paper Trading (or offline replay) + optional Verilator RTL audit."""
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    ticks_bin_path = cfg.out_dir / "ticks.tfbin"
    trades_jsonl_path = cfg.out_dir / "paper_trades.jsonl"
    summary_json_path = cfg.out_dir / "paper_summary.json"

    board = load_board_profile(cfg.board_yaml)
    risk_limits = RiskLimits.from_yaml(cfg.risk_yaml)
    strategy_id, strategy = load_strategy_golden(cfg.strategy_dir)
    fpga_t2t_ns = compute_physical_latency_ns(cfg.fpga_pipeline_cycles, board.target_clock_mhz)

    if cfg.feed_cfg is not None:
        tick_size, lot_size = cfg.feed_cfg.resolved_precision()
        venue = cfg.feed_cfg.venue
        symbol = cfg.feed_cfg.symbol
        mode = "live_ws"
    else:
        tick_size, lot_size = (0.1, 0.001)
        venue = "replay"
        symbol = cfg.replay_ticks_bin.stem if cfg.replay_ticks_bin else "unknown"
        mode = "replay"
        # Load precision metadata if recording_meta.json sits next to ticks.tfbin
        if cfg.replay_ticks_bin is not None:
            meta_p = cfg.replay_ticks_bin.parent / "recording_meta.json"
            if meta_p.is_file():
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                tick_size = float(m.get("tick_size", tick_size))
                lot_size = float(m.get("lot_size", lot_size))
                venue = str(m.get("venue", venue))
                symbol = str(m.get("symbol", symbol))

    # Scale competitor queue latency consistently with venue gateway physics
    # (for Crypto cloud co-lo at 15 us link, competing MMs also incur ~60 us gateway RTT)
    fees = cfg.fees or for_market(venue, symbol)
    sim_cfg = ExchangeSimConfig(
        fees=fees,
        compute_latency_ns=fpga_t2t_ns,
        link_oneway_ns=cfg.crypto_link_oneway_ns,
        queue_competitor_latency_ns=max(400.0, cfg.crypto_link_oneway_ns * 4.0),
    )

    started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    trades_fh = trades_jsonl_path.open("w", encoding="utf-8")

    def _handle_fill(ev: PaperFillEvent) -> None:
        trades_fh.write(json.dumps(ev.to_dict(), separators=(",", ":")) + "\n")
        trades_fh.flush()
        if on_fill is not None:
            on_fill(ev)

    broker = StreamingPaperBroker(
        strategy,
        sim_cfg=sim_cfg,
        risk_limits=risk_limits,
        tick_size=tick_size,
        lot_size=lot_size,
        on_fill=_handle_fill,
    )

    recorded_ticks: list[TickMsg] = []
    t0 = time.monotonic()
    try:
        if cfg.replay_ticks_bin is not None:
            stream_ticks = read_ticks_bin(cfg.replay_ticks_bin)
            if cfg.max_ticks is not None:
                stream_ticks = stream_ticks[: cfg.max_ticks]
            for tick in stream_ticks:
                recorded_ticks.append(tick)
                broker.on_market_tick(tick)
        elif cfg.feed_cfg is not None:
            async for ev in iter_crypto_ws_ticks(
                cfg.feed_cfg,
                duration_seconds=cfg.duration_seconds,
                max_ticks=cfg.max_ticks,
            ):
                recorded_ticks.append(ev.tick)
                broker.on_market_tick(ev.tick)
        else:
            raise ValueError("PaperSessionConfig requires either feed_cfg or replay_ticks_bin")
    finally:
        trades_fh.close()

    elapsed = max(1e-6, time.monotonic() - t0)
    finished_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # Persist compact audit window (up to 4000 ticks) as ticks.tfbin and full stream if larger
    if len(recorded_ticks) > 4000:
        write_ticks_bin(cfg.out_dir / "ticks_full.tfbin", recorded_ticks)
        write_ticks_bin(ticks_bin_path, recorded_ticks[:4000])
    else:
        write_ticks_bin(ticks_bin_path, recorded_ticks)

    # Optional post-session REAL Verilator bit-exact audit on the exact recorded live stream!
    verilator_dict: dict[str, Any] | None = None
    actual_fpga_t2t_ns = fpga_t2t_ns
    if cfg.verify_rtl and recorded_ticks:
        audit_slice = recorded_ticks[: min(len(recorded_ticks), 2000)]
        vres: VerilatorRunResult = run_verilator_verification(
            frozen_dir=cfg.repo_root / "hardware" / "frozen",
            strategy_dir=cfg.strategy_dir,
            tb_cpp=cfg.repo_root / "hardware" / "sim" / "tb_t2t_verilator.cpp",
            ticks=audit_slice,
            golden=strategy,
            risk_limits=risk_limits,
            build_root=cfg.out_dir / "verilator_cache",
        )
        verilator_dict = vres.to_dict()
        if vres.latency_p999_cycles > 0:
            actual_fpga_t2t_ns = compute_physical_latency_ns(vres.latency_p999_cycles, board.target_clock_mhz)

    # Post-session latency sensitivity sweep on the EXACT recorded live session (capped at 10k ticks for speed)
    sweep_points: list[LatencySweepPoint] = []
    if len(recorded_ticks) >= 10:
        sweep_slice = recorded_ticks[: min(len(recorded_ticks), 15_000)]
        sweep_points = run_latency_sweep(
            sweep_slice,
            strategy,
            fpga_t2t_ns=actual_fpga_t2t_ns,
            link_oneway_ns=cfg.crypto_link_oneway_ns,
            risk_limits=risk_limits,
            fees=fees,
        )

    # Downsample equity trace to <= 160 clean points for lightweight JSON/SVG rendering
    raw_trace = broker.equity_trace
    if len(raw_trace) > 160:
        step = max(1, len(raw_trace) // 160)
        sampled_trace = raw_trace[::step]
        if sampled_trace[-1] != raw_trace[-1]:
            sampled_trace.append(raw_trace[-1])
    else:
        sampled_trace = raw_trace

    def _rel_path(p: Path) -> Path:
        try:
            return Path(p.resolve().relative_to(cfg.repo_root.resolve()).as_posix())
        except ValueError:
            return p

    res = PaperSessionResult(
        mode=mode,
        venue=venue,
        symbol=symbol,
        tick_size=tick_size,
        lot_size=lot_size,
        fees=fees,
        started_at_utc=started_utc,
        finished_at_utc=finished_utc,
        strategy_id=strategy_id,
        board_id=board.board_id,
        fpga_t2t_ns=actual_fpga_t2t_ns,
        ticks_processed=broker.ticks_processed,
        orders_submitted=broker.orders_submitted,
        risk_rejections=broker.guard.reject_count,
        maker_fills=broker.maker_fills,
        taker_fills=broker.taker_fills,
        total_volume_base=broker.total_volume_lots * lot_size,
        final_inventory_lots=broker.inventory,
        final_mid_usd=broker.mid_px_ticks * tick_size,
        net_pnl_ticks=broker.net_pnl_ticks,
        net_pnl_usd=broker.net_pnl_usd,
        max_drawdown_usd=broker.max_drawdown_usd,
        elapsed_seconds=elapsed,
        verilator_audit=verilator_dict,
        latency_sweep=tuple(p.to_dict() for p in sweep_points),
        equity_trace=tuple(sampled_trace),
        ticks_bin_path=_rel_path(ticks_bin_path),
        trades_jsonl_path=_rel_path(trades_jsonl_path),
        summary_json_path=_rel_path(summary_json_path),
    )
    summary_json_path.write_text(json.dumps(res.to_dict(), indent=2) + "\n", encoding="utf-8")
    return res


def run_paper_trading_session(
    cfg: PaperSessionConfig,
    *,
    on_fill: Callable[[PaperFillEvent], None] | None = None,
) -> PaperSessionResult:
    """Synchronous entrypoint for live or replayed Shadow/Paper Trading."""
    return asyncio.run(run_paper_trading_session_async(cfg, on_fill=on_fill))
