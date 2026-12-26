"""State reducer, exact grids, risk arithmetic and dry-run invariants."""

from __future__ import annotations

import random
import socket
import time
from dataclasses import asdict, replace
from decimal import Decimal

import pytest

from tickforge.execution import Filters, Gateway, Instrument, Kind, Limits, Order, RiskRejected, State
from tickforge.execution.journal import WriterBusy, status
from tickforge.execution.model import Discrepancy, Fill, Ledger, Update
from tickforge.execution.risk import DAY_NS, Risk, units
from tickforge.execution.transport import REMOTE_HOSTS, VenueError, _check_destination
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL, ACT_NEW_BID, ACT_QUOTE_BOTH, MSG_BOOK_DELTA, MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT, SIDE_BID, OrderMsg, TickMsg,
)

INST = Instrument(tick=1, lot=1)
NEW = Order("order", True, 100, 6, Kind.LIMIT, 1)
ACK = Update("order", 17, State.LIVE, 0, True, 100, 6, Kind.LIMIT)


def test_500_permutations_of_fills_acks_and_terminal_reports():
    rng = random.Random(70913)
    for trial in range(500):
        ledger = Ledger()
        ledger.apply({"event": "scope", "scope": {"venue": "spot", "lot": "1", "base_lots": 0, "quote": "0"}})
        ledger.apply({"event": "order", "order": asdict(NEW)})
        fills = [Fill(i, 17, True, 100 - i, qty, 1000 + i, base_fee=qty * Decimal("0.001"))
                 for i, qty in enumerate((3, 1, 2), 1)]
        terminal = (State.CANCELLED, State.EXPIRED, State.FILLED)[trial % 3]
        if terminal != State.FILLED:
            fills.pop()
        total = sum(f.qty for f in fills)
        events = [ACK, replace(ACK, state=State.PARTIAL, executed=3),
                  replace(ACK, state=terminal, executed=total), *fills]
        events += rng.choices(events, k=rng.randrange(1, 9))
        rng.shuffle(events)
        for event in events:
            if isinstance(event, Fill):
                ledger.apply({"event": "fill", "id": "order", "fill": event.record()})
            else:
                current = ledger.orders["order"]
                ledger.apply({"event": "order", "order": asdict(current.update(event))})
            assert 0 <= ledger.position == ledger.orders["order"].filled <= total
            assert ledger.base_holdings(INST.lot) == ledger.position * Decimal("0.999")
        assert ledger.orders["order"].state == terminal
        assert not ledger.active()
        assert ledger.position == total
        assert ledger.cash_ticks == -sum(f.price * f.qty for f in fills)
        assert len(ledger.trades) == len(fills)


def test_unknown_is_not_cleared_by_a_stream_ack_or_fill():
    order = NEW.unknown().update(ACK).trade(Fill(1, 17, True, 100, 6, 123))
    assert order.state == State.FILLED and order.unresolved
    assert not order.update(replace(ACK, state=State.FILLED, executed=6), queried=True).unresolved
    order = NEW.update(ACK).cancelling().trade(Fill(2, 17, True, 99, 1, 100))
    assert order.update(ACK).state == State.PENDING_CANCEL
    assert order.update(replace(ACK, executed=1, state=State.CANCELLED)).state == State.CANCELLED
    with pytest.raises(Discrepancy):
        order.trade(Fill(3, 17, True, 99, 6, 101))
    with pytest.raises(Discrepancy):
        order.update(replace(ACK, exchange_id=18))
    with pytest.raises(Discrepancy):
        NEW.update(replace(ACK, state=State.REJECTED)).trade(Fill(0, 17, True, 99, 1, 102))


