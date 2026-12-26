"""Single-writer, fsync-before-effect JSONL write-ahead log (POSIX)."""

from __future__ import annotations

import fcntl
import json
import os
import zlib
from pathlib import Path
from typing import BinaryIO

from .model import Ledger


class WriterBusy(Exception):
    pass


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def request_kill(directory: Path) -> None:
    """May be called by a second process, including while the writer is blocked in I/O."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "KILL", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_dir(directory)


def _encode(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _read(file: BinaryIO, ledger: Ledger, *, repair: bool) -> int:
    count = 0
    while line := file.readline():
        if not line.endswith(b"\n"):
            # The newline is the commit marker. Never skip corrupt complete lines.
            if repair:
                file.truncate(file.tell() - len(line))
                os.fsync(file.fileno())
            break
        try:
            data = json.loads(line)
            crc = data.pop("crc32")
            if (data["v"] != 1 or data["n"] != count + 1
                    or zlib.crc32(_encode(data)) != crc):
                raise ValueError
            ledger.apply(data["record"])
        except Exception:
            raise ValueError(f"invalid execution journal at record {count + 1}") from None
        count += 1
    return count


def status(directory: Path) -> dict:
    """Read a committed prefix without taking the writer lock or repairing the tail."""
    ledger = Ledger()
    try:
        with (directory / "orders.jsonl").open("rb") as file:
            _read(file, ledger, repair=False)
    except FileNotFoundError:
        pass
    return {**ledger.status(), "kill_file": (directory / "KILL").exists()}


class Journal:
    def __init__(self, directory: Path, scope: dict) -> None:
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _sync_dir(directory.parent)
        fd = os.open(directory / "orders.jsonl",
                     os.O_CREAT | os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.file = os.fdopen(fd, "a+b", buffering=0)
        self.ledger = Ledger()
        self.failed = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WriterBusy("execution journal already in use") from None
            _sync_dir(directory)
            self.file.seek(0)
            self.count = _read(self.file, self.ledger, repair=True)
            if self.count == 0:
                self.append("scope", scope=scope)
            elif self.ledger.scope != scope:
                raise ValueError("execution journal scope mismatch")
        except BaseException:
            self.close()
            raise

    def append(self, event: str, **fields) -> None:
        if self.failed:
            raise OSError("execution journal unavailable")
        record = {"event": event, **fields}
        data = {"v": 1, "n": self.count + 1, "record": record}
        data["crc32"] = zlib.crc32(_encode(data))
        line = _encode(data) + b"\n"
        try:
            if self.file.write(line) != len(line):
                raise OSError("short journal write")
            os.fsync(self.file.fileno())
            self.ledger.apply(record)
            self.count += 1
        except BaseException:
            self.failed = True
            raise

    def clear_latch(self) -> None:
        # A crash between these operations leaves the durable file asserted.
        self.append("clear")
        (self.directory / "KILL").unlink(missing_ok=True)
        _sync_dir(self.directory)

    def close(self) -> None:
        self.file.close()
