"""Local HTTP + WebSocket integration, reconciliation, crash cuts and fault schedules."""

from __future__ import annotations

import json
import os
import random
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal

import pytest

from tickforge.cli import main
from tickforge.execution import Gateway, Instrument, Kind, Limits, RiskRejected, State
from tickforge.execution import binance as api
from tickforge.execution.journal import Journal, status
from tickforge.execution.mock import MockExchange
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL, ACT_NEW_ASK, ACT_NEW_BID, ACT_QUOTE_BOTH, MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT, SIDE_ASK, SIDE_BID, VENUE_BINANCE, OrderMsg, TickMsg,
)

INST = Instrument(tick=1, lot=1)


@pytest.fixture(autouse=True)
def _mock_auth(monkeypatch):
    for name in ("API_KEY", "API_SECRET"):
        monkeypatch.setenv("TICKFORGE_TESTNET_" + name, secrets.token_hex(16))


def exchange(venue="spot", **kwargs):
    return MockExchange(venue, INST, bid=99, ask=101, **kwargs)


def connect(path, mock, **kwargs):
    return Gateway(path, venue=mock.venue, instrument=INST, testnet=True, local_ports=mock.ports, **kwargs)


def book(bid=99, ask=101):
    return TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=bid, ask_px=ask, bid_qty=20, ask_qty=20)


def message(action=ACT_NEW_BID, *, bid=99, ask=101, qty=4, seq=1):
    return OrderMsg(time.time_ns(), seq, 1, action, bid_px=bid, ask_px=ask, bid_qty=qty, ask_qty=qty)


def eventually(predicate, poll=lambda: None):
    until = time.monotonic() + 2
    while not predicate() and time.monotonic() < until:
        poll()
        time.sleep(0.005)
    assert predicate()


def records(path, event):
    rows = (json.loads(line)["record"] for line in (path / "orders.jsonl").read_text().splitlines())
    return [r for r in rows if r["event"] == event]


@pytest.mark.parametrize(("venue", "tick", "step", "minimum"), [
    ("spot", "0.01", "0.00001", 5), ("futures", "0.10", "0.0001", 50),
])
@pytest.mark.parametrize("testnet", [False, True])
def test_default_btc_grid_and_notional_boundary(tmp_path, venue, tick, step, minimum, testnet):
    with MockExchange(venue) as mock, Gateway(tmp_path, venue=venue, testnet=testnet, local_ports=mock.ports) as g:
        assert g.start(background=False)
        assert g.filters.tick == g.instrument.tick == Decimal(tick)
        assert g.filters.step == g.instrument.lot == Decimal(step)
        assert g.filters.min_notional == minimum
        px = int(Decimal(100_000) / g.instrument.tick)
        g.on_market_tick(book(px, px + 1))
        with pytest.raises(RiskRejected, match="venue_filters"):
            g.submit(message(bid=px, qty=4))  # 4/40 USDT; do not round up to qualify.
        assert g.submit(message(bid=px, qty=5))[0].qty == 5
        assert mock.calls["new"] == int(testnet)


