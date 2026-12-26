"""Clock-accelerated quota, stream ordering and long-run loopback tests."""

from __future__ import annotations

import http.client
import random
import secrets
from contextlib import contextmanager
from decimal import Decimal

import pytest

from tickforge.execution import Gateway, Instrument, RiskRejected, State
from tickforge.execution import binance as api
from tickforge.execution.budget import Budget, Window
from tickforge.execution.mock import MockExchange
from tickforge.execution.transport import Backoff, RequestBudget
from tickforge.protocol.wire import (
    ACT_CANCEL_ALL, ACT_NEW_ASK, ACT_NEW_BID, ACT_QUOTE_BOTH, MSG_BOOK_SNAPSHOT_L1, OrderMsg, TickMsg,
)

INST = Instrument("ETHUSDT", 7, tick="0.01", lot="0.01")
RATE = Decimal("0.001")
BID, ASK = 99_999, 100_001


class Clock:
    """Only exchange and gateway time advance. Socket deadlines still use real time."""

    def __init__(self):
        self.ms = 0
        self.seq = 0

    def monotonic(self):
        return 10_000 + self.ms / 1000

    def time_ns(self):
        return 1_800_000_000_000_000_000 + self.ms * 1_000_000

    def tick(self, g, ms=0):
        self.ms += ms
        self.seq += 1
        g.on_market_tick(TickMsg(self.time_ns(), self.seq, 7, MSG_BOOK_SNAPSHOT_L1, bid_px=BID, ask_px=ASK))

    def order(self, buy=True, qty=6, passive=0):
        self.seq += 1
        bid, ask = (BID - passive, ASK + passive) if passive else (ASK, BID)
        return OrderMsg(self.time_ns(), self.seq, 7, ACT_NEW_BID if buy else ACT_NEW_ASK,
                        bid_px=bid, ask_px=ask, bid_qty=qty, ask_qty=qty)

    def cancel(self):
        self.seq += 1
        return OrderMsg(self.time_ns(), self.seq, 7, ACT_CANCEL_ALL)


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    for name in ("API_KEY", "API_SECRET"):
        monkeypatch.setenv("TICKFORGE_TESTNET_" + name, secrets.token_hex(16))


@contextmanager
def session(path, venue="spot", *, opening=None, venue_settings=None, **settings):
    clock, alerts = Clock(), []
    if opening is None:
        opening = 50 if venue == "spot" else 0
    with MockExchange(venue, INST, bid=BID, ask=ASK, quote=20_000, base_lots=opening,
                      spot_fee_rate=RATE, clock=clock, **(venue_settings or {})) as mock:
        with Gateway(path, venue=venue, instrument=INST, testnet=True, local_ports=mock.ports,
                     initial_quote=20_000, initial_base_lots=opening, clock=clock,
                     on_alert=alerts.append, **settings) as gateway:
            assert gateway.start(background=False)
            clock.tick(gateway)
            yield clock, gateway, mock, alerts


def flush(g):
    # The pong follows any preceding private frames; no polling sleep or REST.
    assert g.client.ws.ping().wait(2)
    g.poll()


def weight(mock):
    return sum(mock.weights.values())


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_one_post_per_fill_and_no_rest_sell_or_account_read(tmp_path, venue):
    with session(tmp_path, venue) as (clock, g, mock, _):
        initial = mock.calls.copy()
        before = weight(mock)
        for i in range(60):
            clock.tick(g, 100)
            mock.inject(balance_first=i % 3 == 0, reorder=i % 4 == 0, duplicate=i % 2 == 0)
            order, = g.submit(clock.order(i % 2 == 0))
            assert order.filled == 6 and not g.killed and g.balances.matches()
            assert mock.calls["trades"] == initial["trades"]
        assert mock.calls - initial == {"new": 60}
        assert weight(mock) - before == 60 and not mock.throttles


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_temporary_balance_difference_settles_without_audit(tmp_path, venue):
    with session(tmp_path, venue) as (clock, g, mock, _):
        before = mock.calls.copy()
        mock.inject(hold_execution=True)
        g.submit(clock.order())
        clock.tick(g, 200)
        flush(g)
        assert not g.killed and not g.balances.matches() and g.ledger.position == 0
        mock.flush_events()
        flush(g)
        assert g.balances.matches() and g.ledger.position == 6
        for _ in range(3):
            clock.tick(g, 100)
            mock.inject(hold_balance=True, duplicate=True, reorder=True)
            g.submit(clock.order())
        assert not g.balances.matches()
        mock.flush_events()  # only the last snapshot, covering all three fills
        flush(g)
        assert g.balances.matches() and not g.killed and g.ledger.position == 24
        assert mock.calls - before == {"new": 4}


