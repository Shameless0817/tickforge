#pragma once
#include <xrt/xrt_device.h>
#include <array>
#include <cerrno>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <pthread.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace stub {
// Forward actual MMIO to the AXI pin-level Verilator testbench. Batch
// adjacent writes, but flush on commands and reads (including RESET).
class Model {
    pid_t pid;
    FILE *in, *out;
    std::vector<std::array<uint32_t, 4>> pending;
public:
    Model() {
        std::string binary = env("TF_STUB_SIM");
        int a[2], b[2];
        if (pipe(a) || pipe(b) || (pid = fork()) < 0) throw std::runtime_error("sim spawn");
        if (!pid) {
            if (dup2(a[0], 0) < 0 || dup2(b[1], 1) < 0) _exit(2);
            close(a[0]); close(a[1]); close(b[0]); close(b[1]);
            execl(binary.c_str(), binary.c_str(), static_cast<char*>(nullptr));
            _exit(3);
        }
        close(a[0]); close(b[1]);
        in = fdopen(a[1], "wb");
        out = fdopen(b[0], "rb");
    }
    ~Model() {
        std::fclose(in);
        std::fclose(out);
        while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {}
    }
    uint32_t request(uint32_t op, uint32_t addr, uint32_t value = 0) {
        pending.push_back({op, addr, value, op == 1 ? 15u : 0u});
        uint32_t count = uint32_t(pending.size());
        if (count < 4096 && op == 1 && addr != 0x10) return 0;
        std::vector<std::array<uint32_t, 2>> replies(count);
        if (std::fwrite(&count, 4, 1, in) != 1 || std::fwrite(pending.data(), 16, count, in) != count ||
            std::fflush(in) || std::fread(replies.data(), 8, count, out) != count)
            throw std::runtime_error("Verilator pipe");
        pending.clear();
        for (auto reply : replies)
            if (reply[0]) throw std::runtime_error("Verilator AXI response");
        return replies.back()[1];
    }
};
} // namespace stub

namespace xrt {
class ip {
    mutable stub::Model sim;
    mutable bool running = false, stopping = false;
    mutable uint64_t counter = 0xf9000000; // exercise the latched carry across 2^32
public:
    ip(const device& d, const uuid& id, const std::string& name) {
        stub::event("IP");
        if (d.get_xclbin_uuid().to_string() != id.to_string() ||
            name != "tickforge_selftest:{tickforge_selftest_1}") throw std::runtime_error("wrong CU");
    }
    uint32_t read_register(uint32_t addr) const {
        if (addr == 0 && stub::fault("unknown_abi")) return 0;
        if (addr == 0x60 && stub::fault("hash")) return sim.request(2, addr) ^ 1;
        if (addr == 0x4c) {
            counter += stub::fault("fast") ? 79000000 : stub::fault("slow") ? 75000000 : 78125000; // synthetic 0.5 s
            return uint32_t(counter);
        }
        if (addr == 0x50) return uint32_t(counter >> 32);
        if (addr == 8 && running) {
            if (stub::fault("timeout")) return 1;
            if (!stub::fault("interrupt") || stopping) sim.request(0, 60000);
        }
        if (addr == 0x34 && running && stub::fault("read")) throw std::runtime_error("read_register");
        return sim.request(2, addr);
    }
    void write_register(uint32_t addr, uint32_t value) const {
        if (addr == 0x18 && stub::fault("write")) throw std::runtime_error("write_register");
        if (addr == 0x10 && value == 4 && stub::fault("term_in_reset")) {
            // The signal finds this thread blocked on the hardware, as after a controller's death.
            std::thread late([to = pthread_self()] { usleep(3000); pthread_kill(to, SIGTERM); });
            try {
                for (int i = 0; i < 4; i++) sim.request(0, 60000);
            } catch (...) {
                late.join();
                throw;
            }
            late.join();
        }
        sim.request(1, addr, value);
        if (addr == 0x10) {
            if (value == 1) {
                running = true;
                stub::event("GO");
                if (stub::fault("term")) std::raise(SIGTERM);
                if (stub::fault("killed")) std::raise(SIGKILL);
            } else if (value == 2) {
                stopping = true;
                stub::event("STOP");
            } else if (value == 4) {
                running = stopping = false;
                stub::event("RESET");
            }
        }
    }
};
} // namespace xrt
