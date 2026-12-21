"""Hardware verification (Verilator) and HWForge/Vivado EDA bridge."""

from tickforge.hardware.eda_bridge import (
    BoardProfile,
    EdaSynthesisResult,
    compute_physical_latency_ns,
    evaluate_vivado_reports,
    load_board_profile,
    run_vivado_ooc_synth,
)
from tickforge.hardware.verilator_runner import (
    VerilatorRunResult,
    run_verilator_verification,
)

__all__ = [
    "BoardProfile",
    "EdaSynthesisResult",
    "VerilatorRunResult",
    "compute_physical_latency_ns",
    "evaluate_vivado_reports",
    "load_board_profile",
    "run_verilator_verification",
    "run_vivado_ooc_synth",
]
