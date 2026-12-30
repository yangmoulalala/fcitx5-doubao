#include "evdev_monitor.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <cerrno>
#include <cstring>
#include <fcntl.h>
#include <filesystem>
#include <iostream>
#include <libudev.h>
#include <linux/input.h>
#include <sys/epoll.h>
#include <sys/ioctl.h>
#include <sys/timerfd.h>
#include <unistd.h>

namespace doubao {

namespace {

constexpr std::size_t bitsToBytes(std::size_t bits) { return (bits + 7) / 8; }

bool testBit(const std::uint8_t *buf, std::size_t bit) {
    return (buf[bit / 8] & (1u << (bit % 8))) != 0;
}

bool isEventNodeName(const std::string &name) {
    if (name.rfind("event", 0) != 0 || name.size() <= 5) {
        return false;
    }
    return std::all_of(name.begin() + 5, name.end(),
                       [](unsigned char c) { return c >= '0' && c <= '9'; });
}

} // namespace

bool inspectInputDevice(const std::string &devPath, InputDeviceInfo &outInfo) {
    int fd = ::open(devPath.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }

    outInfo = InputDeviceInfo{};
    outInfo.path = devPath;

    char nameBuf[256] = {};
    if (::ioctl(fd, EVIOCGNAME(sizeof(nameBuf) - 1), nameBuf) >= 0) {
        outInfo.name = nameBuf;
    }

    char physBuf[256] = {};
    if (::ioctl(fd, EVIOCGPHYS(sizeof(physBuf) - 1), physBuf) >= 0) {
        outInfo.phys = physBuf;
    }

    std::array<std::uint8_t, bitsToBytes(EV_MAX + 1)> evBits{};
    if (::ioctl(fd, EVIOCGBIT(0, evBits.size()), evBits.data()) >= 0 &&
        testBit(evBits.data(), EV_KEY)) {
        std::array<std::uint8_t, bitsToBytes(KEY_MAX + 1)> keyBits{};
        if (::ioctl(fd, EVIOCGBIT(EV_KEY, keyBits.size()), keyBits.data()) >= 0) {
            outInfo.hasRightAlt = testBit(keyBits.data(), KEY_RIGHTALT);
        }
    }

    ::close(fd);
    return true;
}

std::vector<InputDeviceInfo> probeRightAltDevices() {
    std::vector<std::string> paths;
    std::error_code ec;
    for (const auto &entry :
         std::filesystem::directory_iterator("/dev/input", ec)) {
        const std::string fname = entry.path().filename().string();
        if (isEventNodeName(fname)) {
            paths.push_back(entry.path().string());
        }
    }
    std::sort(paths.begin(), paths.end(), [](const std::string &a,
                                             const std::string &b) {
        const auto numA = std::stoi(a.substr(a.rfind("event") + 5));
        const auto numB = std::stoi(b.substr(b.rfind("event") + 5));
        return numA < numB;
    });

    std::vector<InputDeviceInfo> result;
    for (const auto &p : paths) {
        InputDeviceInfo info;
        if (inspectInputDevice(p, info) && info.hasRightAlt) {
            result.push_back(std::move(info));
        }
    }
    return result;
}

EvdevRightAltMonitor::EvdevRightAltMonitor(std::uint32_t holdThresholdMs,
                                           std::uint32_t maxDurationMs,
                                           StartCallback onStart,
                                           StopCallback onStop,
                                           CancelCallback onCancel)
    : holdThresholdMs_(holdThresholdMs), maxDurationMs_(maxDurationMs),
      onStart_(std::move(onStart)), onStop_(std::move(onStop)),
      onCancel_(std::move(onCancel)) {}

EvdevRightAltMonitor::~EvdevRightAltMonitor() { shutdown(); }

bool EvdevRightAltMonitor::init(int epollFd, std::string &errOut) {
    epollFd_ = epollFd;

    holdTimerFd_ = ::timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    maxTimerFd_ = ::timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    if (holdTimerFd_ < 0 || maxTimerFd_ < 0) {
        errOut = std::string("timerfd_create failed: ") + std::strerror(errno);
        shutdown();
        return false;
    }

    auto addEpollFd = [&](int fd) -> bool {
        epoll_event ev{};
        ev.events = EPOLLIN;
        ev.data.fd = fd;
        return ::epoll_ctl(epollFd_, EPOLL_CTL_ADD, fd, &ev) == 0;
    };

    if (!addEpollFd(holdTimerFd_) || !addEpollFd(maxTimerFd_)) {
        errOut = std::string("epoll_ctl(timerfd) failed: ") + std::strerror(errno);
        shutdown();
        return false;
    }

    // Set up libudev hotplug watcher for USB/Bluetooth keyboards.
    udev_ = ::udev_new();
    if (udev_) {
        udevMon_ = ::udev_monitor_new_from_netlink(udev_, "udev");
        if (udevMon_) {
            ::udev_monitor_filter_add_match_subsystem_devtype(udevMon_, "input",
                                                              nullptr);
            ::udev_monitor_enable_receiving(udevMon_);
            udevFd_ = ::udev_monitor_get_fd(udevMon_);
            if (udevFd_ >= 0) {
                int flags = ::fcntl(udevFd_, F_GETFL, 0);
                if (flags >= 0) {
                    ::fcntl(udevFd_, F_SETFL, flags | O_NONBLOCK);
                }
                addEpollFd(udevFd_);
            }
        }
    }

    scanInitialDevices();
    return true;
}

void EvdevRightAltMonitor::shutdown() {
    if (voiceActive_) {
        voiceActive_ = false;
        if (onCancel_) {
            onCancel_("shutdown");
        } else if (onStop_) {
            onStop_("shutdown");
        }
    }
    heldFds_.clear();

    for (auto &[fd, dev] : devices_) {
        if (epollFd_ >= 0) {
            ::epoll_ctl(epollFd_, EPOLL_CTL_DEL, fd, nullptr);
        }
        ::close(fd);
    }
    devices_.clear();
    pathToFd_.clear();

    if (udevFd_ >= 0 && epollFd_ >= 0) {
        ::epoll_ctl(epollFd_, EPOLL_CTL_DEL, udevFd_, nullptr);
    }
    udevFd_ = -1;
    if (udevMon_) {
        ::udev_monitor_unref(udevMon_);
        udevMon_ = nullptr;
    }
    if (udev_) {
        ::udev_unref(udev_);
        udev_ = nullptr;
    }

    if (holdTimerFd_ >= 0) {
        if (epollFd_ >= 0) {
            ::epoll_ctl(epollFd_, EPOLL_CTL_DEL, holdTimerFd_, nullptr);
        }
        ::close(holdTimerFd_);
        holdTimerFd_ = -1;
    }
    if (maxTimerFd_ >= 0) {
        if (epollFd_ >= 0) {
            ::epoll_ctl(epollFd_, EPOLL_CTL_DEL, maxTimerFd_, nullptr);
        }
        ::close(maxTimerFd_);
        maxTimerFd_ = -1;
    }
    epollFd_ = -1;
}

void EvdevRightAltMonitor::scanInitialDevices() {
    for (const auto &info : probeRightAltDevices()) {
        tryAddDevice(info.path);
    }
}

bool EvdevRightAltMonitor::tryAddDevice(const std::string &devPath) {
    if (pathToFd_.find(devPath) != pathToFd_.end()) {
        return true;
    }
    InputDeviceInfo info;
    if (!inspectInputDevice(devPath, info) || !info.hasRightAlt) {
        return false;
    }
    int fd = ::open(devPath.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }

    epoll_event ev{};
    ev.events = EPOLLIN | EPOLLHUP | EPOLLERR;
    ev.data.fd = fd;
    if (::epoll_ctl(epollFd_, EPOLL_CTL_ADD, fd, &ev) != 0) {
        ::close(fd);
        return false;
    }

    devices_.emplace(fd, OpenDevice{fd, devPath, info.name});
    pathToFd_.emplace(devPath, fd);
    std::cerr << "[voice-daemon] monitoring " << devPath << " (" << info.name
              << ")\n";
    return true;
}

void EvdevRightAltMonitor::removeDeviceByFd(int fd) {
    auto it = devices_.find(fd);
    if (it == devices_.end()) {
        return;
    }
    const std::string path = it->second.path;
    const std::string name = it->second.name;
    if (epollFd_ >= 0) {
        ::epoll_ctl(epollFd_, EPOLL_CTL_DEL, fd, nullptr);
    }
    ::close(fd);
    pathToFd_.erase(path);
    devices_.erase(it);
    std::cerr << "[voice-daemon] removed " << path << " (" << name << ")\n";

    if (heldFds_.erase(fd) > 0 && heldFds_.empty()) {
        disarmTimer(holdTimerFd_);
        disarmTimer(maxTimerFd_);
        chordCancelled_ = false;
        if (voiceActive_) {
            voiceActive_ = false;
            if (onCancel_) {
                onCancel_("device_removed");
            } else if (onStop_) {
                onStop_("device_removed");
            }
        }
    }
}

void EvdevRightAltMonitor::removeDeviceByPath(const std::string &devPath) {
    auto it = pathToFd_.find(devPath);
    if (it != pathToFd_.end()) {
        removeDeviceByFd(it->second);
    }
}

bool EvdevRightAltMonitor::handleEpollEvent(int fd, std::uint32_t events) {
    if (fd == holdTimerFd_) {
        handleHoldTimer();
        return true;
    }
    if (fd == maxTimerFd_) {
        handleMaxTimer();
        return true;
    }
    if (fd == udevFd_) {
        handleUdevReadable();
        return true;
    }
    if (devices_.find(fd) != devices_.end()) {
        if ((events & (EPOLLHUP | EPOLLERR)) != 0) {
            removeDeviceByFd(fd);
            return true;
        }
        if ((events & EPOLLIN) != 0) {
            handleDeviceReadable(fd);
        }
        return true;
    }
    return false;
}

void EvdevRightAltMonitor::handleDeviceReadable(int fd) {
    input_event evs[32];
    while (true) {
        ssize_t n = ::read(fd, evs, sizeof(evs));
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                break;
            }
            removeDeviceByFd(fd);
            return;
        }
        if (n == 0) {
            removeDeviceByFd(fd);
            return;
        }
        const std::size_t count =
            static_cast<std::size_t>(n) / sizeof(input_event);
        for (std::size_t i = 0; i < count; ++i) {
            const auto &ev = evs[i];
            if (ev.type != EV_KEY) {
                continue;
            }
            if (ev.code == KEY_RIGHTALT) {
                if (ev.value == 1) {
                    onRightAltPressed(fd);
                } else if (ev.value == 0) {
                    onRightAltReleased(fd);
                }
                // value == 2 is kernel key auto-repeat; intentionally ignored.
            } else if (ev.code == KEY_ESC && ev.value == 1) {
                onEscapePressed();
            } else if (ev.value == 1) {
                onOtherKeyPressed();
            }
        }
    }
}

