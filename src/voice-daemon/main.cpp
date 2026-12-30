#include <csignal>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <string>
#include <sys/epoll.h>
#include <sys/signalfd.h>
#include <unistd.h>

#include "evdev_monitor.h"
#include "ipc_protocol.h"
#include "ipc_sender.h"
#include "unix_socket_utils.h"

namespace {

void printUsage(const char *argv0) {
    std::cout
        << "Usage: " << argv0 << " [options]\n"
        << "  --probe                 Scan /dev/input/event* for KEY_RIGHTALT devices and exit\n"
        << "  --dry-run               Log Right Alt / Esc transitions without sending IPC frames\n"
        << "  --hold-ms <ms>          Minimum hold threshold before voice starts (default: 150)\n"
        << "  --max-ms <ms>           Maximum voice session duration guard (default: 60000)\n"
        << "  --addon-sock <path>     Fcitx5 addon voice socket (default: $XDG_RUNTIME_DIR/fcitx5-doubao/addon.sock)\n"
        << "  --backend-sock <path>   Doubao backend socket (default: $XDG_RUNTIME_DIR/fcitx5-doubao/backend.sock)\n"
        << "  -h, --help              Show this help\n";
}

} // namespace

int main(int argc, char **argv) {
    bool probeOnly = false;
    bool dryRun = false;
    std::uint32_t holdMs = 150;
    std::uint32_t maxMs = 60000;
    std::string addonSock = doubao::defaultAddonSocketPath();
    std::string backendSock = doubao::defaultBackendSocketPath();

    for (int i = 1; i < argc; ++i) {
        const std::string arg = argv[i];
        if (arg == "--probe") {
            probeOnly = true;
        } else if (arg == "--dry-run") {
            dryRun = true;
        } else if (arg == "--hold-ms" && i + 1 < argc) {
            holdMs = static_cast<std::uint32_t>(std::stoul(argv[++i]));
        } else if (arg == "--max-ms" && i + 1 < argc) {
            maxMs = static_cast<std::uint32_t>(std::stoul(argv[++i]));
        } else if (arg == "--addon-sock" && i + 1 < argc) {
            addonSock = argv[++i];
        } else if (arg == "--backend-sock" && i + 1 < argc) {
            backendSock = argv[++i];
        } else if (arg == "-h" || arg == "--help") {
            printUsage(argv[0]);
            return 0;
        } else {
            std::cerr << "Unknown argument: " << arg << "\n";
            printUsage(argv[0]);
            return 2;
        }
    }

    if (probeOnly) {
        const auto devices = doubao::probeRightAltDevices();
        std::cout << "Found " << devices.size()
                  << " input device(s) advertising KEY_RIGHTALT (code 100):\n";
        for (const auto &dev : devices) {
            std::cout << "  " << dev.path << " | name=\"" << dev.name
                      << "\" | phys=\"" << dev.phys << "\"\n";
        }
        return devices.empty() ? 1 : 0;
    }

    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGINT);
    sigaddset(&mask, SIGTERM);
    if (::sigprocmask(SIG_BLOCK, &mask, nullptr) != 0) {
        std::cerr << "sigprocmask failed: " << std::strerror(errno) << "\n";
        return 1;
    }
    int sigFd = ::signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
    if (sigFd < 0) {
        std::cerr << "signalfd failed: " << std::strerror(errno) << "\n";
        return 1;
    }

    int epollFd = ::epoll_create1(EPOLL_CLOEXEC);
    if (epollFd < 0) {
        std::cerr << "epoll_create1 failed: " << std::strerror(errno) << "\n";
        ::close(sigFd);
        return 1;
    }

    epoll_event sigEv{};
    sigEv.events = EPOLLIN;
    sigEv.data.fd = sigFd;
    ::epoll_ctl(epollFd, EPOLL_CTL_ADD, sigFd, &sigEv);

    doubao::IpcSender addonSender(addonSock);
    doubao::IpcSender backendSender(backendSock);
    std::uint64_t sessionCounter = 0;
    std::string activeSessionId;

    doubao::EvdevRightAltMonitor monitor(
        holdMs, maxMs,
        [&]() {
            ++sessionCounter;
            activeSessionId = "v-" + std::to_string(::getpid()) + "-" +
                              std::to_string(sessionCounter);
            std::cerr << "[voice-daemon] VOICE_START session="
                      << activeSessionId << "\n";
            if (!dryRun) {
                auto fields =
                    doubao::makeVoiceStartFields(activeSessionId, "right_alt");
                // Instant zero-latency cursor HUD + backend SAMI recording start.
                addonSender.send("voice_start", fields);
                backendSender.send("voice_start", fields);
            }
        },
        [&](const std::string &reason) {
            std::cerr << "[voice-daemon] VOICE_STOP session=" << activeSessionId
                      << " reason=" << reason << "\n";
            if (!dryRun && !activeSessionId.empty()) {
                auto fields =
                    doubao::makeVoiceStopFields(activeSessionId, reason);
                addonSender.send("voice_stop", fields);
                backendSender.send("voice_stop", fields);
            }
            activeSessionId.clear();
        },
        [&](const std::string &reason) {
            std::cerr << "[voice-daemon] VOICE_CANCEL session="
                      << activeSessionId << " reason=" << reason << "\n";
            if (!dryRun && !activeSessionId.empty()) {
                auto fields =
                    doubao::makeVoiceCancelFields(activeSessionId, reason);
                addonSender.send("voice_cancel", fields);
                backendSender.send("voice_cancel", fields);
            }
            activeSessionId.clear();
        });

    std::string err;
    if (!monitor.init(epollFd, err)) {
        std::cerr << "[voice-daemon] init failed: " << err << "\n";
        ::close(epollFd);
        ::close(sigFd);
        return 1;
    }

    std::cerr << "[voice-daemon] ready: monitoring "
              << monitor.monitoredDeviceCount()
              << " KEY_RIGHTALT device(s), hold_ms=" << holdMs
              << ", max_ms=" << maxMs << "\n";

    bool running = true;
    epoll_event events[16];
    while (running) {
        int n = ::epoll_wait(epollFd, events, 16, -1);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        for (int i = 0; i < n; ++i) {
            const int fd = events[i].data.fd;
            if (fd == sigFd) {
                signalfd_siginfo info{};
                (void)::read(sigFd, &info, sizeof(info));
                running = false;
                break;
            }
            monitor.handleEpollEvent(fd, events[i].events);
        }
    }

    monitor.shutdown();
    ::close(epollFd);
    ::close(sigFd);
    return 0;
}
