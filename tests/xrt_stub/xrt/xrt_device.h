#pragma once
#include "xrt_xclbin.h"
#include <system_error>
#include <unistd.h>

namespace xrt {
namespace info {
enum class device { bdf, name, thermal, electrical };
}

class device {
    std::string address, current;
    bool loaded = false;
    void clients(bool own) const {
        std::ofstream out(stub::file("kdsstat"));
        out << "xclbin:\t\t\t" << current << "\noutstanding execs:\t0\ntotal execs:\t\t13\n"
            << "contexts:\t\t" << int(own && loaded) << "\nclient pid:\n";
        if (own) out << getpid() << "\n";
        if (stub::fault("race") || (loaded && stub::fault("busy_loaded"))) out << getppid() << '\n';
    }
public:
    explicit device(const std::string& bdf) : address(bdf) {
        stub::event("OPEN");
        std::ifstream(stub::file("xclbinuuid")) >> current;
        clients(true);
    }
    ~device() { clients(false); }
    template<info::device key> std::string get_info() const {
        if constexpr (key == info::device::bdf)
            return stub::fault("bdf") ? "0000:01:00.0" : address;
        if constexpr (key == info::device::name) return "xilinx_u50_gen3x16_xdma_base_5";
        if (stub::fault("unsupported"))
            throw std::system_error(std::make_error_code(std::errc::operation_not_supported));
        if (stub::fault("sensor")) throw std::runtime_error("cannot read XRT sensors");
        return key == info::device::thermal ? R"({"degrees":40})" : R"({"watts":24})";
    }
    uuid get_xclbin_uuid() const {
        return uuid(stub::fault("resident") || (loaded && stub::fault("changed")) ? stub::wrong : current);
    }
    uuid load_xclbin(const xclbin& image) {
        stub::event("LOAD");
        current = image.get_uuid().to_string();
        loaded = true;
        std::ofstream(stub::file("xclbinuuid")) << current << "\n";
        clients(true);
        return uuid(stub::fault("loaded_uuid") ? stub::wrong : current);
    }
};
} // namespace xrt
