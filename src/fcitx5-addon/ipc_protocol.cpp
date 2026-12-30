#include "ipc_protocol.h"

#include <chrono>

namespace doubao {

namespace {

std::optional<bool> readOptionalBool(const nlohmann::json &obj,
                                     const char *primaryKey,
                                     const char *aliasKey = nullptr) {
    if (obj.contains(primaryKey) && obj[primaryKey].is_boolean()) {
        return obj[primaryKey].get<bool>();
    }
    if (aliasKey && obj.contains(aliasKey) && obj[aliasKey].is_boolean()) {
        return obj[aliasKey].get<bool>();
    }
    return std::nullopt;
}

std::string readStringAlias(const nlohmann::json &obj, const char *primaryKey,
                            const char *aliasKey = nullptr,
                            const char *aliasKey2 = nullptr) {
    if (obj.contains(primaryKey) && obj[primaryKey].is_string()) {
        return obj[primaryKey].get<std::string>();
    }
    if (aliasKey && obj.contains(aliasKey) && obj[aliasKey].is_string()) {
        return obj[aliasKey].get<std::string>();
    }
    if (aliasKey2 && obj.contains(aliasKey2) && obj[aliasKey2].is_string()) {
        return obj[aliasKey2].get<std::string>();
    }
    return {};
}

int readIntAlias(const nlohmann::json &obj, const char *primaryKey,
                 const char *aliasKey, int fallback) {
    if (obj.contains(primaryKey) && obj[primaryKey].is_number_integer()) {
        return obj[primaryKey].get<int>();
    }
    if (aliasKey && obj.contains(aliasKey) && obj[aliasKey].is_number_integer()) {
        return obj[aliasKey].get<int>();
    }
    return fallback;
}

} // namespace

std::uint64_t steadyNowMs() {
    const auto now = std::chrono::steady_clock::now().time_since_epoch();
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(now).count());
}

std::string encodeMessage(std::uint64_t id, std::string_view op,
                          nlohmann::json fields) {
    nlohmann::json root =
        fields.is_object() ? std::move(fields) : nlohmann::json::object();
    root["v"] = kIpcProtocolVersion;
    if (id != 0) {
        root["id"] = id;
    }
    root["op"] = op;
    if (!root.contains("ts_ms")) {
        root["ts_ms"] = steadyNowMs();
    }
    std::string serialized =
        root.dump(-1, ' ', false, nlohmann::json::error_handler_t::replace);
    serialized.push_back('\n');
    return serialized;
}

bool decodeMessage(std::string_view line, IpcMessage &out,
                   std::string &errorOut) {
    if (line.empty()) {
        errorOut = "empty frame";
        return false;
    }
    if (line.size() > kMaxIpcFrameBytes) {
        errorOut = "frame exceeds maximum allowed size";
        return false;
    }

    try {
        nlohmann::json parsed = nlohmann::json::parse(line.begin(), line.end());
        if (!parsed.is_object()) {
            errorOut = "frame root must be a JSON object";
            return false;
        }
        int version = parsed.value("v", kIpcProtocolVersion);
        if (version != kIpcProtocolVersion) {
            errorOut =
                "unsupported protocol version: " + std::to_string(version);
            return false;
        }

        out = IpcMessage{};
        out.version = version;
        out.id = parsed.value("id", static_cast<std::uint64_t>(0));
        out.tsMs = parsed.value("ts_ms", static_cast<std::uint64_t>(0));

        if (parsed.contains("op") && parsed["op"].is_string()) {
            out.op = parsed["op"].get<std::string>();
        } else if (parsed.contains("type") && parsed["type"].is_string()) {
            out.op = parsed["type"].get<std::string>();
        }

        // Allow replies without "op" when correlated by "id".
        if (out.op.empty() && out.id == 0) {
            errorOut = "missing string field: op";
            return false;
        }

        nlohmann::json body = nlohmann::json::object();
        // Merge legacy nested payload first, then overlay top-level fields.
        if (parsed.contains("payload") && parsed["payload"].is_object()) {
            for (auto &[k, v] : parsed["payload"].items()) {
                body[k] = std::move(v);
            }
        }
        for (auto &[k, v] : parsed.items()) {
            if (k == "v" || k == "id" || k == "op" || k == "type" ||
                k == "ts_ms" || k == "payload") {
                continue;
            }
            body[k] = std::move(v);
        }
        out.body = std::move(body);
        return true;
    } catch (const std::exception &ex) {
        errorOut = ex.what();
        return false;
    }
}

