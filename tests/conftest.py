"""Shared test setup."""

from __future__ import annotations

import http.client
import socket
import struct

import pytest


@pytest.fixture(autouse=True)
def _release_loopback_ports(monkeypatch):
    """Close test connections with a reset, so none waits in TIME_WAIT.

    The gateway opens one connection per request and the long runs make thousands. Without this,
    two runs in a row can exhaust the local port range and fail for no reason of ours.
    """
    connect = http.client.HTTPConnection.connect

    def connect_and_linger(self):
        connect(self)
        if self.host in ("127.0.0.1", "localhost"):
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect_and_linger)
