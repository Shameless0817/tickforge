"""Server-time-aligned REST quotas. The single gateway writer owns all counters."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Window:
    limit: int
    seconds: int
    orders: bool
    header: str
    epoch: int = -1
    used: int = 0

    def roll(self, server_ms: int) -> None:
        epoch = server_ms // (1000 * self.seconds)
        if epoch > self.epoch:
            self.epoch, self.used = epoch, 0


class Budget:
    """All windows must admit a request. Only a stop can spend the final floor."""

    def __init__(self, weight_limit: int, header: str) -> None:
        self.minute = Window(weight_limit, 60, False, header)
        self.windows = {(False, 60): self.minute}
        self.stop_floor = self.reserve = 0

    def configure(self, limits: list[Window], now: int) -> None:
        for window in limits:
            key = (window.orders, window.seconds)
            if key in self.windows:
                current = self.windows[key]
                current.limit = min(current.limit, window.limit)
            else:
                window.roll(now)
                # Include bootstrap traffic even when the venue didn't report a header.
                if not window.orders:
                    window.used = self.minute.used
                self.windows[key] = window

    def observe(self, response, now: int) -> None:
        for window in self.windows.values():
            window.roll(now)
            reported = response.getheader(window.header)
            if reported is not None:
                if not reported.isascii() or not reported.isdigit() or len(reported) > 12:
                    raise ValueError("invalid rate-limit header")
                window.used = max(window.used, int(reported))

    def blocked_until(self, now: int, weight: int, orders: int, priority: str) -> int:
        holdback = {"ordinary": self.reserve, "cancel": self.stop_floor, "stop": 0}[priority]
        blocked = 0
        for window in self.windows.values():
            window.roll(now)
            cost = orders if window.orders else weight + holdback
            if cost and window.used + cost > window.limit:
                blocked = max(blocked, (window.epoch + 1) * window.seconds * 1000)
        return blocked

    def charge(self, weight: int, orders: int) -> None:
        # Count before dispatch, including ambiguous responses. Never refund a timeout.
        for window in self.windows.values():
            window.used += orders if window.orders else weight
