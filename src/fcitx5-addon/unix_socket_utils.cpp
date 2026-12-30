#include "unix_socket_utils.h"

#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

namespace doubao {

namespace {

bool fillUnixAddr(const std::string &socketPath, sockaddr_un &addr,
                  std::string &errOut) {
    std::memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (socketPath.empty() || socketPath.size() >= sizeof(addr.sun_path)) {
        errOut = "invalid unix socket path length: " + socketPath;
        return false;
    }
    std::memcpy(addr.sun_path, socketPath.c_str(), socketPath.size() + 1);
    return true;
}

} // namespace

std::string defaultRuntimeDir() {
    if (const char *xdg = std::getenv("XDG_RUNTIME_DIR"); xdg && *xdg != '\0') {
        return std::string(xdg) + "/fcitx5-doubao";
    }
    return "/tmp/fcitx5-doubao-" + std::to_string(static_cast<unsigned long>(::geteuid()));
}

std::string defaultBackendSocketPath() {
    if (const char *env = std::getenv("FCITX5_DOUBAO_BACKEND_SOCK");
        env && *env != '\0') {
        return std::string(env);
    }
    return defaultRuntimeDir() + "/backend.sock";
}

std::string defaultAddonSocketPath() {
    if (const char *env = std::getenv("FCITX5_DOUBAO_ADDON_SOCK");
        env && *env != '\0') {
        return std::string(env);
    }
    return defaultRuntimeDir() + "/addon.sock";
}

bool ensureParentDirSecure(const std::string &socketPath, std::string &errOut) {
    std::filesystem::path p(socketPath);
    std::filesystem::path parent = p.parent_path();
    if (parent.empty()) {
        return true;
    }
    std::error_code ec;
    std::filesystem::create_directories(parent, ec);
    if (ec) {
        errOut = "failed to create directory " + parent.string() + ": " +
                 ec.message();
        return false;
    }
    if (::chmod(parent.c_str(), 0700) != 0 && errno != EPERM) {
        errOut = "chmod 0700 failed on " + parent.string() + ": " +
                 std::strerror(errno);
        return false;
    }
    return true;
}

bool verifyPeerSameUid(int fd, uid_t expectedUid) {
    ucred cred{};
    socklen_t len = sizeof(cred);
    if (::getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &len) != 0) {
        return false;
    }
    return cred.uid == expectedUid;
}

int createUnixServerSocket(const std::string &socketPath, std::string &errOut) {
    if (!ensureParentDirSecure(socketPath, errOut)) {
        return -1;
    }
    sockaddr_un addr{};
    if (!fillUnixAddr(socketPath, addr, errOut)) {
        return -1;
    }

    int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        errOut = std::string("socket(AF_UNIX) failed: ") + std::strerror(errno);
        return -1;
    }

    ::unlink(socketPath.c_str());

    if (::bind(fd, reinterpret_cast<const sockaddr *>(&addr), sizeof(addr)) != 0) {
        errOut = "bind(" + socketPath + ") failed: " + std::strerror(errno);
        ::close(fd);
        return -1;
    }

    if (::chmod(socketPath.c_str(), 0600) != 0) {
        errOut = "chmod 0600(" + socketPath + ") failed: " + std::strerror(errno);
        ::close(fd);
        ::unlink(socketPath.c_str());
        return -1;
    }

    if (::listen(fd, 16) != 0) {
        errOut = "listen(" + socketPath + ") failed: " + std::strerror(errno);
        ::close(fd);
        ::unlink(socketPath.c_str());
        return -1;
    }

    return fd;
}

int connectUnixSocketNonBlocking(const std::string &socketPath,
                                 bool &inProgress, std::string &errOut) {
    inProgress = false;
    sockaddr_un addr{};
    if (!fillUnixAddr(socketPath, addr, errOut)) {
        return -1;
    }

    int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        errOut = std::string("socket(AF_UNIX) failed: ") + std::strerror(errno);
        return -1;
    }

    int rc = ::connect(fd, reinterpret_cast<const sockaddr *>(&addr), sizeof(addr));
    if (rc == 0) {
        return fd;
    }
    if (errno == EINPROGRESS || errno == EAGAIN) {
        inProgress = true;
        return fd;
    }

    errOut = "connect(" + socketPath + ") failed: " + std::strerror(errno);
    ::close(fd);
    return -1;
}

} // namespace doubao
