// TickForge Cycle-Accurate Verilator Testbench for t2t_shell_wrap (strategy_core + hard_risk_guard).
// Executes:
//   (1) Full line-rate streaming tick replay -> records bit-exact OrderMsg stream + exact per-order
//       tick-to-trade cycle latency (P50 / P99 / P99.9 / Min / Max / Jitter).
//   (2) Random AXI-Stream backpressure (m_axis_order_tready=0) & input bubbles torture -> verifies
//       zero lost/corrupted orders.
//   (3) Mid-flight soft-reset (rst_n=0) recovery torture -> verifies clean deterministic state recovery.
//   (4) Hardware Kill-Switch enforcement test -> asserts hard_risk_guard blocks active orders when kill_switch_i=1.
#include <algorithm>
#include <array>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <string>
#include <unordered_map>
#include <vector>

#include "Vt2t_shell_wrap.h"
#include "verilated.h"

namespace {

using Word256 = std::array<uint32_t, 8>;

inline void tick_clk(Vt2t_shell_wrap* top, uint64_t& cyc) {
    top->clk = 0;
    top->eval();
    top->clk = 1;
    top->eval();
    ++cyc;
}

inline void reset_dut(Vt2t_shell_wrap* top) {
    top->rst_n = 0;
    top->kill_switch_i = 0;
    top->s_axis_tick_tvalid = 0;
    for (int i = 0; i < 8; ++i) top->s_axis_tick_tdata[i] = 0;
    top->m_axis_order_tready = 1;
    uint64_t dummy = 0;
    for (int i = 0; i < 4; ++i) tick_clk(top, dummy);
    top->rst_n = 1;
    tick_clk(top, dummy);
}

inline uint32_t get_seq(const Word256& w) {
    return w[2];  // bits [95:64]
}

inline uint8_t get_action(const Word256& w) {
    return static_cast<uint8_t>((w[3] >> 16) & 0xFFU);  // bits [119:112]
}

inline uint8_t get_risk_flags(const Word256& w) {
    return static_cast<uint8_t>((w[3] >> 24) & 0xFFU);  // bits [127:120]
}

struct RunResult {
    bool ok = true;
    std::vector<Word256> orders;
    std::vector<uint64_t> latencies;
    uint64_t total_cycles = 0;
    int32_t final_net_pos = 0;
    uint32_t final_ref_mid = 0;
    uint32_t final_risk_rejects = 0;
};

RunResult run_stream(
    Vt2t_shell_wrap* top,
    const std::vector<Word256>& ticks,
    bool inject_backpressure,
    bool assert_kill_switch
) {
    RunResult res;
    res.orders.reserve(ticks.size());
    res.latencies.reserve(ticks.size());

    std::unordered_map<uint32_t, uint64_t> send_cycle_by_seq;
    send_cycle_by_seq.reserve(ticks.size() * 2 + 16);

    const uint64_t max_cyc = std::max<uint64_t>(4096ULL, static_cast<uint64_t>(ticks.size()) * 16ULL + 256ULL);
    uint64_t cyc = 0;
    size_t idx = 0;
    uint32_t drain_cycles = 0;
    uint32_t lfsr = 0xACE1U;

    top->kill_switch_i = assert_kill_switch ? 1 : 0;

    while ((idx < ticks.size() || drain_cycles < 32U) && cyc < max_cyc) {
        lfsr = (lfsr >> 1) ^ (-(lfsr & 1U) & 0xB400U);
        bool allow_in = !inject_backpressure || ((lfsr & 3U) != 0U);
        bool allow_out = !inject_backpressure || (((lfsr >> 2) & 3U) != 0U);

        if (idx < ticks.size() && allow_in) {
            for (int k = 0; k < 8; ++k) top->s_axis_tick_tdata[k] = ticks[idx][k];
            top->s_axis_tick_tvalid = 1;
        } else {
            top->s_axis_tick_tvalid = 0;
        }
        top->m_axis_order_tready = allow_out ? 1 : 0;
        top->eval();

        bool fire_in = (idx < ticks.size()) && top->s_axis_tick_tvalid && top->s_axis_tick_tready;
        bool fire_out = top->m_axis_order_tvalid && top->m_axis_order_tready;

        if (fire_in) {
            send_cycle_by_seq[get_seq(ticks[idx])] = cyc;
            ++idx;
        }
        if (fire_out) {
            Word256 ow{};
            for (int k = 0; k < 8; ++k) ow[k] = top->m_axis_order_tdata[k];
            res.orders.push_back(ow);
            uint32_t oseq = get_seq(ow);
            auto it = send_cycle_by_seq.find(oseq);
            if (it != send_cycle_by_seq.end() && cyc >= it->second) {
                res.latencies.push_back(cyc - it->second);
            }
        }
        if (idx >= ticks.size()) {
            ++drain_cycles;
        }
        tick_clk(top, cyc);
    }

    if (idx < ticks.size()) {
        res.ok = false;
    }
    res.total_cycles = cyc;
    res.final_net_pos = static_cast<int32_t>(top->hw_net_pos_o);
    res.final_ref_mid = top->hw_ref_mid_o;
    res.final_risk_rejects = top->risk_reject_cnt_o;
    return res;
}

uint64_t percentile_sorted(const std::vector<uint64_t>& sorted, double pct) {
    if (sorted.empty()) return 0;
    size_t pos = static_cast<size_t>((pct / 100.0) * static_cast<double>(sorted.size() - 1));
    if (pos >= sorted.size()) pos = sorted.size() - 1;
    return sorted[pos];
}

}  // namespace

