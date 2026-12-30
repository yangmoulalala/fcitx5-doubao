#pragma once

#include <cstdint>
#include <functional>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

struct udev;
struct udev_monitor;

namespace doubao {

struct InputDeviceInfo {
    std::string path;
    std::string name;
    std::string phys;
    bool hasRightAlt = false;
};

std::vector<InputDeviceInfo> probeRightAltDevices();
bool inspectInputDevice(const std::string &devPath, InputDeviceInfo &outInfo);

class EvdevRightAltMonitor {
public:
    using StartCallback = std::function<void()>;
    using StopCallback = std::function<void(const std::string &reason)>;
    using CancelCallback = std::function<void(const std::string &reason)>;

    EvdevRightAltMonitor(std::uint32_t holdThresholdMs,
                         std::uint32_t maxDurationMs,
                         StartCallback onStart, StopCallback onStop,
                         CancelCallback onCancel = {});
    ~EvdevRightAltMonitor();

    EvdevRightAltMonitor(const EvdevRightAltMonitor &) = delete;
    EvdevRightAltMonitor &operator=(const EvdevRightAltMonitor &) = delete;

    bool init(int epollFd, std::string &errOut);
    void shutdown();

    // Handle an epoll event if fd belongs to this monitor. Returns true if handled.
    bool handleEpollEvent(int fd, std::uint32_t events);

    std::size_t monitoredDeviceCount() const { return devices_.size(); }
    bool isVoiceActive() const { return voiceActive_; }

private:
    struct OpenDevice {
        int fd = -1;
        std::string path;
        std::string name;
    };

    void scanInitialDevices();
    bool tryAddDevice(const std::string &devPath);
    void removeDeviceByFd(int fd);
    void removeDeviceByPath(const std::string &devPath);

    void handleDeviceReadable(int fd);
    void handleUdevReadable();
    void handleHoldTimer();
    void handleMaxTimer();

    void armTimer(int timerFd, std::uint32_t ms);
    void disarmTimer(int timerFd);
    void onRightAltPressed(int fd);
    void onRightAltReleased(int fd);
    void onEscapePressed();
    void onOtherKeyPressed();

    std::uint32_t holdThresholdMs_ = 150;
    std::uint32_t maxDurationMs_ = 60000;
    StartCallback onStart_;
    StopCallback onStop_;
    CancelCallback onCancel_;

    int epollFd_ = -1;
    int holdTimerFd_ = -1;
    int maxTimerFd_ = -1;

    udev *udev_ = nullptr;
    udev_monitor *udevMon_ = nullptr;
    int udevFd_ = -1;

    std::unordered_map<int, OpenDevice> devices_;
    std::unordered_map<std::string, int> pathToFd_;
    std::unordered_set<int> heldFds_;

    bool chordCancelled_ = false;
    bool voiceActive_ = false;
    bool handsFreeActive_ = false;
    std::uint64_t pressStartMs_ = 0;
    std::uint64_t lastCleanTapMs_ = 0;
};

} // namespace doubao
