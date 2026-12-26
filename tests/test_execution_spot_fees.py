"""Spot custody, marked fee risk and funded sells. All I/O is loopback only."""

from __future__ import annotations

import json
import secrets
import shutil
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

import pytest

from tickforge.execution import Fill, Filters, Gateway, Instrument, Kind, Limits, Order, RiskRejected, State
from tickforge.execution import binance as api
from tickforge.execution.journal import status
from tickforge.execution.mock import MockExchange
from tickforge.execution.model import Ledger
from tickforge.execution.risk import Risk
from tickforge.protocol.wire import ACT_NEW_ASK, ACT_NEW_BID, MSG_BOOK_SNAPSHOT_L1, OrderMsg, TickMsg

# Deliberately not BTC, and neither grid is one. Eight lots = 1 ETH; mid = 100 USDT.
INST = Instrument("ETHUSDT", 7, tick="0.25", lot="0.125")
RATE = Decimal("0.001")


@pytest.fixture(autouse=True)
def fake_keys(monkeypatch):
    for name in ("API_KEY", "API_SECRET"):
        monkeypatch.setenv("TICKFORGE_TESTNET_" + name, secrets.token_hex(16))


def book(bid=399, ask=401):
    return TickMsg(time.time_ns(), 1, 7, MSG_BOOK_SNAPSHOT_L1, bid_px=bid, ask_px=ask)


def buy(qty=8, px=401):
    return OrderMsg(time.time_ns(), 2, 7, ACT_NEW_BID, bid_px=px, bid_qty=qty)


def sell(qty=8, px=399):
    return OrderMsg(time.time_ns(), 3, 7, ACT_NEW_ASK, ask_px=px, ask_qty=qty)


def exchange(*, venue="spot", rate=RATE, opening=0):
    return MockExchange(venue, INST, bid=399, ask=401, base_lots=opening, quote=1000, spot_fee_rate=rate)


@contextmanager
def running(path, mock, *, opening=0, **kwargs):
    with Gateway(path, venue=mock.venue, instrument=INST, testnet=True, local_ports=mock.ports,
                 initial_base_lots=opening, initial_quote=1000, **kwargs) as gateway:
        assert gateway.start(background=False)
        gateway.on_market_tick(book())
        yield gateway


def drain(g, predicate):
    deadline = time.monotonic() + 2
    while not predicate() and time.monotonic() < deadline:
        g.poll()
        time.sleep(0.005)
    assert predicate()


def entries(path, kind):
    rows = (json.loads(line)["record"] for line in (path / "orders.jsonl").read_text().splitlines())
    return [r for r in rows if r["event"] == kind]


def metrics(g):
    return {name: Decimal(value) for name, value in
            (line.split() for line in g.telemetry.render().decode().splitlines())}


def test_decoder_keeps_sub_lot_base_commission_exact():
    row = dict(symbol="ETHUSDT", orderId=12, id=3, price="100.25", qty="1.0", time=12345,
               commission="0.000000000000000123", commissionAsset="ETH", isBuyer=True)
    fill, = api.decode("trades", [row], INST, True)
    assert isinstance(fill.base_fee, Decimal) and fill.base_fee == Decimal("123e-18")
    assert fill.fee == "0" and fill.qty == 8
    assert Fill.from_record(json.loads(json.dumps(fill.record()))) == fill


def fee_ledger():
    ledger = Ledger()
    ledger.apply({"event": "scope", "scope": {
        "venue": "spot", "symbol": "ETHUSDT", "base_lots": 2, "lot": "0.125", "quote": "1000",
    }})
    order = Order("b", True, 401, 8, Kind.LIMIT, 1)
    ledger.apply({"event": "order", "order": asdict(order)})
    fill = Fill(10, 1, True, 401, 8, 1000, base_fee=Decimal("0.001"))
    record = {"event": "fill", "id": "b", "fill": fill.record()}
    ledger.apply(record)
    return ledger, record


def test_base_fee_debits_holdings_not_wire_lots():
    ledger, _ = fee_ledger()
    assert ledger.position == 8 and ledger.cash_ticks == -3208
    assert ledger.traded_base(INST.lot) == Decimal("0.999")
    assert ledger.base_holdings(INST.lot) == Decimal("1.249")