bool isVoiceOp(std::string_view op) {
    return op == "voice_start" || op == "voice_stop" || op == "voice_cancel" ||
           op == "voice_partial" || op == "voice_commit" ||
           op == "voice_done" || op == "voice_error";
}

KeyResult parseKeyResult(const nlohmann::json &body) {
    KeyResult res;
    if (!body.is_object()) {
        return res;
    }
    res.ctx = readStringAlias(body, "ctx", "ic_id");
    res.consumed =
        readOptionalBool(body, "consumed", "handled").value_or(false);
    res.commit = body.value("commit", std::string{});
    res.preedit = body.value("preedit", std::string{});
    res.cursor = readIntAlias(body, "cursor", "preedit_cursor", -1);
    res.selection = readIntAlias(body, "selection", "cursor_index", 0);
    res.hasPrev = body.value("has_prev", false);
    res.hasNext = body.value("has_next", false);
    res.auxUp = body.value("aux_up", std::string{});
    res.auxDown = body.value("aux_down", std::string{});
    res.isChinese = readOptionalBool(body, "is_chinese", "cn_mode");

    if (body.contains("candidates") && body["candidates"].is_array()) {
        int fallbackIdx = 0;
        for (const auto &item : body["candidates"]) {
            if (item.is_string()) {
                CandidateItem cand;
                cand.index = fallbackIdx;
                cand.text = item.get<std::string>();
                res.candidates.push_back(std::move(cand));
                ++fallbackIdx;
            } else if (item.is_object()) {
                CandidateItem cand;
                cand.index = item.value("index", fallbackIdx);
                cand.label = item.value("label", std::string{});
                cand.text = item.value("text", std::string{});
                cand.comment = item.value("comment", std::string{});
                res.candidates.push_back(std::move(cand));
                ++fallbackIdx;
            }
        }
    }
    return res;
}

InputStateSnapshot parseInputState(const nlohmann::json &body) {
    InputStateSnapshot st;
    if (!body.is_object()) {
        return st;
    }
    st.ctx = readStringAlias(body, "ctx", "ic_id");
    st.isChinese = readOptionalBool(body, "is_chinese", "cn_mode");
    st.isFullshape = readOptionalBool(body, "is_fullshape");
    st.isTraditional = readOptionalBool(body, "is_traditional");
    st.isChPunct = readOptionalBool(body, "is_ch_punct");

    // Also support echo replies of {input_type, state}.
    if (body.contains("input_type") && body["input_type"].is_number_integer() &&
        body.contains("state") && body["state"].is_boolean()) {
        const int t = body["input_type"].get<int>();
        const bool val = body["state"].get<bool>();
        switch (static_cast<InputStateType>(t)) {
        case InputStateType::IsChinese:
            st.isChinese = val;
            break;
        case InputStateType::IsFullshape:
            st.isFullshape = val;
            break;
        case InputStateType::IsTraditional:
            st.isTraditional = val;
            break;
        case InputStateType::IsChPunct:
            st.isChPunct = val;
            break;
        }
    }
    return st;
}

BackendStatus parseBackendStatus(const nlohmann::json &body) {
    BackendStatus st;
    if (!body.is_object()) {
        return st;
    }
    st.loggedIn = body.value("logged_in", false);
    st.username =
        readStringAlias(body, "username", "nickname", "account_name");
    st.userId = body.value("user_id", std::string{});
    st.syncState = body.value("sync_state", std::string{"idle"});
    st.backendState = body.value("backend_state", std::string{"ready"});
    st.isChinese = readOptionalBool(body, "is_chinese", "cn_mode");
    st.isFullshape = readOptionalBool(body, "is_fullshape");
    st.isTraditional = readOptionalBool(body, "is_traditional");
    st.isChPunct = readOptionalBool(body, "is_ch_punct");
    st.voiceActive = body.value("voice_active", false);
    return st;
}