@pytest.mark.parametrize("difference", ["base", "quote"])
def test_spot_prefunding_is_confirmed_once_and_excluded_from_risk(tmp_path, difference):
    quote = Decimal("250000.25")
    with MockExchange(base_lots=100_000, quote=quote) as mock:  # 1 BTC, far over the 100-lot cap.
        args = dict(testnet=True, local_ports=mock.ports, limits=Limits(max_position_lots=10, max_notional=20))
        with Gateway(tmp_path / "no-confirmation", **args) as denied:
            assert not denied.start(background=False) and denied.killed
        with Gateway(tmp_path / "manual", initial_base_lots=100_000, initial_quote=quote, **args) as manual:
            assert manual.start(background=False) and manual.ledger.position == manual.guard.net_pos == 0
        with Gateway(tmp_path, capture_baseline=True, **args) as g:
            assert g.start(background=False)
            assert g.ledger.baseline_base == 1 and g.ledger.baseline_quote == quote
            g.on_market_tick(book(mock.bid, mock.ask))
            assert g.risk.equity() == g.ledger.position == g.guard.net_pos == 0
            g.submit(message(bid=mock.ask, qty=10))
            assert mock.position - 100_000 == g.ledger.position == g.guard.net_pos == 10
            with pytest.raises(RiskRejected, match="worst_position"):
                g.submit(message(bid=mock.ask, qty=6))
            assert g.reconcile() and not g.killed
        with Gateway(tmp_path, **args) as restarted:
            assert restarted.start(background=False)
            assert restarted.guard.net_pos == restarted.ledger.position == 10
        if difference == "base":
            mock.base_balance += mock.inst.lot
        else:
            mock.wallet += Decimal("0.01")
        with Gateway(tmp_path, capture_baseline=True, **args) as repeated:
            assert not repeated.start(background=False) and repeated.killed
            assert repeated.ledger.baseline_base == 1 and repeated.ledger.baseline_quote == quote
        baseline, = records(tmp_path, "baseline")
        assert baseline["source"] == "operator-confirmed"


def test_cli_capture_baseline_is_spot_testnet_only(tmp_path):
    blank = tmp_path / "empty.ndjson"
    blank.touch()
    with MockExchange(base_lots=200_000, quote=50_000) as mock:
        args = ["--testnet", "--mock-ports", *map(str, mock.ports), "--state-dir", str(tmp_path)]
        assert main(["gateway", "run", "--capture-baseline", "--input", str(blank), *args]) == 0
        assert Decimal(status(tmp_path)["baseline_base"]) == 2
        assert main(["gateway", "reconcile", *args]) == 0
        with pytest.raises(ValueError, match="baseline capture"):
            Gateway(tmp_path, venue="futures", testnet=True, local_ports=mock.ports, capture_baseline=True)
        with pytest.raises(ValueError, match="baseline capture"):
            Gateway(tmp_path, capture_baseline=True)


def test_funding_duplicate_late_and_restarted_with_realized_pnl_and_fees(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "PAGE", 2)
    with exchange("futures", quote=5000) as mock:
        # Tiny pages deliberately consume several 30-weight income requests
        # per audit; venue headers now carry that usage across restart.
        with connect(tmp_path, mock, initial_quote=5000, weight_limit=1200) as g:
            assert g.start(background=False)
            g.on_market_tick(book())
            order, = g.submit(message())
            mock.disconnect()
            mock.fill(order.client_id, 4)
            mock.trades[0].update(realizedPnl="2.75", commission="0.25")
            mock.wallet += Decimal("2.50")
            mock.fund(71, "-1.25", time_ms=90_000_000, duplicate=True)
            assert g.reconcile() and g.ledger.funding_total == Decimal("-1.25")
            before = g.risk.equity()
            mock.fund(55, "0.625", time_ms=1_000)  # lower ID and earlier timestamp, returned later
            mock.fund(71, "-1.2500")
            assert g.reconcile() and g.risk.equity() == before + Decimal("0.625")
            assert g.reconcile() and g.ledger.funding_total == Decimal("-0.625")
            assert g.ledger.position == g.guard.net_pos == mock.position == 4
        with connect(tmp_path, mock, initial_quote=5000, weight_limit=1200) as restarted:
            assert restarted.start(background=False)
            assert restarted.ledger.funding_total == Decimal("-0.625")
            assert len(records(tmp_path, "funding")) == 2
            mock.wallet += Decimal("0.000001")
            assert not restarted.reconcile() and restarted.killed


def test_wallet_ahead_of_income_cannot_resume_silently(tmp_path):
    with exchange("futures") as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        mock.fund(42, "-0.125")
        delayed = mock.income.pop()
        assert not g.reconcile() and g.killed and not g.ledger.funding
        mock.income.append(delayed)
        assert g.reconcile() and g.killed
        assert g.ledger.funding_total == Decimal("-0.125")


