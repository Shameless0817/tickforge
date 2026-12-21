"""Tests for unified 256-bit wire protocol and multi-venue market adapters."""

from __future__ import annotations

from pathlib import Path

from tickforge.protocol.adapters import (
    encode_itch5_add_order,
    encode_itch5_order_delete,
    encode_itch5_order_executed,
    generate_dataset_splits,
    parse_binance_events,
    parse_fi2010_lob_csv,
    parse_itch5_stream,
    parse_okx_books_events,
)
from tickforge.protocol.wire import (
    ACT_QUOTE_BOTH,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_TRADE,
    SIDE_ASK,
    SIDE_BID,
    VENUE_BINANCE,
    VENUE_FI2010,
    VENUE_NASDAQ_ITCH,
    VENUE_OKX,
    OrderMsg,
    TickMsg,
    read_orders_bin,
    read_ticks_bin,
    write_orders_bin,
    write_ticks_bin,
)


def test_tick_and_order_256bit_roundtrip(tmp_path: Path) -> None:
    ticks = [
        TickMsg(
            ts_ns=1_700_000_000_123,
            seq_num=42,
            symbol_id=7,
            msg_type=MSG_BOOK_SNAPSHOT_L1,
            side=SIDE_BID,
            level_idx=0,
            venue_id=VENUE_BINANCE,
            bid_px=9999,
            ask_px=10001,
            bid_qty=35,
            ask_qty=28,
        ),
        TickMsg(
            ts_ns=1_700_000_000_500,
            seq_num=43,
            symbol_id=7,
            msg_type=MSG_TRADE,
            side=SIDE_ASK,
            level_idx=0,
            venue_id=VENUE_NASDAQ_ITCH,
            bid_px=9999,
            bid_qty=12,
        ),
    ]
    tpath = tmp_path / "ticks.bin"
    assert write_ticks_bin(tpath, ticks) == 2
    assert read_ticks_bin(tpath) == ticks

    orders = [
        OrderMsg(
            ts_ns=1_700_000_000_123,
            seq_num=42,
            symbol_id=7,
            action=ACT_QUOTE_BOTH,
            risk_flags=0,
            bid_px=9998,
            ask_px=10002,
            bid_qty=5,
            ask_qty=5,
        )
    ]
    opath = tmp_path / "orders.bin"
    assert write_orders_bin(opath, orders) == 1
    assert read_orders_bin(opath) == orders


def test_crypto_binance_and_okx_adapters() -> None:
    binance_raw = [
        {"e": "bookTicker", "E": 1700000000001, "b": "100.00", "B": "0.050", "a": "100.02", "A": "0.040"},
        {"e": "aggTrade", "E": 1700000000002, "p": "100.02", "q": "0.010", "m": False},
    ]
    bticks = parse_binance_events(binance_raw, tick_size=0.01, lot_size=0.001)
    assert len(bticks) == 2
    assert bticks[0].venue_id == VENUE_BINANCE
    assert bticks[0].bid_px == 10000 and bticks[0].ask_px == 10002
    assert bticks[1].msg_type == MSG_TRADE and bticks[1].side == SIDE_BID and bticks[1].bid_qty == 10

    okx_raw = [{"ts": "1700000000005", "bids": [["50000.0", "0.25"]], "asks": [["50000.5", "0.30"]]}]
    oticks = parse_okx_books_events(okx_raw, tick_size=0.5, lot_size=0.01)
    assert len(oticks) == 1
    assert oticks[0].venue_id == VENUE_OKX
    assert oticks[0].bid_px == 100000 and oticks[0].ask_px == 100010 // 10 * 10 + 1 or oticks[0].ask_px == 100001


def test_nasdaq_itch5_binary_stream_adapter() -> None:
    raw = b"".join(
        [
            encode_itch5_add_order(
                stock_locate=11, timestamp_ns=1000, order_ref=1, side_buy=True, shares=100, stock="NVDA", price_x10000=1250000
            ),
            encode_itch5_add_order(
                stock_locate=11, timestamp_ns=1100, order_ref=2, side_buy=False, shares=80, stock="NVDA", price_x10000=1250200
            ),
            encode_itch5_order_executed(
                stock_locate=11, timestamp_ns=1300, order_ref=2, executed_shares=30, match_num=99
            ),
            encode_itch5_order_delete(stock_locate=11, timestamp_ns=1500, order_ref=1),
        ]
    )
    ticks = parse_itch5_stream(raw, price_divisor=100, target_stock_locate=11)
    # Expect: BBO after add #2, Trade on exec, BBO after exec (delete empties bids so no BBO)
    assert len(ticks) == 3
    assert ticks[0].venue_id == VENUE_NASDAQ_ITCH
    assert ticks[0].bid_px == 12500 and ticks[0].ask_px == 12502
    assert ticks[1].msg_type == MSG_TRADE and ticks[1].side == SIDE_BID and ticks[1].bid_qty == 30
    assert ticks[2].ask_qty == 50


def test_fi2010_csv_adapter_and_dataset_splits(tmp_path: Path) -> None:
    csv_path = tmp_path / "fi2010_sample.csv"
    csv_path.write_text(
        "ask1_p,ask1_v,bid1_p,bid1_v\n0.2615,120,0.2612,95\n0.2616,80,0.2613,110\n",
        encoding="utf-8",
    )
    ticks = parse_fi2010_lob_csv(csv_path, price_scale=10000.0)
    assert len(ticks) == 2
    assert ticks[0].venue_id == VENUE_FI2010
    assert ticks[0].bid_px == 2612 and ticks[0].ask_px == 2615

    splits = generate_dataset_splits(train_events=300, val_events=300, heldout_events=400)
    assert set(splits.keys()) == {"train", "val", "sealed_heldout"}
    assert len(splits["train"]) == 300
    assert len(splits["sealed_heldout"]) == 400