def test_disagreeing_stream_blocks_funded_sell(tmp_path):
    with session(tmp_path) as (clock, g, mock, _):
        mock.inject(hold_balance=True)
        g.submit(clock.order())
        assert g.ledger.position == 6 and mock.free_base > 0
        before = mock.calls.copy()
        with pytest.raises(RiskRejected, match="balance_pending"):
            g.submit(clock.order(False))
        assert before == mock.calls and not g.killed
        mock.flush_events()
        flush(g)
        assert g.submit(clock.order(False))[0].filled == 6
        # A lock appeared after the last snapshot: the venue's explicit -2010
        # is a rejection, not an ambiguous POST or a reason to liquidate.
        mock.extra_base_lock = mock.base_balance
        assert g.submit(clock.order(False))[0].state == State.REJECTED
        assert not g.killed


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_persistent_difference_triggers_one_audit_then_halt(tmp_path, venue):
    with session(tmp_path, venue, reconcile_seconds=0.5) as (clock, g, mock, alerts):
        mock.wallet += Decimal("0.000000000001")
        mock.emit_balance()
        flush(g)
        clock.tick(g, 490)
        mock.emit_balance()  # Cannot keep extending the grace period.
        flush(g)
        assert not g.killed and mock.calls["account"] == 1
        clock.tick(g, 11)
        g.poll()
        assert g.killed and mock.calls["cancel_all"] == 1
        # Startup, one coalesced mismatch + scheduled audit, one stop verification.
        assert mock.calls["account"] == 3 and "cancellation_unverified" in alerts


def test_rest_can_explain_a_stale_balance_and_coalesces_due_check(tmp_path):
    with session(tmp_path, reconcile_seconds=0.5) as (clock, g, mock, _):
        mock.wallet += 1
        mock.emit_balance()
        mock.wallet -= 1
        flush(g)
        assert not g.killed and not g.balances.matches()
        clock.tick(g, 501)
        g.poll()
        assert g.balances.matches() and not g.killed and mock.calls["account"] == 2
        g.poll()
        assert mock.calls["account"] == 2


def test_gap_and_ambiguous_post_share_one_recovery(tmp_path):
    with session(tmp_path) as (clock, g, mock, alerts):
        mock.inject(drop=True, disconnect=True)
        order, = g.submit(clock.order())
        flush(g)
        assert g.balances.matches() and order.filled == 6 and not g.killed
        assert "stream_gap" in alerts and "unknown_order" in alerts
        assert mock.calls["query"] == mock.calls["new"] == 1
        assert mock.calls["account"] == mock.calls["open"] == 2


def test_partial_assets_keep_independent_timestamps(tmp_path):
    with session(tmp_path) as (clock, g, mock, _):
        stamp = clock.time_ns() // 1_000_000

        def update(ts, asset, free, locked="0"):
            return api.stream_event({"event": {"e": "outboundAccountPosition", "u": stamp + ts,
                                               "B": [{"a": asset, "f": free, "l": locked}]}}, INST, True)

        g.balances.observe(update(2, "ETH", "0.39", "0.11"))
        assert not g.balances.matches()  # Total unchanged, but the lock isn't explained.
        g.balances.observe(update(1, "ETH", "0.50"))
        assert g.balances.free_base == Decimal("0.39")  # late, stale snapshot
        g.balances.observe(update(1, "USDT", "19999.99"))
        g.balances.observe(update(3, "ETH", "0.50"))
        assert not g.balances.matches()
        g.balances.observe(update(2, "USDT", "20000"))
        assert g.balances.matches() and mock.calls["account"] == 1