VoiceEvent parseVoiceEvent(const std::string &op, const nlohmann::json &body) {
    VoiceEvent ev;
    ev.op = op;
    if (!body.is_object()) {
        return ev;
    }
    ev.sessionId = body.value("session_id", std::string{});
    ev.source = body.value("source", std::string{});
    ev.text = body.value("text", std::string{});
    ev.reason = body.value("reason", std::string{});
    ev.code = body.value("code", std::string{});
    ev.message = body.value("message", std::string{});
    ev.level = body.value("level", 0.0);
    ev.durationMs = body.value("duration_ms", static_cast<std::uint32_t>(0));
    ev.sampleRate = body.value("sample_rate", 16000);
    ev.channels = body.value("channels", 1);
    ev.format = body.value("format", std::string{"s16le"});
    return ev;
}

nlohmann::json makePingFields(std::string_view clientName,
                              std::string_view version) {
    return nlohmann::json{{"client", clientName}, {"version", version}};
}

nlohmann::json makePongFields(std::string_view serverName, bool backendReady,
                              std::string_view version) {
    return nlohmann::json{{"ok", true},
                          {"server", serverName},
                          {"version", version},
                          {"backend_ready", backendReady}};
}

nlohmann::json makeAckFields(bool ok, std::string_view message) {
    return nlohmann::json{{"ok", ok}, {"message", message}};
}

nlohmann::json makeErrorFields(std::string_view code,
                               std::string_view message) {
    return nlohmann::json{{"ok", false}, {"code", code}, {"message", message}};
}

nlohmann::json makeKeyEventFields(const std::string &ctx, std::uint32_t keysym,
                                  int keycode, std::uint32_t state,
                                  bool isRelease, const std::string &app,
                                  const std::string &text) {
    nlohmann::json obj = {
        {"ctx", ctx},       {"keysym", keysym},
        {"keycode", keycode}, {"state", state},
        {"is_release", isRelease}, {"app", app},
    };
    if (!text.empty()) {
        obj["text"] = text;
    }
    return obj;
}

nlohmann::json makeSelectCandidateFields(const std::string &ctx, int index,
                                         bool globalIndex) {
    return nlohmann::json{
        {"ctx", ctx}, {"index", index}, {"global", globalIndex}};
}

nlohmann::json makeCtxFields(const std::string &ctx) {
    return nlohmann::json{{"ctx", ctx}};
}

nlohmann::json makeResetFields(const std::string &ctx, std::string_view reason) {
    return nlohmann::json{{"ctx", ctx}, {"reason", reason}};
}

nlohmann::json makeFocusInFields(const std::string &ctx,
                                 const std::string &app) {
    return nlohmann::json{{"ctx", ctx}, {"app", app}};
}

nlohmann::json makeSetInputStateFields(const std::string &ctx,
                                       InputStateType inputType, bool state) {
    return nlohmann::json{
        {"ctx", ctx},
        {"input_type", static_cast<int>(inputType)},
        {"state", state},
    };
}

nlohmann::json makeVoiceStartFields(const std::string &sessionId,
                                    std::string_view source, int sampleRate,
                                    int channels, std::string_view format) {
    return nlohmann::json{
        {"session_id", sessionId}, {"source", source},
        {"sample_rate", sampleRate}, {"channels", channels},
        {"format", format},
    };
}

nlohmann::json makeVoiceStopFields(const std::string &sessionId,
                                   std::string_view reason) {
    return nlohmann::json{{"session_id", sessionId}, {"reason", reason}};
}

nlohmann::json makeVoiceCancelFields(const std::string &sessionId,
                                     std::string_view reason) {
    return nlohmann::json{{"session_id", sessionId}, {"reason", reason}};
}

nlohmann::json makeVoicePartialFields(const std::string &sessionId,
                                      const std::string &text, double level,
                                      std::uint32_t durationMs) {
    return nlohmann::json{{"session_id", sessionId},
                          {"text", text},
                          {"level", level},
                          {"duration_ms", durationMs}};
}

nlohmann::json makeVoiceCommitFields(const std::string &sessionId,
                                     const std::string &text) {
    return nlohmann::json{{"session_id", sessionId}, {"text", text}};
}

nlohmann::json makeVoiceDoneFields(const std::string &sessionId) {
    return nlohmann::json{{"session_id", sessionId}};
}

nlohmann::json makeVoiceErrorFields(const std::string &sessionId,
                                    std::string_view code,
                                    std::string_view message) {
    return nlohmann::json{
        {"session_id", sessionId}, {"code", code}, {"message", message}};
}

} // namespace doubao
