#pragma once

#include <cstdint>
#include <string>

#include "ipc_protocol.h"

namespace doubao {

// Simple best-effort Unix domain socket JSON-lines client used by
// doubao-voice-daemon to push voice_start / voice_stop events to both
// addon.sock (Fcitx5 InputPanel + direct commit) and backend.sock (ASR).
class IpcSender {
public:
    explicit IpcSender(std::string socketPath);
    ~IpcSender();

    IpcSender(const IpcSender &) = delete;
    IpcSender &operator=(const IpcSender &) = delete;

    bool send(const std::string &type, nlohmann::json payload);
    void close();

    const std::string &socketPath() const { return socketPath_; }

private:
    bool ensureConnected();

    std::string socketPath_;
    int fd_ = -1;
    std::uint64_t nextId_ = 1;
};

} // namespace doubao
