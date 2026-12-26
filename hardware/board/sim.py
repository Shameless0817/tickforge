"""Build the complete AXI-Lite CU and passive, simulation-only port monitor."""

import argparse
import subprocess
from pathlib import Path

from hardware.board.gen_config import BOARD, ROOT, generate
from hardware.board.layout import KERNEL


def build(out: Path, board=BOARD):
    out = out.resolve()
    sources = generate(out, board)
    args = ["verilator", "-Wall", "--top-module", KERNEL, *sources]
    sim = ROOT / "hardware/sim"
    for cmd in ([*args, "--lint-only"],
                [*args, "--cc", "--exe", "--build", "-j", "4", "-CFLAGS", "-std=c++17",
                 "--Mdir", out / "obj", sim / "board_port_probe.sv", sim / "tb_board.cpp"]):
        r = subprocess.run(cmd, text=True, capture_output=True, timeout=240)
        if r.returncode:
            raise RuntimeError(r.stderr)
    return out / "obj" / f"V{KERNEL}"


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    print(build(p.parse_args().out))