@pytest.mark.parametrize("bad_row", [
    {"asset": "BTC"}, {"incomeType": "TRANSFER"}, {"symbol": "ETHUSDT"}, {"income": "0.75"},
])
def test_wrong_or_conflicting_income_is_not_wallet_credit(tmp_path, bad_row):
    with exchange("futures") as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        mock.fund(12, "0.25")
        assert g.reconcile()
        mock.income.append({**mock.income[0], **bad_row})
        assert not g.reconcile() and g.killed
        assert len(records(tmp_path, "funding")) == 1


def test_funding_loss_trips_daily_limit(tmp_path):
    with exchange("futures") as mock, connect(tmp_path, mock, limits=Limits(daily_loss=1)) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        mock.fund(1, "-1")
        assert not g.reconcile() and g.ledger.halt == "daily_loss"


def test_incremental_overlap_accepts_late_trade_without_regressing_cursor(tmp_path):
    with exchange() as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        mock.next_trade_id = 1000
        g.on_market_tick(book())
        g.submit(message(bid=101))
        assert g.ledger.trade_cursor == 0  # Stream fills alone cannot advance a REST cursor.
        assert g.reconcile()
        assert g.ledger.trade_cursor == status(tmp_path)["trade_cursor"] == 1001
        resting, = g.submit(message())
        mock.disconnect()
        mock.next_trade_id = 985
        mock.fill(resting.client_id, 4)
        assert g.reconcile() and mock.trade_cursors[-1] == 969  # next_id - 32
        assert g.ledger.trade_cursor == 1001 and set(g.ledger.trades) == {985, 1000}
        assert g.reconcile() and g.ledger.position == mock.position == 8
        assert len(records(tmp_path, "trade-cursor")) == 1


@pytest.mark.parametrize("full_check", ["manual", "scheduled", "startup", "clear"])
def test_full_audit_finds_trade_inserted_behind_cursor(tmp_path, full_check):
    with exchange() as mock:
        with connect(tmp_path, mock) as g:
            assert g.start(background=False)
            mock.next_trade_id = 1000
            g.on_market_tick(book())
            g.submit(message(bid=101))
            assert g.reconcile()
            if full_check == "clear":
                assert g.kill()
            # History-only backfill outside the overlap. Any cash/position change
            # would independently trip the account comparison on the next poll.
            mock.trades.insert(0, {**mock.trades[0], "id": 1, "orderId": 999})
            if full_check != "clear":
                assert g.reconcile()
                assert mock.trade_cursors[-1] == 969 and not g.killed
            if full_check == "scheduled":
                g._last_check = 0
                g.poll()
                assert g.killed and mock.trade_cursors[-1] == 0
                return
            if full_check == "manual":
                assert not g.reconcile(full=True) and g.killed
                assert mock.trade_cursors[-1] == 0
                return
        with connect(tmp_path, mock) as restarted:
            assert restarted.ledger.trade_cursor == 1001
            before = len(mock.trade_cursors)
            if full_check == "startup":
                assert not restarted.start(background=False)
            else:
                assert not restarted.clear_kill()
            assert mock.trade_cursors[before] == 0 and restarted.killed


