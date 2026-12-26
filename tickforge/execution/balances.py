"""Ephemeral private-stream mirror. Only a reconciled REST snapshot can seed it."""

from __future__ import annotations

from decimal import Decimal, localcontext

from .model import BalanceUpdate, Discrepancy, Ledger, SpotBalance
from .risk import Instrument


class Balances:
    def __init__(self, ledger: Ledger, instrument: Instrument) -> None:
        self.ledger, self.inst = ledger, instrument
        self.base = self.quote = self.free_base = self.free_quote = None
        self.base_ms = self.quote_ms = -1
        self.other_base_lock = self.other_quote_lock = Decimal(0)
        self.pending_since: float | None = None
        self.delta_only = False

    def _locks(self) -> tuple[Decimal, Decimal]:
        # A cancellation isn't a release until confirmed. Never finance a sell
        # with the unexecuted portion of a purchase.
        orders = self.ledger.active()
        base = sum(o.remaining for o in orders if not o.buy) * self.inst.lot
        quote = sum(o.remaining * o.price for o in orders if o.buy) * self.inst.scale
        return base, quote

    def seed(self, account: SpotBalance | tuple[Decimal, Decimal], server_ms: int) -> None:
        if self.ledger.spot:
            self.base, self.quote = account.base, account.quote
            self.free_base, self.free_quote = account.free_base, account.free_quote
            with localcontext(prec=80):
                base, quote = self._locks()
                self.other_base_lock = self.base - self.free_base - base
                self.other_quote_lock = self.quote - self.free_quote - quote
                if min(self.other_base_lock, self.other_quote_lock) < 0:
                    raise Discrepancy("missing spot order locks")
        else:
            self.base, self.quote = account
        self.base_ms = self.quote_ms = server_ms
        self.pending_since = None
        self.delta_only = False

    def observe(self, update: BalanceUpdate | None) -> None:
        if update is None:
            # A balanceUpdate delta is not an authoritative holdings snapshot.
            self.delta_only = True
            return
        if update.base is not None and update.time_ms >= self.base_ms:
            self.base, self.free_base, self.base_ms = update.base, update.free_base, update.time_ms
            self.delta_only = False
        if update.quote is not None and update.time_ms >= self.quote_ms:
            self.quote, self.free_quote, self.quote_ms = update.quote, update.free_quote, update.time_ms
            self.delta_only = False

    def matches(self) -> bool:
        if (self.delta_only or self.base != self.ledger.base_holdings(self.inst.lot)
                or self.quote != self.ledger.wallet(self.inst.scale)):
            return False
        if self.ledger.spot:
            with localcontext(prec=80):
                base, quote = self._locks()
                return (self.free_base == self.base - base - self.other_base_lock
                        and self.free_quote == self.quote - quote - self.other_quote_lock)
        return True

    def unsettled(self, now: float) -> bool:
        if self.matches() and not any(o.unresolved for o in self.ledger.active()):
            self.pending_since = None
            return False
        if self.pending_since is None:
            self.pending_since = now  # Later mismatches must not push this deadline out.
        return True