def test_duplicate_fill_never_debits_base_twice():
    ledger, record = fee_ledger()
    ledger.apply(record)
    ledger.apply(record)
    assert len(ledger.trades) == 1 and ledger.position == 8
    assert ledger.base_fees == Decimal("0.001") and ledger.fees == 0


def test_current_half_tick_mark_revalues_base_fee(tmp_path):
    with exchange() as mock, running(tmp_path, mock) as g:
        g.submit(buy())
        assert g.risk.equity() == Decimal("-0.350")  # -100.25 + 0.999 × 100
        g.on_market_tick(book(439, 442))
        g.poll()
        # Not the fill price, bid, ask, integer mid, or a fixed USDT fee.
        assert g.risk.equity() == Decimal("9.764875")  # -100.25 + 0.999 × 110.125
        assert metrics(g)["tickforge_day_loss_usdt"] == Decimal("-9.764875")


def test_base_fee_alone_trips_daily_loss(tmp_path):
    with exchange() as mock, running(tmp_path, mock, limits=Limits(daily_loss="0.10")) as g:
        order, = g.submit(buy(px=400))
        mock.fill(order.client_id, 8)  # Exactly at the opening mark. No trading loss.
        assert not g.reconcile() and g.killed and g.ledger.halt == "daily_loss"
        assert g.ledger.verified and not mock.opened()
        assert metrics(g)["tickforge_day_loss_usdt"] == Decimal("0.10")


@pytest.mark.parametrize("full", [False, True])
def test_reconciliation_subtracts_base_fee_exactly(tmp_path, full):
    with exchange() as mock, running(tmp_path, mock) as g:
        order, = g.submit(buy(px=400))
        mock.disconnect()
        mock.fill(order.client_id, 8, commission="0.000000000000000123")
        assert g.reconcile(full=full) and mock.base_balance == Decimal("0.999999999999999877")
        mock.base_balance += Decimal("0.000000000000000001")
        assert not g.reconcile(full=full) and g.killed


def test_oversize_sell_never_reaches_venue_and_dust_is_visible(tmp_path):
    with exchange() as mock, running(tmp_path, mock) as g:
        g.submit(buy())
        refused = sell()
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(refused)
        assert mock.calls["new"] == 1 and mock.free_base == Decimal("0.999")
        rejection, = g.submit(refused)  # Same ID does not become a different-sized order.
        assert rejection.qty == 8 and rejection.state == State.REJECTED and rejection.sent_ns == 0
        assert entries(tmp_path, "order")[-1]["order"]["qty"] == 8
        sold, = g.submit(sell(7))
        assert sold.filled == 7 and mock.calls["new"] == 2 and g.reconcile(full=True)
        assert g.ledger.position == g.guard.net_pos == 1
        assert g.ledger.fees == Decimal("0.08728125") and mock.wallet == Decimal("986.94396875")
        assert mock.free_base == Decimal("0.124")
        report, gauges = status(tmp_path), metrics(g)
        for name, expected in (("base_balance", "0.124"), ("base_dust", "0.124"), ("base_fees", "0.001")):
            assert Decimal(report[name]) == gauges["tickforge_" + name] == Decimal(expected)


def test_account_free_is_a_separate_cap_and_exact_coverage_works(tmp_path):
    with exchange(opening=10) as mock, running(tmp_path, mock, opening=10) as g:
        mock.extra_base_lock = Decimal("0.25")
        assert mock.free_base == 1 and g.reconcile()
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(sell(9))
        assert mock.calls["new"] == 0
        assert g.submit(sell(8))[0].filled == 8
        assert mock.free_base == 0 and g.reconcile()


def test_resting_sell_locks_and_partial_fill_not_double_counted(tmp_path):
    with exchange(opening=8) as mock, running(tmp_path, mock, opening=8) as g:
        order, = g.submit(sell(7, 401))
        assert mock.locked_base == Decimal("0.875")
        mock.fill(order.client_id, 3, duplicate=True, reorder=True)
        assert g.reconcile() and mock.free_base == Decimal("0.125")
        assert mock.locked_base == Decimal("0.500") and g.ledger.position == -3
        # The local reservation is needed even if the venue snapshot is stale.
        extra = Order("other", False, 401, 2, Kind.LIMIT, 1)
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.risk.check(extra, time.time_ns(), killed=False, free_base=mock.base_balance)
        g.risk.check(replace(extra, qty=1), time.time_ns(), killed=False, free_base=mock.free_base)
        # Replacement must release the old lock but never restore the traded 3 lots.
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(sell(6, 402))
        assert mock.calls["new"] == 1 and not mock.opened()
        assert g.submit(sell(5))[0].filled == 5 and mock.free_base == 0


