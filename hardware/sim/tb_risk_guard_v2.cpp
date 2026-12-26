// Binary cycle vectors from tests/test_risk_guard_v2.py. In addition to the
// reference comparison, check AXI ownership, exposure and incidents directly
// on DUT signals. No DPI, wall clock or simulator RNG.
#include "Vhard_risk_guard_v2.h"
#include "verilated.h"

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <iostream>

namespace {
using Word = std::array<uint32_t, 8>;
constexpr unsigned N = TF_LANES;
static_assert(N <= 32);  // test transport uses one word for each lane mask

// Raw limits precede the stream, independently of SV parameter packing.
struct Limits {
    uint32_t cap, max_orders;
    uint64_t window_ns;
};
static_assert(sizeof(Limits) == 16);

struct Window {
    uint64_t start = 0, accepted = 0;
};

struct Lane {
    uint32_t net, buy, sell, mid;
    uint64_t pnl, last_ns;
    uint32_t seq, pending;
};

struct Frame {
    uint64_t now;
    uint32_t ctrl, clear;
    Word tick, order;
    uint32_t handshakes, rejects, loss, gap, stale, fault, fatal, padding;
    Word output;
    Lane lanes[N];
};
static_assert(sizeof(Frame) == 144 + 40 * N);

unsigned action(const Word& w) { return (w[3] >> 16) & 255; }
unsigned symbol(const Word& w) { return w[3] & 65535; }
Word output(const Vhard_risk_guard_v2& d) {
    Word w;
    std::copy_n(&d.m_axis_order_tdata[0], 8, w.begin());
    return w;
}

uint64_t cycle = 0;
void check(bool ok, const char* message) {
    if (!ok) {
        std::cerr << "cycle " << cycle << " invariant: " << message << '\n';
        std::exit(1);
    }
}
void compare(const char* field, uint64_t got, uint64_t expected, int index = -1) {
    if (got != expected) {
        std::cerr << "cycle " << cycle << " mismatch: " << field;
        if (index >= 0) std::cerr << '[' << index << ']';
        std::cerr << std::hex << " RTL=0x" << got << " model=0x" << expected << '\n';
        std::exit(1);
    }
}
}  // namespace

