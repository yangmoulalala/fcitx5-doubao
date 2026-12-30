#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>

#include <fcitx-utils/event.h>
#include <fcitx-utils/handlertable.h>
#include <fcitx-utils/key.h>
#include <fcitx-utils/signals.h>
#include <fcitx-utils/trackableobject.h>
#include <fcitx/action.h>
#include <fcitx/addonfactory.h>
#include <fcitx/addonmanager.h>
#include <fcitx/candidatelist.h>
#include <fcitx/inputcontext.h>
#include <fcitx/inputcontextproperty.h>
#include <fcitx/inputmethodengine.h>
#include <fcitx/instance.h>
#include <fcitx/text.h>

#include "ipc_client.h"
#include "ipc_protocol.h"
#include "voice_server.h"

namespace doubao {

class DoubaoEngine;

class DoubaoState final : public fcitx::InputContextProperty {
public:
    bool cnMode = true;
    bool fullshape = false;
    bool traditional = false;
    bool chPunct = true;

    bool composing = false;
    std::string preedit;
    bool shiftPressedAlone = false;
    std::uint64_t shiftPressMs = 0;

    int candidateCount = 0;
    bool hasPrevPage = false;
    bool hasNextPage = false;

    void copyTo(fcitx::InputContextProperty *other) override {
        auto *dst = static_cast<DoubaoState *>(other);
        dst->cnMode = cnMode;
        dst->fullshape = fullshape;
        dst->traditional = traditional;
        dst->chPunct = chPunct;
    }

    bool needCopy() const override { return true; }

    void clearComposition() {
        composing = false;
        preedit.clear();
        candidateCount = 0;
        hasPrevPage = false;
        hasNextPage = false;
    }
};

class DoubaoCandidateWord final : public fcitx::CandidateWord {
public:
    DoubaoCandidateWord(DoubaoEngine *engine, int candidateIndex,
                        std::string text, std::string comment = {});

    void select(fcitx::InputContext *inputContext) const override;

private:
    DoubaoEngine *engine_;
    int index_;
};

// Backend-paginated candidate list: supports both mouse-clicking candidates and
// mouse-clicking prev/next page arrows in kimpanel / classicui.
class DoubaoCandidateList final : public fcitx::CandidateList,
                                  public fcitx::PageableCandidateList {
public:
    DoubaoCandidateList(DoubaoEngine *engine, fcitx::InputContext *ic,
                        const std::vector<CandidateItem> &items, int selection,
                        bool hasPrev, bool hasNext);

    const fcitx::Text &label(int idx) const override;
    const fcitx::CandidateWord &candidate(int idx) const override;
    int size() const override;
    int cursorIndex() const override;
    fcitx::CandidateLayoutHint layoutHint() const override;

    bool hasPrev() const override { return hasPrev_; }
    bool hasNext() const override { return hasNext_; }
    void prev() override;
    void next() override;
    bool usedNextBefore() const override { return usedNextBefore_; }

private:
    DoubaoEngine *engine_;
    fcitx::TrackableObjectReference<fcitx::InputContext> ic_;
    std::vector<fcitx::Text> labels_;
    std::vector<std::unique_ptr<DoubaoCandidateWord>> words_;
    int cursorIndex_ = 0;
    bool hasPrev_ = false;
    bool hasNext_ = false;
    bool usedNextBefore_ = false;
    fcitx::Text emptyLabel_;
};

class DoubaoEngine final : public fcitx::InputMethodEngineV2 {
public:
    explicit DoubaoEngine(fcitx::Instance *instance);
    ~DoubaoEngine() override;

    void keyEvent(const fcitx::InputMethodEntry &entry,
                  fcitx::KeyEvent &keyEvent) override;
    void activate(const fcitx::InputMethodEntry &entry,
                  fcitx::InputContextEvent &event) override;
    void deactivate(const fcitx::InputMethodEntry &entry,
                    fcitx::InputContextEvent &event) override;
    void reset(const fcitx::InputMethodEntry &entry,
               fcitx::InputContextEvent &event) override;

