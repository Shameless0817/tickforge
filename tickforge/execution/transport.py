"""Pinned, direct testnet connections. No URL overrides, proxies, redirects or HTTP retries."""

from __future__ import annotations

import hmac
import http.client
import json
import logging
import os
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, suppress
from decimal import Decimal
from urllib.parse import urlencode

from requests.certs import where
from websockets.client import ClientProtocol
from websockets.sync.client import ClientConnection
from websockets.uri import parse_uri

from . import binance as api
from .budget import Budget
from .model import CommissionError, Fill, Funding
from .risk import Instrument, RiskRejected

# Intentionally independent of the venue origin and address functions. Do NOT generate this
# second barrier from the routing contract, a config object or the environment.
REMOTE_HOSTS = frozenset({
    "testnet.binance.vision",
    "ws-api.testnet.binance.vision",
    "testnet.binancefuture.com",
    "stream.binancefuture.com",
})


class VenueError(Exception):
    """No raw response, request object, chained client exception, key or URL escapes."""


class Rejected(VenueError):
    """Explicit venue rejection, not a timeout or ambiguous execution."""


class Backoff(Rejected):
    """A remote 429/418 or its still-active cooldown."""


class RequestBudget(Exception):
    """No socket opened. Local admission is separate from a remote ban."""


class StreamGap(VenueError):
    pass


def _check_destination(host: str, port: int, secure: bool, *, local: bool) -> None:
    if type(host) is str and type(port) is int:
        if local and secure is False and host == "127.0.0.1" and 1 <= port <= 65535:
            return
        if not local and secure is True and port == 443 and host in REMOTE_HOSTS:
            return
    raise VenueError("socket destination not permitted")


def hmac_sha256(key: bytes, message: bytes) -> str:
    return hmac.digest(key, message, "sha256").hex()


def _credentials() -> tuple[str, str]:
    if any(name.startswith("TICKFORGE_TESTNET_") and name.endswith(("HOST", "URL", "ENDPOINT", "PROXY"))
           for name in os.environ):
        raise ValueError("testnet endpoint overrides are not permitted")
    key = os.getenv("TICKFORGE_TESTNET_API_KEY", "")
    secret = os.getenv("TICKFORGE_TESTNET_API_SECRET", "")
    if not re.fullmatch("[A-Za-z0-9_-]{1,256}", key) or not re.fullmatch("[!-~]{1,512}", secret):
        raise VenueError("testnet credentials required")
    return key, secret


def _tls() -> ssl.SSLContext:
    # Do not load environment-selected CA bundles or SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=where())
    return context