def test_conservative_decimal_rounding_and_no_rounding_up_to_minimum():
    inst = Instrument(tick="0.01", lot="0.001")
    filters = Filters("0.05", "0.003", "0.01", market_step="0.006")
    for p in range(1000, 1020):
        for q in range(6, 21):
            buy = filters.normalize(inst, "a", True, p, q, Kind.LIMIT, 0)
            sell = filters.normalize(inst, "b", False, p, q, Kind.MARKET, 0)
            assert buy.price <= p <= sell.price
            assert buy.price % 5 == sell.price % 5 == 0
            assert 0 < buy.qty <= q and buy.qty % 3 == 0
            assert 0 < sell.qty <= q and sell.qty % 6 == 0
    with pytest.raises(RiskRejected):
        Filters("0.05", "0.003", 5).normalize(inst, "a", True, 1000, 6, Kind.LIMIT, 0)
    with pytest.raises(RiskRejected):
        filters.normalize(inst, "b", False, 1000, 1, Kind.LIMIT, 0)
    with pytest.raises(Discrepancy):
        units(Decimal("0.0009"), inst.lot)
    with pytest.raises(ValueError):
        Filters(0, 1, 0)
    with pytest.raises(ValueError):
        Limits(max_order_lots=21)
    with pytest.raises(ValueError):
        Limits(daily_loss="NaN")


def test_last_mile_risk_does_not_net_opposite_orders_or_trust_message_clock():
    now = 500 * DAY_NS
    ledger = Ledger()
    ledger.day = now // DAY_NS
    risk = Risk(INST, Limits(max_position_lots=10, stale_ns=50), ledger)
    risk.observe(TickMsg(now, 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=99, ask_px=101), now)
    ledger.apply({"event": "order", "order": asdict(replace(NEW, client_id="bid", state=State.PARTIAL, filled=2))})
    ledger.apply({"event": "order", "order": asdict(replace(NEW, client_id="ask", state=State.LIVE, buy=False, price=101))})
    ledger.position = 1
    with pytest.raises(RiskRejected, match="worst_position"):
        risk.check(NEW, now, killed=False)
    risk.check(replace(NEW, qty=5), now, killed=False)
    with pytest.raises(RiskRejected, match="worst_position"):
        risk.check(replace(NEW, buy=False, price=101), now, killed=False)
    with pytest.raises(RiskRejected, match="kill_switch"):
        risk.check(NEW, now, killed=True)
    with pytest.raises(RiskRejected, match="price_collar"):
        risk.check(replace(NEW, price=200), now, killed=False)
    with pytest.raises(RiskRejected, match="self_cross"):
        risk.check(replace(NEW, price=101), now, killed=False)
    with pytest.raises(RiskRejected, match="order_size"):
        risk.check(replace(NEW, qty=21), now, killed=False)
    risk.limits = Limits(max_notional=500, stale_ns=50)
    with pytest.raises(RiskRejected, match="gross_notional"):
        risk.check(NEW, now, killed=False)
    ledger.apply({"event": "order", "order": asdict(ledger.orders["ask"].unknown())})
    with pytest.raises(RiskRejected, match="unresolved"):
        risk.check(NEW, now, killed=False)
    risk.observe(TickMsg(now + 51, 2, 1, MSG_BOOK_DELTA, side=SIDE_BID, bid_px=99), now + 51)
    with pytest.raises(RiskRejected, match="stale_market"):
        risk.check(NEW, now + 51, killed=False)  # Updating one side cannot refresh the other.


