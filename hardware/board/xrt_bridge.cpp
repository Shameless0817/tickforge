// Sole XRT owner. Same little-endian batches and replies as tb_board.cpp.
// Starting the process does NOT open a device; OPEN does NOT load an image.
#include <xrt/xrt_device.h>
#if __has_include(<xrt/xrt_xclbin.h>)
#include <xrt/xrt_xclbin.h>
#else
#include <experimental/xrt_xclbin.h>
#endif
#include <experimental/xrt_ip.h>
#include <algorithm>
#include <array>
#include <cerrno>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <memory>
#include <poll.h>
#include <regex>
#include <stdexcept>
#include <string>
#include <system_error>
#include <unistd.h>
#include <vector>
#ifdef __linux__
#include <sys/prctl.h>
#endif

namespace {
using Command = std::array<uint32_t, 4>;
using Reply = std::array<uint32_t, 2>;
constexpr uint32_t OPEN = 0x100, LOAD = 0x101, INFO = 0x102, FETCH = 0x103;
constexpr uint32_t MAGIC = 0x54465354, ABI = 0x10000, CMD = 0x10, REPEAT = 0x24;
constexpr uint32_t MAX_RUN = 4096; // never start an unbounded hardware run
volatile std::sig_atomic_t interrupted = 0;
pid_t parent;

void halt(int) { interrupted = 1; }

// Stop signals wait while XRT works; the loop sees them between commands.
// A dying controller closes the pipe first and its death signal follows, so
// without this the signal lands in the middle of the final CU reset.
class Uninterrupted {
    sigset_t before;
public:
    Uninterrupted() {
        sigset_t stop;
        sigemptyset(&stop);
        for (int sig : {SIGINT, SIGTERM, SIGHUP}) sigaddset(&stop, sig);
        pthread_sigmask(SIG_BLOCK, &stop, &before);
    }
    ~Uninterrupted() { pthread_sigmask(SIG_SETMASK, &before, nullptr); }
};

void require(bool ok, const char* why) {
    if (!ok) throw std::runtime_error(why);
}

void check_parent() {
    require(!interrupted && getppid() == parent, "stop signal or controller lost");
}

// No XRT calls from a signal handler. poll also covers a signal arriving
// just before a blocking read, or a parent disappearing mid-batch.
bool transfer(int fd, void* memory, size_t size, bool sending = false) {
    auto* bytes = static_cast<uint8_t*>(memory);
    size_t at = 0;
    while (at < size) {
        check_parent();
        pollfd p{fd, short(sending ? POLLOUT : POLLIN), 0};
        int ready = poll(&p, 1, 200);
        if (!ready || (ready < 0 && errno == EINTR)) continue;
        require(ready > 0 && !(p.revents & (POLLERR | POLLNVAL)), "control pipe failed");
        const auto n = sending ? write(fd, bytes+at, size-at) : read(fd, bytes+at, size-at);
        if (n < 0 && errno == EINTR) continue;
        if (!sending && !n && !at) return false;
        require(n > 0, "short control frame");
        at += size_t(n);
    }
    return true;
}

class Session {
    const std::string bdf, path, previous, target, expected_hash;
    std::unique_ptr<xrt::xclbin> image;
    std::unique_ptr<xrt::device> device;
    std::unique_ptr<xrt::ip> ip;
    bool known_cu = false;
    std::string text;

    void check_uuid(const std::string& expected) const {
        require(device->get_xclbin_uuid().to_string() == expected, "resident UUID changed");
    }

    void open() {
        require(!device, "duplicate OPEN");
        image = std::make_unique<xrt::xclbin>(path);
        require(image->get_uuid().to_string() == target, "XRT image UUID mismatch");
        device = std::make_unique<xrt::device>(bdf);
        require(device->get_info<xrt::info::device::bdf>() == bdf, "XRT BDF mismatch");
        check_uuid(previous);
    }

    void load() {
        require(device && !ip, "LOAD without OPEN or duplicate LOAD");
        check_uuid(previous);
        check_parent();
        const auto loaded = device->load_xclbin(*image);
        require(loaded.to_string() == target, "LOAD returned wrong UUID");
        check_uuid(target);
        ip = std::make_unique<xrt::ip>(*device, loaded, "tickforge_selftest:{tickforge_selftest_1}");
        require(ip->read_register(0) == MAGIC && ip->read_register(4) == ABI, "unknown CU ABI; not writing");
        known_cu = true;
        std::string hash;
        for (int i = 7; i >= 0; --i) {
            char word[9];
            std::snprintf(word, sizeof(word), "%08x", ip->read_register(0x60 + 4*i));
            hash += word;
        }
        require(hash == expected_hash, "loaded CU source hash mismatch");
    }

