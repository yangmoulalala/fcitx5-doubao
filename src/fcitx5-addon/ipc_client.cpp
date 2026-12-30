#include "ipc_client.h"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include <fcitx-utils/log.h>

#include "unix_socket_utils.h"

namespace doubao {

namespace {
constexpr std::uint64_t kInitialReconnectMs = 500;
constexpr std::uint64_t kMaxReconnectMs = 5000;
constexpr std::uint64_t kHeartbeatIntervalMs = 15000;
constexpr std::size_t kMaxTxQueueBytes = 256 * 1024;
} // namespace

IpcClient::IpcClient(fcitx::EventLoop *loop, std::string socketPath,
                     MessageCallback onMessage,
                     ConnectionCallback onConnectionChanged)
    : loop_(loop), socketPath_(std::move(socketPath)),
      onMessage_(std::move(onMessage)),
      onConnectionChanged_(std::move(onConnectionChanged)) {}

IpcClient::~IpcClient() { stop(); }

void IpcClient::start() {
    if (running_ || !loop_) {
        return;
    }
    running_ = true;
    reconnectDelayMs_ = kInitialReconnectMs;
    attemptConnect();
}

void IpcClient::stop() {
    running_ = false;
    reconnectTimer_.reset();
    heartbeatTimer_.reset();
    const bool wasConnected = connected_;
    closeSocketOnly();
    if (wasConnected && onConnectionChanged_) {
        onConnectionChanged_(false);
    }
}

void IpcClient::forceReconnect() {
    if (!running_) {
        return;
    }
    disconnectAndScheduleReconnect();
}

std::uint64_t IpcClient::sendMessage(const std::string &op,
                                     nlohmann::json fields) {
    if (!connected_ || fd_ < 0) {
        return 0;
    }
    const std::uint64_t id = nextId_++;
    std::string frame = encodeMessage(id, op, std::move(fields));
    if (txBuf_.size() + frame.size() > kMaxTxQueueBytes) {
        FCITX_WARN()
            << "fcitx5-doubao: IPC TX queue overflow, resetting connection";
        disconnectAndScheduleReconnect();
        return 0;
    }
    txBuf_.append(frame);
    handleWritable();
    if (connected_ && !txBuf_.empty()) {
        updateIoInterest();
    }
    return id;
}

bool IpcClient::sendNotification(const std::string &op, nlohmann::json fields) {
    if (!connected_ || fd_ < 0) {
        return false;
    }
    std::string frame = encodeMessage(0, op, std::move(fields));
    if (txBuf_.size() + frame.size() > kMaxTxQueueBytes) {
        disconnectAndScheduleReconnect();
        return false;
    }
    txBuf_.append(frame);
    handleWritable();
    if (connected_ && !txBuf_.empty()) {
        updateIoInterest();
    }
    return true;
}

void IpcClient::attemptConnect() {
    if (!running_ || !loop_) {
        return;
    }
    reconnectTimer_.reset();
    closeSocketOnly();

    bool inProgress = false;
    std::string err;
    int fd = connectUnixSocketNonBlocking(socketPath_, inProgress, err);
    if (fd < 0) {
        scheduleReconnect();
        return;
    }

    fd_ = fd;
    connecting_ = inProgress;

    if (!inProgress) {
        completeConnect();
        return;
    }

    ioEvent_ = loop_->addIOEvent(
        fd_,
        fcitx::IOEventFlags{fcitx::IOEventFlag::Out, fcitx::IOEventFlag::Err,
                            fcitx::IOEventFlag::Hup},
        [this](fcitx::EventSourceIO *, int, fcitx::IOEventFlags flags) {
            onSocketEvent(flags);
            return true;
        });
}

void IpcClient::completeConnect() {
    if (fd_ < 0) {
        return;
    }
    int soErr = 0;
    socklen_t len = sizeof(soErr);
    if (::getsockopt(fd_, SOL_SOCKET, SO_ERROR, &soErr, &len) != 0 ||
        soErr != 0) {
        disconnectAndScheduleReconnect();
        return;
    }

    if (!verifyPeerSameUid(fd_, ::geteuid())) {
        FCITX_ERROR() << "fcitx5-doubao: backend socket peer UID mismatch on "
                      << socketPath_;
        disconnectAndScheduleReconnect();
        return;
    }

    connecting_ = false;
    connected_ = true;
    reconnectDelayMs_ = kInitialReconnectMs;

    ioEvent_.reset();
    ioEvent_ = loop_->addIOEvent(
        fd_,
        fcitx::IOEventFlags{fcitx::IOEventFlag::In, fcitx::IOEventFlag::Err,
                            fcitx::IOEventFlag::Hup},
        [this](fcitx::EventSourceIO *, int, fcitx::IOEventFlags flags) {
            onSocketEvent(flags);
            return true;
        });

    scheduleHeartbeat();
    if (onConnectionChanged_) {
        onConnectionChanged_(true);
    }
}

void IpcClient::onSocketEvent(fcitx::IOEventFlags flags) {
    if (connecting_) {
        if (flags.testAny(fcitx::IOEventFlags{fcitx::IOEventFlag::Err,
                                              fcitx::IOEventFlag::Hup})) {
            disconnectAndScheduleReconnect();
            return;
        }
        if (flags.test(fcitx::IOEventFlag::Out)) {
            completeConnect();
        }
        return;
    }

    if (flags.test(fcitx::IOEventFlag::In)) {
        handleReadable();
        if (!connected_) {
            return;
        }
    }
    if (flags.test(fcitx::IOEventFlag::Out)) {
        handleWritable();
        if (!connected_) {
            return;
        }
    }
    if (flags.testAny(fcitx::IOEventFlags{fcitx::IOEventFlag::Err,
                                          fcitx::IOEventFlag::Hup})) {
        disconnectAndScheduleReconnect();
    }
}

void IpcClient::handleReadable() {
    char buf[4096];
    while (connected_ && fd_ >= 0) {
        ssize_t n = ::recv(fd_, buf, sizeof(buf), 0);
        if (n > 0) {
            rxBuf_.append(buf, static_cast<std::size_t>(n));
            if (rxBuf_.size() > kMaxIpcFrameBytes * 2) {
                FCITX_WARN() << "fcitx5-doubao: IPC RX buffer exceeded limit";
                disconnectAndScheduleReconnect();
                return;
            }
            std::size_t pos = 0;
            while ((pos = rxBuf_.find('\n')) != std::string::npos) {
                std::string line = rxBuf_.substr(0, pos);
                rxBuf_.erase(0, pos + 1);
                if (!line.empty() && line.back() == '\r') {
                    line.pop_back();
                }
                if (line.empty()) {
                    continue;
                }
                IpcMessage msg;
                std::string parseErr;
                if (!decodeMessage(line, msg, parseErr)) {
                    FCITX_WARN() << "fcitx5-doubao: bad backend frame: "
                                 << parseErr;
                    continue;
                }
                if (onMessage_) {
                    onMessage_(msg);
                }
                if (!connected_) {
                    return;
                }
            }
            continue;
        }
        if (n == 0) {
            disconnectAndScheduleReconnect();
            return;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            break;
        }
        disconnectAndScheduleReconnect();
        return;
    }
}

void IpcClient::handleWritable() {
    while (connected_ && fd_ >= 0 && !txBuf_.empty()) {
        ssize_t n = ::send(fd_, txBuf_.data(), txBuf_.size(), MSG_NOSIGNAL);
        if (n > 0) {
            txBuf_.erase(0, static_cast<std::size_t>(n));
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            break;
        }
        disconnectAndScheduleReconnect();
        return;
    }
    if (connected_) {
        updateIoInterest();
    }
}

void IpcClient::updateIoInterest() {
    if (!ioEvent_) {
        return;
    }
    fcitx::IOEventFlags flags{fcitx::IOEventFlag::In, fcitx::IOEventFlag::Err,
                              fcitx::IOEventFlag::Hup};
    if (!txBuf_.empty()) {
        flags |= fcitx::IOEventFlag::Out;
    }
    ioEvent_->setEvents(flags);
}

void IpcClient::closeSocketOnly() {
    ioEvent_.reset();
    if (fd_ >= 0) {
        ::close(fd_);
        fd_ = -1;
    }
    connecting_ = false;
    connected_ = false;
    rxBuf_.clear();
    txBuf_.clear();
}

void IpcClient::disconnectAndScheduleReconnect() {
    const bool wasConnected = connected_;
    heartbeatTimer_.reset();
    closeSocketOnly();
    if (wasConnected && onConnectionChanged_) {
        onConnectionChanged_(false);
    }
    if (running_) {
        scheduleReconnect();
    }
}

void IpcClient::scheduleReconnect() {
    if (!running_ || !loop_) {
        return;
    }
    const std::uint64_t delayUs = reconnectDelayMs_ * 1000ULL;
    reconnectDelayMs_ = std::min(reconnectDelayMs_ * 2, kMaxReconnectMs);
    reconnectTimer_ = loop_->addTimeEvent(
        CLOCK_MONOTONIC, fcitx::now(CLOCK_MONOTONIC) + delayUs, 10000,
        [this](fcitx::EventSourceTime *, std::uint64_t) {
            reconnectTimer_.reset();
            attemptConnect();
            return true;
        });
}

void IpcClient::scheduleHeartbeat() {
    if (!running_ || !connected_ || !loop_) {
        return;
    }
    heartbeatTimer_ = loop_->addTimeEvent(
        CLOCK_MONOTONIC,
        fcitx::now(CLOCK_MONOTONIC) + kHeartbeatIntervalMs * 1000ULL, 100000,
        [this](fcitx::EventSourceTime *, std::uint64_t) {
            heartbeatTimer_.reset();
            if (connected_) {
                sendMessage("ping", makePingFields("fcitx5-addon"));
                scheduleHeartbeat();
            }
            return true;
        });
}

} // namespace doubao