def exhaust(clock, g, *, resting=True, n=11):
    for i in range(n):
        clock.tick(g, 125)
        g.submit(clock.order(passive=1 if resting and i == n - 1 else 0))


def test_ordinary_orders_cannot_spend_reserve(tmp_path):
    with session(tmp_path, weight_limit=156) as (clock, g, mock, alerts):
        exhaust(clock, g, resting=False)
        assert g.client.used == 78 and g.client.budget.reserve == 78
        before = mock.calls.copy()
        for _ in range(3):
            clock.tick(g, 125)
            with pytest.raises(RiskRejected, match="request_budget"):
                g.submit(clock.order())
        assert not g.killed and mock.calls == before and not mock.throttles
        assert alerts.count("request_budget") == 1
        assert g.telemetry.values["request_budget_rejections_total"] == 3
        assert not g.reconcile() and not g.killed and mock.calls == before


def test_local_budget_refuses_then_resumes_without_restart(tmp_path):
    with session(tmp_path, weight_limit=156) as (clock, g, mock, alerts):
        exhaust(clock, g, resting=False)
        with pytest.raises(RiskRejected, match="request_budget"):
            g.submit(clock.order(False))
        assert not g.killed and not mock.throttles and alerts == ["request_budget"]
        clock.tick(g, 60_000)
        assert g.submit(clock.order(False))[0].filled == 6 and not g.killed
        assert g.kill()


@pytest.mark.parametrize(("venue", "limit"), [("spot", 156), ("futures", 106)])
def test_verified_kill_at_every_budget_cut(tmp_path, venue, limit):
    cuts = list(range(12))
    random.Random(702).shuffle(cuts)
    for n in cuts:
        with session(tmp_path / str(n), venue, weight_limit=limit) as (clock, g, mock, alerts):
            exhaust(clock, g, n=n)
            if n:
                assert len(mock.opened()) == 1
            if n == 11:
                assert g.client.used + g.client.budget.reserve == limit
                with pytest.raises(RiskRejected, match="request_budget"):
                    g.submit(clock.order())
            assert g.kill() and not mock.opened() and g.ledger.verified
            assert mock.calls["cancel_all"] == 1 and mock.calls["open"] >= 3
            assert "cancellation_unverified" not in alerts and not mock.throttles
            assert weight(mock) <= limit


def test_cancel_all_cannot_starve_stop_and_unknown_is_never_resent(tmp_path):
    with session(tmp_path, weight_limit=156) as (clock, g, mock, _):
        exhaust(clock, g)
        g.submit(clock.cancel())
        assert not mock.opened() and g.client.used > 78 and not g.killed
        assert g.kill() and g.ledger.verified and not mock.throttles
    with session(tmp_path / "unknown", weight_limit=156) as (clock, g, mock, _):
        exhaust(clock, g, resting=False, n=10)
        clock.tick(g, 125)
        mock.inject(drop=True)
        request = clock.order()
        assert g.submit(request)[0].needs_query
        assert g.submit(request)[0].needs_query and mock.calls["new"] == 11
        with pytest.raises(RiskRejected, match="request_budget"):
            g.submit(clock.order())
        assert g.kill() and g.ledger.verified
        assert g.ledger.position == 66 and mock.calls["query"] == 1 and not mock.throttles


