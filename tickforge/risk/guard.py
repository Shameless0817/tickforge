"""Bit-accurate Python mirror of hardware/frozen/hard_risk_guard.sv + SHA-256 contract lock."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from tickforge.protocol.wire import (
    ACT_CANCEL_ALL,
    ACT_NEW_ASK,
    ACT_NEW_BID,
    ACT_NO_ACTION,
    ACT_QUOTE_BOTH,
    MSG_BOOK_SNAPSHOT_L1,
    MSG_FILL_REPORT,
    RISK_KILL_SWITCH,
    RISK_MAX_POS,
    RISK_MAX_QTY,
    RISK_PRICE_COLLAR,
    RISK_RATE_LIMIT,
    RISK_SELF_CROSS,
    SIDE_BID,
    OrderMsg,
    TickMsg,
)


class FrozenContractError(ValueError):
    """Raised when any SHA-256 locked shell/risk/constraint file is tampered with or missing."""


@dataclass(frozen=True)
class RiskLimits:
    max_order_qty: int = 20
    max_net_pos: int = 100
    price_collar_ticks: int = 50
    max_orders_per_window: int = 64
    rate_window_ns: int = 1000
    allow_cancel_during_kill_switch: bool = True

    @classmethod
    def from_yaml(cls, path: Path) -> "RiskLimits":
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(
            max_order_qty=int(raw.get("max_order_qty", 20)),
            max_net_pos=int(raw.get("max_net_pos", 100)),
            price_collar_ticks=int(raw.get("price_collar_ticks", 50)),
            max_orders_per_window=int(raw.get("max_orders_per_window", 64)),
            rate_window_ns=int(raw.get("rate_window_ns", 1000)),
            allow_cancel_during_kill_switch=bool(raw.get("allow_cancel_during_kill_switch", True)),
        )


class HardRiskGuard:
    """Bit-accurate mirror of hardware/frozen/hard_risk_guard.sv."""

    def __init__(self, limits: RiskLimits | None = None, *, kill_switch: bool = False) -> None:
        self.limits = limits or RiskLimits()
        self.kill_switch = kill_switch
        self.net_pos: int = 0
        self.ref_mid: int = 0
        self.ref_mid_valid: bool = False
        self.win_active: bool = False
        self.win_start_ts: int = 0
        self.win_orders: int = 0
        self.reject_count: int = 0

    def reset(self) -> None:
        self.net_pos = 0
        self.ref_mid = 0
        self.ref_mid_valid = False
        self.win_active = False
        self.win_start_ts = 0
        self.win_orders = 0
        self.reject_count = 0

    def snoop_tick(self, tick: TickMsg) -> None:
        if tick.msg_type == MSG_BOOK_SNAPSHOT_L1 and tick.bid_px > 0 and tick.ask_px > tick.bid_px:
            self.ref_mid = (tick.bid_px + tick.ask_px) >> 1
            self.ref_mid_valid = True
        elif tick.msg_type == MSG_FILL_REPORT:
            if tick.side == SIDE_BID:
                self.net_pos += tick.bid_qty
            else:
                self.net_pos -= tick.bid_qty

    def check_order(self, order: OrderMsg) -> OrderMsg:
        act = order.action
        is_cancel = act == ACT_CANCEL_ALL
        has_bid = act in {ACT_NEW_BID, ACT_QUOTE_BOTH}
        has_ask = act in {ACT_NEW_ASK, ACT_QUOTE_BOTH}
        is_active = has_bid or has_ask

        win_expired = (
            (not self.win_active)
            or (order.ts_ns < self.win_start_ts)
            or ((order.ts_ns - self.win_start_ts) >= self.limits.rate_window_ns)
        )
        eff_win_ord = 0 if win_expired else self.win_orders

        flags = 0
        if is_active and not is_cancel:
            if self.kill_switch:
                flags |= RISK_KILL_SWITCH
            if (has_bid and (order.bid_qty == 0 or order.bid_qty > self.limits.max_order_qty)) or (
                has_ask and (order.ask_qty == 0 or order.ask_qty > self.limits.max_order_qty)
            ):
                flags |= RISK_MAX_QTY
            if (has_bid and (self.net_pos + order.bid_qty > self.limits.max_net_pos)) or (
                has_ask and (self.net_pos - order.ask_qty < -self.limits.max_net_pos)
            ):
                flags |= RISK_MAX_POS
            if (
                has_bid
                and (
                    order.bid_px == 0
                    or (self.ref_mid_valid and abs(order.bid_px - self.ref_mid) > self.limits.price_collar_ticks)
                )
            ) or (
                has_ask
                and (
                    order.ask_px == 0
                    or (self.ref_mid_valid and abs(order.ask_px - self.ref_mid) > self.limits.price_collar_ticks)
                )
            ):
                flags |= RISK_PRICE_COLLAR
            if eff_win_ord >= self.limits.max_orders_per_window:
                flags |= RISK_RATE_LIMIT
            if act == ACT_QUOTE_BOTH and order.bid_px >= order.ask_px:
                flags |= RISK_SELF_CROSS

        if flags != 0:
            self.reject_count += 1
            return OrderMsg(
                ts_ns=order.ts_ns,
                seq_num=order.seq_num,
                symbol_id=order.symbol_id,
                action=ACT_NO_ACTION,
                risk_flags=flags,
                bid_px=order.bid_px,
                ask_px=order.ask_px,
                bid_qty=0,
                ask_qty=0,
            )

        if is_active:
            if win_expired:
                self.win_active = True
                self.win_start_ts = order.ts_ns
                self.win_orders = 1
            else:
                self.win_orders += 1

        return OrderMsg(
            ts_ns=order.ts_ns,
            seq_num=order.seq_num,
            symbol_id=order.symbol_id,
            action=act,
            risk_flags=0,
            bid_px=order.bid_px,
            ask_px=order.ask_px,
            bid_qty=order.bid_qty,
            ask_qty=order.ask_qty,
        )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


FROZEN_REQUIRED_FILES: tuple[str, ...] = (
    "tickforge_wire_pkg.sv",
    "hard_risk_guard.sv",
    "t2t_shell_wrap.sv",
    "constraints_u50.xdc",
)


def generate_frozen_manifest(frozen_dir: Path) -> dict[str, Any]:
    """Compute and write SHA-256 lockfile for all human-frozen hardware files."""
    files_map: dict[str, str] = {}
    for name in FROZEN_REQUIRED_FILES:
        p = frozen_dir / name
        if not p.is_file():
            raise FrozenContractError(f"missing required frozen file: {p}")
        files_map[name] = _sha256_file(p)
    manifest = {
        "schema_version": 1,
        "files": files_map,
    }
    manifest_path = frozen_dir / "frozen_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_frozen_contract(frozen_dir: Path) -> dict[str, str]:
    """Fail-closed cryptographic verification of all frozen shell/risk/XDC files."""
    manifest_path = frozen_dir / "frozen_manifest.json"
    if not manifest_path.is_file():
        raise FrozenContractError(f"missing frozen_manifest.json in {frozen_dir}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = data.get("files")
    if not isinstance(expected, dict) or not expected:
        raise FrozenContractError("frozen_manifest.json has invalid or empty 'files' map")

    verified: dict[str, str] = {}
    for name in FROZEN_REQUIRED_FILES:
        if name not in expected:
            raise FrozenContractError(f"required frozen file missing from manifest: {name}")
    for name, exp_sha in expected.items():
        p = frozen_dir / name
        if not p.is_file():
            raise FrozenContractError(f"frozen file deleted or missing: {p}")
        actual = _sha256_file(p)
        if actual != exp_sha:
            raise FrozenContractError(
                f"FROZEN CONTRACT TAMPERED: {name} expected {exp_sha}, got {actual}"
            )
        verified[name] = actual
    return verified