    void info(uint32_t key) {
        require(bool(device), "INFO without OPEN");
        check_uuid(ip ? target : previous);
        try {
            switch (key) {
            case 0: text = device->get_info<xrt::info::device::name>(); break;
            case 1: text = device->get_info<xrt::info::device::thermal>(); break;
            case 2: text = device->get_info<xrt::info::device::electrical>(); break;
            default: throw std::runtime_error("unknown device info key");
            }
        } catch (const std::system_error& err) {
            if (!key || (err.code() != std::errc::operation_not_supported &&
                         err.code() != std::errc::function_not_supported)) throw;
            text.clear();
        }
        require(text.size() <= 1024*1024, "unreasonable device info size");
    }

public:
    explicit Session(char** a)
        : bdf(a[1]), path(a[2]), previous(a[3]), target(a[4]), expected_hash(a[5]) {
        require(std::regex_match(bdf, std::regex("[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\\.1")),
                "require user BDF (.1), never management");
        require(std::regex_match(expected_hash, std::regex("[0-9a-f]{64}")), "invalid source ID");
    }

    uint32_t request(const Command& c) {
        check_parent();
        Uninterrupted hold;
        const auto [op, addr, value, opts] = c;
        if (op == OPEN || op == LOAD) {
            require(addr == MAGIC && value == ABI && opts == 0, "invalid control token");
            if (op == OPEN) open();
            else load();
            return uint32_t(getpid());
        }
        if (op == INFO) {
            info(addr);
            return uint32_t(text.size());
        }
        if (op == FETCH) {
            require(addr < text.size(), "info offset out of range");
            uint32_t word = 0;
            std::memcpy(&word, text.data()+addr, std::min<size_t>(4, text.size()-addr));
            return word;
        }
        require(known_cu && !(addr & 3) && addr < 0x290, "invalid MMIO or command before LOAD");
        if (op == 2 && opts == 0) return ip->read_register(addr);
        require(op == 1 && opts == 15 && (addr == CMD || (addr >= 0x18 && addr <= 0x30) ||
                (addr >= 0x80 && addr <= 0xb8) || addr == 0xc0), "invalid register write");
        if (addr == REPEAT) require(value && value <= MAX_RUN, "unsafe iteration count");
        if (addr == CMD) {
            require(value == 1 || value == 2 || value == 4, "unknown command");
            check_uuid(target);
            if (value == 1) {
                auto count = ip->read_register(REPEAT);
                require(count && count <= MAX_RUN, "refusing unbounded GO");
                check_parent();
            }
        }
        ip->write_register(addr, value);
        return 0;
    }

    void shutdown() {
        if (!known_cu) return;
        Uninterrupted hold;
        check_uuid(target); // never write another user's replacement image
        ip->write_register(CMD, 4); // only the self-test CU, not the device
        require(ip->read_register(8) == 4 && ip->read_register(0x14) == 0 &&
                ip->read_register(0xc) == 0, "CU reset unverified");
    }
};

void serve(Session& session, int output) {
    uint32_t count;
    while (transfer(STDIN_FILENO, &count, sizeof(count))) {
        require(count && count <= 4096, "invalid batch size");
        std::vector<Command> commands(count);
        require(transfer(STDIN_FILENO, commands.data(), count*sizeof(Command)), "missing batch");
        std::vector<Reply> replies(count);
        for (size_t i = 0; i < count; i++) {
            require(count == 1 || commands[i][0] == 1 || commands[i][0] == 2 ||
                    commands[i][0] == FETCH, "management operation must be a separate command");
            replies[i] = {0, session.request(commands[i])};
        }
        transfer(output, replies.data(), count*sizeof(Reply), true);
    }
}
} // namespace

int main(int argc, char** argv) {
    try {
        require(argc == 7, "use hardware.board.run_card; no direct card operation");
        parent = pid_t(std::stol(argv[6]));
        require(parent > 1, "invalid controller PID");
        // Keep XRT diagnostics off the binary reply channel.
        int output = fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, 3);
        require(output >= 0 && dup2(STDERR_FILENO, STDOUT_FILENO) >= 0, "cannot isolate protocol");
        struct sigaction action{};
        action.sa_handler = halt;
        sigemptyset(&action.sa_mask);
        for (int sig : {SIGINT, SIGTERM, SIGHUP})
            require(!sigaction(sig, &action, nullptr), "cannot install signal handler");
        std::signal(SIGPIPE, SIG_IGN);
#ifdef __linux__
        require(!prctl(PR_SET_PDEATHSIG, SIGTERM), "cannot install parent-death signal");
#endif
        check_parent();
        Session session(argv);
        try {
            serve(session, output);
        } catch (...) {
            session.shutdown();
            throw;
        }
        session.shutdown();
        return 0;
    } catch (const std::exception& e) {
        std::fprintf(stderr, "XRT bridge stopped: %s\n", e.what());
    } catch (...) {
        std::fprintf(stderr, "XRT bridge stopped: unknown exception\n");
    }
    return 1;
}
