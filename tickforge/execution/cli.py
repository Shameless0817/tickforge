"""NDJSON TickMsg / OrderMsg gateway and offline operator commands."""

from __future__ import annotations

import argparse
import json
import logging
import os
import select
import signal
import sys
import time
from pathlib import Path

from tickforge.protocol.wire import ACT_CANCEL_ALL, OrderMsg, TickMsg

from .binance import default_instrument
from .gateway import Gateway
from .journal import WriterBusy, request_kill, status
from .model import Kind
from .risk import Instrument, Limits, RiskRejected
from .telemetry import LOG
from .transport import VenueError


def add_gateway_parser(sub) -> None:
    gateway = sub.add_parser("gateway", help="Research order gateway (dry-run unless --testnet)")
    actions = gateway.add_subparsers(dest="operation", required=True)
    for name in ("run", "status", "kill", "clear-kill", "reconcile"):
        parser = actions.add_parser(name, allow_abbrev=False)
        parser.set_defaults(func=_command)
        parser.add_argument("--state-dir", type=Path, default=Path(".tickforge_runs/gateway"))
        if name == "status":
            continue
        parser.add_argument("--testnet", action="store_true", help="Requires testnet credentials in environment")
        parser.add_argument("--venue", choices=["spot", "futures"], default="spot")
        parser.add_argument("--mock-ports", nargs=2, type=int, metavar=("HTTP", "WS"), help="Loopback only")
        parser.add_argument("--symbol", default="BTCUSDT")
        parser.add_argument("--symbol-id", type=int, default=1)
        parser.add_argument("--tick-size", help="Default: BTCUSDT tick on the selected testnet")
        parser.add_argument("--lot-size", help="Default: BTCUSDT step on the selected testnet")
        parser.add_argument("--initial-base-lots", type=int, default=0)
        parser.add_argument("--initial-quote", default="0")
        parser.add_argument("--weight-limit", type=int, default=600, help="Maximum REST weight per minute")
        if name == "run":
            parser.add_argument("--capture-baseline", action="store_true",
                                help="Confirm pre-existing spot testnet funds on first start only")
            parser.add_argument("--input", type=Path, help="NDJSON file, defaults to stdin")
            parser.add_argument("--metrics-port", type=int, default=0, help="Loopback only; 0 selects a free port")
            parser.add_argument("--halt-linger", type=float, help="Seconds to keep exporting metrics after a halt. "
                                "Default: 60 with --metrics-port, otherwise 0")
            parser.add_argument("--daily-loss", default="100")
            parser.add_argument("--max-notional", default="10000")
            parser.add_argument("--max-orders", type=int, default=10, help="Burst cap per rolling second")
            parser.add_argument("--reconcile-seconds", type=float, default=30)
            parser.add_argument("--max-reconcile-delay", type=float, default=65, help="Max local quota deferral (s)")
            parser.add_argument("--settle-seconds", type=float, default=0.5, help="Private event ordering grace (s)")


def _lines(gateway: Gateway, path: Path | None):
    if path:
        with path.open("rb") as stream:
            yield from stream
        return
    # Poll rather than block on readline: SIGTERM or a KILL file must work on idle stdin.
    fd = sys.stdin.fileno()
    pending = b""
    while not gateway.killed:
        if not select.select([fd], [], [], 0.1)[0]:
            continue
        block = os.read(fd, 65536)
        if not block:
            if pending:
                yield pending
            return
        *lines, pending = (pending + block).split(b"\n")
        yield from lines
        if len(pending) > 65536:
            raise ValueError("oversized input")


def _after_halt(gateway: Gateway, args: argparse.Namespace, signalled: list[int]) -> None:
    """Stay up after a halt. The background loop keeps retrying an unconfirmed
    cancellation, and a scraper sees the halt instead of a vanished process.
    A signal still ends the process at once."""
    if args.input is None:
        sys.stdin.close()  # A producer gets EPIPE now, as if the process had exited.
    linger = args.halt_linger if args.halt_linger is not None else 60 if args.metrics_port else 0
    until = time.monotonic() + linger
    while not signalled and (time.monotonic() < until or not gateway.zero_open_verified):
        time.sleep(0.05)


def _run(gateway: Gateway, args: argparse.Namespace) -> bool:
    signalled: list[int] = []

    def stop(number, _):
        # No exchange I/O, logging or gateway lock inside a signal handler.
        signalled.append(number)
        request_kill(args.state_dir)

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        port = gateway.telemetry.serve(args.metrics_port)
        gateway.telemetry.event("metrics", port=port)
        if not gateway.start():
            return False
        for line in _lines(gateway, args.input):
            if gateway.killed:
                break
            if not line.strip():
                continue
            data = json.loads(line)
            try:
                if set(data) == {"tick"}:
                    gateway.on_market_tick(TickMsg(**data["tick"]))
                elif set(data) in ({"order"}, {"order", "kind"}):
                    gateway.submit(OrderMsg(**data["order"]), kind=Kind(data["kind"]) if "kind" in data else None)
                else:
                    raise ValueError("expected tick or order")
            except RiskRejected:
                continue
        if gateway.killed:
            gateway.kill()
            _after_halt(gateway, args, signalled)
            return False
        gateway.submit(OrderMsg(time.time_ns(), 0, args.symbol_id, ACT_CANCEL_ALL))
        return not gateway.killed
    except Exception:
        gateway.kill()
        _after_halt(gateway, args, signalled)
        raise
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


def _control(args: argparse.Namespace) -> bool:
    if args.operation == "status":
        return True
    if args.operation == "kill":
        # Durable even when another writer holds the lock or credentials are missing.
        request_kill(args.state_dir)
    limits = (Limits(daily_loss=args.daily_loss, max_notional=args.max_notional, max_orders=args.max_orders)
              if args.operation == "run" else Limits())
    defaults = default_instrument(args.venue)
    timing = {key: getattr(args, key) for key in ("reconcile_seconds", "max_reconcile_delay", "settle_seconds")
              if hasattr(args, key)}
    try:
        with Gateway(
            args.state_dir, testnet=args.testnet, venue=args.venue, limits=limits,
            local_ports=tuple(args.mock_ports) if args.mock_ports else None,
            instrument=Instrument(args.symbol, args.symbol_id, args.tick_size or defaults.tick,
                                  args.lot_size or defaults.lot),
            initial_base_lots=args.initial_base_lots, initial_quote=args.initial_quote,
            capture_baseline=args.operation == "run" and args.capture_baseline,
            weight_limit=args.weight_limit, **timing,
        ) as gateway:
            if args.operation == "run":
                return _run(gateway, args)
            if args.operation == "kill":
                return gateway.kill()
            if args.operation == "clear-kill":
                return gateway.clear_kill()
            return gateway.reconcile(full=True)
    except WriterBusy:
        if args.operation != "kill":
            raise
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if status(args.state_dir)["zero_open_verified"]:
                return True
            time.sleep(0.05)
        return False


def _command(args: argparse.Namespace) -> int:
    handler, previous = logging.StreamHandler(), LOG.level
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    try:
        ok = _control(args)
        print(json.dumps(status(args.state_dir)))
        return 0 if ok else 1
    except WriterBusy:
        print('{"error":"gateway already running"}', file=sys.stderr)
    except VenueError:
        print('{"error":"testnet credentials required or venue unavailable"}', file=sys.stderr)
    except Exception:
        print('{"error":"gateway failed; check configuration, input, journal and kill status"}', file=sys.stderr)
    finally:
        LOG.removeHandler(handler)
        LOG.setLevel(previous)
    return 1
