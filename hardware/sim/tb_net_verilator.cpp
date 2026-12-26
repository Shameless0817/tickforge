// Binary stdin records: {A[8], keep, V|L<<1|U<<2}, same for B, control.
// Sample handshakes *before* each rising edge; Python independently decodes
// the complete TX frames and scores every tick, order and status register.
#include <array>
#include <cstdint>
#include <iostream>
#include <stdexcept>
#include <string>
#include "Vtickforge_net_top.h"

static uint64_t word(const uint8_t* raw) {
    uint64_t w = 0;
    for (unsigned i = 0; i < 8; ++i) w |= uint64_t(raw[i]) << (8 * i);
    return w;
}

static void append(std::string& s, uint64_t w, int n) {
    constexpr char hex[] = "0123456789abcdef";
    for (int i = 0; i < n; ++i, w >>= 8) {
        s += hex[(w >> 4) & 15];
        s += hex[w & 15];
    }
}

int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    Vtickforge_net_top d;
    std::array<uint8_t, 21> v{};
    uint64_t cycle = 0, start = 0, stalls = 0, held_data = 0;
    uint8_t held_keep = 0, held_last = 0;
    bool held = false, fault = false, ended = false;
    int warnings = 0, halted = 0;
    std::string frame;
    auto require = [&](bool ok, const char* why) {
        if (!ok) throw std::runtime_error(std::to_string(cycle) + ": " + why);
    };
    while (std::cin.read(reinterpret_cast<char*>(v.data()), v.size())) {
        d.clk = 0;
        d.s_axis_a_tdata = word(v.data());
        d.s_axis_a_tkeep = v[8];
        d.s_axis_a_tvalid = v[9] & 1;
        d.s_axis_a_tlast = (v[9] >> 1) & 1;
        d.s_axis_a_tuser = (v[9] >> 2) & 1;
        d.s_axis_b_tdata = word(v.data() + 10);
        d.s_axis_b_tkeep = v[18];
        d.s_axis_b_tvalid = v[19] & 1;
        d.s_axis_b_tlast = (v[19] >> 1) & 1;
        d.s_axis_b_tuser = (v[19] >> 2) & 1;
        d.rst_n = v[20] & 1;
        d.m_axis_tx_tready = (v[20] >> 1) & 1;
        d.kill_switch_i = (v[20] >> 2) & 1;
        d.itch_i = (v[20] >> 3) & 1;
        d.eval();
        if (!d.rst_n) {
            if (!frame.empty()) std::cout << "R " << cycle << ' ' << frame.size() / 2 << '\n';
            frame.clear();
            fault = ended = held = false;
            warnings = halted = 0;
        } else {
            const int lines = d.line_a_warning_o | (d.line_b_warning_o << 1);
            require((lines & warnings) == warnings, "nonsticky line warning");
            if (lines != warnings) std::cout << "W " << cycle << ' ' << lines << '\n';
            if (halted != d.trading_halted_o)
                std::cout << "H " << cycle << ' ' << int(d.trading_halted_o) << '\n';
            warnings = lines;
            halted = d.trading_halted_o;
            require(!fault || d.feed_fault_o, "nonsticky feed fault");
            require(!ended || d.ended_o, "nonsticky end of session");
            if (!fault && d.feed_fault_o) std::cout << "F " << cycle << '\n';
            if (!ended && d.ended_o) std::cout << "E " << cycle << '\n';
            fault = d.feed_fault_o;
            ended = d.ended_o;
            if (d.tick_fire_o) {
                std::string tick;
                for (int i = 0; i < 8; ++i) append(tick, d.tick_data_o[i], 4);
                std::cout << "T " << cycle << ' ' << tick << '\n';
            }
            const bool valid = d.m_axis_tx_tvalid;
            const bool last = d.m_axis_tx_tlast;
            const uint64_t data = d.m_axis_tx_tdata;
            const uint8_t keep = d.m_axis_tx_tkeep;
            require(frame.empty() || valid, "TX bubble inside frame");
            require(!held || (valid && data == held_data && keep == held_keep && last == held_last),
                    "TX changed while stalled");
            held = valid && !d.m_axis_tx_tready;
            held_data = data;
            held_keep = keep;
            held_last = last;
            stalls += held;
            if (valid) {
                require(!d.m_axis_tx_tuser && keep == (last ? 3 : 255), "TX sideband");
                if (!held) {
                    if (frame.empty()) start = cycle;
                    append(frame, data, last ? 2 : 8);
                    require(frame.size() <= 164, "TX missing tlast");
                    if (last) {
                        std::cout << "X " << start << ' ' << cycle << ' ' << frame << '\n';
                        frame.clear();
                    }
                }
            }
        }
        d.clk = 1;
        d.eval();
        ++cycle;
    }
    require(std::cin.eof() && std::cin.gcount() == 0, "partial input record");
    require(frame.empty() && !d.m_axis_tx_tvalid && !d.tick_fire_o, "drain timeout");
    std::cout << "S";
    for (int i = 5; i >= 0; --i) std::cout << ' ' << d.rx_a_o[i];
    for (int i = 5; i >= 0; --i) std::cout << ' ' << d.rx_b_o[i];
    std::cout << ' ' << d.expected_o << ' ' << d.missing_o << ' ' << d.accepted_o
              << ' ' << d.duplicates_o << ' ' << d.gaps_o << ' ' << d.heartbeats_o
              << ' ' << d.ends_o << ' ' << d.after_end_o << ' ' << d.ignored_o
              << ' ' << d.ticks_o << ' ' << d.tx_frames_o << ' ' << int(d.gap_o)
              << ' ' << int(d.ended_o) << ' ' << int(d.feed_fault_o) << ' ' << int(d.book_errors_o)
              << ' ' << int32_t(d.hw_net_pos_o) << ' ' << d.hw_ref_mid_o << ' ' << d.risk_reject_cnt_o
              << ' ' << int(d.line_a_warning_o) << ' ' << int(d.line_b_warning_o)
              << ' ' << int(d.trading_halted_o) << ' ' << d.skipped_o << ' ' << d.order_high_water_o
              << ' ' << d.no_action_o << ' ' << d.throttled_o << ' ' << d.voided_o
              << ' ' << stalls << ' ' << cycle << '\n';
    d.final();
}