def test_pending_buy_does_not_finance_sell_after_partial_fill(tmp_path):
    with exchange() as mock, running(tmp_path, mock) as g:
        order, = g.submit(buy(px=399))
        mock.disconnect()
        mock.fill(order.client_id, 4)
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(sell(4))
        assert g.ledger.position == 4 and mock.calls["new"] == 1
        assert not mock.opened() and mock.free_base == Decimal("0.4995")
        assert g.submit(sell(3))[0].filled == 3


def test_spot_sell_grid_cannot_shrink_request_and_dry_run_checks_balance(tmp_path):
    with Gateway(tmp_path, instrument=INST, initial_base_lots=4, dry_filters=Filters("0.25", "0.25", "5")) as g:
        assert g.start(background=False)
        g.on_market_tick(book())
        with pytest.raises(RiskRejected, match="sell_grid_reduction"):
            g.submit(sell(3))
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(sell(6))
        assert not g.ledger.active() and g.client is None


def test_software_limits_cover_wire_and_net_short_exposure():
    ledger, _ = fee_ledger()
    risk = Risk(INST, Limits(max_position_lots=8), ledger)
    assert not risk.position_ok([Order("b2", True, 399, 1, Kind.LIMIT, 1)])
    ledger.position = -8
    assert not risk.position_ok([])  # -1.001 ETH after base fees, though the wire says -8.
    ledger.position = 0
    ledger.baseline_base = Decimal("10")
    assert not risk.position_ok([Order("s", False, 401, 8, Kind.LIMIT, 1)])
    ledger.day = time.time_ns() // 86_400_000_000_000
    ledger.cash_ticks = 0
    risk.observe(book(), time.time_ns())
    risk.limits = Limits(max_notional="12.60")
    with pytest.raises(RiskRejected, match="gross_notional"):
        risk.check(Order("b3", True, 399, 1, Kind.LIMIT, 1), time.time_ns(), killed=False)


def test_duplicate_reordered_late_trades_restart_and_both_scans(tmp_path):
    with exchange() as mock:
        with running(tmp_path, mock) as g:
            mock.next_trade_id = 1000
            order, = g.submit(buy(px=399))
            mock.fill(order.client_id, 4, reorder=True, duplicate=True)
            drain(g, lambda: len(g.ledger.trades) == 2)
            assert g.reconcile() and g.ledger.trade_cursor == 1002
            mock.disconnect()
            mock.next_trade_id = 990
            mock.fill(order.client_id, 4)
            assert g.reconcile() and mock.trade_cursors[-1] == 970
            assert g.ledger.base_fees == Decimal("0.001") and g.ledger.trade_cursor == 1002
            assert len(entries(tmp_path, "fill")) == 3
        with running(tmp_path, mock) as restarted:
            assert mock.trade_cursors[-1] == 0 and restarted.reconcile(full=True)
            assert restarted.guard.net_pos == restarted.ledger.position == 8
            assert set(restarted.ledger.trades) == {990, 1000, 1001}
            assert restarted.ledger.base_fees == Decimal("0.001")
            assert restarted.risk.equity() == Decimal("0.15")
            assert len(entries(tmp_path, "fill")) == 3


def test_mixed_commission_currencies_on_one_order_then_conflicting_duplicate(tmp_path):
    with exchange() as mock, running(tmp_path, mock) as g:
        order, = g.submit(buy(px=400))
        mock.fill(order.client_id, 2, commission_asset="USDT", commission="0.03")
        mock.fill(order.client_id, 3, commission_asset="ETH", commission="0.0005")
        mock.fill(order.client_id, 3, commission_asset="BNB", commission="0")
        drain(g, lambda: len(g.ledger.trades) == 3)
        mock.trades[2]["commissionAsset"] = None
        assert g.reconcile(full=True) and g.ledger.fees == Decimal("0.03")
        assert g.ledger.base_fees == Decimal("0.0005") and g.risk.equity() == Decimal("-0.08")
        mock.trades[1]["commissionAsset"] = "USDT"
        assert not g.reconcile() and g.ledger.halt == "invalid_commission"
        assert len(entries(tmp_path, "fill")) == 3