void EvdevRightAltMonitor::handleUdevReadable() {
    while (udevMon_) {
        udev_device *dev = ::udev_monitor_receive_device(udevMon_);
        if (!dev) {
            break;
        }
        const char *action = ::udev_device_get_action(dev);
        const char *devNode = ::udev_device_get_devnode(dev);
        if (action && devNode) {
            std::filesystem::path p(devNode);
            if (isEventNodeName(p.filename().string())) {
                if (std::strcmp(action, "add") == 0) {
                    tryAddDevice(devNode);
                } else if (std::strcmp(action, "remove") == 0) {
                    removeDeviceByPath(devNode);
                }
            }
        }
        ::udev_device_unref(dev);
    }
}

namespace {

std::uint64_t steadyNowMsLocal() {
    using namespace std::chrono;
    return static_cast<std::uint64_t>(
        duration_cast<milliseconds>(steady_clock::now().time_since_epoch()).count());
}

constexpr std::uint64_t kDoubleTapWindowMs = 360;

} // namespace

void EvdevRightAltMonitor::onRightAltPressed(int fd) {
    const bool wasEmpty = heldFds_.empty();
    heldFds_.insert(fd);
    if (!wasEmpty) {
        return;
    }
    chordCancelled_ = false;
    pressStartMs_ = steadyNowMsLocal();

    // If hands-free continuous voice is active, tapping Right Alt stops & commits.
    if (voiceActive_ && handsFreeActive_) {
        voiceActive_ = false;
        handsFreeActive_ = false;
        lastCleanTapMs_ = 0;
        disarmTimer(holdTimerFd_);
        disarmTimer(maxTimerFd_);
        if (onStop_) {
            onStop_("handsfree_toggle");
        }
        return;
    }

    if (holdThresholdMs_ == 0) {
        voiceActive_ = true;
        handsFreeActive_ = false;
        if (maxDurationMs_ > 0) {
            armTimer(maxTimerFd_, maxDurationMs_);
        }
        if (onStart_) {
            onStart_();
        }
    } else {
        armTimer(holdTimerFd_, holdThresholdMs_);
    }
}