class Strategy:
    def reset(self):
        self.fills = []

    def on_tick(self, tick):
        if tick.msg_type == MSG_FILL_REPORT:
            self.fills.append(TickMsg.unpack(tick.pack()))
        elif tick.msg_type == MSG_BOOK_SNAPSHOT_L1:
            return message(ACT_QUOTE_BOTH)


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_paper_semantics_strategy_feedback_and_restart(tmp_path, venue):
    strategy = Strategy()
    opening = 4 if venue == "spot" else 0
    with exchange(venue, skew_ms=55_000, base_lots=opening, spot_fee_rate=Decimal("0.001")) as mock:
        with connect(tmp_path, mock, strategy=strategy, recv_window=2000, initial_base_lots=opening) as g:
            assert g.start(background=False)
            assert abs(g.client.offset_ms - 55_000) < 100
            bid, ask = g.on_market_tick(book())
            assert bid.kind == ask.kind == Kind.POST_ONLY
            assert len(mock.opened()) == 2
            assert mock.opened()[0]["type"] == ("LIMIT_MAKER" if venue == "spot" else "LIMIT")
            assert mock.opened()[0]["timeInForce"] == ("GTC" if venue == "spot" else "GTX")
            assert not g.submit(message(ACT_QUOTE_BOTH))  # Preserve both queue positions.
            assert mock.calls["new"] == 2
            g.submit(message(ACT_NEW_ASK))
            assert mock.opened() == [mock.orders[ask.client_id]]
            assert g.ledger.orders[bid.client_id].state == State.CANCELLED
            sell, = g.submit(message(ACT_NEW_ASK, ask=99, qty=3))
            assert sell.kind == Kind.IOC and sell.state == State.FILLED
            buy, = g.submit(message(qty=2), kind=Kind.MARKET)
            assert buy.state == State.FILLED and mock.orders[buy.client_id]["type"] == "MARKET"
            assert g.reconcile()
            assert mock.position - opening == g.ledger.position == g.guard.net_pos == -1
            if venue == "spot":
                assert g.ledger.base_holdings(INST.lot) == mock.base_balance == Decimal("2.998")
                assert g.ledger.fees == Decimal("0.297")
            assert [(t.side, t.bid_px, t.bid_qty) for t in strategy.fills] == [
                (SIDE_ASK, 99, 3), (SIDE_BID, 101, 2),
            ]
            assert all(t.venue_id == VENUE_BINANCE and t.symbol_id == 1 for t in strategy.fills)
            assert not mock.opened()
            assert g.telemetry.values["ack_latency_seconds_count"] == 4
        with connect(tmp_path, mock, strategy=strategy, initial_base_lots=opening) as g:
            assert g.start(background=False)
            assert g.guard.net_pos == g.ledger.position == -1 and len(strategy.fills) == 2
            assert g.reconcile() and len(strategy.fills) == 2


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_stream_duplicate_reordered_partial_and_final_fills(tmp_path, venue):
    with exchange(venue) as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        first, = g.submit(message(qty=5))
        mock.fill(first.client_id, 3, duplicate=True, reorder=True)
        eventually(lambda: g.ledger.position == 3, g.poll)
        assert g.ledger.orders[first.client_id].state == State.PARTIAL
        assert len(g.ledger.trades) == 2 and not g.killed
        mock.move_book(98, 99)
        eventually(lambda: g.ledger.position == 5, g.poll)
        assert g.ledger.orders[first.client_id].state == State.FILLED
        assert g.reconcile() and g.guard.net_pos == 5
        mock.inject(partial=2, duplicate=True, reorder=True)
        second, = g.submit(message(bid=101))
        assert second.state == State.EXPIRED and second.filled == 2
        assert g.reconcile() and mock.position == g.ledger.position == 7
        assert len(g.ledger.trades) == 5


@pytest.mark.parametrize("fault", [{"delay": 0.25}, {"drop": True}, {"status": 500}, {"status": 503}])
def test_ambiguous_post_is_queried_never_replayed(tmp_path, fault):
    request = message(bid=101)
    with exchange() as mock:
        mock.inject(**fault)
        with connect(tmp_path, mock, timeout=0.12) as g:
            assert g.start(background=False)
            g.on_market_tick(book())
            done, = g.submit(request)
            assert done.state == State.FILLED and done.filled == mock.position == 4
            assert not done.unresolved and mock.calls["query"] >= 1
            assert g.submit(request) == (done,) and mock.calls["new"] == 1
            assert '"state":"unknown"' in (tmp_path / "orders.jsonl").read_text()
        with connect(tmp_path, mock) as g:
            assert g.start(background=False)
            assert g.submit(request) == (done,) and mock.calls["new"] == 1
            g.on_market_tick(book())
            next_order, = g.submit(replace(request, ts_ns=request.ts_ns + 1))
            assert next_order.client_id != done.client_id and mock.calls["new"] == 2