def test_zero_commission_sell_all_and_base_charged_sell(tmp_path):
    with exchange(rate=Decimal(0)) as mock, running(tmp_path, mock) as g:
        g.submit(buy())
        assert g.submit(sell())[0].filled == 8 and mock.free_base == 0
        assert g.ledger.base_fees == 0 and g.ledger.fees == 0
        g.submit(buy())
        mock.inject(commission_asset="ETH", commission="0.0004")
        g.submit(sell(7))
        assert g.reconcile() and g.ledger.base_fees == Decimal("0.0004")
        assert mock.free_base == Decimal("0.1246")


@pytest.mark.parametrize("source", ["rest", "stream"])
def test_third_asset_latches_and_alerts(tmp_path, source):
    alerts = []
    with exchange() as mock, running(tmp_path, mock, on_alert=alerts.append) as g:
        order, = g.submit(buy(px=400))
        if source == "rest":
            mock.disconnect()
        mock.fill(order.client_id, 2, commission_asset="BNB", commission="0.0001")
        if source == "rest":
            assert not g.reconcile()
        else:
            drain(g, lambda: g.killed)
            assert "stream_gap" not in alerts
        assert g.killed and g.ledger.halt == "unsupported_commission_asset"
        assert "unsupported_commission_asset" in alerts and not mock.opened()
        assert not g.ledger.trades and not g.ledger.verified


@pytest.mark.parametrize(("asset", "amount"), [
    ("ETH", "0.010000000000000001"), ("USDT", "1.002500000000000001"), ("ETH", "-0.0001"),
])
def test_implausible_commission_is_a_discrepancy(tmp_path, asset, amount):
    with exchange() as mock, running(tmp_path, mock) as g:
        mock.inject(commission_asset=asset, commission=amount)
        with pytest.raises(RiskRejected, match="execution_halted"):
            g.submit(buy())
        assert g.ledger.halt == "invalid_commission" and not g.ledger.trades


def test_futures_keep_signed_quote_fees_and_no_spot_sell_constraint(tmp_path):
    with exchange(venue="futures") as mock, running(tmp_path, mock) as g:
        mock.inject(commission="-0.125", commission_asset="USDT")
        assert g.submit(sell())[0].filled == 8
        assert g.reconcile() and g.ledger.position == -8 and g.ledger.base_fees == 0
        assert g.ledger.fees == Decimal("-0.125") and mock.wallet == Decimal("1000.125")
        assert "base_dust" not in status(tmp_path)
        mock.inject(commission="0.001", commission_asset="ETH")
        with pytest.raises(RiskRejected):
            g.submit(buy())
        assert g.ledger.halt == "unsupported_commission_asset"


def test_legacy_v1_journal_replays_without_rewriting_or_reinterpreting_fee(tmp_path):
    # Captured with the unmodified 4ad64ea Gateway + loopback mock before this change.
    source = Path(__file__).parent / "fixtures" / "execution_v1" / "orders.jsonl"
    path = tmp_path / "orders.jsonl"
    shutil.copyfile(source, path)
    legacy, = entries(tmp_path, "fill")
    assert "base_fee" not in legacy["fill"]
    inst = Instrument(tick=1, lot=1)
    with MockExchange("spot", inst, base_lots=6, quote=Decimal("603.75")) as mock:
        mock.trades.append(dict(symbol="BTCUSDT", orderId=1, id=1, price="99", qty="4",
                                commission="0.25", commissionAsset="USDT", isBuyer=True,
                                time=legacy["fill"]["time_ms"]))
        with Gateway(tmp_path, testnet=True, instrument=inst, local_ports=mock.ports) as g:
            assert g.start(background=False) and g.reconcile(full=True)
            assert g.ledger.position == g.guard.net_pos == 4 and g.ledger.cash_ticks == -396
            assert g.ledger.fees == Decimal("0.25") and g.ledger.base_fees == 0
            assert g.ledger.base_holdings(inst.lot) == 6 and g.ledger.trade_cursor == 2
            assert path.read_bytes() == source.read_bytes()
