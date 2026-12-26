"""Safety boundary tests. Any non-loopback dial in this module is a test failure."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tickforge.cli import main
from tickforge.execution import Gateway, Instrument, Limits, RiskRejected
from tickforge.execution import binance as api
from tickforge.execution import transport
from tickforge.execution.journal import status
from tickforge.execution.mock import MockExchange
from tickforge.execution.transport import BinanceTestnet, RequestBudget, VenueError, hmac_sha256
from tickforge.protocol.wire import ACT_NEW_BID, MSG_BOOK_SNAPSHOT_L1, OrderMsg, TickMsg

# Review these literals separately from BOTH routing and transport.
EXPECTED_ORIGINS = {
    "spot": ("https://testnet.binance.vision", "wss://ws-api.testnet.binance.vision"),
    "futures": ("https://testnet.binancefuture.com", "wss://stream.binancefuture.com"),
}
EXPECTED_HOSTS = {
    "testnet.binance.vision", "ws-api.testnet.binance.vision",
    "testnet.binancefuture.com", "stream.binancefuture.com",
}


@pytest.fixture(autouse=True)
def local(monkeypatch):
    for name in ("API_KEY", "API_SECRET"):
        monkeypatch.setenv("TICKFORGE_TESTNET_" + name, secrets.token_hex(20))
    resolver = socket.getaddrinfo

    def only_loopback(host, *args, **kwargs):
        if host != "127.0.0.1":
            pytest.fail("attempt to resolve a non-loopback host")
        return resolver(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", only_loopback)


def test_hmac_sha256_rfc4231_case_1():
    # RFC 4231 §4.2, test case 1 (published expected digest, not a self-comparison).
    assert hmac_sha256(b"\x0b" * 20, b"Hi There") == (
        "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
    )


def test_exact_testnet_origins_and_frozen_socket_hosts():
    assert type(transport.REMOTE_HOSTS) is frozenset
    assert transport.REMOTE_HOSTS == EXPECTED_HOSTS
    for venue, origins in EXPECTED_ORIGINS.items():
        assert api.origins(venue) == origins
        for ws, origin in enumerate(origins):
            assert api.address(venue, origin, websocket=bool(ws)) == (origin.split("://")[1], 443, True)


def test_execution_tree_contains_only_testnet_binance_hostnames():
    # Search the whole tree (not just Python string expressions or known modules).
    pattern = re.compile(rb"(?<![\w.-])(?:[\w-]+\.)*binance[\w-]*(?:\.[\w-]+)+", re.I)
    root = Path(api.__file__).parent
    for path in root.rglob("*"):
        # Compiled files repeat the source's strings, each followed by a type byte
        # that can read as part of the name.
        if path.is_file() and "__pycache__" not in path.parts:
            data = path.read_bytes()
            hosts = {raw.decode("ascii").lower() for raw in pattern.findall(data)}
            assert hosts <= EXPECTED_HOSTS, (path, hosts - EXPECTED_HOSTS)


@pytest.mark.parametrize(("venue", "stream", "forbidden_origin"), [
    ("spot", False, "https://api.binance.com"),
    ("spot", True, "wss://ws-api.binance.com"),
    ("futures", False, "https://fapi.binance.com"),
    ("futures", True, "wss://fstream.binance.com"),
])
def test_mutated_route_blocked_before_any_socket(monkeypatch, venue, stream, forbidden_origin):
    def forbidden(*args, **kwargs):
        pytest.fail("attempted DNS or socket open for a poisoned route")

    def poisoned(which, local_ports=None):
        pair = list(EXPECTED_ORIGINS[which])
        pair[stream] = forbidden_origin
        return tuple(pair)

    monkeypatch.setattr(api, "origins", poisoned)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", forbidden)
    client = BinanceTestnet(venue, Instrument(), testnet=True)
    client.time_synced = True
    with pytest.raises(VenueError, match="socket destination not permitted"):
        if stream:
            client.connect_stream()
        else:
            client.request("time")


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_connection_object_is_checked_again_just_before_it_connects(monkeypatch, venue):
    """The route is right, but the connection built from it points elsewhere."""
    build = http.client.HTTPSConnection.__init__

    def redirected(self, *args, **kwargs):
        build(self, *args, **kwargs)
        self.host = "api.binance.com"

    monkeypatch.setattr(http.client.HTTPSConnection, "__init__", redirected)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", lambda self: pytest.fail("connected"))
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: pytest.fail("connected"))
    client = BinanceTestnet(venue, Instrument(), testnet=True)
    with pytest.raises(VenueError):
        client.request("time")


def test_deny_host_bypasses_before_any_socket(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected socket")

    class Tricky(str):
        def __eq__(self, other):
            return True

    class Port(int):
        def __format__(self, spec):
            return "80@blocked.invalid"

    monkeypatch.setattr(socket, "socket", forbidden)
    with pytest.raises(TypeError):
        class Override(BinanceTestnet):
            pass
    with pytest.raises(ValueError):
        BinanceTestnet("spot", Instrument())
    with pytest.raises(ValueError):
        Gateway(tmp_path, testnet=1)
    with pytest.raises(ValueError):
        Gateway(tmp_path, testnet=True, venue=Tricky("bad"))
    for ports in [("host.invalid", 3), (True, 4), (-1, 3), [80, 80], (80, 65536), (1, Port(2))]:
        with pytest.raises(ValueError):
            Gateway(tmp_path, testnet=True, local_ports=ports)
    for venue in ("spot", "futures"):
        for websocket, allowed in enumerate(api.origins(venue)):
            ws = bool(websocket)
            assert api.address(venue, allowed, websocket=ws)[1:] == (443, True)
            for origin in [
                Tricky("evil"), "https://other.invalid", "http://127.1:80", "http://2130706433:80",
                "http://localhost.localdomain:80", "http://localhost:80@untrusted.invalid",
                "http://[::ffff:192.0.2.1]:80", "ws://127.0.0.1:8080/../", "http://localhost:0",
                allowed + ".evil.invalid", allowed + ":443", allowed + "@fake.invalid", allowed + ".",
                allowed + "/%2f%2fevil.invalid", allowed + "\\@evil.invalid", allowed + "#@x",
                allowed + "?x", allowed + "\n", " " + allowed, allowed.replace("s://", "://"),
                api.origins(venue)[not ws], api.origins("futures" if venue == "spot" else "spot")[ws],
            ]:
                with pytest.raises(ValueError):
                    api.address(venue, origin, websocket=ws)
    assert api.address("spot", "http://localhost:8090") == ("127.0.0.1", 8090, False)
    client = BinanceTestnet("spot", Instrument(), testnet=True, local_ports=(1, 2))
    client.local_ports = (3, Port(4))
    with pytest.raises(ValueError):
        client.request("time")
    with pytest.raises(ValueError):
        client.connect_stream()
    for name in ("TICKFORGE_TESTNET_HOST", "TICKFORGE_TESTNET_WS_URL", "TICKFORGE_TESTNET_REST_ENDPOINT"):
        monkeypatch.setenv(name, "https://blocked.invalid")
        with pytest.raises(ValueError, match="overrides"):
            Gateway(tmp_path, testnet=True)
        monkeypatch.delenv(name)
    monkeypatch.delenv("TICKFORGE_TESTNET_API_SECRET")
    monkeypatch.setenv("BINANCE_API_SECRET", secrets.token_hex(20))
    with pytest.raises(VenueError, match="credentials"):
        Gateway(tmp_path, testnet=True)
    assert main(["gateway", "run", "--testnet", "--state-dir", str(tmp_path)]) == 1
    with pytest.raises(SystemExit):
        main(["gateway", "run", "--test"])


def test_neither_http_nor_ws_follows_redirects_or_proxies(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "WS_PROXY"):
        monkeypatch.setenv(name, "http://blocked.invalid:8000")
    monkeypatch.setenv("NO_PROXY", "")

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "ws://blocked.invalid/private")
            self.end_headers()

        def log_message(self, *args):
            pass

    with MockExchange() as mock, ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as http:
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        try:
            client = BinanceTestnet("spot", Instrument(), testnet=True, local_ports=(mock.ports[0], http.server_port))
            mock.inject("time", redirect="https://blocked.invalid/api")
            with pytest.raises(VenueError, match="redirect"):
                client.sync_time()
            assert mock.calls["time"] == 1
            client.sync_time()
            with pytest.raises(VenueError, match="handshake"):
                client.connect_stream()
        finally:
            http.shutdown()


def test_weights_block_before_socket_and_recvwindow_resync():
    with MockExchange(skew_ms=32_000) as mock:
        client = BinanceTestnet("spot", Instrument(), testnet=True, local_ports=mock.ports,
                                 weight_limit=102, recv_window=1000)  # 24 ordinary + 78 protected
        client.sync_time()
        mock.skew_ms = -15_000
        with pytest.raises(transport.Rejected):
            client.request("account")
        assert not client.time_synced
        client.sync_time()
        with pytest.raises(RequestBudget):
            client.request("account")
        assert mock.calls["account"] == 1 and client.local_retry_at > time.monotonic()
        assert client.retry_at == 0  # not a venue ban


@pytest.mark.parametrize("venue", ["spot", "futures"])
def test_no_credentials_or_signatures_in_exceptions_logs_journal_metrics_or_cli(
    tmp_path, venue, monkeypatch, capsys, caplog,
):
    key = os.environ["TICKFORGE_TESTNET_API_KEY"]
    secret = os.environ["TICKFORGE_TESTNET_API_SECRET"]
    signatures, alerts = [], []

    def trace_signature(*args):
        result = hmac_sha256(*args)
        signatures.append(result)
        return result

    def exploding_client(self, method, url, **kwargs):
        raise OSError(url + key + secret)

    monkeypatch.setattr(transport, "hmac_sha256", trace_signature)
    caplog.set_level(logging.DEBUG)
    with MockExchange(venue) as mock, Gateway(tmp_path, testnet=True, local_ports=mock.ports,
                                             venue=venue, on_alert=alerts.append) as g:
        assert g.start(background=False)
        g.on_market_tick(TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=mock.bid, ask_px=mock.ask))
        mock.inject(status=503)
        g.submit(OrderMsg(time.time_ns(), 2, 1, ACT_NEW_BID, bid_px=mock.ask, bid_qty=10))
        assert "unknown_order" in alerts
        with monkeypatch.context() as patch:
            patch.setattr(http.client.HTTPConnection, "request", exploding_client)
            with pytest.raises(VenueError) as err:
                g.client.request("account")
            assert err.value.__context__ is None and err.value.__cause__ is None
        assert g.kill()
        rendered = g.telemetry.render().decode() + repr(g.client) + repr(g.ledger.status())
    assert main(["gateway", "status", "--state-dir", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    output = "".join([
        rendered, captured.out, captured.err, caplog.text, repr(alerts), repr(err.value),
        "".join(traceback.format_exception(err.value)),
        *(p.read_text() for p in tmp_path.iterdir() if p.is_file()),
    ])
    assert len(signatures) > 3
    assert not any(s in output for s in [key, secret, "mock-only", "signature=", *signatures])


def test_risk_rechecked_after_blocking_connect_before_post(tmp_path, monkeypatch):
    with MockExchange() as mock, Gateway(tmp_path, testnet=True, local_ports=mock.ports,
                                        limits=Limits(stale_ns=1_000_000_000)) as g:
        assert g.start(background=False)
        g.on_market_tick(TickMsg(time.time_ns(), 1, 1, MSG_BOOK_SNAPSHOT_L1, bid_px=mock.bid, ask_px=mock.ask))
        original = http.client.HTTPConnection.connect

        def flip_switch(connection):
            original(connection)
            (tmp_path / "KILL").touch()

        monkeypatch.setattr(http.client.HTTPConnection, "connect", flip_switch)
        with pytest.raises(RiskRejected, match="kill_switch"):
            g.submit(OrderMsg(time.time_ns(), 5, 1, ACT_NEW_BID, bid_px=mock.bid, bid_qty=10))
        assert mock.calls["new"] == 0 and g.killed and g.ledger.verified


def test_loopback_metrics_and_cli_dry_run_control(tmp_path, capsys):
    with Gateway(tmp_path) as g:
        port = g.telemetry.serve()
        assert g.start(background=False)
        assert g.telemetry.server.server_address == ("127.0.0.1", port)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        c.request("GET", "/metrics")
        response = c.getresponse()
        assert response.status == 200
        data = response.read().decode()
        assert "tickforge_heartbeat_timestamp_seconds " in data
        assert "tickforge_order_latency_seconds_sum " in data and "tickforge_ack_latency_seconds_sum " in data
        c.close()
    args = ["--state-dir", str(tmp_path)]
    path = tmp_path / "input.ndjson"
    now = time.time_ns()
    path.write_text("\n".join(json.dumps(d) for d in [
        {"tick": {"ts_ns": now, "symbol_id": 1, "seq_num": 1, "msg_type": 1, "bid_px": 9999999, "ask_px": 10000001}},
        {"order": {"ts_ns": now, "symbol_id": 1, "seq_num": 1, "action": 1, "bid_px": 9999999, "bid_qty": 10}},
    ]))
    assert main(["gateway", "run", "--input", str(path), *args]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["scope"]["mode"] == "dry-run"
    assert any(event["event"] == "order" and event["dry_run"]
               for event in map(json.loads, captured.err.splitlines()))
    assert main(["gateway", "kill", *args]) == 0
    assert main(["gateway", "status", *args]) == 0
    assert status(tmp_path)["zero_open_verified"]
    assert main(["gateway", "clear-kill", *args]) == 0
    assert main(["gateway", "reconcile", *args]) == 0
    assert not status(tmp_path)["kill_file"]


@pytest.mark.parametrize("how", ["signal", "kill-command"])
def test_idle_cli_run_can_be_killed_and_verifies_remote_zero(tmp_path, how):
    with MockExchange() as mock:
        args = ["--state-dir", str(tmp_path), "--testnet", "--mock-ports", *map(str, mock.ports)]
        with subprocess.Popen([sys.executable, "-m", "tickforge.cli", "gateway", "run", *args],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                now = time.time_ns()
                for row in [
                    {"tick": {"ts_ns": now, "symbol_id": 1, "seq_num": 1, "msg_type": 1,
                              "bid_px": mock.bid, "ask_px": mock.ask}},
                    {"order": {"ts_ns": now, "symbol_id": 1, "seq_num": 1, "action": 1,
                               "bid_px": mock.bid, "bid_qty": 10}},
                ]:
                    proc.stdin.write(json.dumps(row).encode() + b"\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 4
                while not mock.opened() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert mock.opened()
                if how == "signal":
                    proc.send_signal(signal.SIGTERM)
                else:
                    assert main(["gateway", "kill", *args]) == 0
                assert proc.wait(timeout=5) == 1
                assert not mock.opened() and mock.calls["cancel_all"] >= 1
                assert status(tmp_path)["zero_open_verified"] and (tmp_path / "KILL").exists()
            finally:
                if proc.poll() is None:
                    proc.kill()


def _metrics_of(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        c.request("GET", "/metrics")
        return dict(line.split() for line in c.getresponse().read().decode().splitlines())
    finally:
        c.close()


def _wait(condition, seconds=8.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _resting(proc, mock):
    now = time.time_ns()
    for row in [{"tick": {"ts_ns": now, "symbol_id": 1, "seq_num": 1, "msg_type": 1, "bid_px": mock.bid, "ask_px": mock.ask}},
                {"order": {"ts_ns": now, "symbol_id": 1, "seq_num": 1, "action": 1, "bid_px": mock.bid, "bid_qty": 10}}]:
        proc.stdin.write(json.dumps(row).encode() + b"\n")
    proc.stdin.flush()
    assert _wait(mock.opened)


@pytest.mark.parametrize("how", ["expires", "signal", "bad-input"])
def test_halt_stays_visible_to_a_scraper_until_the_linger_ends(tmp_path, how):
    with MockExchange() as mock, socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        args = ["--state-dir", str(tmp_path), "--testnet", "--mock-ports", *map(str, mock.ports)]
        linger = "1.5" if how == "expires" else "60"
        with subprocess.Popen([sys.executable, "-m", "tickforge.cli", "gateway", "run", "--metrics-port", str(port),
                               "--halt-linger", linger, *args], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                _resting(proc, mock)
                if how == "bad-input":
                    proc.stdin.write(b"{\"nonsense\": 1}\n")
                    proc.stdin.flush()
                else:
                    assert main(["gateway", "kill", *args]) == 0
                assert _wait(lambda: _metrics_of(port)["tickforge_halted"] == "1")
                assert not mock.opened()
                beat = float(_metrics_of(port)["tickforge_heartbeat_timestamp_seconds"])
                # Still beating, or GatewayFrozen would fire on top of TradingHalted.
                assert _wait(lambda: float(_metrics_of(port)["tickforge_heartbeat_timestamp_seconds"]) > beat, 1)
                if how != "expires":
                    assert proc.poll() is None
                    proc.send_signal(signal.SIGTERM)
                assert proc.wait(timeout=5) == 1
            finally:
                if proc.poll() is None:
                    proc.kill()


def test_run_keeps_retrying_until_the_venue_confirms_zero_orders(tmp_path):
    """The venue rate-limits us just as the gateway halts. Exiting then would abandon the order."""
    with MockExchange() as mock:
        args = ["--state-dir", str(tmp_path), "--testnet", "--mock-ports", *map(str, mock.ports)]
        with subprocess.Popen([sys.executable, "-m", "tickforge.cli", "gateway", "run", "--reconcile-seconds", "0.5", *args],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                _resting(proc, mock)
                mock.inject("cancel_all", status=429, retry_after=2)
                (tmp_path / "KILL").touch()
                assert _wait(lambda: mock.calls["cancel_all"] >= 1)
                assert not status(tmp_path)["zero_open_verified"]
                time.sleep(0.8)  # the old behaviour was to be gone by now
                assert proc.poll() is None and mock.opened()
                assert proc.wait(timeout=15) == 1
                assert not mock.opened() and status(tmp_path)["zero_open_verified"]
            finally:
                if proc.poll() is None:
                    proc.kill()


def test_signal_ends_a_run_that_cannot_confirm(tmp_path):
    with MockExchange() as mock:
        args = ["--state-dir", str(tmp_path), "--testnet", "--mock-ports", *map(str, mock.ports)]
        with subprocess.Popen([sys.executable, "-m", "tickforge.cli", "gateway", "run", *args],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                _resting(proc, mock)
                mock.inject("cancel_all", status=429, retry_after=100)
                (tmp_path / "KILL").touch()
                assert _wait(lambda: mock.calls["cancel_all"] >= 1)
                time.sleep(0.5)
                assert proc.poll() is None
                proc.send_signal(signal.SIGTERM)
                assert proc.wait(timeout=5) == 1
                assert mock.opened() and not status(tmp_path)["zero_open_verified"]
            finally:
                if proc.poll() is None:
                    proc.kill()