@pytest.mark.parametrize("code", [429, 418])
def test_backoff_stops_subsequent_sends_without_sleeping(tmp_path, code):
    with exchange() as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        mock.inject(status=code, retry_after=20)
        before = time.monotonic()
        reject, = g.submit(message())
        assert reject.state == State.REJECTED
        assert g.client.retry_at >= before + (120 if code == 418 else 20)
        assert g.submit(message(seq=2))[0].state == State.REJECTED
        assert not mock.opened() and mock.calls["new"] == 1
        assert g.ledger.position == mock.position


def test_explicit_reject_and_lost_cancel_response(tmp_path):
    with exchange() as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        mock.inject(reject=True)
        assert g.submit(message())[0].state == State.REJECTED
        assert mock.calls["query"] == 0
        g.submit(message())
        mock.inject("cancel", drop=True)
        g.submit(message(bid=98))
        assert len(mock.opened()) == 1 and mock.calls["query"] >= 1
        mock.inject("cancel_all", status=502)
        g.submit(message(ACT_CANCEL_ALL))
        assert not mock.opened() and not g.ledger.active() and not g.killed


def test_incomplete_cancellation_cannot_report_verified(tmp_path):
    with exchange() as mock:
        with connect(tmp_path, mock) as g:
            assert g.start(background=False)
            g.on_market_tick(book())
            g.submit(message())
            mock.inject("cancel_all", redirect="http://127.0.0.1:1")
            assert not g.kill()
            assert g.killed and not g.ledger.verified and mock.opened()
        with connect(tmp_path, mock) as g:
            assert not g.clear_kill()
            assert g.kill() and not mock.opened()
            assert g.clear_kill()


def test_wal_failure_blocks_new_risk_and_still_cancels(tmp_path, monkeypatch):
    alerts = []
    with exchange() as mock, connect(tmp_path, mock, on_alert=alerts.append) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        g.submit(message())
        original = os.fsync

        def failure(fd):
            if fd == g.journal.file.fileno():
                raise OSError("simulated WAL failure")
            original(fd)

        monkeypatch.setattr(os, "fsync", failure)
        with pytest.raises(RiskRejected, match="execution_halted"):
            g.submit(message(bid=98))
        assert g.killed and g.journal.failed and (tmp_path / "KILL").exists()
        assert "cancellation_unverified" in alerts
        assert not mock.opened() and mock.calls["new"] == 1


def test_trades_pagination_fee_accounting_and_dedup(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "PAGE", 1)
    with exchange() as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        order, = g.submit(message())
        mock.disconnect()
        mock.fill(order.client_id, 2, commission="1.00", commission_asset="USDT")
        mock.fill(order.client_id, 2)
        before = mock.calls["trades"]
        assert g.reconcile()
        assert mock.calls["trades"] - before == 3
        assert g.reconcile() and len(g.ledger.trades) == 2 and g.ledger.fees == 1


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_stream_gap_and_server_restart_recovered_by_rest(tmp_path, venue):
    alerts = []
    with exchange(venue) as mock, connect(tmp_path, mock, on_alert=alerts.append) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        order, = g.submit(message())
        g.client.keepalive()
        assert mock.calls["renew"] == (venue == "futures")
        mock.disconnect()
        mock.fill(order.client_id, 1)
        eventually(lambda: g.ledger.position == 1, g.poll)
        assert "stream_gap" in alerts and mock.calls["connections"] >= 2
        mock.restart()
        mock.fill(order.client_id, 3)
        eventually(lambda: g.ledger.position == 4, g.poll)
        assert g.ledger.position == mock.position and g.reconcile()
        assert alerts.count("stream_gap") == 2 and not g.killed


