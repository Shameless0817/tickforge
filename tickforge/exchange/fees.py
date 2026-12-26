"""Exchange fee schedules. Fees are charged on traded value, the way crypto venues bill them.

Base-tier rates below are recorded from memory of public schedules (December 2026) and must be
checked against the fee page of the account actually used before drawing conclusions from them.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FeeSchedule:
    name: str
    maker_bps: float = 0.0  # negative means a rebate
    taker_bps: float = 0.0
    maker_per_lot_ticks: float = 0.0  # flat charge, used only by the synthetic market
    taker_per_lot_ticks: float = 0.0

    def to_dict(self) -> dict[str, float | str]:
        return {
            "name": self.name,
            "maker_bps": self.maker_bps,
            "taker_bps": self.taker_bps,
            "maker_per_lot_ticks": self.maker_per_lot_ticks,
            "taker_per_lot_ticks": self.taker_per_lot_ticks,
        }

    def cost_ticks(self, price: int, qty: int, *, is_maker: bool) -> float:
        """Cost of a fill in price ticks x lots; negative when the venue pays us."""
        if is_maker:
            return qty * (price * self.maker_bps / 1e4 + self.maker_per_lot_ticks)
        return qty * (price * self.taker_bps / 1e4 + self.taker_per_lot_ticks)


CRYPTO_SPOT_BASE = FeeSchedule("crypto spot, base tier", maker_bps=10.0, taker_bps=10.0)
CRYPTO_PERP_BASE = FeeSchedule("crypto perpetual, base tier", maker_bps=2.0, taker_bps=5.0)
# Upper validation bound, not a prediction of a particular account's fee tier.
MAX_COMMISSION_BPS = 100
# The generated toxic-sweep market has no real venue. Its flat charge is a modelling choice and
# says nothing about profitability anywhere.
SYNTHETIC_FLAT = FeeSchedule("synthetic flat charge", maker_per_lot_ticks=-0.08, taker_per_lot_ticks=0.30)
ZERO = FeeSchedule("no fees")


def custom(maker_bps: float, taker_bps: float) -> FeeSchedule:
    """The rates of an actual account, in basis points of traded value."""
    for bps in (maker_bps, taker_bps):
        if not -10.0 <= bps <= MAX_COMMISSION_BPS:
            raise ValueError(f"fee of {bps} bps is outside -10..{MAX_COMMISSION_BPS}; give basis points, not percent")
    return FeeSchedule(f"custom, {maker_bps:g}/{taker_bps:g} bps", maker_bps=maker_bps, taker_bps=taker_bps)


def for_market(venue: str, symbol: str = "") -> FeeSchedule:
    """Base-tier schedule for a recorded or live feed; unknown venues get the costlier one."""
    if venue.lower().strip() == "binance-futures" or symbol.upper().endswith("SWAP"):
        return CRYPTO_PERP_BASE
    return CRYPTO_SPOT_BASE