int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    if (argc < 4) {
        std::cerr << "usage: tb_t2t <input_ticks.bin> <output_orders.bin> <verdict.json>\n";
        return 2;
    }

    std::ifstream in(argv[1], std::ios::binary);
    std::ofstream out(argv[2], std::ios::binary);
    if (!in || !out) {
        std::cerr << "failed to open input/output files\n";
        return 2;
    }

    uint32_t num_ticks = 0;
    in.read(reinterpret_cast<char*>(&num_ticks), sizeof(num_ticks));
    std::vector<Word256> ticks(num_ticks);
    for (uint32_t i = 0; i < num_ticks; ++i) {
        in.read(reinterpret_cast<char*>(ticks[i].data()), 32);
    }

    Vt2t_shell_wrap top;

    // 1. Primary line-rate run (II=1, zero backpressure)
    reset_dut(&top);
    RunResult primary = run_stream(&top, ticks, false, false);

    uint32_t num_orders = static_cast<uint32_t>(primary.orders.size());
    out.write(reinterpret_cast<const char*>(&num_orders), sizeof(num_orders));
    for (const auto& ow : primary.orders) {
        out.write(reinterpret_cast<const char*>(ow.data()), 32);
    }

    std::vector<uint64_t> sorted_lat = primary.latencies;
    std::sort(sorted_lat.begin(), sorted_lat.end());
    uint64_t lat_min = sorted_lat.empty() ? 0 : sorted_lat.front();
    uint64_t lat_p50 = percentile_sorted(sorted_lat, 50.0);
    uint64_t lat_p99 = percentile_sorted(sorted_lat, 99.0);
    uint64_t lat_p999 = percentile_sorted(sorted_lat, 99.9);
    uint64_t lat_max = sorted_lat.empty() ? 0 : sorted_lat.back();
    uint64_t jitter = (lat_max >= lat_min) ? (lat_max - lat_min) : 0;

    // 2. Backpressure + input bubble torture on prefix (must produce identical order stream)
    const size_t torture_n = std::min<size_t>(ticks.size(), 128);
    std::vector<Word256> prefix(ticks.begin(), ticks.begin() + torture_n);

    reset_dut(&top);
    RunResult ref_prefix = run_stream(&top, prefix, false, false);

    reset_dut(&top);
    RunResult bp_prefix = run_stream(&top, prefix, true, false);
    bool backpressure_ok = bp_prefix.ok && (bp_prefix.orders == ref_prefix.orders);

    // 3. Mid-flight soft-reset recovery torture
    reset_dut(&top);
    uint64_t dummy_cyc = 0;
    if (!prefix.empty()) {
        for (int k = 0; k < 8; ++k) top.s_axis_tick_tdata[k] = prefix[0][k];
        top.s_axis_tick_tvalid = 1;
        top.m_axis_order_tready = 0;
        for (int k = 0; k < 3; ++k) tick_clk(&top, dummy_cyc);
    }
    reset_dut(&top);
    RunResult rec_prefix = run_stream(&top, prefix, false, false);
    bool reset_ok = rec_prefix.ok && (rec_prefix.orders == ref_prefix.orders);

    // 4. Hardware Kill-Switch torture: verify NO active NEW_BID/NEW_ASK/QUOTE_BOTH ever escapes
    reset_dut(&top);
    RunResult ks_prefix = run_stream(&top, prefix, false, true);
    bool kill_switch_ok = ks_prefix.ok;
    for (const auto& ow : ks_prefix.orders) {
        uint8_t act = get_action(ow);
        uint8_t flags = get_risk_flags(ow);
        if (act == 1 || act == 2 || act == 4) {
            kill_switch_ok = false;
        }
        if (act == 0 && (flags & 0x01U) == 0U) {
            kill_switch_ok = false;
        }
    }

    bool all_ok = primary.ok && backpressure_ok && reset_ok && kill_switch_ok;

    std::ofstream vout(argv[3]);
    vout << "{\n"
         << "  \"passed\": " << (all_ok ? "true" : "false") << ",\n"
         << "  \"ticks_total\": " << num_ticks << ",\n"
         << "  \"orders_emitted\": " << num_orders << ",\n"
         << "  \"total_cycles\": " << primary.total_cycles << ",\n"
         << "  \"latency_min_cycles\": " << lat_min << ",\n"
         << "  \"latency_p50_cycles\": " << lat_p50 << ",\n"
         << "  \"latency_p99_cycles\": " << lat_p99 << ",\n"
         << "  \"latency_p999_cycles\": " << lat_p999 << ",\n"
         << "  \"latency_max_cycles\": " << lat_max << ",\n"
         << "  \"jitter_cycles\": " << jitter << ",\n"
         << "  \"hw_final_net_pos\": " << primary.final_net_pos << ",\n"
         << "  \"hw_final_ref_mid\": " << primary.final_ref_mid << ",\n"
         << "  \"hw_risk_reject_cnt\": " << primary.final_risk_rejects << ",\n"
         << "  \"backpressure_passed\": " << (backpressure_ok ? "true" : "false") << ",\n"
         << "  \"reset_torture_passed\": " << (reset_ok ? "true" : "false") << ",\n"
         << "  \"kill_switch_passed\": " << (kill_switch_ok ? "true" : "false") << "\n"
         << "}\n";

    return all_ok ? 0 : 1;
}