@pytest.mark.parametrize("difference", [
    "position", "wallet", "trade", "foreign", "terms", "deleted_trade", "external_cancel",
])
def test_unexplained_difference_latches_and_alerts(tmp_path, difference):
    alerts = []
    with exchange() as mock, connect(tmp_path, mock, on_alert=alerts.append) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        g.submit(message(bid=101))
        order, = g.submit(message())
        if difference == "position":
            mock.base_balance += mock.inst.lot
        elif difference == "wallet":
            mock.wallet += 10
        elif difference == "trade":
            mock.trades.append({**mock.trades[0], "id": 3, "orderId": 555})
        elif difference == "foreign":
            mock.orders["alien"] = {**mock.opened()[0], "clientOrderId": "alien", "orderId": 999}
        elif difference == "terms":
            mock.orders[order.client_id]["origQty"] = "9"
        elif difference == "external_cancel":
            mock.orders[order.client_id]["status"] = "CANCELED"
        else:
            mock.trades.clear()
        assert not g.reconcile()
        assert g.killed and "reconciliation_failed" in alerts
        assert g.ledger.position == 4 and len(g.ledger.trades) == 1
        assert not mock.opened()
        with pytest.raises(RiskRejected):
            g.submit(message())


@pytest.mark.parametrize("venue", ["spot", "futures"])
@pytest.mark.parametrize("own", [False, True])
def test_a_foreign_open_order_alone_is_a_difference(tmp_path, venue, own):
    """Nobody's balance or position has moved. Only the list of open orders shows it."""
    alerts = []
    with exchange(venue) as mock, connect(tmp_path, mock, on_alert=alerts.append) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        order, = g.submit(message())
        assert g.reconcile()
        alien = {**mock.opened()[0], "clientOrderId": "alien", "orderId": 999, "origQty": "0", "executedQty": "0"}
        if own:  # ours is still there as well
            mock.orders["alien"] = alien
        else:  # and here it replaced ours, so the number of orders is unchanged
            mock.orders[order.client_id]["status"] = "CANCELED"
            mock.orders["alien"] = alien
        assert not g.reconcile()
        assert g.killed and "reconciliation_failed" in alerts and not mock.opened()


def test_periodic_reconciliation_and_startup_are_mandatory(tmp_path):
    with exchange() as mock:
        with connect(tmp_path, mock, reconcile_seconds=0.05) as g:
            with pytest.raises(RiskRejected, match="not_ready"):
                g.submit(message())
            assert g.start()
            mock.wallet = 55
            eventually(lambda: g.killed)
        with connect(tmp_path, mock) as g:
            assert not g.start() and g.killed
        with connect(tmp_path, mock) as g:
            assert not g.clear_kill()
        with connect(tmp_path / "new", mock) as g:
            assert not g.start() and g.killed and g.ledger.position == 0


def test_kill_during_first_leg_of_inflight_quote_is_latched_and_verified(tmp_path):
    hold = threading.Event()
    with exchange() as mock:
        with connect(tmp_path, mock) as g, ThreadPoolExecutor(2) as pool:
            assert g.start(background=False)
            g.on_market_tick(book())
            mock.inject(hold=hold)
            sending = pool.submit(g.submit, message(ACT_QUOTE_BOTH))
            assert mock.accepted.wait(2)
            killing = pool.submit(g.kill)
            eventually(lambda: (tmp_path / "KILL").exists())
            hold.set()
            with pytest.raises(RiskRejected):
                sending.result(3)
            assert killing.result(3)
            assert mock.calls["new"] == 1 and not mock.opened()
            assert mock.calls["open"] > 1 and g.ledger.verified
            assert status(tmp_path)["zero_open_verified"] and g.killed
        (tmp_path / "KILL").unlink()  # File deletion alone isn't explicit clearance.
        with connect(tmp_path, mock) as g:
            assert not g.start(background=False) and g.killed
        with connect(tmp_path, mock) as g:
            assert g.clear_kill() and not g.killed
            assert g.start(background=False)
            g.on_market_tick(book())
            g.submit(message())
            (tmp_path / "KILL").touch()
            g.poll()
            assert g.killed and g.ledger.verified and not mock.opened()


