#include "voice_server.h"

#include <cerrno>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include <fcitx-utils/log.h>

#include "unix_socket_utils.h"

namespace doubao {

VoiceServer::VoiceServer(fcitx::EventLoop *loop, std::string socketPath,
                         VoiceCallback onVoiceEvent)
    : loop_(loop), socketPath_(std::move(socketPath)),
      onVoiceEvent_(std::move(onVoiceEvent)) {}

VoiceServer::~VoiceServer() { stop(); }

bool VoiceServer::start() {
    if (!loop_ || serverFd_ >= 0) {
        return serverFd_ >= 0;
    }
    std::string err;
    int fd = createUnixServerSocket(socketPath_, err);
    if (fd < 0) {
        FCITX_ERROR() << "fcitx5-doubao: VoiceServer failed to bind "
                      << socketPath_ << ": " << err;
        return false;
    }
    serverFd_ = fd;
    serverIo_ = loop_->addIOEvent(
        serverFd_,
        fcitx::IOEventFlags{fcitx::IOEventFlag::In, fcitx::IOEventFlag::Err},
        [this](fcitx::EventSourceIO *, int, fcitx::IOEventFlags flags) {
            onAcceptReady(flags);
            return true;
        });
    FCITX_INFO() << "fcitx5-doubao: VoiceServer listening on " << socketPath_;
    return true;
}

void VoiceServer::stop() {
    for (auto &[fd, conn] : clients_) {
        conn->ioEvent.reset();
        ::close(fd);
    }
    clients_.clear();

    serverIo_.reset();
    if (serverFd_ >= 0) {
        struct stat fdSt{};
        struct stat pathSt{};
        const bool sameInode =
            (::fstat(serverFd_, &fdSt) == 0 &&
             ::stat(socketPath_.c_str(), &pathSt) == 0 &&
             fdSt.st_dev == pathSt.st_dev &&
             fdSt.st_ino == pathSt.st_ino);
        ::close(serverFd_);
        serverFd_ = -1;
        if (sameInode) {
            ::unlink(socketPath_.c_str());
        }
    }
}

void VoiceServer::onAcceptReady(fcitx::IOEventFlags flags) {
    if (flags.test(fcitx::IOEventFlag::Err)) {
        FCITX_ERROR() << "fcitx5-doubao: VoiceServer socket error";
        return;
    }
    while (true) {
        int clientFd = ::accept4(serverFd_, nullptr, nullptr,
                                 SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (clientFd < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                break;
            }
            FCITX_WARN() << "fcitx5-doubao: accept4 failed: " << errno;
            break;
        }
        if (!verifyPeerSameUid(clientFd, ::geteuid())) {
            FCITX_WARN()
                << "fcitx5-doubao: rejected unauthorized peer on addon.sock";
            ::close(clientFd);
            continue;
        }

        auto conn = std::make_unique<ClientConn>();
        conn->fd = clientFd;
        conn->ioEvent = loop_->addIOEvent(
            clientFd,
            fcitx::IOEventFlags{fcitx::IOEventFlag::In, fcitx::IOEventFlag::Err,
                                fcitx::IOEventFlag::Hup},
            [this, clientFd](fcitx::EventSourceIO *, int,
                             fcitx::IOEventFlags evFlags) {
                onClientEvent(clientFd, evFlags);
                return true;
            });
        clients_.emplace(clientFd, std::move(conn));
    }
}

void VoiceServer::onClientEvent(int clientFd, fcitx::IOEventFlags flags) {
    auto it = clients_.find(clientFd);
    if (it == clients_.end()) {
        return;
    }
    ClientConn *conn = it->second.get();

    if (flags.test(fcitx::IOEventFlag::In)) {
        char buf[4096];
        while (true) {
            ssize_t n = ::recv(clientFd, buf, sizeof(buf), 0);
            if (n > 0) {
                conn->rxBuf.append(buf, static_cast<std::size_t>(n));
                if (conn->rxBuf.size() > kMaxIpcFrameBytes * 2) {
                    queueReply(
                        *conn,
                        encodeMessage(0, "error",
                                      makeErrorFields("frame_too_large",
                                                      "frame exceeds 64KiB")));
                    flushClientTx(*conn);
                    closeClient(clientFd);
                    return;
                }
                std::size_t pos = 0;
                while ((pos = conn->rxBuf.find('\n')) != std::string::npos) {
                    std::string line = conn->rxBuf.substr(0, pos);
                    conn->rxBuf.erase(0, pos + 1);
                    if (!line.empty() && line.back() == '\r') {
                        line.pop_back();
                    }
                    if (line.empty()) {
                        continue;
                    }
                    IpcMessage msg;
                    std::string err;
                    if (!decodeMessage(line, msg, err)) {
                        queueReply(
                            *conn,
                            encodeMessage(0, "error",
                                          makeErrorFields("invalid_frame",
                                                          err)));
                        continue;
                    }
                    handleClientMessage(*conn, msg);
                }
                continue;
            }
            if (n == 0) {
                closeClient(clientFd);
                return;
            }
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                break;
            }
            closeClient(clientFd);
            return;
        }
    }

    if (flags.test(fcitx::IOEventFlag::Out)) {
        flushClientTx(*conn);
    }

    if (flags.testAny(fcitx::IOEventFlags{fcitx::IOEventFlag::Err,
                                          fcitx::IOEventFlag::Hup})) {
        closeClient(clientFd);
    }
}

void VoiceServer::handleClientMessage(ClientConn &conn, const IpcMessage &msg) {
    if (msg.op == "ping") {
        queueReply(conn, encodeMessage(msg.id, "pong",
                                       makePongFields("fcitx5-doubao-addon")));
        return;
    }

    if (isVoiceOp(msg.op)) {
        VoiceEvent ev = parseVoiceEvent(msg.op, msg.body);
        std::string replyMsg;
        bool ok = true;
        if (onVoiceEvent_) {
            ok = onVoiceEvent_(ev, replyMsg);
        }
        if (msg.id != 0) {
            queueReply(conn,
                       encodeMessage(msg.id, "ack", makeAckFields(ok, replyMsg)));
        }
        return;
    }

    if (msg.id != 0) {
        queueReply(
            conn,
            encodeMessage(
                msg.id, "error",
                makeErrorFields("unsupported_op",
                                "unsupported addon.sock op: " + msg.op)));
    }
}

void VoiceServer::queueReply(ClientConn &conn, std::string frame) {
    conn.txBuf.append(frame);
    flushClientTx(conn);
}

void VoiceServer::flushClientTx(ClientConn &conn) {
    while (!conn.txBuf.empty()) {
        ssize_t n =
            ::send(conn.fd, conn.txBuf.data(), conn.txBuf.size(), MSG_NOSIGNAL);
        if (n > 0) {
            conn.txBuf.erase(0, static_cast<std::size_t>(n));
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            break;
        }
        break;
    }
    if (conn.ioEvent) {
        fcitx::IOEventFlags flags{fcitx::IOEventFlag::In,
                                  fcitx::IOEventFlag::Err,
                                  fcitx::IOEventFlag::Hup};
        if (!conn.txBuf.empty()) {
            flags |= fcitx::IOEventFlag::Out;
        }
        conn.ioEvent->setEvents(flags);
    }
}

void VoiceServer::closeClient(int clientFd) {
    auto it = clients_.find(clientFd);
    if (it == clients_.end()) {
        return;
    }
    it->second->ioEvent.reset();
    ::close(clientFd);
    clients_.erase(it);
}

} // namespace doubao