int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    Vhard_risk_guard_v2 d;
    std::array<Limits, N> limits;
    if (std::fread(limits.data(), sizeof(Limits), N, stdin) != N) return 2;
    std::array<Window, N> windows{};
    uint64_t peak_time = 0;
    Frame f;
    Word held{};
    bool waiting = false, prev_kill = false;
    uint32_t prev_feed = 0, prev_loss = 0;
    std::array<uint32_t, N> due{};
    uint64_t inputs = 0, delivered = 0, flushed = 0, autos = 0, stalls = 0, resets = 0;

    while (const size_t bytes = std::fread(&f, 1, sizeof(f), stdin)) {
        if (bytes != sizeof(f)) return 2;
        d.clk = 0;
        d.now_ns_i = f.now;
        d.rst_n = f.ctrl & 1;
        d.kill_switch_i = (f.ctrl >> 1) & 1;
        d.snoop_tick_fire = (f.ctrl >> 2) & 1;
        d.s_axis_order_tvalid = (f.ctrl >> 3) & 1;
        d.m_axis_order_tready = (f.ctrl >> 4) & 1;
        d.clear_loss_i = f.clear;
        std::copy_n(f.tick.begin(), 8, &d.snoop_tick_tdata[0]);
        std::copy_n(f.order.begin(), 8, &d.s_axis_order_tdata[0]);
        d.eval();

        const bool ready = d.s_axis_order_tready;
        const bool take = ready && d.s_axis_order_tvalid;
        const bool old_valid = d.m_axis_order_tvalid;
        const bool old_auto = d.m_axis_order_auto_o;
        const bool stalled = old_valid && !d.m_axis_order_tready;
        const Word old = output(d);
        const uint32_t loss = d.hw_loss_latched_o;
        const uint32_t blocked = loss | d.hw_gap_o | d.hw_stale_o | d.hw_feed_fault_o;
        uint32_t alarm = d.hw_gap_o | d.hw_fatal_o;
        for (unsigned i = 0; i < N; ++i)
            if (d.hw_ref_mid_o[i]) alarm |= d.hw_stale_o & (1u << i);
        if (d.rst_n && waiting)
            check(d.s_axis_order_tvalid && held == f.order, "source withdrew or changed held order");
        waiting = d.rst_n && d.s_axis_order_tvalid && !ready;
        held = f.order;

        d.clk = 1;
        d.eval();
        const Word out = output(d);
        const bool valid = d.m_axis_order_tvalid, automatic = d.m_axis_order_auto_o;
        if (!d.rst_n) {
            check(!ready && !valid && !automatic, "reset");
            flushed += cycle && old_valid && !old_auto;
            due.fill(0);
            windows.fill(Window{});
            peak_time = 0;
            prev_feed = prev_loss = 0;
            prev_kill = false;
            ++resets;
        } else {
            if (stalled) {
                ++stalls;
                check(!ready && valid && automatic == old_auto && out == old, "stalled output changed");
            } else {
                if (old_valid) old_auto ? ++autos : ++delivered;
                check(take == (valid && !automatic), "lost or duplicated strategy beat");
                check(ready != automatic, "output slot ownership");
                if (d.s_axis_order_tvalid && action(f.order) == 3 && old_auto)
                    check(ready, "strategy cancel starved");
                if (automatic) {
                    const unsigned id = symbol(out);
                    check(valid && id && id <= N && due[id - 1], "unsolicited or duplicate cancel");
                    --due[id - 1];
                    const Word cancel{uint32_t(f.now), uint32_t(f.now >> 32), 0, (3u << 16) | id, 0, 0, 0, 0};
                    check(out == cancel, "malformed automatic cancel");
                } else if (take) {
                    ++inputs;
                    const uint32_t flags = out[3] >> 24;
                    Word expected = f.order;
                    expected[3] &= 0x00ffffff;
                    if (flags) {
                        check(action(f.order) != 3, "strategy cancel rejected");
                        expected[3] = (flags << 24) | symbol(f.order);
                        expected[6] = expected[7] = 0;
                    }
                    check(expected == out, "strategy payload or reject encoding");
                    if (action(out) != 0 && action(out) != 3) {
                        const unsigned id = symbol(out);
                        check(id && id <= N && !d.kill_switch_i && !(blocked & (1u << (id - 1))),
                              "active order admitted during fault");
                        // Count each actual admission once, not stalled output
                        // clocks, strategy timestamps, or Python's window state.
                        check(f.now >= peak_time, "active order during clock rollback");
                        auto& window = windows[id - 1];
                        const auto& bound = limits[id - 1];
                        if (!window.accepted || f.now - window.start >= bound.window_ns)
                            window = {f.now, 0};
                        check(++window.accepted <= bound.max_orders, "guard rate window exceeded");
                    }
                }
            }
            for (unsigned i = 0; i < N; ++i) {
                if ((d.kill_switch_i && !prev_kill) ||
                    (((loss & ~prev_loss) | (alarm & ~prev_feed)) & (1u << i))) ++due[i];
                check(due[i] == d.hw_cancel_pending_o[i], "lost or duplicated cancel request");
                // A deliberately oversized, unreserved exchange fill can itself
                // exceed the cap. No reservation may increase that breach.
                const int64_t cap = limits[i].cap;
                const int64_t pos = static_cast<int32_t>(d.hw_net_pos_o[i]);
                check(pos + d.hw_open_buy_o[i] <= std::max(cap, pos), "long exposure");
                check(pos - d.hw_open_sell_o[i] >= std::min(-cap, pos), "short exposure");
            }
            prev_kill = d.kill_switch_i;
            prev_feed = alarm;
            prev_loss = loss;
            peak_time = std::max(peak_time, f.now);
        }

        compare("ready/valid/auto", ready | (valid << 1) | (automatic << 2), f.handshakes);
        compare("rejects", d.risk_reject_cnt_o, f.rejects);
        compare("loss", d.hw_loss_latched_o, f.loss);
        compare("gap", d.hw_gap_o, f.gap);
        compare("stale", d.hw_stale_o, f.stale);
        compare("fault", d.hw_feed_fault_o, f.fault);
        compare("fatal", d.hw_fatal_o, f.fatal);
        for (int k = 0; k < 8; ++k) compare("out", out[k], f.output[k], k);
        for (unsigned i = 0; i < N; ++i) {
            const auto& e = f.lanes[i];
            compare("net", d.hw_net_pos_o[i], e.net, i);
            compare("open_buy", d.hw_open_buy_o[i], e.buy, i);
            compare("open_sell", d.hw_open_sell_o[i], e.sell, i);
            compare("mid", d.hw_ref_mid_o[i], e.mid, i);
            compare("pnl", d.hw_pnl_o[i], e.pnl, i);
            compare("last_ns", d.hw_last_md_ns_o[i], e.last_ns, i);
            compare("seq", d.hw_last_md_seq_o[i], e.seq, i);
            compare("pending", d.hw_cancel_pending_o[i], e.pending, i);
        }
        ++cycle;
    }
    if (!cycle || std::ferror(stdin)) return 2;
    check(!waiting && !d.m_axis_order_tvalid && inputs == delivered + flushed, "incomplete drain");
    for (auto count : due) check(count == 0, "undelivered incident");
    d.final();
    std::cout << "cycles=" << cycle << " inputs=" << inputs << " delivered=" << delivered
              << " reset_flushed=" << flushed << " auto=" << autos << " stalls=" << stalls
              << " resets=" << resets << '\n';
}