    std::string subMode(const fcitx::InputMethodEntry &entry,
                        fcitx::InputContext &ic) override;
    std::string subModeIconImpl(const fcitx::InputMethodEntry &entry,
                                fcitx::InputContext &ic) override;
    std::string subModeLabelImpl(const fcitx::InputMethodEntry &entry,
                                 fcitx::InputContext &ic) override;

    void selectCandidate(fcitx::InputContext *ic, int index);
    void requestPageChange(fcitx::InputContext *ic, bool next);

private:
    struct PendingKey {
        fcitx::TrackableObjectReference<fcitx::InputContext> ic;
        fcitx::Key rawKey;
        bool isRelease = false;
        int time = 0;
        std::uint64_t sentAtMs = 0;
    };

    void registerActions();
    void registerEventWatchers();
    void updateActionTexts(fcitx::InputContext *ic = nullptr);
    void showNotice(fcitx::InputContext *ic, const std::string &message);

    void toggleCnEnMode(fcitx::InputContext *ic);
    void toggleTraditionalMode(fcitx::InputContext *ic);
    void toggleFullshapeMode(fcitx::InputContext *ic);
    void toggleChPunctMode(fcitx::InputContext *ic);
    void triggerManualSync(fcitx::InputContext *ic);
    void cancelActiveVoice(const std::string &reason);

    std::uint64_t sendBackendRequest(const std::string &op,
                                     nlohmann::json fields = nlohmann::json::object());

    void onBackendConnectionChanged(bool connected);
    void onBackendMessage(const IpcMessage &msg);
    void applyKeyResult(const KeyResult &result, std::uint64_t replyId);
    void applyInputState(const InputStateSnapshot &snapshot);
    void applyStatusResult(const BackendStatus &status);

    void armPendingKeyWatchdog();
    void onPendingKeyWatchdog();
    void failOpenAllPendingKeys();
    void startClipboardWatcher();
    void pollFcitxClipboard();

    bool handleVoiceEvent(const VoiceEvent &event, std::string &replyMessage);
    void clearVoiceOverlay(fcitx::InputContext *ic);
    void scheduleVoiceClearTimer(std::uint64_t delayMs);

    fcitx::InputContext *resolveTargetInputContext();
    fcitx::InputContext *findInputContextById(const std::string &icId);

    static std::string uuidToHex(const fcitx::ICUUID &uuid);
    static bool hexToUuid(const std::string &hex, fcitx::ICUUID &out);

    fcitx::Instance *instance_ = nullptr;
    fcitx::FactoryFor<DoubaoState> stateFactory_;

    std::unique_ptr<IpcClient> backendClient_;
    std::unique_ptr<VoiceServer> voiceServer_;

    // Clean minimal status-area actions: CN/EN toggle + Doubao Settings.
    fcitx::SimpleAction modeAction_;
    fcitx::SimpleAction settingsAction_;

    std::vector<fcitx::ScopedConnection> actionConnections_;
    std::vector<std::unique_ptr<fcitx::HandlerTableEntry<fcitx::EventHandler>>>
        eventWatchers_;

    BackendStatus status_;
    bool globalCnMode_ = true;
    bool globalFullshape_ = false;
    bool globalTraditional_ = false;
    bool globalChPunct_ = true;

    bool voiceActive_ = false;
    bool voiceProcessing_ = false;
    std::string activeVoiceSession_;
    fcitx::TrackableObjectReference<fcitx::InputContext> voiceTargetIc_;
    std::unique_ptr<fcitx::EventSourceTime> voiceClearTimer_;

    std::unordered_map<std::uint64_t, PendingKey> pendingKeys_;
    std::unordered_map<std::uint64_t, std::string> pendingOps_;
    std::unique_ptr<fcitx::EventSourceTime> pendingKeyTimer_;
    std::unique_ptr<fcitx::EventSourceTime> clipboardTimer_;
    std::string lastClipboardText_;
};

class DoubaoEngineFactory final : public fcitx::AddonFactory {
public:
    fcitx::AddonInstance *create(fcitx::AddonManager *manager) override {
        return new DoubaoEngine(manager->instance());
    }
};

} // namespace doubao
