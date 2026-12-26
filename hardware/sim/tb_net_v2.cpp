// Fixed little-endian cycle records: v1 dual MAC (21 bytes), sync/exec,
// clear mask, reserved, trusted time, private execution TickMsg. Passively
// sample before rising edges; Python checks the raw AXI beats and every lane.
#include <array>
#include <cstdint>
#include <iostream>
#include "Vtickforge_net_top_v2.h"

static uint64_t load(const uint8_t* p, int bytes = 8) {
    uint64_t x = 0;
    for (int i = 0; i < bytes; i++) x |= uint64_t(p[i]) << (8*i);
    return x;
}

static void put(uint64_t x, int bytes = 4) {
    for (int i = 0; i < bytes; i++, x >>= 8) std::cout.put(char(x & 255));
}

static void wide(const VlWide<8>& w, bool valid) {
    for (int i = 0; i < 8; i++) put(valid ? w[i] : 0);
}

int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    Vtickforge_net_top_v2 d;
    std::array<uint8_t, 64> b{};
    while (std::cin.read(reinterpret_cast<char*>(b.data()), b.size())) {
        d.clk = 0;
        d.s_axis_a_tdata = load(b.data());
        d.s_axis_a_tkeep = b[8];
        d.s_axis_a_tvalid = b[9] & 1;
        d.s_axis_a_tlast = (b[9] >> 1) & 1;
        d.s_axis_a_tuser = (b[9] >> 2) & 1;
        d.s_axis_b_tdata = load(b.data() + 10);
        d.s_axis_b_tkeep = b[18];
        d.s_axis_b_tvalid = b[19] & 1;
        d.s_axis_b_tlast = (b[19] >> 1) & 1;
        d.s_axis_b_tuser = (b[19] >> 2) & 1;
        d.rst_n = b[20] & 1;
        d.m_axis_tx_tready = (b[20] >> 1) & 1;
        d.kill_switch_i = (b[20] >> 2) & 1;
        d.itch_i = (b[20] >> 3) & 1;
        d.time_synced_i = b[21] & 1;
        d.s_axis_exec_tvalid = (b[21] >> 1) & 1;
        d.clear_loss_i = b[22];
        d.now_ns_i = load(b.data() + 24);
        for (int i = 0; i < 8; ++i) d.s_axis_exec_tdata[i] = load(b.data() + 32 + 4*i, 4);
        d.eval();
        if (d.rst_n) {
            put(d.s_axis_exec_tready, 1);
            put(d.snoop_source_o, 1);
            put(d.checked_valid_o, 1);
            put(d.checked_ready_o, 1);
            put(d.checked_auto_o, 1);
            put(d.launch_o, 1);
            put(d.m_axis_tx_tvalid, 1);
            put(d.m_axis_tx_tkeep, 1);
            put(d.m_axis_tx_tlast, 1);
            put(d.m_axis_tx_tuser, 1);
            wide(d.snoop_data_o, d.snoop_source_o);
            wide(d.checked_data_o, d.checked_valid_o);
            wide(d.launch_data_o, d.launch_o);
            put(d.m_axis_tx_tdata, 8);
            put(d.hw_loss_latched_o, 1);
            put(d.hw_gap_o, 1);
            put(d.hw_stale_o, 1);
            put(d.hw_feed_fault_o, 1);
            put(d.hw_fatal_o, 1);
            put(d.trading_halted_o, 1);
            put(d.time_fault_o, 1);
            put(d.strategy_fault_o, 1);
            put(d.ended_o, 1);
            put(d.audit_book_fault_o, 1);
            put(d.audit_invalidating_o, 1);
            put(d.audit_strategy_fire_o, 1);
            put(d.gaps_o);
            for (int i = 0; i < TF_LANES; i++) {
                put(d.hw_net_pos_o[i]);
                put(d.hw_open_buy_o[i]);
                put(d.hw_open_sell_o[i]);
                put(d.hw_ref_mid_o[i]);
                put(d.hw_pnl_o[i], 8);
                put(d.hw_last_md_seq_o[i]);
                put(d.hw_last_md_ns_o[i], 8);
                put(d.hw_cancel_pending_o[i]);
            }
        }
        d.clk = 1;
        d.eval();
    }
    if (!std::cin.eof() || std::cin.gcount()) return 2;
    for (int i = 5; i >= 0; i--) put(d.rx_a_o[i]);
    for (int i = 5; i >= 0; i--) put(d.rx_b_o[i]);
    put(d.expected_o, 8); put(d.missing_o, 8);
    put(d.accepted_o); put(d.duplicates_o); put(d.gaps_o);
    put(d.heartbeats_o); put(d.ends_o); put(d.after_end_o);
    put(d.ignored_o); put(d.skipped_o); put(d.md_dropped_o); put(d.exec_ignored_o);
    put(d.refused_o); put(d.pressure_refused_o); put(d.coalesced_o);
    put(d.order_high_water_o); put(d.no_action_o); put(d.voided_o); put(d.local_done_o);
    put(d.tx_frames_o); put(d.book_errors_o); put(d.line_a_warning_o); put(d.line_b_warning_o);
    put(d.risk_reject_cnt_o);
    d.final();
}
