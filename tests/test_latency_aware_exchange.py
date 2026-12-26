"""Tests proving Latency-Aware Exchange Simulation physically rewards FPGA ns speed over CPU us latency."""

from __future__ import annotations

from hardware.strategies.ofi_mm_v0.golden import OfiMmV0Golden
from tickforge.exchange.fees import SYNTHETIC_FLAT
from tickforge.exchange.simulator import ExchangeSimConfig, run_latency_aware_simulation, run_latency_sweep
from tickforge.protocol.adapters import MicrostructureConfig, generate_microstructure_stream


def test_fpga_beats_cpu_under_toxic_sweep_race_to_cancel() -> None:
    ticks = generate_microstructure_stream(
        MicrostructureConfig(
            num_events=2500,
            seed=2026,
            toxic_sweep_prob=0.065,
            precursor_to_sweep_ns=350,
        )
    )
    strategy = OfiMmV0Golden()

    fpga_res = run_latency_aware_simulation(
        ticks,
        strategy,
        sim_cfg=ExchangeSimConfig(compute_latency_ns=16.0, link_oneway_ns=120.0, fees=SYNTHETIC_FLAT),
    )
    cpu_res = run_latency_aware_simulation(
        ticks,
        strategy,
        sim_cfg=ExchangeSimConfig(compute_latency_ns=25_000.0, link_oneway_ns=120.0, fees=SYNTHETIC_FLAT),
    )

    assert fpga_res.risk_rejections == 0
    assert fpga_res.maker_fills > 0
    # FPGA cancels arrive in 256 ns < 350 ns sweep window; CPU arrives in 25,240 ns >> 350 ns!
    assert fpga_res.cancel_win_rate > cpu_res.cancel_win_rate
    assert fpga_res.toxic_fill_rate < cpu_res.toxic_fill_rate
    assert fpga_res.net_pnl_ticks > cpu_res.net_pnl_ticks

    sweep = run_latency_sweep(ticks, strategy, fpga_t2t_ns=16.0, link_oneway_ns=120.0, fees=SYNTHETIC_FLAT)
    assert len(sweep) == 4
    assert sweep[0].net_pnl_ticks > sweep[-1].net_pnl_ticks
