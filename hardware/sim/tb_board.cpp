// Local binary AXI4-Lite transactor. Only the optional passive DPI monitor
// sees the inner ports. All control, loading and readback use the CU pins.
#include <array>
#include <cstdint>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <vector>
#include "Vtickforge_selftest.h"
#include "Vtickforge_selftest__Dpi.h"

static std::ofstream trace;

extern "C" void sample_ports(const svBitVecVal* pins, const svBitVecVal* tx) {
    if (!trace.is_open()) return;
    trace.write(reinterpret_cast<const char*>(pins), 64);
    trace.write(reinterpret_cast<const char*>(tx), 10);
}

using Dut = Vtickforge_selftest;
using Command = std::array<uint32_t, 4>;
using Reply = std::array<uint32_t, 2>;

static void cycle(Dut& d) {
    d.ap_clk = 1;
    d.eval();
    d.ap_clk = 0;
    d.eval();
}

static Reply request(Dut& d, const Command& cmd) {
    const auto [op, address, value, opts] = cmd;
    d.s_axi_control_bready = d.s_axi_control_rready = 0;
    d.s_axi_control_awvalid = d.s_axi_control_wvalid = d.s_axi_control_arvalid = 0;
    if (op == 0) {
        for (uint32_t t = 0; t < address; ++t) cycle(d);
        return {};
    }
    bool aw = op == 1, w = aw, ar = op == 2;
    const unsigned aw_delay = (opts >> 8) & 255, w_delay = (opts >> 16) & 255;
    unsigned stalls = opts >> 24;
    d.s_axi_control_awaddr = d.s_axi_control_araddr = address;
    d.s_axi_control_wdata = value;
    d.s_axi_control_wstrb = opts & 15;
    bool held = false;
    Reply prior{};
    for (unsigned t = 0; t < 1024; ++t) {
        d.s_axi_control_awvalid = aw && t >= aw_delay;
        d.s_axi_control_wvalid = w && t >= w_delay;
        d.s_axi_control_arvalid = ar && t >= aw_delay;
        d.s_axi_control_bready = op == 1 && !stalls;
        d.s_axi_control_rready = op == 2 && !stalls;
        d.eval();
        const bool valid = op == 1 ? d.s_axi_control_bvalid : d.s_axi_control_rvalid;
        Reply response = op == 1 ? Reply{d.s_axi_control_bresp, 0}
                                 : Reply{d.s_axi_control_rresp, d.s_axi_control_rdata};
        if (held && (!valid || response != prior)) throw std::runtime_error("unstable AXI response");
        if (valid && (aw || w || ar)) throw std::runtime_error("response before request");
        if (d.s_axi_control_awvalid && d.s_axi_control_awready) aw = false;
        if (d.s_axi_control_wvalid && d.s_axi_control_wready) w = false;
        if (d.s_axi_control_arvalid && d.s_axi_control_arready) ar = false;
        cycle(d);
        if (valid && !stalls) return response;
        held = valid;
        prior = response;
        if (valid) --stalls;
    }
    throw std::runtime_error("AXI timeout");
}

int main(int argc, char** argv) {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    if (argc > 1) {
        trace.open(argv[1], std::ios::binary);
        if (!trace) return 2;
    }
    Dut d;
    d.ap_clk = d.ap_rst_n = 0;
    d.s_axi_control_awprot = d.s_axi_control_arprot = 0;
    d.s_axi_control_awvalid = d.s_axi_control_wvalid = d.s_axi_control_arvalid = 0;
    d.s_axi_control_bready = d.s_axi_control_rready = 0;
    d.eval();
    for (int i = 0; i < 5; ++i) cycle(d);
    d.ap_rst_n = 1;
    cycle(d);
    uint32_t count;
    while (std::cin.read(reinterpret_cast<char*>(&count), 4)) {
        if (count > 65536) return 3;
        std::vector<Command> batch(count);
        if (!std::cin.read(reinterpret_cast<char*>(batch.data()), count*sizeof(Command))) return 4;
        for (const auto& cmd : batch) {
            Reply result = request(d, cmd);
            std::cout.write(reinterpret_cast<const char*>(result.data()), sizeof(result));
        }
        std::cout.flush();
    }
    d.final();
    return std::cin.eof() ? 0 : 5;
}
