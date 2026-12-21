"""End-to-end tests for Live Binance & OKX WebSocket recording, Shadow/Paper Trading, and Verilator RTL Audit."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import websockets

from tickforge.autopilot.runner import evaluate_strategy_once
from tickforge.live.feeds import CryptoFeedConfig
from tickforge.live.paper_trader import PaperSessionConfig, run_paper_trading_session_async
from tickforge.live.recorder import record_live_stream_async
from tickforge.protocol.wire import read_ticks_bin

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_binance_frames(count: int = 45) -> list[dict]:
    frames = []
    base_ts = 1_735_000_000_000
    mid = 95000.0
    for i in range(count):
        ts = base_ts + i * 50
        if i % 3 == 0:
            frames.append(
                {
                    "stream": "btcusdt@aggTrade",
                    "data": {
                        "e": "aggTrade",
                        "E": ts,
                        "s": "BTCUSDT",
                        "p": f"{mid + (0.1 if i % 2 == 0 else -0.1):.2f}",
                        "q": "0.025",
                        "m": (i % 2 == 1),
                    },
                }
            )
        else:
            step = 0.1 if (i % 5 == 0) else (-0.1 if (i % 7 == 0) else 0.0)
            mid += step
            frames.append(
                {
                    "stream": "btcusdt@bookTicker",
                    "data": {
                        "e": "bookTicker",
                        "E": ts,
                        "s": "BTCUSDT",
                        "b": f"{mid - 0.1:.2f}",
                        "B": "0.180",
                        "a": f"{mid + 0.1:.2f}",
                        "A": "0.150",
                    },
                }
            )
    return frames


def _make_okx_frames(count: int = 45) -> list[dict]:
    frames = []
    base_ts = 1_735_000_100_000
    mid = 95050.0
    for i in range(count):
        ts = base_ts + i * 60
        if i % 4 == 0:
            frames.append(
                {
                    "arg": {"channel": "trades", "instId": "BTC-USDT-SWAP"},
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "px": f"{mid + (0.1 if i % 2 == 0 else -0.1):.1f}",
                            "sz": "0.12",
                            "side": "buy" if i % 2 == 0 else "sell",
                            "ts": str(ts),
                        }
                    ],
                }
            )
        else:
            frames.append(
                {
                    "arg": {"channel": "books5", "instId": "BTC-USDT-SWAP"},
                    "data": [
                        {
                            "ts": str(ts),
                            "bids": [
                                [f"{mid - 0.1:.1f}", "1.50"],
                                [f"{mid - 0.2:.1f}", "2.10"],
                            ],
                            "asks": [
                                [f"{mid + 0.1:.1f}", "1.40"],
                                [f"{mid + 0.2:.1f}", "2.30"],
                            ],
                        }
                    ],
                }
            )
    return frames


def test_live_binance_ws_record_and_evaluate_ticks_file(tmp_path: Path) -> None:
    async def _run() -> None:
        frames = _make_binance_frames(60)

        async def _handler(ws) -> None:
            for fr in frames:
                await ws.send(json.dumps(fr))
                await asyncio.sleep(0.001)
            await asyncio.sleep(0.1)

        async with websockets.serve(_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = CryptoFeedConfig(
                venue="binance",
                symbol="BTCUSDT",
                tick_size=0.1,
                lot_size=0.001,
                ws_url_override=f"ws://127.0.0.1:{port}/stream",
            )
            summary = await record_live_stream_async(
                cfg,
                out_dir=tmp_path / "rec_binance",
                duration_seconds=5.0,
                max_ticks=50,
            )
            assert summary.ticks_recorded == 50
            assert summary.l1_snapshots > 20
            assert summary.trades_recorded > 10
            assert summary.ticks_bin_path.is_file()
            assert summary.raw_jsonl_path.is_file()
            assert len(read_ticks_bin(summary.ticks_bin_path)) == 50

            # Feed the recorded live Binance ticks straight into evaluate_strategy_once!
            sid, card, _ = evaluate_strategy_once(
                repo_root=REPO_ROOT,
                strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
                board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_u50_hft.yaml",
                risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
                work_dir=tmp_path / "eval_binance",
                ticks_file=summary.ticks_bin_path,
            )
            assert sid == "ofi_mm_v0"
            assert card.valid, f"Failed on recorded Binance ticks: {card.gate_failures}"
            assert card.t2t_p999_ns == 16.0

    asyncio.run(_run())


def test_live_okx_ws_shadow_paper_trading_with_real_verilator_audit(tmp_path: Path) -> None:
    async def _run() -> None:
        frames = _make_okx_frames(50)

        async def _handler(ws) -> None:
            # Receive OKX subscribe message and respond with ack + live market data
            sub_raw = await ws.recv()
            sub = json.loads(sub_raw)
            assert sub["op"] == "subscribe"
            await ws.send(json.dumps({"event": "subscribe", "arg": sub["args"][0]}))
            for fr in frames:
                await ws.send(json.dumps(fr))
                await asyncio.sleep(0.001)
            await asyncio.sleep(0.1)

        async with websockets.serve(_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            feed = CryptoFeedConfig(
                venue="okx",
                symbol="BTC-USDT-SWAP",
                tick_size=0.1,
                lot_size=0.01,
                ws_url_override=f"ws://127.0.0.1:{port}/ws/v5/public",
            )
            cfg = PaperSessionConfig(
                repo_root=REPO_ROOT,
                strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
                board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_u50_hft.yaml",
                risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
                out_dir=tmp_path / "paper_okx",
                feed_cfg=feed,
                duration_seconds=5.0,
                max_ticks=80,
                verify_rtl=True,
                crypto_link_oneway_ns=15_000.0,
            )
            res = await run_paper_trading_session_async(cfg)
            assert res.mode == "live_ws"
            assert res.ticks_processed == 80
            assert res.orders_submitted > 20
            assert res.risk_rejections == 0
            assert res.fpga_t2t_ns == 16.0
            assert res.verilator_audit is not None
            assert res.verilator_audit["passed"] is True
            assert res.verilator_audit["bit_exact_ok"] is True
            assert res.verilator_audit["jitter_cycles"] == 0
            assert res.summary_json_path.is_file()
            assert len(res.latency_sweep) == 4

            # Also verify offline --replay mode on the exact recorded session
            replay_cfg = PaperSessionConfig(
                repo_root=REPO_ROOT,
                strategy_dir=REPO_ROOT / "hardware" / "strategies" / "ofi_mm_v0",
                board_yaml=REPO_ROOT / "configs" / "boards" / "alveo_u50_hft.yaml",
                risk_yaml=REPO_ROOT / "configs" / "risk_limits.yaml",
                out_dir=tmp_path / "paper_replay",
                replay_ticks_bin=res.ticks_bin_path,
                verify_rtl=False,
            )
            rres = await run_paper_trading_session_async(replay_cfg)
            assert rres.mode == "replay"
            assert rres.ticks_processed == res.ticks_processed
            assert rres.orders_submitted == res.orders_submitted

    asyncio.run(_run())
