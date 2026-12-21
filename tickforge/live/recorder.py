"""Live Crypto WebSocket Tick Recorder -> raw_events.jsonl + 256-bit ticks.tfbin + recording_meta.json."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tickforge.live.feeds import CryptoFeedConfig, iter_crypto_ws_ticks
from tickforge.protocol.wire import MSG_BOOK_SNAPSHOT_L1, MSG_TRADE, TickMsg, write_ticks_bin


@dataclass(frozen=True)
class RecordingSummary:
    venue: str
    symbol: str
    tick_size: float
    lot_size: float
    ticks_recorded: int
    l1_snapshots: int
    trades_recorded: int
    duration_seconds: float
    msg_per_sec: float
    avg_spread_ticks: float
    min_mid_usd: float
    max_mid_usd: float
    ticks_bin_path: Path
    raw_jsonl_path: Path
    meta_json_path: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "symbol": self.symbol,
            "tick_size": self.tick_size,
            "lot_size": self.lot_size,
            "ticks_recorded": self.ticks_recorded,
            "l1_snapshots": self.l1_snapshots,
            "trades_recorded": self.trades_recorded,
            "duration_seconds": round(self.duration_seconds, 3),
            "msg_per_sec": round(self.msg_per_sec, 2),
            "avg_spread_ticks": round(self.avg_spread_ticks, 3),
            "min_mid_usd": round(self.min_mid_usd, 4),
            "max_mid_usd": round(self.max_mid_usd, 4),
            "ticks_bin_path": str(self.ticks_bin_path),
            "raw_jsonl_path": str(self.raw_jsonl_path),
            "meta_json_path": str(self.meta_json_path),
        }


async def record_live_stream_async(
    cfg: CryptoFeedConfig,
    *,
    out_dir: Path,
    duration_seconds: float | None = 30.0,
    max_ticks: int | None = None,
) -> RecordingSummary:
    """Connect to Binance/OKX WebSocket and persist raw JSONL + canonical 256-bit ticks.tfbin."""
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_jsonl_path = out_dir / "raw_events.jsonl"
    ticks_bin_path = out_dir / "ticks.tfbin"
    meta_json_path = out_dir / "recording_meta.json"
    tick_size, lot_size = cfg.resolved_precision()

    ticks: list[TickMsg] = []
    l1_cnt = 0
    trade_cnt = 0
    spread_sum = 0.0
    min_mid = float("inf")
    max_mid = 0.0

    t0 = time.monotonic()
    seen_frames: set[int] = set()
    with raw_jsonl_path.open("w", encoding="utf-8") as rf:
        async for ev in iter_crypto_ws_ticks(
            cfg, duration_seconds=duration_seconds, max_ticks=max_ticks
        ):
            t = ev.tick
            ticks.append(t)
            fid = id(ev.raw_frame)
            if fid not in seen_frames:
                seen_frames.add(fid)
                rf.write(
                    json.dumps(
                        {
                            "local_rx_ns": ev.local_rx_ns,
                            "venue": ev.venue,
                            "payload": ev.raw_frame,
                        },
                        separators=(",", ":"),
                    )
                    + "\n"
                )
            if t.msg_type == MSG_BOOK_SNAPSHOT_L1 and t.bid_px > 0 and t.ask_px > t.bid_px:
                l1_cnt += 1
                spread_sum += float(t.ask_px - t.bid_px)
                mid_usd = 0.5 * (t.bid_px + t.ask_px) * tick_size
                if mid_usd < min_mid:
                    min_mid = mid_usd
                if mid_usd > max_mid:
                    max_mid = mid_usd
            elif t.msg_type == MSG_TRADE:
                trade_cnt += 1

    elapsed = max(1e-6, time.monotonic() - t0)
    write_ticks_bin(ticks_bin_path, ticks)

    summary = RecordingSummary(
        venue=cfg.venue,
        symbol=cfg.symbol,
        tick_size=tick_size,
        lot_size=lot_size,
        ticks_recorded=len(ticks),
        l1_snapshots=l1_cnt,
        trades_recorded=trade_cnt,
        duration_seconds=elapsed,
        msg_per_sec=len(ticks) / elapsed,
        avg_spread_ticks=(spread_sum / l1_cnt) if l1_cnt > 0 else 0.0,
        min_mid_usd=0.0 if min_mid == float("inf") else min_mid,
        max_mid_usd=max_mid,
        ticks_bin_path=ticks_bin_path,
        raw_jsonl_path=raw_jsonl_path,
        meta_json_path=meta_json_path,
    )
    meta_json_path.write_text(json.dumps(summary.to_dict(), indent=2) + "\n", encoding="utf-8")
    return summary


def record_live_stream(
    cfg: CryptoFeedConfig,
    *,
    out_dir: Path,
    duration_seconds: float | None = 30.0,
    max_ticks: int | None = None,
) -> RecordingSummary:
    """Synchronous entrypoint for live Crypto WebSocket recording."""
    return asyncio.run(
        record_live_stream_async(
            cfg,
            out_dir=out_dir,
            duration_seconds=duration_seconds,
            max_ticks=max_ticks,
        )
    )