def test_dry_run_is_offline_and_idempotent_across_restart(tmp_path, monkeypatch):
    def no_socket(*args, **kwargs):
        pytest.fail("dry run tried to connect")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setenv("TICKFORGE_TESTNET_MODE", "testnet")
    monkeypatch.setenv("TICKFORGE_TESTNET_HOST", "https://not-allowed.invalid")
    quote = OrderMsg(time.time_ns(), 7, 1, ACT_QUOTE_BOTH, bid_px=99, ask_px=101, bid_qty=2, ask_qty=2)
    limits = Limits(max_orders=2, window_ns=60_000_000_000)
    with Gateway(tmp_path, instrument=INST, limits=limits, initial_base_lots=2) as g:
        assert g.start(background=False)
        with pytest.raises(RiskRejected, match="stale_market"):
            g.submit(quote)
        g.on_market_tick(TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=99, ask_px=101))
        orders = g.submit(quote)
        assert len(orders) == 2 and orders == g.submit(quote)
        assert all(o.kind == Kind.POST_ONLY for o in orders)
        assert g.ledger.position == 0 and g.client is None
        assert status(tmp_path)["scope"]["mode"] == "dry-run"
        with pytest.raises(WriterBusy):
            Gateway(tmp_path)
        with pytest.raises(RiskRejected, match="conflicting_retry"):
            g.submit(replace(quote, bid_qty=3))
        with pytest.raises(RiskRejected, match="invalid_market"):
            g.on_market_tick(TickMsg(time.time_ns(), 3, 1, MSG_FILL_REPORT, bid_qty=10))
    with Gateway(tmp_path, instrument=INST, limits=limits, initial_base_lots=2) as g:
        assert g.start(background=False)
        g.on_market_tick(TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=99, ask_px=101))
        assert g.submit(quote) == orders
        g.submit(replace(quote, action=ACT_CANCEL_ALL))
        with pytest.raises(RiskRejected, match="order_rate"):
            g.submit(replace(quote, seq_num=8, action=ACT_NEW_BID, ts_ns=1))
        assert not g.ledger.active()
    with pytest.raises(ValueError, match="scope"):
        Gateway(tmp_path, instrument=Instrument(tick=2, lot=1))


def test_torn_tail_repaired_before_next_append_and_corrupt_line_refused(tmp_path):
    with Gateway(tmp_path) as g:
        assert g.start(background=False)
    path = tmp_path / "orders.jsonl"
    original = path.read_bytes()
    path.write_bytes(original + b'{"v":1,"n":2,"record":')
    assert status(tmp_path)["scope"]["mode"] == "dry-run"
    with Gateway(tmp_path) as g:
        assert g.kill()
    assert path.read_bytes().startswith(original)
    assert status(tmp_path)["zero_open_verified"]
    path.write_bytes(path.read_bytes().replace(b'"v":1', b'"v":2', 1))
    with pytest.raises(ValueError, match="invalid execution journal"):
        Gateway(tmp_path)


def test_fees_alone_trip_the_daily_loss_limit():
    # A flat book traded at mid has no price loss; only commissions count against it.
    ledger = Ledger()
    ledger.day = 500
    risk = Risk(INST, Limits(daily_loss=10), ledger)
    risk.observe(TickMsg(1, 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=99, ask_px=101), 1)
    ledger.fees = Decimal("9.99")
    assert risk.equity() == Decimal("-9.99") and not risk.loss_breached()
    ledger.fees = Decimal(10)
    assert risk.loss_breached()


def test_repeated_funding_record_is_counted_once():
    ledger = Ledger()
    ledger.apply({"event": "scope", "scope": {"venue": "futures", "lot": "1", "base_lots": 0, "quote": "0"}})
    item = {"transaction_id": 5, "time_ms": 1, "amount": "-2.5"}
    for _ in range(2):
        ledger.apply({"event": "funding", "item": item})
    assert ledger.funding_total == Decimal("-2.5")


def test_unreadable_kill_switch_stops_trading(tmp_path, monkeypatch):
    with Gateway(tmp_path) as g:
        assert not g.killed

        def denied(self):
            raise PermissionError(13, "denied")

        with monkeypatch.context() as patch:
            patch.setattr(type(tmp_path), "lstat", denied)
            assert g.killed


def test_plain_text_or_wrong_port_never_reaches_a_remote_host():
    for host in REMOTE_HOSTS:
        _check_destination(host, 443, True, local=False)
        for port, secure, local in ((443, False, False), (80, True, False), (443, True, True)):
            with pytest.raises(VenueError):
                _check_destination(host, port, secure, local=local)
