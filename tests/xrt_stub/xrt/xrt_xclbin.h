#pragma once
// Test-only XRT ABI surface. No hardware libraries or device nodes.
#include <cstdlib>
#include <fstream>
#include <stdexcept>
#include <string>

namespace stub {
inline std::string env(const char* name) {
    const char* value = std::getenv(name);
    if (!value || !*value) throw std::runtime_error(name);
    return value;
}
inline std::string file(const char* leaf) { return env("TF_STUB_PCI") + "/" + leaf; }
inline bool fault(const char* name) { return env("TF_STUB_FAULT") == name; }
inline void event(const std::string& name) {
    std::ofstream(file("events"), std::ios::app) << name << '\n';
    if (fault(name.c_str())) throw std::runtime_error("injected XRT exception: " + name);
}
constexpr char target[] = "bbbb2222-1111-2222-3333-444444444444";
constexpr char wrong[] = "cccc3333-1111-2222-3333-444444444444";
} // namespace stub

namespace xrt {
class uuid {
    std::string value;
public:
    explicit uuid(std::string id) : value(id) {}
    std::string to_string() const { return value; }
};
class xclbin {
public:
    explicit xclbin(const std::string& path) {
        stub::event("IMAGE");
        if (!std::ifstream(path)) throw std::runtime_error("missing image");
    }
    uuid get_uuid() const { return uuid(stub::fault("image_uuid") ? stub::wrong : stub::target); }
};
} // namespace xrt