class BinanceTestnet:
    """Private transport for a single gateway. All I/O is serialized by that gateway."""

    def __init_subclass__(cls, **kwargs):
        raise TypeError("testnet transport cannot be subclassed")

    def __init__(self, venue: str, instrument: Instrument, *, testnet: bool = False,
                 local_ports: tuple[int, int] | None = None, timeout: float = 3,
                 recv_window: int = 5000, weight_limit: int = 600, clock=time) -> None:
        if testnet is not True:
            raise ValueError("explicit testnet flag required")
        if (type(instrument) is not Instrument or type(recv_window) is not int or not 1 <= recv_window <= 60000
                or not 0 < timeout <= 30 or type(weight_limit) is not int or not 0 < weight_limit <= 1200):
            raise ValueError("invalid testnet settings")
        self.venue, self.instrument, self.local_ports = venue, instrument, local_ports
        self.timeout, self.window = timeout, recv_window
        self.clock = clock
        self.budget = Budget(weight_limit, api.WEIGHT_HEADER)
        self.strikes = self.income_rows = 0
        self.retry_at = self.local_retry_at = 0.0
        self.offset_ms = 0
        self.time_synced = False
        self.ws: ClientConnection | None = None
        self._stream_context = ExitStack()
        api.origins(venue, local_ports)
        _credentials()
        self.protect(0, 0)

    @property
    def used(self) -> int:
        self.budget.minute.roll(self.server_ms())
        return self.budget.minute.used

    @property
    def weight_limit(self) -> int:
        return self.budget.minute.limit

    def server_ms(self) -> int:
        return self.clock.time_ns() // 1_000_000 + self.offset_ms

    def cost(self, op: str) -> int:
        return api.route(self.venue, op)[2]

    def comparison_weight(self, trades: int, queries: int) -> int:
        total = self.cost("open") + queries * self.cost("query") + self.cost("account")
        total += (trades // api.PAGE + 1) * self.cost("trades")
        if self.venue == "futures":
            total += ((self.income_rows + 1) // api.PAGE + 1) * self.cost("income")
        return total

    def protect(self, trades: int, active: int) -> None:
        # At most one order per side. Account for all possible unreported fills
        # (one per remaining lot), pagination, time sync and a final empty read.
        queries = max(2, active)
        cancel = self.cost("time") + self.cost("cancel_all") + self.cost("open")
        self.budget.stop_floor = self.comparison_weight(trades, queries) + cancel
        # Ordinary cancel verification may spend this layer but not the stop floor.
        self.budget.reserve = self.budget.stop_floor + cancel + queries * self.cost("query")

    def require(self, weight: int, orders: int = 0, *, priority: str = "ordinary") -> None:
        now = self.server_ms()
        retry = self.budget.blocked_until(now, weight, orders, priority)
        if retry:
            self.local_retry_at = self.clock.monotonic() + (retry - now) / 1000
            raise RequestBudget("request_budget")

    def _reserve(self, op: str, weight: int, priority: str) -> None:
        if priority != "ordinary" and op not in {"time", "cancel", "cancel_all", "open", "query",
                                                "account", "trades", "income"}:
            raise ValueError("operation cannot spend protected capacity")
        if self.clock.monotonic() < self.retry_at:
            raise Backoff("venue cooldown")
        orders = int(op == "new")
        self.require(weight, orders, priority=priority)
        self.budget.charge(weight, orders)

    def _throttle(self, status: int, retry: str | None) -> None:
        self.strikes = min(self.strikes + 1, 10)
        seconds = int(retry) if retry and re.fullmatch("[0-9]{1,9}", retry) else 0
        self.retry_at = self.clock.monotonic() + max(seconds, 2 ** (self.strikes - 1), 120 if status == 418 else 1)

    def sync_time(self, *, priority: str = "ordinary") -> None:
        before = self.clock.time_ns() // 1_000_000
        server = self.request("time", priority=priority)
        after = self.clock.time_ns() // 1_000_000
        if not 0 <= after - before < self.window:
            raise VenueError("unreliable server time sample")
        self.offset_ms = server - (before + after) // 2
        self.time_synced = True

    def request(self, op: str, arg=None, *, before_send: Callable[[], None] | None = None,
                priority: str = "ordinary"):
        if op == "new" and not callable(before_send):
            raise ValueError("missing pre-send risk check")
        origin, _ = api.origins(self.venue, self.local_ports)
        host, port, secure = api.address(self.venue, origin)
        local = self.local_ports is not None
        _check_destination(host, port, secure, local=local)
        method, path, weight = api.route(self.venue, op)
        fields = api.params(op, self.venue, self.instrument, arg)
        key, secret = _credentials()
        if op not in api.PUBLIC and not self.time_synced:
            raise VenueError("server clock not synchronized")
        self._reserve(op, weight, priority)
        # http.client does not consult proxy settings, .netrc or follow Location.
        # Finish TLS *before* the last risk check, then send exactly one request.
        try:
            connection = (http.client.HTTPSConnection(host, port, timeout=self.timeout, context=_tls())
                          if secure else http.client.HTTPConnection(host, port, timeout=self.timeout))
            connection.set_debuglevel(0)
            connection.auto_open = False  # Never implicitly reconnect inside request().
            try:
                _check_destination(connection.host, connection.port, secure, local=local)
                connection.connect()
                headers = {} if op in api.PUBLIC else {api.API_KEY_HEADER: key}
                if op in api.PUBLIC or op in api.KEY_ONLY:
                    query = urlencode(fields)
                else:
                    query = api.signed(fields, self.server_ms(), self.window,
                                       lambda text: hmac_sha256(secret.encode(), text.encode()))
                if before_send is not None:
                    before_send()
                connection.request(method, path + ("?" + query if query else ""), headers=headers)
                reply = connection.getresponse()
                status = reply.status
                self.budget.observe(reply, self.server_ms())
                if status in (418, 429):
                    self._throttle(status, reply.getheader("Retry-After"))
                    raise Backoff("testnet rate limit")
                if 300 <= status < 400 or status >= 500:
                    raise VenueError("redirect or ambiguous response")
                data = json.loads(reply.read(4 * 1024 * 1024 + 1), parse_float=Decimal)
                if not 200 <= status < 300:
                    code = api.error_code(data)
                    if code == -1021:
                        self.time_synced = False
                    if code in api.REJECT_CODES:
                        raise Rejected("explicit testnet rejection")
                    raise VenueError("unresolved venue error")
                self.strikes = 0
                if op == "info":
                    self.budget.configure(api.quotas(data), self.server_ms())
                    self.budget.observe(reply, self.server_ms())
                return api.decode(op, data, self.instrument, self.venue == "spot")
            finally:
                connection.close()
        except (VenueError, RiskRejected, CommissionError):
            raise
        except Exception:
            # Discard parser and transport exceptions, including their context chains.
            pass
        raise VenueError("transport failure or invalid response")

    def trades(self, cursor: int = 0, *, priority: str = "ordinary") -> Iterator[Fill]:
        while True:
            page = self.request("trades", cursor, priority=priority)
            for fill in page:
                if fill.trade_id < cursor:
                    raise VenueError("trade cursor regressed")
                yield fill
                cursor = fill.trade_id + 1
            if len(page) < api.PAGE:
                break

    def funding(self, *, priority: str = "ordinary") -> Iterator[Funding]:
        # Funding is infrequent and can arrive out of order. Scan all visible
        # pages rather than treating tranId or the last timestamp as a cursor.
        page_no = 1
        while True:
            page = self.request("income", page_no, priority=priority)
            self.income_rows = max(self.income_rows, (page_no - 1) * api.PAGE + len(page))
            yield from page
            if len(page) < api.PAGE:
                return
            page_no += 1

    def connect_stream(self) -> None:
        self.close_stream()
        _, origin = api.origins(self.venue, self.local_ports)
        host, port, secure = api.address(self.venue, origin, websocket=True)
        local = self.local_ports is not None
        # Reject even before the ancillary futures listen-key HTTP request.
        _check_destination(host, port, secure, local=local)
        key, secret = _credentials()
        if not self.time_synced:
            raise VenueError("server clock not synchronized")
        spot = self.venue == "spot"
        listen_key = "" if spot else self.request("listen")
        # Single handshake on a preconnected socket. No websocket redirect engine,
        # proxy lookup or library debug/wire logs (the path may contain a listen key).
        logger = logging.Logger("tickforge.private-stream")
        logger.disabled = True
        sock = None
        try:
            uri = parse_uri(origin + api.stream_path(self.venue, listen_key))
            protocol = ClientProtocol(uri, logger=logger)
            _check_destination(host, port, secure, local=local)
            sock = socket.create_connection((host, port), timeout=self.timeout)
            if secure:
                sock = _tls().wrap_socket(sock, server_hostname=host)
            sock.settimeout(None)
            connection = ClientConnection(sock, protocol, close_timeout=self.timeout)
            connection.handshake(timeout=self.timeout)
            self.ws = self._stream_context.enter_context(connection)
            if hasattr(self.ws, "start_keepalive"):
                self.ws.start_keepalive()
            if spot:
                subscription = api.subscribe(key, self.server_ms(), self.window,
                                             lambda text: hmac_sha256(secret.encode(), text.encode()))
                self.ws.send(json.dumps(subscription))
                if not api.subscribed(json.loads(self.ws.recv(timeout=self.timeout))):
                    raise ValueError
            return
        except Exception:
            self.close_stream()
            if sock is not None:
                with suppress(OSError):
                    sock.close()
        raise VenueError("private stream handshake failed")

    def keepalive(self) -> None:
        if self.venue == "futures":
            self.request("renew")
        try:
            if self.ws is not None and self.ws.ping().wait(timeout=self.timeout):
                return
        except Exception:
            pass
        raise VenueError("private stream keepalive failed")

    def receive(self, timeout: float = 0):
        """Return False for idle, a balance update, or an order + optional fill."""
        try:
            message = self.ws.recv(timeout=timeout)
            return api.stream_event(json.loads(message, parse_float=Decimal), self.instrument, self.venue == "spot")
        except TimeoutError:
            return False
        except CommissionError:
            raise  # An unsupported debit is not a transient stream gap.
        except Exception:
            pass
        raise StreamGap("private stream gap")

    def close_stream(self) -> None:
        self.ws = None
        with suppress(Exception):
            self._stream_context.close()