void EvdevRightAltMonitor::onRightAltReleased(int fd) {
    heldFds_.erase(fd);
    if (!heldFds_.empty()) {
        return;
    }
    disarmTimer(holdTimerFd_);
    const bool wasCancelled = chordCancelled_;
    chordCancelled_ = false;

    if (voiceActive_) {
        if (handsFreeActive_) {
            // Stay recording in hands-free mode after release!
            return;
        }
        disarmTimer(maxTimerFd_);
        voiceActive_ = false;
        lastCleanTapMs_ = 0;
        if (onStop_) {
            onStop_("key_release");
        }
        return;
    }

    // Check for clean double-tap Right Alt -> Hands-free continuous voice mode.
    const std::uint64_t now = steadyNowMsLocal();
    const std::uint64_t pressDur = (now >= pressStartMs_) ? (now - pressStartMs_) : 9999;
    if (!wasCancelled && pressDur <= holdThresholdMs_ + 120) {
        if (lastCleanTapMs_ > 0 && (now - lastCleanTapMs_) <= kDoubleTapWindowMs) {
            lastCleanTapMs_ = 0;
            voiceActive_ = true;
            handsFreeActive_ = true;
            if (maxDurationMs_ > 0) {
                armTimer(maxTimerFd_, maxDurationMs_);
            }
            if (onStart_) {
                onStart_();
            }
        } else {
            lastCleanTapMs_ = now;
        }
    } else {
        lastCleanTapMs_ = 0;
    }
}

