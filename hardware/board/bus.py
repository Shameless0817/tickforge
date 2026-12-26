"""Shared AXI register driver. Python 3.8, standard library only."""

import os
import select
import struct
import subprocess
import time

from . import layout as r


class Transactor:
    """One binary protocol for AXI simulation and XRT, no in-process MMIO."""

    def __init__(self, argv, timeout=30):
        self.timeout = timeout
        self.broken = False
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  bufsize=0, start_new_session=True)
        for stream in (self.p.stdin, self.p.stdout):
            os.set_blocking(stream.fileno(), False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.p.stdin.close()
        self.p.stdout.close()
        # EOF is the normal shutdown command. A stuck helper or a lost
        # connection is never evidence that the CU has been reset.
        try:
            result = self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.p.terminate()
            try:
                self.p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait(timeout=3)
            raise RuntimeError("transactor shutdown timed out; reset unverified")
        if (result or self.broken) and not exc[0]:
            raise RuntimeError("transactor exited with status %d; reset unverified" % result)

    def raw(self, commands):
        if self.broken or not 1 <= len(commands) <= 4096:
            raise RuntimeError("broken connection or invalid batch size")
        data = b"".join(struct.pack("<IIII", *cmd) for cmd in commands)
        request = memoryview(struct.pack("<I", len(commands)) + data)
        result = bytearray()
        deadline = time.monotonic() + self.timeout
        try:
            while len(result) < 8*len(commands):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("AXI transactor I/O timeout")
                reads = [] if request else [self.p.stdout]
                writes = [self.p.stdin] if request else []
                rd, wr, _ = select.select(reads, writes, [], left)
                if wr:
                    sent = self.p.stdin.write(request)
                    if sent:
                        request = request[sent:]
                if rd:
                    part = self.p.stdout.read(8*len(commands) - len(result))
                    if part == b"":
                        raise RuntimeError("transactor closed early; see its diagnostic on stderr")
                    if part:
                        result += part
        except BaseException:
            # A write may already have taken effect. Never retry a partial
            # transaction or interpret an old reply as a new one.
            self.broken = True
            raise
        return list(struct.iter_unpack("<II", result))

    def batch(self, commands):
        for start in range(0, len(commands), 4096):
            part = commands[start:start+4096]
            for cmd, (status, value) in zip(part, self.raw(part)):
                if status:
                    raise RuntimeError("AXI response %d at %#x" % (status, cmd[1]))
                if cmd[0] == 2:
                    yield value

    def read_register(self, address):
        return next(self.batch([(2, address, 0, 0)]))

    def write_register(self, address, value):
        list(self.batch([(1, address, value, 15)]))


class Sim(Transactor):
    def __init__(self, binary, trace=None):
        super().__init__([str(binary)] + ([str(trace)] if trace else []))

    def advance(self, clocks):
        self.raw([(0, clocks, 0, 0)])


class Card(Transactor):
    """Only the child process can open the device. LOAD is a separate RPC."""

    OPEN, LOAD, INFO, FETCH = range(0x100, 0x104)
    MAX_RUN = 4096

    def __init__(self, binary, address, path, current, target, digest):
        super().__init__([str(binary.resolve()), address, str(path.resolve()), current,
                          target, digest, str(os.getpid())])

    def _control(self, op):
        if self.raw([(op, r.MAGIC, r.ABI, 0)]) != [(0, self.p.pid)]:
            raise RuntimeError("incorrect XRT bridge acknowledgement")

    def open(self):
        self._control(self.OPEN)

    def program(self):
        self._control(self.LOAD)

    def info(self, key):
        (status, size), = self.raw([(self.INFO, key, 0, 0)])
        if status or size > 1024*1024:
            raise RuntimeError("invalid XRT info header")
        data = bytearray()
        for start in range(0, size, 4096*4):
            offsets = range(start, min(start+4096*4, size), 4)
            for status, word in self.raw([(self.FETCH, i, 0, 0) for i in offsets]):
                if status:
                    raise RuntimeError("invalid XRT info data")
                data += struct.pack("<I", word)
        return data[:size].decode("utf-8")


def identify(ip):
    if (ip.read_register(r.ID), ip.read_register(r.VERSION)) != (r.MAGIC, r.ABI):
        raise RuntimeError("unexpected CU ID/version; no commands issued")
    words = [ip.read_register(r.HASH+4*i) for i in range(8)]
    return "".join("%08x" % word for word in reversed(words))


def reset(ip):
    # This is a register in our user logic, NOT a device reset.
    ip.write_register(r.CMD, r.RESET)
    if ip.read_register(r.STATUS) != r.HELD or ip.read_register(r.ROWS) or ip.read_register(r.FLAGS):
        raise RuntimeError("could not verify CU reset")


def load(ip, item, data, iterations):
    if r.sha(data) != item["stim_sha256"]:
        raise ValueError("stimulus changed since preflight")
    words = (item["start"] & r.MASK, item["start"] >> 32, item["step"], iterations,
             *item["signature"], item["beats"])
    for i, value in enumerate(words):
        ip.write_register(r.START_LO+4*i, value)
    writes = []
    for row in r.ROW.iter_unpack(data):
        writes.extend((1, r.STAGE+4*i, val, 15) for i, val in enumerate(row))
        writes.append((1, r.PUSH, 1, 15))
    list(ip.batch(writes))
    if (ip.read_register(r.ROWS), ip.read_register(r.REPORTS), ip.read_register(r.FLAGS)) != (
            item["rows"], item["reports"], 0):
        raise RuntimeError("incomplete or invalid stimulus upload")
    if any(ip.read_register(r.START_LO+4*i) != x for i, x in enumerate(words)):
        raise RuntimeError("configuration readback mismatch")


def wait(ip, timeout, stop_requested=lambda: False):
    until = time.monotonic() + timeout
    stopping = False
    while True:
        status = ip.read_register(r.STATUS)
        if status & r.DONE:
            if status & r.BUSY or not status & r.HELD:
                raise RuntimeError("inconsistent DONE status")
            return stopping
        if not status & r.BUSY:
            raise RuntimeError("CU did not start")
        if time.monotonic() >= until:
            raise TimeoutError("self-test completion timeout")
        if stop_requested() and not stopping:
            ip.write_register(r.CMD, r.STOP)
            stopping = True
        if isinstance(ip, Sim):
            ip.advance(1024)
        else:
            time.sleep(0.001)


def capture(ip):
    read = ip.read_register
    count = read(r.CAPTURED)
    if count > r.MAX_BEATS:
        raise RuntimeError("capture count out of range")
    record = dict(beats=count, flags=read(r.FLAGS), passes=read(r.PASSES), failures=read(r.FAILURES),
                  first_bad=read(r.FIRST_BAD), signature=[read(r.CRC), read(r.STAMP_SUM)])
    commands = []
    for i in range(count):
        commands.append((1, r.CAP_ADDR, i, 15))
        commands.extend((2, r.CAP_DATA+4*j, 0, 0) for j in range(4))
    commands.extend((2, r.STATE+4*j, 0, 0) for j in range(r.SNAPSHOT.size // 4))
    raw = b"".join(struct.pack("<I", x) for x in ip.batch(commands))
    return record, raw[:count*r.BEAT.size], raw[count*r.BEAT.size:]
