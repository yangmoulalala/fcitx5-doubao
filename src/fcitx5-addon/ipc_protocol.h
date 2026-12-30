#pragma once

#include <cstddef>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include <nlohmann/json.hpp>

namespace doubao {

inline constexpr int kIpcProtocolVersion = 1;
inline constexpr std::size_t kMaxIpcFrameBytes = 65536;

enum class InputStateType : int {
    IsChinese = 1,
    IsFullshape = 2,
    IsTraditional = 3,
    IsChPunct = 4,
};

struct IpcMessage {
    int version = kIpcProtocolVersion;
    std::uint64_t id = 0;
    std::string op;
    std::uint64_t tsMs = 0;
    nlohmann::json body = nlohmann::json::object();
};

struct CandidateItem {
    int index = 0;
    std::string label;
    std::string text;
    std::string comment;
};

struct KeyResult {
    std::string ctx;
    bool consumed = false;
    std::string commit;
    std::string preedit;
    int cursor = -1;
    std::vector<CandidateItem> candidates;
    int selection = 0;
    bool hasPrev = false;
    bool hasNext = false;
    std::string auxUp;
    std::string auxDown;
    std::optional<bool> isChinese;
};

struct InputStateSnapshot {
    std::string ctx;
    std::optional<bool> isChinese;
    std::optional<bool> isFullshape;
    std::optional<bool> isTraditional;
    std::optional<bool> isChPunct;
};

struct BackendStatus {
    bool loggedIn = false;
    std::string username;
    std::string userId;
    std::string syncState = "offline";
    std::string backendState = "disconnected";
    std::optional<bool> isChinese;
    std::optional<bool> isFullshape;
    std::optional<bool> isTraditional;
    std::optional<bool> isChPunct;
    bool voiceActive = false;
};

struct VoiceEvent {
    std::string op;
    std::string sessionId;
    std::string source;
    std::string text;
    std::string reason;
    std::string code;
    std::string message;
    double level = 0.0;
    std::uint32_t durationMs = 0;
    int sampleRate = 16000;
    int channels = 1;
    std::string format = "s16le";
};

std::uint64_t steadyNowMs();

// Encodes flat NDJSON: {"v":1,"id":...,"op":"...", ...fields...}\n
std::string encodeMessage(std::uint64_t id, std::string_view op,
                          nlohmann::json fields = nlohmann::json::object());

// Decodes flat {"v":1,"op":"...",...} AND legacy {"v":1,"type":"...","payload":{...}}.
bool decodeMessage(std::string_view line, IpcMessage &out,
                   std::string &errorOut);

KeyResult parseKeyResult(const nlohmann::json &body);
InputStateSnapshot parseInputState(const nlohmann::json &body);
BackendStatus parseBackendStatus(const nlohmann::json &body);
VoiceEvent parseVoiceEvent(const std::string &op, const nlohmann::json &body);

bool isVoiceOp(std::string_view op);

nlohmann::json makePingFields(std::string_view clientName,
                              std::string_view version = "0.1.0");
nlohmann::json makePongFields(std::string_view serverName,
                              bool backendReady = true,
                              std::string_view version = "0.1.0");
nlohmann::json makeAckFields(bool ok, std::string_view message = "");
nlohmann::json makeErrorFields(std::string_view code,
                               std::string_view message);

nlohmann::json makeKeyEventFields(const std::string &ctx, std::uint32_t keysym,
                                  int keycode, std::uint32_t state,
                                  bool isRelease, const std::string &app,
                                  const std::string &text = {});
nlohmann::json makeSelectCandidateFields(const std::string &ctx, int index,
                                         bool globalIndex = false);
nlohmann::json makeCtxFields(const std::string &ctx);
nlohmann::json makeResetFields(const std::string &ctx, std::string_view reason);
nlohmann::json makeFocusInFields(const std::string &ctx,
                                 const std::string &app);
nlohmann::json makeSetInputStateFields(const std::string &ctx,
                                       InputStateType inputType, bool state);

nlohmann::json makeVoiceStartFields(const std::string &sessionId,
                                    std::string_view source,
                                    int sampleRate = 16000, int channels = 1,
                                    std::string_view format = "s16le");
nlohmann::json makeVoiceStopFields(const std::string &sessionId,
                                   std::string_view reason);
nlohmann::json makeVoiceCancelFields(const std::string &sessionId,
                                     std::string_view reason);
nlohmann::json makeVoicePartialFields(const std::string &sessionId,
                                      const std::string &text,
                                      double level = 0.0,
                                      std::uint32_t durationMs = 0);
nlohmann::json makeVoiceCommitFields(const std::string &sessionId,
                                     const std::string &text);
nlohmann::json makeVoiceDoneFields(const std::string &sessionId);
nlohmann::json makeVoiceErrorFields(const std::string &sessionId,
                                    std::string_view code,
                                    std::string_view message);

} // namespace doubao
