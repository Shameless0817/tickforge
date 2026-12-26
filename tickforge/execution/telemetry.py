"""Structured execution events and a process-local Prometheus text exporter."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger("tickforge.execution")


class Telemetry:
    def __init__(self, on_alert: Callable[[str], None] | None = None) -> None:
        self.hook = on_alert
        self.lock = threading.Lock()
        self.next_log = 0.0
        self.values = Counter({
            "heartbeat_timestamp_seconds": 0,
            "orders_total": 0, "fills_total": 0, "alerts_total": 0,
            "risk_rejections_total": 0, "reconciliations_total": 0,
            "request_budget_rejections_total": 0, "reconciliations_deferred_total": 0,
            "ack_latency_seconds_sum": 0, "ack_latency_seconds_count": 0,
            "order_latency_seconds_sum": 0, "order_latency_seconds_count": 0,
        })
        self.server: ThreadingHTTPServer | None = None

    def event(self, event: str, *, alert: bool = False, **fields) -> None:
        # Call sites only pass normalized data and fixed reason codes. No raw I/O.
        LOG.log(logging.WARNING if alert else logging.INFO,
                json.dumps({"ts_ns": time.time_ns(), "event": event, **fields}, separators=(",", ":")))

    def alert(self, code: str) -> None:
        self.count("alerts_total")
        self.event("alert", alert=True, code=code)
        if self.hook:
            try:
                self.hook(code)
            except Exception:
                self.event("alert_hook_failed", alert=True)

    def count(self, name: str) -> None:
        with self.lock:
            self.values[name] += 1

    def latency(self, name: str, seconds: float) -> None:
        with self.lock:
            self.values[f"{name}_latency_seconds_sum"] += max(0.0, seconds)
            self.values[f"{name}_latency_seconds_count"] += 1

    def heartbeat(self, position: int, active: int, halted: bool, gauges: dict[str, float | Decimal]) -> None:
        with self.lock:
            self.values["heartbeat_timestamp_seconds"] = time.time()
            self.values["position_lots"] = position
            self.values["open_orders"] = active
            self.values["halted"] = int(halted)
            for name, value in gauges.items():
                self.values[name] = value  # Counter.update would add.
            if time.monotonic() < self.next_log:
                return
            self.next_log = time.monotonic() + 10
        self.event("heartbeat", position_lots=position, open_orders=active, halted=halted)

    def render(self) -> bytes:
        with self.lock:
            return "".join(f"tickforge_{name} {value}\n" for name, value in sorted(self.values.items())).encode()

    def serve(self, port: int = 0) -> int:
        render = self.render

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                data = render()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        if self.server:
            raise ValueError("metrics already running")
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self.server.server_port

    def close(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
