#pragma once

#include <functional>
#include <memory>
#include <string>
#include <unordered_map>

#include <fcitx-utils/event.h>

#include "ipc_protocol.h"

namespace doubao {

// Local Unix domain socket server hosted inside the Fcitx5 addon event loop.
// Allows doubao-voice-daemon and doubao_backend.py (same UID via SO_PEERCRED)
// to push voice_start / voice_partial / voice_stop / voice_cancel /
// voice_commit / voice_done / voice_error directly into Fcitx5 without touching
// clipboard or DBus permissions.
class VoiceServer {
public:
    using VoiceCallback =
        std::function<bool(const VoiceEvent &event, std::string &replyMessage)>;

    VoiceServer(fcitx::EventLoop *loop, std::string socketPath,
                VoiceCallback onVoiceEvent);
    ~VoiceServer();

    VoiceServer(const VoiceServer &) = delete;
    VoiceServer &operator=(const VoiceServer &) = delete;

    bool start();
    void stop();

    bool isListening() const { return serverFd_ >= 0; }
    const std::string &socketPath() const { return socketPath_; }

private:
    struct ClientConn {
        int fd = -1;
        std::string rxBuf;
        std::string txBuf;
        std::unique_ptr<fcitx::EventSourceIO> ioEvent;
    };

    void onAcceptReady(fcitx::IOEventFlags flags);
    void onClientEvent(int clientFd, fcitx::IOEventFlags flags);
    void handleClientMessage(ClientConn &conn, const IpcMessage &msg);
    void queueReply(ClientConn &conn, std::string frame);
    void flushClientTx(ClientConn &conn);
    void closeClient(int clientFd);

    fcitx::EventLoop *loop_ = nullptr;
    std::string socketPath_;
    VoiceCallback onVoiceEvent_;

    int serverFd_ = -1;
    std::unique_ptr<fcitx::EventSourceIO> serverIo_;
    std::unordered_map<int, std::unique_ptr<ClientConn>> clients_;
};

} // namespace doubao
