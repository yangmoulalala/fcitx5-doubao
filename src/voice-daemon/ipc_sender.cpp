#include "ipc_sender.h"

#include <cerrno>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include "unix_socket_utils.h"

namespace doubao {

namespace {

// Drain any queued ack/pong responses without blocking so kernel RX buffers
// never back up on persistent connections.
void drainReadable(int fd, bool &peerClosed) {
    peerClosed = false;
    char buf[1024];
    while (true) {
        ssize_t n = ::recv(fd, buf, sizeof(buf), MSG_DONTWAIT);
        if (n > 0) {
            continue;
        }
        if (n == 0) {
            peerClosed = true;
            return;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            return;
        }
        peerClosed = true;
        return;
    }
}

} // namespace

IpcSender::IpcSender(std::string socketPath)
    : socketPath_(std::move(socketPath)) {}

IpcSender::~IpcSender() { close(); }

void IpcSender::close() {
    if (fd_ >= 0) {
        ::close(fd_);
        fd_ = -1;
    }
}

bool IpcSender::ensureConnected() {
    if (fd_ >= 0) {
        bool peerClosed = false;
        drainReadable(fd_, peerClosed);
        if (!peerClosed) {
            return true;
        }
        close();
    }
    bool inProgress = false;
    std::string err;
    int fd = connectUnixSocketNonBlocking(socketPath_, inProgress, err);
    if (fd < 0) {
        return false;
    }
    if (inProgress) {
        pollfd pfd{fd, POLLOUT, 0};
        int rc = ::poll(&pfd, 1, 200);
        if (rc <= 0) {
            ::close(fd);
            return false;
        }
        int soErr = 0;
        socklen_t len = sizeof(soErr);
        if (::getsockopt(fd, SOL_SOCKET, SO_ERROR, &soErr, &len) != 0 ||
            soErr != 0) {
            ::close(fd);
            return false;
        }
    }
    if (!verifyPeerSameUid(fd, ::geteuid())) {
        ::close(fd);
        return false;
    }
    fd_ = fd;
    return true;
}

bool IpcSender::send(const std::string &op, nlohmann::json fields) {
    if (!ensureConnected()) {
        return false;
    }
    const std::string frame = encodeMessage(nextId_++, op, std::move(fields));
    std::size_t offset = 0;
    while (offset < frame.size()) {
        ssize_t n = ::send(fd_, frame.data() + offset, frame.size() - offset,
                           MSG_NOSIGNAL);
        if (n > 0) {
            offset += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            pollfd pfd{fd_, POLLOUT, 0};
            if (::poll(&pfd, 1, 200) <= 0) {
                close();
                return false;
            }
            continue;
        }
        close();
        return false;
    }
    bool peerClosed = false;
    drainReadable(fd_, peerClosed);
    if (peerClosed) {
        close();
    }
    return true;
}

} // namespace doubao
