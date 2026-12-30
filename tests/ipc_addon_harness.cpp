#include <iostream>
#include <string>
#include <time.h>

#include <fcitx-utils/event.h>

#include "ipc_client.h"
#include "ipc_protocol.h"
#include "voice_server.h"

// Runs a real fcitx::EventLoop with our production IpcClient and VoiceServer so
// tests/mock_backend.py can verify full non-blocking AF_UNIX framing,
// typing/input-state/account/sync/UI request-response flows, and voice injection.
int main(int argc, char **argv) {
    if (argc < 3) {
        std::cerr << "Usage: " << argv[0]
                  << " <backend.sock> <addon.sock>\n";
        return 2;
    }

    const std::string backendSock = argv[1];
    const std::string addonSock = argv[2];
    const std::string testCtx = "1115d5b749e146eab8a59d8242fd50f3";

    fcitx::EventLoop loop;
    int step = 0;
    int voiceEventsReceived = 0;
    bool backendSequenceDone = false;
    bool voiceSequenceDone = false;
    int exitCode = 1;

    auto checkDone = [&]() {
        if (backendSequenceDone && voiceSequenceDone) {
            exitCode = 0;
            loop.exit();
        }
    };

    doubao::VoiceServer voiceServer(
        &loop, addonSock,
        [&](const doubao::VoiceEvent &ev, std::string &replyMsg) -> bool {
            ++voiceEventsReceived;
            std::cout << "VOICE_EVENT:" << ev.op << ":" << ev.sessionId
                      << ":" << ev.text << ":" << ev.reason << ":" << ev.code
                      << std::endl;
            replyMsg = "handled_" + ev.op;
            if (ev.op == "voice_error") {
                voiceSequenceDone = true;
                checkDone();
            }
            return true;
        });

    if (!voiceServer.start()) {
        std::cerr << "VoiceServer failed to start on " << addonSock << "\n";
        return 1;
    }

    doubao::IpcClient *clientPtr = nullptr;
    doubao::IpcClient client(
        &loop, backendSock,
        [&](const doubao::IpcMessage &msg) {
            std::cout << "BACKEND_MSG:" << msg.op << ":" << msg.id
                      << std::endl;
            if (msg.op == "pong" && step == 0) {
                step = 1;
                clientPtr->sendMessage("get_status", nlohmann::json::object());
            } else if (msg.op == "status_result" && step == 1) {
                auto st = doubao::parseBackendStatus(msg.body);
                std::cout << "STATUS:" << (st.loggedIn ? 1 : 0) << ":"
                          << st.username << ":" << st.syncState << std::endl;
                step = 2;
                clientPtr->sendMessage(
                    "focus_in",
                    doubao::makeFocusInFields(testCtx, "google-chrome.desktop"));
            } else if (msg.op == "ack" && step == 2) {
                step = 3;
                clientPtr->sendMessage(
                    "key_event",
                    doubao::makeKeyEventFields(testCtx, 'n', 57, 0, false,
                                               "google-chrome.desktop", "n"));
            } else if (msg.op == "key_result" && step == 3) {
                auto res = doubao::parseKeyResult(msg.body);
                std::cout << "KEY_RESULT:" << res.preedit << ":"
                          << res.candidates.size() << ":"
                          << (res.candidates.empty() ? "" : res.candidates[0].text)
                          << std::endl;
                step = 4;
                clientPtr->sendMessage("page_next",
                                       doubao::makeCtxFields(testCtx));
            } else if (msg.op == "key_result" && step == 4) {
                step = 5;
                clientPtr->sendMessage("page_prev",
                                       doubao::makeCtxFields(testCtx));
            } else if (msg.op == "key_result" && step == 5) {
                step = 6;
                clientPtr->sendMessage(
                    "select_candidate",
                    doubao::makeSelectCandidateFields(testCtx, 0, false));
            } else if (msg.op == "key_result" && step == 6) {
                auto res = doubao::parseKeyResult(msg.body);
                std::cout << "COMMIT:" << res.commit << std::endl;
                step = 7;
                clientPtr->sendMessage(
                    "set_input_state",
                    doubao::makeSetInputStateFields(
                        testCtx, doubao::InputStateType::IsChinese, false));
            } else if (msg.op == "input_state" && step == 7) {
                step = 8;
                clientPtr->sendMessage("manual_sync", nlohmann::json::object());
            } else if ((msg.op == "sync_result" || msg.op == "ack") && step == 8) {
                step = 9;
                clientPtr->sendMessage("open_login", nlohmann::json::object());
            } else if (msg.op == "ack" && step == 9) {
                step = 10;
                clientPtr->sendMessage("open_settings",
                                       nlohmann::json::object());
            } else if (msg.op == "ack" && step == 10) {
                step = 11;
                clientPtr->sendMessage(
                    "reset", doubao::makeResetFields(testCtx, "client"));
            } else if ((msg.op == "ack" || msg.op == "key_result") && step == 11) {
                step = 12;
                clientPtr->sendMessage("focus_out",
                                       doubao::makeCtxFields(testCtx));
            } else if (msg.op == "ack" && step == 12) {
                step = 13;
                backendSequenceDone = true;
                checkDone();
            }
        },
        [&](bool connected) {
            std::cout << "BACKEND_CONN:" << (connected ? 1 : 0) << std::endl;
            if (connected && step == 0) {
                clientPtr->sendMessage("ping",
                                       doubao::makePingFields("ipc-harness"));
            }
        });
    clientPtr = &client;
    client.start();

    auto watchdog = loop.addTimeEvent(
        CLOCK_MONOTONIC, fcitx::now(CLOCK_MONOTONIC) + 10ULL * 1000000ULL,
        10000, [&](fcitx::EventSourceTime *, std::uint64_t) {
            std::cerr << "TIMEOUT step=" << step
                      << " voiceEvents=" << voiceEventsReceived << "\n";
            exitCode = 1;
            loop.exit();
            return false;
        });

    loop.exec();
    return exitCode;
}