def test_mtm_daily_loss_cancels_without_a_new_order(tmp_path):
    with exchange() as mock, connect(tmp_path, mock, limits=Limits(daily_loss=10)) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        g.submit(message(bid=101))
        g.submit(message())
        with pytest.raises(RiskRejected, match="daily_loss"):
            g.on_market_tick(book(95, 97))
        assert g.ledger.halt == "daily_loss" and g.ledger.verified
        assert not mock.opened() and mock.position == g.ledger.position == 4


class PowerCut(BaseException):
    """Simulate process death, bypassing normal Exception handlers."""


def test_funding_survives_crash_before_comparison_completes(tmp_path, monkeypatch):
    with exchange("futures") as mock:
        with connect(tmp_path, mock) as g:
            assert g.start(background=False)
            mock.fund(37, "-0.125", duplicate=True)
            append = g.journal.append

            def power_cut(event, **fields):
                append(event, **fields)
                if event == "funding":
                    raise PowerCut

            monkeypatch.setattr(g.journal, "append", power_cut)
            with pytest.raises(PowerCut):
                g.reconcile()
        with connect(tmp_path, mock) as restarted:
            assert restarted.start(background=False)
            assert restarted.ledger.funding_total == mock.wallet == Decimal("-0.125")
            assert len(records(tmp_path, "funding")) == 1


def test_failed_comparison_cannot_move_trade_cursor(tmp_path):
    with exchange() as mock, connect(tmp_path, mock) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        live, = g.submit(message())
        mock.disconnect()
        mock.fill(live.client_id, 2)
        mock.wallet += 1
        assert not g.reconcile() and g.killed
        assert g.ledger.position == 2
        assert status(tmp_path)["trade_cursor"] == 0 and not records(tmp_path, "trade-cursor")


def test_crash_and_restart_at_every_journal_write(tmp_path, monkeypatch):
    original = Journal.append
    intent = message(bid=101)

    def scenario(path, mock):
        with connect(path, mock) as g:
            assert g.start(background=False)
            g.on_market_tick(book())
            mock.inject(drop=True, partial=2)
            g.submit(intent, kind=Kind.LIMIT)
            g.submit(message(bid=101), kind=Kind.MARKET)
            mock.inject(reject=True)
            g.submit(message())
            g.submit(message(), kind=Kind.IOC)
            g.submit(message())
            assert g.kill()
        with connect(path, mock) as g:
            assert g.clear_kill()

    with exchange(spot_fee_rate=Decimal("0.001")) as mock:
        scenario(tmp_path / "baseline", mock)
    records = [json.loads(line)["record"] for line in
               (tmp_path / "baseline" / "orders.jsonl").read_text().splitlines()]
    assert {r["event"] for r in records} >= {
        "scope", "baseline", "command", "order", "fill", "trade-cursor", "day", "halt", "zero-open", "clear",
    }
    assert {r["order"]["state"] for r in records if r["event"] == "order"} == set(State)
    for cut in range(1, len(records) + 1):
        path = tmp_path / str(cut)

        def crash(self, *args, **kwargs):
            original(self, *args, **kwargs)
            if self.count == cut:
                raise PowerCut

        with exchange(spot_fee_rate=Decimal("0.001")) as mock:
            with monkeypatch.context() as patch:
                patch.setattr(Journal, "append", crash)
                with pytest.raises(PowerCut):
                    scenario(path, mock)
            posts = mock.calls["new"]
            with connect(path, mock) as recovered:
                running = recovered.start(background=False)
                assert recovered.killed or recovered.ledger.position == mock.position
                if running:
                    recovered.on_market_tick(book())
                    if posts:
                        recovered.submit(intent, kind=Kind.LIMIT)
                    assert recovered.reconcile()
                    assert recovered.guard.net_pos == recovered.ledger.position == mock.position
                    assert recovered.ledger.base_holdings(INST.lot) == mock.base_balance
                    assert recovered.ledger.base_fees == mock.position * Decimal("0.001")
                else:
                    assert recovered.killed and not mock.opened()
                assert mock.calls["new"] == posts


