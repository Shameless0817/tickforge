"""One source list and one risk-parameter generator for simulation, OOC and XO."""

import argparse
import hashlib
import json
from pathlib import Path

from tickforge.risk import RiskLimitsV2, verify_frozen_contract, verify_frozen_contract_v2

BOARD = Path(__file__).resolve().parent
ROOT = BOARD.parents[1]
RECEIPT = ROOT / "data/vivado_receipts_net/net_v2_u50_156/receipt.json"
WRAPPER = ("board_monitor.sv", "board_replay.sv", "tickforge_selftest.sv")
LIMITS = RiskLimitsV2.from_yaml(ROOT / "configs/risk_limits_v2.yaml")


def configuration(board=BOARD):
    locked = json.loads(RECEIPT.read_text())["rtl_sha256"]
    verify_frozen_contract(ROOT / "hardware/frozen")
    verify_frozen_contract_v2(ROOT / "hardware/frozen_v2")
    for filename, expected in locked.items():
        if hashlib.sha256((ROOT / filename).read_bytes()).hexdigest() != expected:
            raise ValueError(f"source differs from routed design: {filename}")
    if LIMITS.num_instruments != 4:
        raise ValueError("the card snapshot ABI requires the routed four-lane configuration")
    sources = [ROOT / f for f in locked if f.endswith(".sv")] + [board / f for f in WRAPPER]
    # Include the actual packed generics in the ID, not a host path or timestamp.
    params = LIMITS.rtl_parameters()
    info = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sources}
    digest = hashlib.sha256(json.dumps([info, params], sort_keys=True).encode()).hexdigest()
    return sources, params, digest


def generate(out: Path, board=BOARD):
    sources, params, digest = configuration(board)
    out.mkdir(parents=True, exist_ok=True)
    pkg = out / "tf_board_config.sv"
    lines = ["package tf_board_config;", f"    localparam logic [255:0] SOURCE_HASH = 256'h{digest};"]
    for key, value in params.items():
        width, _, _ = value.partition("'")
        kind = "int unsigned" if key == "NUM_INSTRUMENTS" else f"logic [{int(width)-1}:0]"
        lines.append(f"    localparam {kind} {key} = {value};")
    pkg.write_text("\n".join([*lines, "endpackage", ""]))
    paths = [pkg, *sources]
    (out / "sources.tcl").write_text("set board_sources [list " + " ".join(
        "{"+str(p.resolve())+"}" for p in paths) + "]\n")
    (out / "source.sha256").write_text(digest + "\n")
    return paths


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    generate(parser.parse_args().out)