void EvdevRightAltMonitor::onEscapePressed() {
    lastCleanTapMs_ = 0;
    if (voiceActive_) {
        voiceActive_ = false;
        handsFreeActive_ = false;
        chordCancelled_ = true;
        disarmTimer(holdTimerFd_);
        disarmTimer(maxTimerFd_);
        if (onCancel_) {
            onCancel_("escape");
        } else if (onStop_) {
            onStop_("cancel");
        }
    } else if (!heldFds_.empty()) {
        // Cancel pending hold timer before activation.
        chordCancelled_ = true;
        disarmTimer(holdTimerFd_);
    }
}

void EvdevRightAltMonitor::onOtherKeyPressed() {
    // Any other key breaks double-tap cadence.
    lastCleanTapMs_ = 0;
    // User is typing a RightAlt (AltGr) chord before hold threshold elapsed.
    if (!heldFds_.empty() && !voiceActive_) {
        chordCancelled_ = true;
        disarmTimer(holdTimerFd_);
    }
}

void EvdevRightAltMonitor::handleHoldTimer() {
    std::uint64_t expirations = 0;
    if (::read(holdTimerFd_, &expirations, sizeof(expirations)) < 0) {
        return;
    }
    if (!heldFds_.empty() && !chordCancelled_ && !voiceActive_) {
        voiceActive_ = true;
        if (maxDurationMs_ > 0) {
            armTimer(maxTimerFd_, maxDurationMs_);
        }
        if (onStart_) {
            onStart_();
        }
    }
}

void EvdevRightAltMonitor::handleMaxTimer() {
    std::uint64_t expirations = 0;
    if (::read(maxTimerFd_, &expirations, sizeof(expirations)) < 0) {
        return;
    }
    if (voiceActive_) {
        voiceActive_ = false;
        if (onStop_) {
            onStop_("timeout");
        }
    }
}

void EvdevRightAltMonitor::armTimer(int timerFd, std::uint32_t ms) {
    itimerspec its{};
    its.it_value.tv_sec = static_cast<time_t>(ms / 1000);
    its.it_value.tv_nsec = static_cast<long>((ms % 1000) * 1000000L);
    ::timerfd_settime(timerFd, 0, &its, nullptr);
}

void EvdevRightAltMonitor::disarmTimer(int timerFd) {
    itimerspec its{};
    ::timerfd_settime(timerFd, 0, &its, nullptr);
}

} // namespace doubao