def test_power_cut_after_matching_before_persisting_response(tmp_path, monkeypatch):
    intent = message(bid=101)
    with exchange(spot_fee_rate=Decimal("0.001")) as mock:
        with connect(tmp_path, mock) as g:
            assert g.start(background=False)
            g.on_market_tick(book())
            original = g.client.request

            def crash(op, *args, **kwargs):
                result = original(op, *args, **kwargs)
                if op == "new":
                    raise PowerCut
                return result

            monkeypatch.setattr(g.client, "request", crash)
            with pytest.raises(PowerCut):
                g.submit(intent)
            assert mock.position == 4 and g.ledger.position == 0
        with connect(tmp_path, mock) as recovered:
            assert recovered.start(background=False)
            assert recovered.submit(intent)[0].state == State.FILLED
            assert mock.calls["new"] == 1 and mock.calls["query"] >= 1
            assert mock.position == recovered.guard.net_pos == recovered.ledger.position
            assert recovered.ledger.base_fees == Decimal("0.004")
            assert mock.base_balance == Decimal("3.996")


@pytest.mark.parametrize("venue", ["spot", "futures"])
@pytest.mark.parametrize("seed", range(13031, 13056))
def test_conservation_under_seeded_fault_schedules(tmp_path, venue, seed):
    rng = random.Random(seed)
    # Use compatible pairs so one fault cannot mask the other. A ban is terminal
    # and may occur only on the last step; an early halt must not make a case pass.
    schedule = rng.sample([
        {"duplicate": True, "reorder": True}, {"partial": 2, "reorder": True},
        {"partial": 1, "disconnect": True}, {"duplicate": True, "drop": True},
        {"reorder": True, "status": 503}, {"duplicate": True, "delay": 0.002},
        {"reject": True, "delay": 0.002}, {"partial": 3, "status": 500},
        {"partial": 2, "duplicate": True}, {"delay": 0.002, "disconnect": True},
        {"partial": 2, "drop": True}, {"status": 502, "disconnect": True},
    ], 7)
    schedule.append(rng.choice([{"status": 429, "delay": 0.002}, {"status": 418, "delay": 0.002},
                                {"reorder": True, "drop": True}]))
    # Independent cashbook driven solely by the requests and scheduled faults,
    # not by mock responses, gateway conversion helpers or the local fill log.
    rate = Decimal("0.001")
    opening = 40 if venue == "spot" else 0
    base, quote = Decimal(opening), Decimal(10_000)
    gross = 0
    base_fees = quote_fees = Decimal(0)
    with exchange(venue, base_lots=opening, quote=quote, spot_fee_rate=rate) as mock, connect(
        tmp_path, mock, weight_limit=1200, initial_base_lots=opening, initial_quote=quote,
    ) as g:
        assert g.start(background=False)
        for seq, fault in enumerate(schedule):
            g.on_market_tick(book())
            mock.inject(**fault)
            action = rng.choice([ACT_NEW_ASK, ACT_NEW_BID])
            g.submit(message(action, bid=101, ask=99, seq=seq))
            if not fault.get("reject") and fault.get("status") not in (418, 429):
                qty = fault.get("partial", 4)
                gross += qty if action == ACT_NEW_BID else -qty
                if venue == "spot" and action == ACT_NEW_BID:
                    base += qty * (1 - rate)
                    quote -= qty * 101
                    base_fees += qty * rate
                elif venue == "spot":
                    base -= qty
                    quote += qty * 99 * (1 - rate)
                    quote_fees += qty * 99 * rate
            reconciled = g.reconcile()
            assert g.killed == (fault.get("status") in (418, 429))
            assert g.killed or reconciled
            assert gross == g.ledger.position == g.guard.net_pos == mock.position - opening
            assert (base_fees, quote_fees) == (g.ledger.base_fees, g.ledger.fees)
            cash_change = g.ledger.cash_ticks if venue == "spot" else g.ledger.realized
            assert quote == mock.wallet == g.ledger.baseline_quote + cash_change - quote_fees
            if venue == "spot":
                assert base == mock.base_balance == g.ledger.base_holdings(INST.lot)
        assert mock.calls["new"] == len(schedule) == 8
