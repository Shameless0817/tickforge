"""Byte-oriented, offline oracle for the research MAC. No network or HDL dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from struct import pack, unpack, unpack_from

from tickforge.protocol.wire import (
    MSG_BOOK_SNAPSHOT_L1,
    MSG_TRADE,
    VENUE_NASDAQ_ITCH,
    OrderMsg,
    TickMsg,
)

SESSION = b"TICKFORGE "
MAC = (bytes.fromhex("01005e010203"), bytes.fromhex("01005e010204"))
GROUP = (0xEF010203, 0xEF010204)
PORT = (18000, 18001)
LOCATES = (11, 42)
# Field layouts after the common 11-byte header. Use struct's exact-size
# unpacking (not a copy of the RTL size lookup) for the non-book records.
ADMIN = {
    "S": "!c", "R": "!8sccIcc2scccccIc", "Y": "!8sc", "L": "!4s8sccc",
    "V": "!QQQ", "W": "!c", "K": "!8sIcI", "J": "!8sIIII", "h": "!8scc",
    "Q": "!Q8sIQc", "B": "!Q", "I": "!QQc8sIIIcc", "N": "!8sc", "O": "!8scIIIQII",
}


def checksum(data: bytes) -> int:
    """RFC 1071 Internet checksum, including an implicit final zero octet."""
    data += b"\0" * (len(data) % 2)
    total = sum(unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total >> 16) + (total & 0xFFFF)
    return total ^ 0xFFFF


def udp_check(src: int, dst: int, udp: bytes) -> int:
    return checksum(pack("!IIBBH", src, dst, 0, 17, len(udp)) + udp)


def frame(
    line: int,
    seq: int,
    bodies: list[bytes],
    *,
    vlan: bool = False,
    checked: bool = True,
    count: int | None = None,
    session: bytes = SESSION,
    flags: int = 0x4000,
    options: bytes = b"",
    group: int | None = None,
    port: int | None = None,
    trailer: bytes = b"",
) -> bytes:
    """Construct an RX frame, starting at destination MAC, ending before FCS."""
    src, dst = 0xC000020A, GROUP[line] if group is None else group
    payload = pack("!10sQH", session, seq, len(bodies) if count is None else count)
    payload += b"".join(pack("!H", len(b)) + b for b in bodies) + trailer
    udp = pack("!HHHH", 12000, PORT[line] if port is None else port, len(payload) + 8, 0) + payload
    if checked:
        udp = udp[:6] + pack("!H", udp_check(src, dst, udp) or 0xFFFF) + udp[8:]
    ip = pack("!BBHHHBBHII", 0x45 + len(options) // 4, 0, 20 + len(options) + len(udp),
              0x4A3C, flags, 64, 17, 0, src, dst) + options
    ip = ip[:10] + pack("!H", checksum(ip)) + ip[12:]
    tag = bytes.fromhex("8100a123") if vlan else b""
    return MAC[line] + bytes.fromhex("02000000000a") + tag + b"\x08\x00" + ip + udp


def decode_tx(raw: bytes) -> tuple[int, OrderMsg]:
    assert len(raw) == 82 and raw[:14] == bytes.fromhex("0200000000020200000000010800")
    ip, udp = raw[14:34], raw[34:]
    assert ip[:10] == bytes.fromhex("45000044000040004011") and checksum(ip) == 0
    src, dst = unpack_from("!II", ip, 12)
    assert (src, dst) == (0xC0000201, 0xC0000202)
    assert unpack_from("!HHH", udp) == (19000, 19001, len(udp))
    assert udp[6:8] != b"\0\0" and udp_check(src, dst, udp) == 0
    return unpack_from("!Q", udp, 8)[0], OrderMsg.unpack(udp[16:])


@dataclass(frozen=True)
class Itch:
    op: str
    locate: int
    ts: int
    ref: int = 0
    side: int = 0
    qty: int = 0
    px: int = 0
    new_ref: int = 0
    printable: bool = False
    state: bytes = b""

    @classmethod
    def decode(cls, b: bytes) -> Itch:
        kind, sym, _, raw_ts = unpack_from("!cHH6s", b)
        ts = int.from_bytes(raw_ts, "big")
        op = kind.decode("ascii")
        if (not sym and op not in ADMIN) or ts >= 86_400_000_000_000:
            raise ValueError("stock locate or time of day")
        if op in ADMIN:
            unpack(ADMIN[op], b[11:])
            return cls(op, sym, ts)
        if op == "H":
            _, state, _, _ = unpack("!8scc4s", b[11:])
            return cls(op, sym, ts, state=state)
        args = op, sym, ts, unpack_from("!Q", b, 11)[0]
        rest = b[19:]
        if op in ("A", "F", "P"):
            side, qty, _, px, *_ = unpack("!cI8sI" + {"A": "", "F": "4s", "P": "Q"}[op], rest)
            if side not in (b"B", b"S") or not qty or not 0 < px <= 2_000_000_000:
                raise ValueError("add/trade fields")
            return cls(*args, side=int(side == b"S"), qty=qty, px=px)
        if op in ("E", "C", "X"):
            qty, *extra = unpack({"E": "!IQ", "C": "!IQcI", "X": "!I"}[op], rest)
            if not qty or (op == "C" and (extra[1] not in (b"Y", b"N") or not 0 < extra[2] <= 2_000_000_000)):
                raise ValueError("reduction fields")
            return cls(*args, qty=qty, px=extra[2] if op == "C" else 0,
                       printable=op == "E" or (op == "C" and extra[1] == b"Y"))
        if op == "U":
            new_ref, qty, px = unpack("!QII", rest)
            if not qty or not 0 < px <= 2_000_000_000:
                raise ValueError("replacement fields")
            return cls(*args, qty=qty, px=px, new_ref=new_ref)
        if op == "D" and not rest:
            return cls(*args)
        raise ValueError("unsupported ITCH or wrong length")


def decode_native(b: bytes, *, market_only=False) -> TickMsg:
    t = TickMsg.unpack(b)
    if market_only and t.msg_type in (4, 6):
        return t  # consumed as an opaque block, filtered before the v2 snoop
    if (t.side > 1 or t.msg_type > 4 or (t.msg_type == 1 and not 0 < t.bid_px < t.ask_px)
            or (t.msg_type in (3, 4) and t.bid_qty == 0) or (t.msg_type == 3 and t.bid_px == 0)):
        raise ValueError("invalid native tick")
    return t


def addressed(line: int, raw: bytes, bad_keep: tuple[int, int] | None = None) -> bool:
    """Require the entire destination tuple, regardless of other bytes/FCS."""
    eth = 18 if raw[12:14] == b"\x81\x00" else 14
    if len(raw) < eth + 20 or raw[:6] != MAC[line] or raw[eth-2:eth] != b"\x08\x00":
        return False
    port_at = eth + max(5, raw[eth] & 15) * 4 + 2
    if bad_keep:
        beat, mask = bad_keep
        required = (*range(6), 12, 13, eth-2, eth-1, eth, eth+9, *range(eth+16, eth+20), port_at, port_at+1)
        if any(i // 8 == beat and not (mask >> (i % 8)) & 1 for i in required):
            return False
    return (raw[eth+9] == 17 and raw[eth+16:eth+20] == pack("!I", GROUP[line])
            and raw[port_at:port_at+2] == pack("!H", PORT[line]))


def decode_rx(line: int, raw: bytes, itch: bool, *, market_only=False) -> tuple[bool, int, int, list[Itch | TickMsg]]:
    """Filter first. Only a matched tuple can raise a wire validation error."""
    if not addressed(line, raw):
        return False, 0, 0, []
    eth = 18 if raw[12:14] == b"\x81\x00" else 14
    ip, udp = raw[eth:eth + 20], raw[eth + 20:]
    ver, _, size, _, flags, ttl, proto, _, src, dst = unpack("!BBHHHBBHII", ip)
    if (raw[eth-2:eth] != b"\x08\x00" or ver != 0x45 or size != len(raw) - eth or size > 1500
            or flags not in (0, 0x4000) or not ttl or proto != 17 or checksum(ip)):
        raise ValueError("Ethernet/IP")
    _, _, length, check = unpack_from("!HHHH", udp)
    if length != len(udp) or (check and udp_check(src, dst, udp)):
        raise ValueError("UDP")
    session, first, count = unpack_from("!10sQH", udp, 8)
    n = 0 if count == 0xFFFF else count
    if session != SESSION or first == 0 or first + n >= 1 << 64:
        raise ValueError("session/sequence")
    offset = 28
    blocks = []
    for _ in range(n):
        length, = unpack_from("!H", udp, offset)
        offset += 2
        b = udp[offset:offset + length]
        blocks.append(Itch.decode(b) if itch else decode_native(b, market_only=market_only))
        offset += length
    if offset != len(udp):
        raise ValueError("Mold length or count")
    return True, first, count, blocks


class Book:
    """Independent dictionary implementation: rescan exact integer price levels."""

    def __init__(self, locates=LOCATES) -> None:
        self.locates = locates
        self.orders: dict[int, tuple[int, int, int, int]] = {}
        self.error = 0
        self.ignored = 0
        self.skipped = 0

    def apply(self, seq: int, m: Itch, gap: bool) -> list[TickMsg]:
        if gap:
            self.error |= 16
            return []
        if m.op in ADMIN or m.locate not in self.locates:
            self.ignored += 1
            self.skipped += int(m.op in ADMIN)
            return []
        if self.error:
            return []
        common = dict(ts_ns=m.ts, seq_num=seq & 0xFFFFFFFF, symbol_id=m.locate, venue_id=VENUE_NASDAQ_ITCH)

        def trade(side: int, px: int) -> TickMsg:
            return TickMsg(**common, msg_type=MSG_TRADE, side=side, bid_px=px, bid_qty=m.qty)

        if m.op == "P":
            return [trade(m.side, m.px)]
        out = []
        if m.op in ("A", "F"):
            self.error = int(m.ref in self.orders) | (2 if len(self.orders) == 16 else 0)
            if self.error:
                return []
            self.orders[m.ref] = m.locate, m.side, m.px, m.qty
        else:
            if m.ref not in self.orders or self.orders[m.ref][0] != m.locate:
                self.error = 1
                return []
            sym, side, px, qty = self.orders[m.ref]
            if m.op == "U" and m.new_ref in self.orders:
                self.error = 1
                return []
            del self.orders[m.ref]
            if m.op == "U":
                self.orders[m.new_ref] = sym, side, m.px, m.qty
            elif m.op != "D":
                if m.qty > qty:
                    self.error = 4
                    return []
                if m.qty < qty:
                    self.orders[m.ref] = sym, side, px, qty - m.qty
                if m.printable:
                    out.append(trade(1 - side, m.px if m.op == "C" else px))
        levels = ({}, {})
        for sym, side, px, qty in self.orders.values():
            if sym == m.locate:
                levels[side][px] = levels[side].get(px, 0) + qty
        bids, asks = levels
        bp, ap = max(bids, default=0), min(asks, default=0)
        bq, aq = bids.get(bp, 0), asks.get(ap, 0)
        if max(bq, aq) >= 1 << 32:
            self.error = 8
            return []
        out.append(TickMsg(**common, msg_type=MSG_BOOK_SNAPSHOT_L1, bid_px=bp, ask_px=ap,
                           bid_qty=bq, ask_qty=aq))
        return out
