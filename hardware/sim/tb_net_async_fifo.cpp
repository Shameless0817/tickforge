// Exercise unrelated clocks, simultaneous edges, full/empty transitions,
// repeated pointer wrap and a common reset asserted between clocks.
#include <cstdint>
#include <deque>
#include <iostream>
#include <random>
#include "Vnet_async_fifo.h"

static bool run(unsigned wr_period, unsigned rd_period, unsigned phase) {
    Vnet_async_fifo d;
    std::mt19937_64 rng(0xc0ffee + wr_period);
    std::deque<uint64_t> expected;
    bool holding = false;
    unsigned reads = 0, writes = 0, full = 0, stalls = 0, flushed = 0;
    d.arst_n = 1;
    d.wr_clk = d.rd_clk = d.s_valid = d.m_ready = 0;
    d.eval();
    constexpr unsigned stop = 250000;
    for (unsigned t = 0; t < stop + 2000; ++t) {
        bool wr = t % wr_period == 0, rd = t % rd_period == phase;
        d.wr_clk = d.rd_clk = 0;
        d.arst_n = t >= 23 && !(t >= 100013 && t < 100051) && !(t >= 179989 && t < 180021);
        if (!d.arst_n) {
            flushed += expected.size();
            expected.clear();
            d.s_valid = 0;
            holding = false;
        } else if (wr && !d.s_valid && t < stop && (t < 1000 || rng() % 4)) {
            d.s_data = rng();
            d.s_valid = 1;
        }
        if (rd) d.m_ready = t >= stop || (t >= 1000 && rng() % 3);
        d.eval();
        if (!d.arst_n && (d.s_ready || d.m_valid)) {
            std::cerr << t << ": transfer enabled in reset\n";
            return false;
        }
        if ((holding && !d.m_valid) || (d.m_valid && (expected.empty() || expected.front() != d.m_data))) {
            std::cerr << t << ": wrong read head, occupancy=" << expected.size() << '\n';
            return false;
        }
        bool pop = rd && d.m_ready && d.m_valid;
        bool push = wr && d.s_valid && d.s_ready;
        holding = d.m_valid && !pop;
        if (wr && d.s_valid && !d.s_ready) ++full;
        if (rd && d.m_valid && !d.m_ready) ++stalls;
        if (push) {
            if (expected.size() == 16) {
                std::cerr << t << ": capacity exceeded\n";
                return false;
            }
            expected.push_back(d.s_data);
            ++writes;
        }
        if (pop) {
            expected.pop_front();
            ++reads;
        }
        d.wr_clk = wr;
        d.rd_clk = rd;
        d.eval();
        if (push) d.s_valid = 0;
    }
    std::cout << "CDC periods=" << wr_period << '/' << rd_period << " phase=" << phase
              << " writes=" << writes << " reads=" << reads << " flushed=" << flushed
              << " full=" << full << " stalls=" << stalls << '\n';
    d.final();
    return expected.empty() && !d.m_valid && reads + flushed == writes &&
           reads > 5000 && full > 0 && stalls > 0 && flushed > 0;
}

int main() {
    return run(2, 7, 1) && run(7, 3, 2) && run(5, 5, 0) && run(11, 13, 6) ? 0 : 1;
}
