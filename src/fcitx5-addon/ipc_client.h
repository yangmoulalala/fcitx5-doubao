#pragma once

#include <cstdint>
#include <functional>
#include <memory>
#include <string>

#include <fcitx-utils/event.h>

#include "ipc_protocol.h"

namespace doubao {

class IpcClient {
public:
    using MessageCallback = std::function<void(const IpcMessage &)>;
    using ConnectionCallback = std::function<void(bool connected)>;

    IpcClient(fcitx::EventLoop *loop, std::string socketPath,
              MessageCallback onMessage,
              ConnectionCallback onConnectionChanged = {});
    ~IpcClient();

    IpcClient(const IpcClient &) = delete;
    IpcClient &operator=(const IpcClient &) = delete;

    void start();
    void stop();
    void forceReconnect();

    bool isConnected() const { return connected_; }
    const std::string &socketPath() const { return socketPath_; }

    // Returns assigned correlation id (>0) if queued while connected, else 0.
    std::uint64_t sendMessage(const std::string &op,
                              nlohmann::json fields = nlohmann::json::object());
    bool sendNotification(const std::string &op,
                          nlohmann::json fields = nlohmann::json::object());

private:
    void attemptConnect();
    void onSocketEvent(fcitx::IOEventFlags flags);
    void completeConnect();
    void handleReadable();
    void handleWritable();
    void updateIoInterest();
    void disconnectAndScheduleReconnect();
    void closeSocketOnly();
    void scheduleReconnect();
    void scheduleHeartbeat();

    fcitx::EventLoop *loop_ = nullptr;
    std::string socketPath_;
    MessageCallback onMessage_;
    ConnectionCallback onConnectionChanged_;

    int fd_ = -1;
    bool running_ = false;
    bool connecting_ = false;
    bool connected_ = false;
    std::uint64_t nextId_ = 1;
    std::uint64_t reconnectDelayMs_ = 500;

    std::string rxBuf_;
    std::string txBuf_;

    std::unique_ptr<fcitx::EventSourceIO> ioEvent_;
    std::unique_ptr<fcitx::EventSourceTime> reconnectTimer_;
    std::unique_ptr<fcitx::EventSourceTime> heartbeatTimer_;
};

} // namespace doubao
