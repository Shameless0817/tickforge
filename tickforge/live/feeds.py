"""Async WebSocket feed clients for Binance Spot, Binance USDT-M Futures, and OKX v5 Public."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator

import websockets

from tickforge.protocol.adapters import parse_binance_ws_frame, parse_okx_ws_frame
from tickforge.protocol.wire import TickMsg

VALID_VENUES = ("binance", "binance-vision", "binance-futures", "okx")

# Sensible default (tick_size_usd, lot_size_base) so prices stay cleanly inside uint32
# and 50-tick HardRiskGuard collars match realistic tight HFT bounds (~5-50 bps).
_SYMBOL_PRECISION_DEFAULTS: dict[str, tuple[float, float]] = {
    "BTCUSDT": (0.1, 0.05),
    "BTC-USDT": (0.1, 0.05),
    "BTC-USDT-SWAP": (0.1, 0.05),
    "ETHUSDT": (0.01, 0.1),
    "ETH-USDT": (0.01, 0.1),
    "ETH-USDT-SWAP": (0.01, 0.1),
    "SOLUSDT": (0.01, 1.0),
    "SOL-USDT": (0.01, 1.0),
    "SOL-USDT-SWAP": (0.01, 1.0),
}


def default_symbol_precision(symbol: str) -> tuple[float, float]:
    """Return sensible default (tick_size_usd, lot_size_base) for a crypto symbol."""
    key = symbol.upper().strip()
    if key in _SYMBOL_PRECISION_DEFAULTS:
        return _SYMBOL_PRECISION_DEFAULTS[key]
    if "BTC" in key:
        return (0.1, 0.001)
    if "ETH" in key:
        return (0.01, 0.001)
    return (0.001, 0.1)


@dataclass(frozen=True)
class CryptoFeedConfig:
    venue: str = "okx"               # "binance" | "binance-vision" | "binance-futures" | "okx"
    symbol: str = "BTC-USDT-SWAP"    # e.g. "BTCUSDT" (Binance) or "BTC-USDT-SWAP" (OKX)
    tick_size: float | None = None
    lot_size: float | None = None
    symbol_id: int = 1
    include_depth: bool = True
    ws_url_override: str | None = None
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 15.0
    max_reconnects: int = 10

    def resolved_precision(self) -> tuple[float, float]:
        dt, dl = default_symbol_precision(self.symbol)
        return (
            float(self.tick_size) if self.tick_size is not None else dt,
            float(self.lot_size) if self.lot_size is not None else dl,
        )

    def resolve_ws_url_and_subscribe(self) -> tuple[str, dict[str, Any] | None]:
        venue = self.venue.lower().strip()
        if venue not in VALID_VENUES:
            raise ValueError(f"unsupported venue {self.venue!r}; expected one of {VALID_VENUES}")

        if venue == "okx":
            inst = self.symbol.upper().strip()
            if "-" not in inst and inst.endswith("USDT"):
                inst = f"{inst[:-4]}-USDT-SWAP"
            args: list[dict[str, str]] = [
                {"channel": "books5" if self.include_depth else "bbo-tbt", "instId": inst},
                {"channel": "trades", "instId": inst},
            ]
            url = self.ws_url_override or "wss://ws.okx.com:8443/ws/v5/public"
            return url, {"op": "subscribe", "args": args}

        # Binance Spot / Vision / USDT-M Futures combined stream
        sym_low = self.symbol.replace("-", "").replace("SWAP", "").lower().strip()
        streams = [f"{sym_low}@bookTicker", f"{sym_low}@aggTrade"]
        if self.include_depth:
            streams.append(f"{sym_low}@depth5@100ms")
        stream_q = "/".join(streams)

        if self.ws_url_override:
            return self.ws_url_override, None
        if venue == "binance-futures":
            return f"wss://fstream.binance.com/stream?streams={stream_q}", None
        if venue == "binance-vision":
            return f"wss://data-stream.binance.vision/stream?streams={stream_q}", None
        return f"wss://stream.binance.com:9443/stream?streams={stream_q}", None


@dataclass(frozen=True)
class LiveTickEvent:
    tick: TickMsg
    local_rx_ns: int
    venue: str
    raw_frame: dict[str, Any]


async def iter_crypto_ws_ticks(
    cfg: CryptoFeedConfig,
    *,
    duration_seconds: float | None = None,
    max_ticks: int | None = None,
) -> AsyncIterator[LiveTickEvent]:
    """Stream normalized 256-bit TickMsg events from live Binance or OKX WebSocket."""
    url, sub_msg = cfg.resolve_ws_url_and_subscribe()
    tick_size, lot_size = cfg.resolved_precision()
    venue = cfg.venue.lower().strip()

    deadline = (time.monotonic() + duration_seconds) if duration_seconds is not None else None
    seq = 1
    emitted = 0
    reconnects = 0
    last_wire_ts_ns = 0

    while True:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if max_ticks is not None and emitted >= max_ticks:
            break

        try:
            async with websockets.connect(
                url,
                open_timeout=cfg.connect_timeout_s,
                ping_interval=15,
                ping_timeout=10,
                max_size=2 * 1024 * 1024,
            ) as ws:
                reconnects = 0
                if sub_msg is not None:
                    await ws.send(json.dumps(sub_msg))

                while True:
                    if max_ticks is not None and emitted >= max_ticks:
                        return
                    remaining = (deadline - time.monotonic()) if deadline is not None else cfg.read_timeout_s
                    if deadline is not None and remaining <= 0:
                        return
                    wait_s = min(cfg.read_timeout_s, max(0.05, remaining))
                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=wait_s)
                    except asyncio.TimeoutError:
                        if deadline is not None and time.monotonic() >= deadline:
                            return
                        if venue == "okx":
                            await ws.send("ping")
                        continue

                    local_rx_ns = time.time_ns()
                    if isinstance(raw_msg, bytes):
                        raw_msg = raw_msg.decode("utf-8", errors="ignore")
                    if raw_msg in {"pong", "ping"}:
                        if raw_msg == "ping":
                            await ws.send("pong")
                        continue

                    try:
                        frame = json.loads(raw_msg)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    # Ignore OKX subscription acknowledgments
                    if frame.get("event") in {"subscribe", "unsubscribe"}:
                        continue

                    if venue == "okx":
                        ticks = parse_okx_ws_frame(
                            frame,
                            seq_start=seq,
                            local_rx_ns=local_rx_ns,
                            tick_size=tick_size,
                            lot_size=lot_size,
                            symbol_id=cfg.symbol_id,
                        )
                    else:
                        ticks = parse_binance_ws_frame(
                            frame,
                            seq_start=seq,
                            local_rx_ns=local_rx_ns,
                            tick_size=tick_size,
                            lot_size=lot_size,
                            symbol_id=cfg.symbol_id,
                        )

                    for t in ticks:
                        # Enforce strictly monotonic hardware wire-arrival timestamps (like FPGA PTP NIC stamping)
                        wire_ts = max(local_rx_ns, last_wire_ts_ns + 1)
                        last_wire_ts_ns = wire_ts
                        stamped = TickMsg(
                            ts_ns=wire_ts,
                            seq_num=seq,
                            symbol_id=t.symbol_id,
                            msg_type=t.msg_type,
                            side=t.side,
                            level_idx=t.level_idx,
                            venue_id=t.venue_id,
                            bid_px=t.bid_px,
                            ask_px=t.ask_px,
                            bid_qty=t.bid_qty,
                            ask_qty=t.ask_qty,
                        )
                        seq += 1
                        emitted += 1
                        yield LiveTickEvent(
                            tick=stamped,
                            local_rx_ns=local_rx_ns,
                            venue=venue,
                            raw_frame=frame,
                        )
                        if max_ticks is not None and emitted >= max_ticks:
                            return
        except (websockets.WebSocketException, OSError):
            reconnects += 1
            if reconnects > cfg.max_reconnects:
                raise
            await asyncio.sleep(min(2.0, 0.25 * reconnects))
