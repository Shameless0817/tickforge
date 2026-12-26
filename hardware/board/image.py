"""Read the 2022.2 AXLF v2 identity metadata without opening XRT.

The clock table in an image lists the shell's programmable clocks. With
--clock.freqHz, v++ gives this kernel its own clock from the card's fixed
100 MHz instead, and no section of the image describes it. The routed
checkpoint does, and the card run counts it.

Do not confuse the two-stage platform's interface UUID with the image UUID.
"""

import math
import re
import struct
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

from . import layout as r

TARGET_HZ = 156250000
ZERO_UUID = str(uuid.UUID(int=0))


def check_timing(metrics):
    values = [metrics[k] for k in ("period_ns", "wns_ns", "whs_ns")]
    if (not all(math.isfinite(x) for x in values) or values[0] != 6.4
            or min(values[1:]) < 0):
        raise RuntimeError("timing/period failed: %s" % metrics)


def check_linked(metrics):
    """Timing of the whole shell design, and where the kernel's clock comes from."""
    check_timing(metrics)
    if min(metrics["kernel_wns_ns"], metrics["kernel_whs_ns"]) < 0:
        raise RuntimeError("kernel timing failed: %s" % metrics)
    # XRT programs the scalable clocks when it loads an image. If one of them fed
    # the kernel, the routed period would only hold for that setting.
    if metrics["reference_period_ns"] != 10.0 or "/freerun_clk/" not in metrics["reference_driver"]:
        raise RuntimeError("kernel clock is not derived from the fixed 100 MHz: %s" % metrics)


def as_uuid(value):
    if not re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", value):
        raise ValueError("invalid UUID: %r" % value)
    return str(uuid.UUID(value))


def validate_clock(samples, period_ns):
    """Recompute every sample from the two raw deltas, also on receipt readback."""
    if len(samples) != 3 or period_ns != 6.4:
        raise ValueError("missing samples or unverified routed period")
    hz = []
    for sample in samples:
        cycles, elapsed = sample["cycles"], sample["elapsed_ns"]
        if type(cycles) is not int or type(elapsed) is not int or cycles <= 0 or elapsed <= 0:
            raise ValueError("invalid counter sample")
        rate = cycles * 10**9 / elapsed
        if abs(rate - TARGET_HZ) > TARGET_HZ / 1000:
            raise ValueError("counted clock is not 156.25 MHz within 0.1%%: %.1f Hz" % rate)
        hz.append(rate)
    median = sorted(hz)[1]
    if max(hz) - min(hz) > median / 1000:
        raise ValueError("counter samples differ by more than 0.1%: %s" % hz)
    return median


def partition_ids(blob):
    # FDT string properties start immediately after a binary name offset
    # (its low byte can itself be an ASCII digit). Match their NUL-terminated
    # values only inside section 20, not the AXLF header or other sections.
    tokens = re.findall(rb"([0-9a-fA-F]{32})(?=\0|$)", blob)
    ids = sorted({x.decode("ascii").lower() for x in tokens if int(x, 16)})
    if not ids:
        raise ValueError("missing interface UUID in PARTITION_METADATA (20)")
    return ids


def inspect(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError("expected a regular xclbin file")
    size = path.stat().st_size
    sections = {}
    with path.open("rb") as fp:
        # xclbin.h: 304-byte axlf prefix, 152-byte axlf_header,
        # 40-byte axlf_section_header entries (8-byte alignment).
        header = fp.read(456)
        if len(header) != 456 or header[:8] != b"xclbin2\0" or struct.unpack_from("<Q", header, 304)[0] != size:
            raise ValueError("not an intact 2022.2 xclbin2")
        platform = header[352:416].split(b"\0", 1)[0].decode("ascii")
        image_id = uuid.UUID(bytes=header[416:432])
        count, = struct.unpack_from("<I", header, 448)
        if platform != r.PLATFORM or not image_id.int or not 1 <= count <= 1024:
            raise ValueError("wrong xclbin platform, UUID or section count")
        for _ in range(count):
            kind, offset, length = struct.unpack("<I20xQQ", fp.read(40))
            if kind in (2, 8, 11, 20):  # EMBEDDED_METADATA, IP_LAYOUT, CLOCK_FREQ_TOPOLOGY, PARTITION_METADATA
                if kind in sections or offset < 456 + count*40 or offset+length > size or length > 16*1024*1024:
                    raise ValueError("invalid xclbin metadata")
                sections[kind] = offset, length

        def section(k):
            if k not in sections:
                raise ValueError("missing xclbin section %d" % k)
            offset, length = sections[k]
            fp.seek(offset)
            return fp.read(length)

        xml = ET.fromstring(section(2).rstrip(b"\0"))
        layout = section(8)
        clocks = section(11)
        interfaces = partition_ids(section(20))

    kernels = [el for el in xml.iter() if el.tag.split("}")[-1] == "kernel"]
    if len(kernels) != 1 or kernels[0].get("name") != r.KERNEL:
        raise ValueError("unexpected kernels in image")
    ports = [el for el in kernels[0].iter() if el.tag.split("}")[-1] == "port"]
    # package_xo is told user_managed; v++ 2022.2 writes ap_ctrl_none into the image.
    # XRT 2.14 knows only the latter, and allows xrt::ip alone to use such a kernel.
    if (kernels[0].get("hwControlProtocol") != "ap_ctrl_none" or len(ports) != 1
            or ports[0].get("name", "").lower() != "s_axi_control"
            or ports[0].get("mode", "").lower() != "slave" or ports[0].get("dataWidth") != "32"
            or ports[0].get("range") != "0x10000"):
        raise ValueError("image is not an isolated AP_CTRL_NONE AXI-Lite kernel")
    # ip_layout: int32 m_count, padding, then ip_data{uint32 type, uint32 properties,
    # uint64 base, char name[64]}. The driver goes by this, not by the XML.
    n, = struct.unpack_from("<i", layout)
    if not 1 <= n <= 1024 or len(layout) != 8 + n*80:
        raise ValueError("unsupported IP layout")
    units = [(properties, base, name.split(b"\0", 1)[0].decode("ascii"))
             for kind, properties, base, name in struct.iter_unpack("<IIQ64s", layout[8:]) if kind == 1]
    if len(units) != 1 or units[0][2] != "%s:%s_1" % (r.KERNEL, r.KERNEL):
        raise ValueError("expected exactly one compute unit, found %s" % units)
    properties, base, _ = units[0]
    if properties != 2 << 8 or base in (0, 2**64-1) or base & 0xffff:  # AP_CTRL_NONE, no interrupt
        raise ValueError("compute unit has an interrupt, a start protocol or no address")
    # clock_freq_topology.m_count; clock_freq{uint16 MHz, uint8 type,
    # uint8 reserved[5], char name[128]}. Recorded only: none of these is ours.
    n, = struct.unpack_from("<H", clocks)
    if not 1 <= n <= 64 or len(clocks) != 2 + n*136:
        raise ValueError("unsupported clock topology")
    shell = {name.split(b"\0", 1)[0].decode("ascii"): mhz
             for mhz, _, name in struct.iter_unpack("<HB5x128s", clocks[2:])}
    return dict(platform=platform, uuid=str(image_id), xclbin_sha256=r.file_sha(path),
                interface_uuids=interfaces, requested_hz=TARGET_HZ, cu_base=base, shell_clocks_mhz=shell)