def test_requests_count_locally_when_the_venue_reports_no_usage():
    budget = Budget(100, "x-used")
    assert not budget.blocked_until(0, 60, 0, "stop")
    budget.charge(60, 1)
    assert budget.blocked_until(0, 41, 0, "stop") == 60_000
    assert not budget.blocked_until(0, 40, 0, "stop") and not budget.blocked_until(60_000, 41, 0, "stop")
    budget.configure([Window(2, 10, True, "x-orders")], 0)
    budget.charge(1, 1)
    assert not budget.blocked_until(0, 1, 1, "ordinary")
    budget.charge(1, 1)
    assert budget.blocked_until(0, 1, 1, "ordinary") == 10_000 and not budget.blocked_until(0, 1, 0, "stop")


def test_external_transfer_is_audited_without_waiting_for_the_schedule(tmp_path):
    # Spot reports a deposit or withdrawal as a bare change, not as a balance.
    with session(tmp_path) as (clock, g, mock, _):
        audits = mock.calls["account"]
        with mock.lock:
            mock.wallet += 5
            mock._send({"e": "balanceUpdate", "a": "USDT", "d": "5", "T": clock.time_ns() // 1_000_000})
        flush(g)
        assert not g.killed and not g.balances.matches() and mock.calls["account"] == audits
        clock.tick(g, 600)
        flush(g)
        # Audited once, then stopped. The books still disagree, so the stop must not claim to be clean.
        assert g.killed and not g.ledger.verified and not mock.opened()
        assert mock.calls["account"] == audits + 2


def test_repeated_cancels_stop_at_the_final_floor(tmp_path):
    # A strategy that cancels in a loop may use the cancel share, never the part kept for a kill.
    with session(tmp_path, weight_limit=156) as (clock, g, mock, _):
        exhaust(clock, g)
        with pytest.raises(RiskRejected, match="request_budget"):
            for _ in range(200):
                g.submit(clock.cancel())
        assert not g.killed and g.client.used + g.client.budget.stop_floor <= g.client.weight_limit
        assert g.kill() and g.ledger.verified and not mock.opened() and not mock.throttles


def test_reserve_covers_unreported_two_sided_fills_and_pagination(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "PAGE", 2)
    with session(tmp_path, weight_limit=300) as (clock, g, mock, _):
        bid, ask = g.submit(OrderMsg(clock.time_ns(), 71, 7, ACT_QUOTE_BOTH, bid_px=BID,
                                     ask_px=ASK, bid_qty=6, ask_qty=6))
        for order in (bid, ask):
            for _ in range(6):
                mock.fill(order.client_id, 1, hold_execution=True, hold_balance=True)
        assert not g.ledger.trades and len(mock.trades) == 12
        while g.client.used + g.client.budget.reserve < g.client.weight_limit:
            g.client.request("time")
        with pytest.raises(RequestBudget):
            g.client.request("time")
        assert g.kill() and g.ledger.verified and len(g.ledger.trades) == 12
        assert g.ledger.base_holdings(INST.lot) == mock.base_balance and not mock.throttles


def test_budget_deferral_recovers_or_expires(tmp_path):
    with session(tmp_path, weight_limit=156, reconcile_seconds=4, max_reconcile_delay=2) as (clock, g, mock, alerts):
        exhaust(clock, g)
        clock.tick(g, 3000)
        g.poll()
        assert not g.killed and mock.calls["account"] == 1
        clock.tick(g, 1000)
        g.poll()
        assert not g.killed
        clock.tick(g, 1000)
        g.poll()
        assert g.killed and g.ledger.halt == "reconciliation_overdue"
        assert g.ledger.verified and not mock.opened() and not mock.throttles
        assert alerts.count("request_budget") == 1
    with session(tmp_path / "reset", weight_limit=156) as (clock, g, mock, _):
        exhaust(clock, g, resting=False)
        clock.tick(g, 30_000)
        g.poll()
        assert not g.killed and mock.calls["account"] == 1
        clock.tick(g, 30_000)
        g.poll()
        assert not g.killed and mock.calls["account"] == 2
        assert g.submit(clock.order(False))[0].filled == 6 and not mock.throttles


def test_venue_order_and_weight_limits_and_header_are_binding(tmp_path):
    with session(tmp_path, venue_settings={"order_limit": 2, "weight_limit": 200}) as (clock, g, mock, alerts):
        assert g.client.weight_limit == 200
        exhaust(clock, g, resting=False, n=2)
        with pytest.raises(RiskRejected, match="request_budget"):
            g.submit(clock.order())
        clock.tick(g, 10_000)
        assert g.submit(clock.order())[0].filled == 6
        # Other traffic on this IP appears in the used-weight response header.
        minute = clock.time_ns() // 60_000_000_000
        mock.weights[minute] = 121
        g.client.request("time")
        assert g.client.used == 122
        with pytest.raises(RiskRejected, match="request_budget"):
            g.submit(clock.order())
        assert alerts.count("request_budget") == 2
        assert g.kill() and not mock.throttles


def test_mock_penalizes_ignored_throttle_and_gateway_honors_ban(tmp_path):
    with MockExchange(weight_limit=1, clock=Clock()) as mock:
        for status in (200, 429, 418):
            client = http.client.HTTPConnection("127.0.0.1", mock.ports[0], timeout=2)
            client.request("GET", api.route("spot", "time")[1])
            response = client.getresponse()
            assert response.status == status
            assert int(response.getheader("Retry-After")) >= 1
            response.read()
            client.close()
    with session(tmp_path / "external", venue_settings={"order_limit": 1}) as (clock, g, mock, _):
        # Another client takes the final order slot between the last header and this POST.
        mock.order_counts[clock.time_ns() // 10_000_000_000] = 1
        assert g.submit(clock.order())[0].state == State.REJECTED
        assert mock.throttles[429] == 1 and not mock.orders
    with session(tmp_path) as (clock, g, mock, alerts):
        g.submit(clock.order(passive=1))
        mock.inject("time", status=429, retry_after=10)
        with pytest.raises(Backoff):
            g.client.request("time")
        assert not g.kill() and g.killed and not g.ledger.verified and mock.opened()
        assert "cancellation_unverified" in alerts and mock.calls["cancel_all"] == 0
        clock.tick(g, 11_000)
        assert g.kill() and not mock.opened() and not mock.throttles[418]


def test_fee_buffer_pays_for_exactly_the_sized_number_of_round_trips(tmp_path):
    with session(tmp_path, opening=0) as (clock, g, mock, alerts):
        assert alerts.count("spot_base_buffer") == 1
        g.submit(clock.order(qty=5))
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(clock.order(False, qty=5))
        assert mock.calls["new"] == 1
    with session(tmp_path / "buffer", opening=1) as (clock, g, mock, alerts):
        assert "spot_base_buffer" not in alerts
        # A five-lot buy costs .005 lot each time. One extra lot funds 200
        # complete five-in/five-out cycles, not an impossible perpetual supply.
        for cycle in range(200):
            for buy in (True, False):
                clock.tick(g, 500)
                assert g.submit(clock.order(buy, qty=5))[0].filled == 5
            assert g.ledger.position == 0
            assert mock.base_balance == INST.lot * (1 - (cycle + 1) * 5 * RATE)
        assert not g.killed and not mock.throttles and mock.free_base == 0
        clock.tick(g, 500)
        g.submit(clock.order(qty=5))
        with pytest.raises(RiskRejected, match="insufficient_free_base"):
            g.submit(clock.order(False, qty=5))
        assert g.kill()


@pytest.mark.parametrize("venue", ["spot", "futures"])
@pytest.mark.parametrize("bursts", [False, True], ids=["steady", "bursts"])
def test_thirty_minutes_at_one_per_second_and_bursts(tmp_path, venue, bursts):
    rng = random.Random((6033 if venue == "spot" else 6077) + (0 if bursts else 1))
    stop_second = 1800 + rng.randrange(1, 21)
    with session(tmp_path, venue) as (clock, g, mock, alerts):
        base, quote = Decimal("0.50"), Decimal(20_000)
        gross = 0
        funding = fees = base_fees = Decimal(0)
        checks = g.telemetry.values["reconciliations_total"]
        initial_weight, initial_calls = weight(mock), sum(mock.calls.values()) - mock.calls["connections"]

        def assert_book():
            nonlocal checks
            assert not g.killed and not mock.throttles
            assert gross == g.guard.net_pos == g.ledger.position
            assert g.ledger.base_fees == base_fees and g.ledger.fees == fees
            if venue == "spot":
                assert base == mock.base_balance == g.ledger.base_holdings(INST.lot)
            else:
                assert mock.position == gross and g.ledger.funding_total == funding
            assert quote == mock.wallet == g.ledger.wallet(INST.scale)
            checks = g.telemetry.values["reconciliations_total"]

        for second in range(stop_second):
            count = 10 if bursts and second % 60 in (10, 11, 12) else 1
            for slot in range(count):
                target = second * 1000 + slot * 100
                clock.tick(g, target - clock.ms)
                g.poll()
                if g.telemetry.values["reconciliations_total"] != checks:
                    assert_book()
                buy = gross < -6 or (gross <= 6 and rng.choice([True, False]))
                qty = rng.randint(2, 4) if venue == "spot" else rng.randint(6, 8)
                fault = {}
                if second % 180 == 42:
                    fault["drop"] = True
                elif second % 180 == 123:
                    fault["disconnect"] = True
                passive = rng.randint(1, 8) if not fault and rng.random() < 0.09 and not g.ledger.active() else 0
                if passive:
                    lots = rng.randrange(qty)
                else:
                    lots = rng.randint(1, qty) if rng.random() < 0.2 else qty
                    if lots < qty:
                        fault["partial"] = lots
                    fault.update(balance_first=rng.random() < 0.25, duplicate=rng.random() < 0.12,
                                 reorder=rng.random() < 0.12)
                mock.inject(**fault)
                order, = g.submit(clock.order(buy, qty, passive))
                if passive and lots:
                    mock.fill(order.client_id, lots, balance_first=True, duplicate=True)
                    flush(g)
                # Independent cashbook: use only the requested action and fault
                # schedule, never exchange fills or gateway conversion helpers.
                px = ((BID - passive if buy else ASK + passive) if passive else (ASK if buy else BID))
                size = Decimal(lots) / 100
                value = size * px / 100
                gross += lots if buy else -lots
                if venue == "spot":
                    if buy:
                        base += size * (1 - RATE)
                        quote -= value
                        base_fees += size * RATE
                    else:
                        base -= size
                        quote += value * (1 - RATE)
                        fees += value * RATE
                if passive and rng.random() < 0.5:
                    g.submit(clock.cancel())
                assert_book()
            if venue == "futures" and second in (301, 907, 1513):
                delta = Decimal("0.125") if second == 907 else Decimal("-0.25")
                mock.fund(second, str(delta), duplicate=True)
                quote += delta
                funding += delta
                flush(g)
        burst_seconds = sum(bursts and s % 60 in (10, 11, 12) for s in range(stop_second))
        assert checks >= 60 and mock.calls["new"] == stop_second + 9 * burst_seconds
        assert mock.calls["cancel"] and mock.calls["cancel_all"]
        assert "stream_gap" in alerts and "unknown_order" in alerts
        assert "request_budget" not in alerts and not mock.throttles
        calls = sum(mock.calls.values()) - mock.calls["connections"] - initial_calls
        print(venue, "bursts" if bursts else "steady", "seconds", stop_second, "orders", mock.calls["new"], "checks", checks,
              "REST", calls, "weight", weight(mock) - initial_weight)
        clock.tick(g, 1000)
        g.submit(clock.order(passive=1))
        assert mock.opened() and g.kill() and g.ledger.verified and not mock.opened()
        assert not mock.throttles
