#include "doubao_engine.h"

#include <algorithm>
#include <array>
#include <time.h>

#include <fcitx-utils/capabilityflags.h>
#include <fcitx-utils/log.h>
#include <fcitx-utils/textformatflags.h>
#include <fcitx/inputcontextmanager.h>
#include <fcitx/inputpanel.h>
#include <fcitx/statusarea.h>
#include <fcitx/userinterfacemanager.h>

#if defined(__has_include)
#if __has_include(<fcitx-module/clipboard/clipboard_public.h>)
#include <fcitx-module/clipboard/clipboard_public.h>
#define DOUBAO_HAS_FCITX_CLIPBOARD 1
#endif
#endif

#include "unix_socket_utils.h"

namespace doubao {

namespace {

constexpr std::size_t kMaxPendingKeys = 64;
constexpr std::size_t kMaxPendingOps = 128;
constexpr std::uint64_t kKeyTimeoutMs = 500;
constexpr std::uint64_t kShiftTapMaxMs = 400;
constexpr std::uint64_t kVoiceProcessingTimeoutMs = 10000;
constexpr std::uint64_t kVoiceErrorDisplayMs = 2500;

bool isShiftKeySym(fcitx::KeySym sym) {
    return sym == FcitxKey_Shift_L || sym == FcitxKey_Shift_R;
}

std::uint32_t extractWireKeyState(const fcitx::KeyEvent &event) {
    const fcitx::KeyStates relevant =
        event.rawKey().states() &
        fcitx::KeyStates{fcitx::KeyState::Shift, fcitx::KeyState::CapsLock,
                         fcitx::KeyState::Ctrl, fcitx::KeyState::Alt,
                         fcitx::KeyState::NumLock, fcitx::KeyState::Super,
                         fcitx::KeyState::Meta};
    return static_cast<std::uint32_t>(relevant);
}

bool shouldForwardKeyToBackend(const fcitx::KeyEvent &event,
                               const DoubaoState &state) {
    const fcitx::Key key = event.key();
    const fcitx::KeySym sym = key.sym();

    // Never intercept Ctrl/Alt/Super/Meta desktop shortcuts.
    const fcitx::KeyStates mods =
        event.rawKey().states() &
        fcitx::KeyStates{fcitx::KeyState::Ctrl, fcitx::KeyState::Alt,
                         fcitx::KeyState::Super, fcitx::KeyState::Meta};
    if (mods != fcitx::KeyState::NoState) {
        return false;
    }

    if (state.composing) {
        if (sym == FcitxKey_BackSpace || sym == FcitxKey_Return ||
            sym == FcitxKey_KP_Enter || sym == FcitxKey_space ||
            sym == FcitxKey_Escape || sym == FcitxKey_Tab ||
            sym == FcitxKey_Left || sym == FcitxKey_Right ||
            sym == FcitxKey_Up || sym == FcitxKey_Down ||
            sym == FcitxKey_Home || sym == FcitxKey_End ||
            sym == FcitxKey_Page_Up || sym == FcitxKey_Page_Down ||
            sym == FcitxKey_minus || sym == FcitxKey_equal ||
            sym == FcitxKey_bracketleft || sym == FcitxKey_bracketright) {
            return true;
        }
        if (key.isDigit() || key.isLAZ() || key.isUAZ()) {
            return true;
        }
        if (sym >= 0x20 && sym <= 0x7e) {
            return true;
        }
        return false;
    }

    if (!state.cnMode) {
        return false;
    }

    // Starting composition in Chinese mode: lowercase a-z (Shift+A..Z passes
    // straight through as uppercase Latin without starting Pinyin).
    if (key.isLAZ()) {
        return true;
    }
    if (state.chPunct) {
        switch (sym) {
        case FcitxKey_comma:
        case FcitxKey_period:
        case FcitxKey_semicolon:
        case FcitxKey_colon:
        case FcitxKey_question:
        case FcitxKey_exclam:
        case FcitxKey_quotedbl:
        case FcitxKey_apostrophe:
        case FcitxKey_parenleft:
        case FcitxKey_parenright:
        case FcitxKey_bracketleft:
        case FcitxKey_bracketright:
        case FcitxKey_less:
        case FcitxKey_greater:
        case FcitxKey_backslash:
        case FcitxKey_slash:
        case FcitxKey_dollar:
        case FcitxKey_asciitilde:
        case FcitxKey_asciicircum:
        case FcitxKey_underscore:
            return true;
        default:
            break;
        }
    }
    return false;
}

template <typename WordT>
void applyCandidateComment(WordT &word, std::string comment) {
    if (comment.empty()) {
        return;
    }
    if constexpr (requires(WordT &w, fcitx::Text t) {
                      w.setComment(std::move(t));
                  }) {
        word.setComment(fcitx::Text(std::move(comment)));
    } else {
        (void)word;
    }
}

template <typename InstT>
void showInstanceNotice(InstT *inst, fcitx::InputContext *ic,
                        const std::string &message) {
    if (!inst || !ic) {
        return;
    }
    if constexpr (requires(InstT *i, fcitx::InputContext *ctx,
                           const std::string &m) {
                      i->showCustomInputMethodInformation(ctx, m);
                  }) {
        inst->showCustomInputMethodInformation(ic, message);
    } else {
        (void)message;
        inst->showInputMethodInformation(ic);
    }
}

} // namespace

DoubaoCandidateWord::DoubaoCandidateWord(DoubaoEngine *engine,
                                         int candidateIndex, std::string text,
                                         std::string comment)
    : fcitx::CandidateWord(fcitx::Text(std::move(text))), engine_(engine),
      index_(candidateIndex) {
    applyCandidateComment(*this, std::move(comment));
}

void DoubaoCandidateWord::select(fcitx::InputContext *inputContext) const {
    if (engine_ && inputContext) {
        engine_->selectCandidate(inputContext, index_);
    }
}

DoubaoCandidateList::DoubaoCandidateList(
    DoubaoEngine *engine, fcitx::InputContext *ic,
    const std::vector<CandidateItem> &items, int selection, bool hasPrev,
    bool hasNext)
    : engine_(engine), ic_(ic ? ic->watch()
                              : fcitx::TrackableObjectReference<
                                    fcitx::InputContext>()),
      cursorIndex_(selection), hasPrev_(hasPrev), hasNext_(hasNext) {
    setPageable(this);
    labels_.reserve(items.size());
    words_.reserve(items.size());
    for (std::size_t i = 0; i < items.size(); ++i) {
        const auto &item = items[i];
        std::string lbl = item.label.empty() ? std::to_string(i + 1) + ". "
                                             : item.label + ". ";
        labels_.emplace_back(std::move(lbl));
        words_.push_back(std::make_unique<DoubaoCandidateWord>(
            engine_, item.index, item.text, item.comment));
    }
    if (cursorIndex_ < 0 ||
        cursorIndex_ >= static_cast<int>(words_.size())) {
        cursorIndex_ = words_.empty() ? -1 : 0;
    }
}

const fcitx::Text &DoubaoCandidateList::label(int idx) const {
    if (idx < 0 || idx >= static_cast<int>(labels_.size())) {
        return emptyLabel_;
    }
    return labels_[static_cast<std::size_t>(idx)];
}

const fcitx::CandidateWord &DoubaoCandidateList::candidate(int idx) const {
    return *words_.at(static_cast<std::size_t>(idx));
}

int DoubaoCandidateList::size() const {
    return static_cast<int>(words_.size());
}

int DoubaoCandidateList::cursorIndex() const { return cursorIndex_; }

fcitx::CandidateLayoutHint DoubaoCandidateList::layoutHint() const {
    return fcitx::CandidateLayoutHint::Horizontal;
}

void DoubaoCandidateList::prev() {
    if (!hasPrev_ || !engine_) {
        return;
    }
    if (auto *ic = ic_.get()) {
        engine_->requestPageChange(ic, false);
    }
}

void DoubaoCandidateList::next() {
    if (!hasNext_ || !engine_) {
        return;
    }
    usedNextBefore_ = true;
    if (auto *ic = ic_.get()) {
        engine_->requestPageChange(ic, true);
    }
}

DoubaoEngine::DoubaoEngine(fcitx::Instance *instance)
    : instance_(instance),
      stateFactory_([this](fcitx::InputContext &) {
          auto *st = new DoubaoState();
          st->cnMode = globalCnMode_;
          st->fullshape = globalFullshape_;
          st->traditional = globalTraditional_;
          st->chPunct = globalChPunct_;
          return st;
      }) {
    instance_->inputContextManager().registerProperty("doubaoState",
                                                      &stateFactory_);

    registerActions();
    registerEventWatchers();

    backendClient_ = std::make_unique<IpcClient>(
        &instance_->eventLoop(), defaultBackendSocketPath(),
        [this](const IpcMessage &msg) { onBackendMessage(msg); },
        [this](bool connected) { onBackendConnectionChanged(connected); });
    backendClient_->start();

    voiceServer_ = std::make_unique<VoiceServer>(
        &instance_->eventLoop(), defaultAddonSocketPath(),
        [this](const VoiceEvent &ev, std::string &reply) {
            return handleVoiceEvent(ev, reply);
        });
    voiceServer_->start();
    startClipboardWatcher();

    FCITX_INFO() << "fcitx5-doubao engine initialized (backend="
                 << backendClient_->socketPath()
                 << ", voice_sock=" << voiceServer_->socketPath() << ")";
}

DoubaoEngine::~DoubaoEngine() {
    clipboardTimer_.reset();
    voiceClearTimer_.reset();
    pendingKeyTimer_.reset();
    if (voiceServer_) {
        voiceServer_->stop();
    }
    if (backendClient_) {
        backendClient_->stop();
    }
    auto &uiMgr = instance_->userInterfaceManager();
    uiMgr.unregisterAction(&modeAction_);
    uiMgr.unregisterAction(&settingsAction_);
}

void DoubaoEngine::registerActions() {
    auto &uiMgr = instance_->userInterfaceManager();

    modeAction_.setShortText("中 / 英（中文）");
    modeAction_.setLongText("切换中文 / 英文输入 (Shift)");
    modeAction_.setIcon("fcitx-doubao-cn");
    uiMgr.registerAction("doubao-mode", &modeAction_);
    actionConnections_.push_back(
        modeAction_.connect<fcitx::SimpleAction::Activated>(
            [this](fcitx::InputContext *ic) { toggleCnEnMode(ic); }));

    settingsAction_.setShortText("豆包设置");
    settingsAction_.setLongText("打开豆包输入法设置中心");
    settingsAction_.setIcon("preferences-system-symbolic");
    uiMgr.registerAction("doubao-settings", &settingsAction_);
    actionConnections_.push_back(
        settingsAction_.connect<fcitx::SimpleAction::Activated>(
            [this](fcitx::InputContext *ic) {
                if (backendClient_ && backendClient_->isConnected()) {
                    sendBackendRequest("open_settings");
                } else {
                    showNotice(ic, "豆包后端未连接，无法打开设置");
                }
            }));
}

void DoubaoEngine::registerEventWatchers() {
    // Allow Escape to cancel active voice even in EN mode or another IM.
    eventWatchers_.push_back(instance_->watchEvent(
        fcitx::EventType::InputContextKeyEvent,
        fcitx::EventWatcherPhase::PreInputMethod, [this](fcitx::Event &event) {
            if (!voiceActive_ && !voiceProcessing_) {
                return;
            }
            auto &keyEv = static_cast<fcitx::KeyEvent &>(event);
            if (!keyEv.isRelease() && keyEv.key().sym() == FcitxKey_Escape) {
                cancelActiveVoice("escape");
                keyEv.filterAndAccept();
            }
        }));

    eventWatchers_.push_back(instance_->watchEvent(
        fcitx::EventType::InputContextFocusIn,
        fcitx::EventWatcherPhase::Default, [this](fcitx::Event &event) {
            auto &icEvent = static_cast<fcitx::InputContextEvent &>(event);
            auto *ic = icEvent.inputContext();
            if (!ic || !backendClient_ || !backendClient_->isConnected()) {
                return;
            }
            backendClient_->sendNotification(
                "focus_in",
                makeFocusInFields(uuidToHex(ic->uuid()), ic->program()));
        }));

    eventWatchers_.push_back(instance_->watchEvent(
        fcitx::EventType::InputContextFocusOut,
        fcitx::EventWatcherPhase::Default, [this](fcitx::Event &event) {
            auto &icEvent = static_cast<fcitx::InputContextEvent &>(event);
            auto *ic = icEvent.inputContext();
            if (!ic || !backendClient_ || !backendClient_->isConnected()) {
                return;
            }
            backendClient_->sendNotification(
                "focus_out", makeCtxFields(uuidToHex(ic->uuid())));
        }));
}

void DoubaoEngine::activate(const fcitx::InputMethodEntry &,
                            fcitx::InputContextEvent &event) {
    auto *ic = event.inputContext();
    if (!ic) {
        return;
    }
    ic->statusArea().addAction(fcitx::StatusGroup::InputMethod, &modeAction_);
    ic->statusArea().addAction(fcitx::StatusGroup::InputMethod, &settingsAction_);
    updateActionTexts(ic);

    if (backendClient_ && backendClient_->isConnected()) {
        const std::string ctx = uuidToHex(ic->uuid());
        backendClient_->sendNotification("focus_in",
                                         makeFocusInFields(ctx, ic->program()));
        sendBackendRequest("get_input_state", makeCtxFields(ctx));
    }
}

void DoubaoEngine::deactivate(const fcitx::InputMethodEntry &entry,
                              fcitx::InputContextEvent &event) {
    reset(entry, event);
    auto *ic = event.inputContext();
    if (ic && backendClient_ && backendClient_->isConnected()) {
        backendClient_->sendNotification(
            "reset", makeResetFields(uuidToHex(ic->uuid()), "deactivate"));
    }
}

void DoubaoEngine::reset(const fcitx::InputMethodEntry &,
                         fcitx::InputContextEvent &event) {
    auto *ic = event.inputContext();
    if (!ic) {
        return;
    }
    auto *state = ic->propertyFor(&stateFactory_);
    if (state) {
        state->clearComposition();
        state->shiftPressedAlone = false;
    }
    if (!voiceActive_ && !voiceProcessing_) {
        ic->inputPanel().reset();
        ic->updatePreedit();
        ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
    }

    if (backendClient_ && backendClient_->isConnected()) {
        backendClient_->sendNotification(
            "reset", makeResetFields(uuidToHex(ic->uuid()), "client"));
    }
}

void DoubaoEngine::keyEvent(const fcitx::InputMethodEntry &,
                            fcitx::KeyEvent &keyEvent) {
    auto *ic = keyEvent.inputContext();
    if (!ic) {
        return;
    }

    // Never intercept password or sensitive fields.
    if (ic->capabilityFlags().testAny(
            fcitx::CapabilityFlag::PasswordOrSensitive)) {
        return;
    }

    // Escape cancels active voice session even when in EN mode.
    if ((voiceActive_ || voiceProcessing_) && !keyEvent.isRelease() &&
        keyEvent.key().sym() == FcitxKey_Escape) {
        cancelActiveVoice("escape");
        keyEvent.filterAndAccept();
        return;
    }

    auto *state = ic->propertyFor(&stateFactory_);
    if (!state) {
        return;
    }

    const fcitx::Key key = keyEvent.key();
    const fcitx::KeySym sym = key.sym();

    // Smooth Shift-tap CN/EN switching without breaking Shift+letter uppercase.
    if (isShiftKeySym(sym)) {
        if (!keyEvent.isRelease()) {
            const fcitx::KeyStates otherMods =
                keyEvent.rawKey().states() &
                fcitx::KeyStates{fcitx::KeyState::Ctrl, fcitx::KeyState::Alt,
                                 fcitx::KeyState::Super, fcitx::KeyState::Meta};
            if (!state->composing && otherMods == fcitx::KeyState::NoState) {
                state->shiftPressedAlone = true;
                state->shiftPressMs = steadyNowMs();
            } else {
                state->shiftPressedAlone = false;
            }
        } else {
            if (state->shiftPressedAlone && !state->composing &&
                (steadyNowMs() - state->shiftPressMs) <= kShiftTapMaxMs) {
                toggleCnEnMode(ic);
            }
            state->shiftPressedAlone = false;
        }
        return;
    }
    // Any other key press while Shift is down cancels standalone Shift-tap.
    if (!keyEvent.isRelease()) {
        state->shiftPressedAlone = false;
    }

    if (keyEvent.isRelease()) {
        return;
    }

    // Fail open if backend is disconnected so keyboard input never freezes.
    if (!backendClient_ || !backendClient_->isConnected()) {
        return;
    }

    // Standard Windows Doubao hotkeys when idle
    if (!state->composing) {
        const fcitx::KeyStates mods =
            keyEvent.rawKey().states() &
            fcitx::KeyStates{fcitx::KeyState::Ctrl, fcitx::KeyState::Alt,
                             fcitx::KeyState::Shift, fcitx::KeyState::Super};
        if (mods == (fcitx::KeyStates{fcitx::KeyState::Ctrl, fcitx::KeyState::Shift}) &&
            (sym == FcitxKey_F || sym == FcitxKey_f)) {
            toggleTraditionalMode(ic);
            keyEvent.filterAndAccept();
            return;
        }
        if (mods == fcitx::KeyState::Shift && sym == FcitxKey_space) {
            toggleFullshapeMode(ic);
            keyEvent.filterAndAccept();
            return;
        }
        if (mods == fcitx::KeyState::Ctrl && sym == FcitxKey_period) {
            toggleChPunctMode(ic);
            keyEvent.filterAndAccept();
            return;
        }
    }

    // Handle candidate selection, pagination, and Escape while composing.
    if (state->composing) {
        const bool inVMode =
            !state->preedit.empty() &&
            (state->preedit[0] == 'v' || state->preedit[0] == 'V');
        if (sym == FcitxKey_Escape) {
            state->clearComposition();
            ic->inputPanel().reset();
            ic->updatePreedit();
            ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
            backendClient_->sendNotification(
                "reset", makeResetFields(uuidToHex(ic->uuid()), "escape"));
            keyEvent.filterAndAccept();
            return;
        }
        if (!inVMode) {
            const int digitIdx = key.digitSelection();
            if (digitIdx >= 0 && digitIdx < state->candidateCount) {
                selectCandidate(ic, digitIdx);
                keyEvent.filterAndAccept();
                return;
            }
            if ((sym == FcitxKey_Page_Up || sym == FcitxKey_minus ||
                 sym == FcitxKey_comma || sym == FcitxKey_bracketleft) &&
                state->hasPrevPage) {
                requestPageChange(ic, false);
                keyEvent.filterAndAccept();
                return;
            }
            if ((sym == FcitxKey_Page_Down || sym == FcitxKey_equal ||
                 sym == FcitxKey_period || sym == FcitxKey_bracketright) &&
                state->hasNextPage) {
                requestPageChange(ic, true);
                keyEvent.filterAndAccept();
                return;
            }
        } else {
            if (sym == FcitxKey_Page_Up && state->hasPrevPage) {
                requestPageChange(ic, false);
                keyEvent.filterAndAccept();
                return;
            }
            if (sym == FcitxKey_Page_Down && state->hasNextPage) {
                requestPageChange(ic, true);
                keyEvent.filterAndAccept();
                return;
            }
        }
    }

    if (!shouldForwardKeyToBackend(keyEvent, *state)) {
        return;
    }

    const std::string utf8 = fcitx::Key::keySymToUTF8(sym);
    const std::uint64_t reqId = sendBackendRequest(
        "key_event",
        makeKeyEventFields(uuidToHex(ic->uuid()),
                           static_cast<std::uint32_t>(sym), key.code(),
                           extractWireKeyState(keyEvent), keyEvent.isRelease(),
                           ic->program(), utf8));
    if (reqId == 0) {
        return;
    }

    if (pendingKeys_.size() >= kMaxPendingKeys) {
        failOpenAllPendingKeys();
        return;
    }
    pendingKeys_.emplace(
        reqId, PendingKey{ic->watch(), keyEvent.rawKey(), keyEvent.isRelease(),
                          keyEvent.time(), steadyNowMs()});
    armPendingKeyWatchdog();
    keyEvent.filterAndAccept();
}

std::string DoubaoEngine::subMode(const fcitx::InputMethodEntry &,
                                  fcitx::InputContext &ic) {
    auto *state = ic.propertyFor(&stateFactory_);
    return (state && !state->cnMode) ? "英" : "中";
}

std::string DoubaoEngine::subModeIconImpl(const fcitx::InputMethodEntry &,
                                          fcitx::InputContext &) {
    return "fcitx-doubao";
}

std::string DoubaoEngine::subModeLabelImpl(const fcitx::InputMethodEntry &,
                                           fcitx::InputContext &) {
    // Keep empty so GNOME kimpanel displays the Doubao avatar as the main panel icon
    // instead of overriding it with text.
    return "";
}

void DoubaoEngine::selectCandidate(fcitx::InputContext *ic, int index) {
    if (!ic || !backendClient_ || !backendClient_->isConnected()) {
        return;
    }
    sendBackendRequest("select_candidate",
                       makeSelectCandidateFields(uuidToHex(ic->uuid()), index,
                                                 false));
}

void DoubaoEngine::requestPageChange(fcitx::InputContext *ic, bool next) {
    if (!ic || !backendClient_ || !backendClient_->isConnected()) {
        return;
    }
    sendBackendRequest(next ? "page_next" : "page_prev",
                       makeCtxFields(uuidToHex(ic->uuid())));
}

std::uint64_t DoubaoEngine::sendBackendRequest(const std::string &op,
                                               nlohmann::json fields) {
    if (!backendClient_ || !backendClient_->isConnected()) {
        return 0;
    }
    const std::uint64_t id = backendClient_->sendMessage(op, std::move(fields));
    if (id != 0) {
        if (pendingOps_.size() >= kMaxPendingOps) {
            pendingOps_.clear();
        }
        pendingOps_[id] = op;
    }
    return id;
}

void DoubaoEngine::showNotice(fcitx::InputContext *ic,
                              const std::string &message) {
    if (!ic) {
        ic = resolveTargetInputContext();
    }
    if (ic) {
        showInstanceNotice(instance_, ic, message);
    }
}

void DoubaoEngine::toggleCnEnMode(fcitx::InputContext *ic) {
    if (!ic) {
        ic = resolveTargetInputContext();
    }
    if (!ic) {
        return;
    }
    auto *state = ic->propertyFor(&stateFactory_);
    if (!state) {
        return;
    }
    state->cnMode = !state->cnMode;
    globalCnMode_ = state->cnMode;
    ic->updateProperty(&stateFactory_);
    updateActionTexts(ic);
    ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    showNotice(ic, state->cnMode ? "中" : "英");

    if (backendClient_ && backendClient_->isConnected()) {
        sendBackendRequest("set_input_state",
                           makeSetInputStateFields(uuidToHex(ic->uuid()),
                                                   InputStateType::IsChinese,
                                                   state->cnMode));
    }
}

void DoubaoEngine::toggleTraditionalMode(fcitx::InputContext *ic) {
    if (!ic) {
        ic = resolveTargetInputContext();
    }
    if (!ic) {
        return;
    }
    auto *state = ic->propertyFor(&stateFactory_);
    if (!state) {
        return;
    }
    state->traditional = !state->traditional;
    globalTraditional_ = state->traditional;
    ic->updateProperty(&stateFactory_);
    updateActionTexts(ic);
    ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    showNotice(ic, state->traditional ? "繁体中文" : "简体中文");

    if (backendClient_ && backendClient_->isConnected()) {
        sendBackendRequest(
            "set_input_state",
            makeSetInputStateFields(uuidToHex(ic->uuid()),
                                    InputStateType::IsTraditional,
                                    state->traditional));
    }
}

void DoubaoEngine::toggleFullshapeMode(fcitx::InputContext *ic) {
    if (!ic) {
        ic = resolveTargetInputContext();
    }
    if (!ic) {
        return;
    }
    auto *state = ic->propertyFor(&stateFactory_);
    if (!state) {
        return;
    }
    state->fullshape = !state->fullshape;
    globalFullshape_ = state->fullshape;
    ic->updateProperty(&stateFactory_);
    updateActionTexts(ic);
    ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    showNotice(ic, state->fullshape ? "全角" : "半角");

    if (backendClient_ && backendClient_->isConnected()) {
        sendBackendRequest(
            "set_input_state",
            makeSetInputStateFields(uuidToHex(ic->uuid()),
                                    InputStateType::IsFullshape,
                                    state->fullshape));
    }
}

void DoubaoEngine::toggleChPunctMode(fcitx::InputContext *ic) {
    if (!ic) {
        ic = resolveTargetInputContext();
    }
    if (!ic) {
        return;
    }
    auto *state = ic->propertyFor(&stateFactory_);
    if (!state) {
        return;
    }
    state->chPunct = !state->chPunct;
    globalChPunct_ = state->chPunct;
    ic->updateProperty(&stateFactory_);
    updateActionTexts(ic);
    ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    showNotice(ic, state->chPunct ? "中文标点" : "英文标点");

    if (backendClient_ && backendClient_->isConnected()) {
        sendBackendRequest(
            "set_input_state",
            makeSetInputStateFields(uuidToHex(ic->uuid()),
                                    InputStateType::IsChPunct,
                                    state->chPunct));
    }
}

void DoubaoEngine::triggerManualSync(fcitx::InputContext *ic) {
    if (!backendClient_ || !backendClient_->isConnected()) {
        showNotice(ic, "豆包后端未连接，无法同步词库");
        return;
    }
    sendBackendRequest("manual_sync");
    showNotice(ic, "☁️ 正在同步豆包词库…");
}

void DoubaoEngine::cancelActiveVoice(const std::string &reason) {
    const std::string sid = activeVoiceSession_;
    VoiceEvent ev;
    ev.op = "voice_cancel";
    ev.sessionId = sid;
    ev.reason = reason;
    std::string unused;
    handleVoiceEvent(ev, unused);

    if (backendClient_ && backendClient_->isConnected()) {
        sendBackendRequest("voice_cancel", makeVoiceCancelFields(sid, reason));
    }
}

void DoubaoEngine::updateActionTexts(fcitx::InputContext *ic) {
    bool cnMode = globalCnMode_;
    if (ic) {
        if (auto *state = ic->propertyFor(&stateFactory_)) {
            cnMode = state->cnMode;
        }
    }

    modeAction_.setShortText(cnMode ? "中 / 英（中文）" : "中 / 英（英文）");
    modeAction_.setIcon(cnMode ? "fcitx-doubao-cn" : "fcitx-doubao-en");

    if (ic) {
        modeAction_.update(ic);
        settingsAction_.update(ic);
    }
}

void DoubaoEngine::onBackendConnectionChanged(bool connected) {
    FCITX_INFO() << "fcitx5-doubao: backend connection "
                 << (connected ? "established" : "lost");
    if (connected) {
        status_.backendState = "ready";
        sendBackendRequest("ping", makePingFields("fcitx5-addon"));
        sendBackendRequest("get_status");
        if (auto *ic = resolveTargetInputContext()) {
            sendBackendRequest("get_input_state",
                               makeCtxFields(uuidToHex(ic->uuid())));
        }
    } else {
        status_.backendState = "disconnected";
        status_.syncState = "offline";
        failOpenAllPendingKeys();
        pendingOps_.clear();
    }
    if (auto *ic = resolveTargetInputContext()) {
        updateActionTexts(ic);
        ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    } else {
        updateActionTexts(nullptr);
    }
}

void DoubaoEngine::onBackendMessage(const IpcMessage &msg) {
    std::string originOp;
    if (msg.id != 0) {
        auto it = pendingOps_.find(msg.id);
        if (it != pendingOps_.end()) {
            originOp = it->second;
            pendingOps_.erase(it);
        }
    }

    const std::string &op = msg.op;

    if (op == "key_result" ||
        (op.empty() &&
         (originOp == "key_event" || originOp == "select_candidate" ||
          originOp == "page_prev" || originOp == "page_next"))) {
        applyKeyResult(parseKeyResult(msg.body), msg.id);
        return;
    }

    if (op == "input_state" || op == "mode_result" ||
        (op.empty() &&
         (originOp == "get_input_state" || originOp == "set_input_state"))) {
        applyInputState(parseInputState(msg.body));
        return;
    }

    if (op == "status_result" || (op.empty() && originOp == "get_status")) {
        applyStatusResult(parseBackendStatus(msg.body));
        return;
    }

    if (op == "sync_result" || originOp == "manual_sync") {
        const bool ok = msg.body.value("ok", true);
        const std::string notice =
            msg.body.value("message", ok ? std::string{"☁️ 豆包词库同步完成"}
                                         : std::string{"☁️ 豆包词库同步失败"});
        if (msg.body.contains("sync_state") &&
            msg.body["sync_state"].is_string()) {
            status_.syncState = msg.body["sync_state"].get<std::string>();
            if (auto *ic = resolveTargetInputContext()) {
                updateActionTexts(ic);
                ic->updateUserInterface(
                    fcitx::UserInterfaceComponent::StatusArea);
            }
        }
        showNotice(nullptr, notice);
        return;
    }

    if (isVoiceOp(op)) {
        std::string unused;
        handleVoiceEvent(parseVoiceEvent(op, msg.body), unused);
        return;
    }

    if (op == "pong" || op == "ack") {
        return;
    }

    if (op == "error") {
        FCITX_WARN() << "fcitx5-doubao: backend error: "
                     << msg.body.value("code", std::string{}) << " - "
                     << msg.body.value("message", std::string{});
        // If this error was for a pending key, fail open immediately.
        auto pendingIt = pendingKeys_.find(msg.id);
        if (pendingIt != pendingKeys_.end()) {
            if (auto *ic = pendingIt->second.ic.get()) {
                ic->forwardKey(pendingIt->second.rawKey,
                               pendingIt->second.isRelease,
                               pendingIt->second.time);
            }
            pendingKeys_.erase(pendingIt);
            if (pendingKeys_.empty()) {
                pendingKeyTimer_.reset();
            }
        }
    }
}

void DoubaoEngine::applyKeyResult(const KeyResult &result,
                                  std::uint64_t replyId) {
    fcitx::InputContext *ic = nullptr;
    auto pendingIt = pendingKeys_.find(replyId);
    if (pendingIt != pendingKeys_.end()) {
        ic = pendingIt->second.ic.get();
        if (!result.consumed && ic) {
            ic->forwardKey(pendingIt->second.rawKey,
                           pendingIt->second.isRelease,
                           pendingIt->second.time);
        }
        pendingKeys_.erase(pendingIt);
        if (pendingKeys_.empty()) {
            pendingKeyTimer_.reset();
        }
        if (!result.consumed && result.commit.empty() &&
            result.preedit.empty() && result.candidates.empty()) {
            if (result.isChinese.has_value() && ic) {
                InputStateSnapshot snap;
                snap.ctx = uuidToHex(ic->uuid());
                snap.isChinese = result.isChinese;
                applyInputState(snap);
            }
            return;
        }
    }

    if (!ic && !result.ctx.empty()) {
        ic = findInputContextById(result.ctx);
    }
    if (!ic) {
        ic = resolveTargetInputContext();
    }
    if (!ic) {
        return;
    }

    auto *state = ic->propertyFor(&stateFactory_);

    if (!result.commit.empty()) {
        ic->commitString(result.commit);
    }

    auto &panel = ic->inputPanel();
    panel.reset();

    const bool hasContent = !result.preedit.empty() ||
                            !result.candidates.empty() ||
                            !result.auxUp.empty() || !result.auxDown.empty();

    if (hasContent) {
        if (!result.preedit.empty()) {
            fcitx::Text preeditText(result.preedit,
                                    fcitx::TextFormatFlag::Underline);
            const int cursor = result.cursor >= 0
                                   ? result.cursor
                                   : static_cast<int>(result.preedit.size());
            preeditText.setCursor(cursor);
            if (ic->capabilityFlags().test(fcitx::CapabilityFlag::Preedit)) {
                panel.setClientPreedit(preeditText);
            } else {
                panel.setPreedit(preeditText);
            }
        }
        if (!result.auxUp.empty()) {
            panel.setAuxUp(fcitx::Text(result.auxUp));
        }
        if (!result.auxDown.empty()) {
            panel.setAuxDown(fcitx::Text(result.auxDown));
        }
        if (!result.candidates.empty()) {
            auto candList = std::make_unique<DoubaoCandidateList>(
                this, ic, result.candidates, result.selection, result.hasPrev,
                result.hasNext);
            panel.setCandidateList(std::move(candList));
        }
        if (state) {
            state->composing = true;
            state->preedit = result.preedit;
            state->candidateCount = static_cast<int>(result.candidates.size());
            state->hasPrevPage = result.hasPrev;
            state->hasNextPage = result.hasNext;
        }
    } else if (state) {
        state->clearComposition();
    }

    if (result.isChinese.has_value()) {
        globalCnMode_ = *result.isChinese;
        if (state && state->cnMode != *result.isChinese) {
            state->cnMode = *result.isChinese;
            ic->updateProperty(&stateFactory_);
        }
        updateActionTexts(ic);
        ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    }

    ic->updatePreedit();
    ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel);
}

void DoubaoEngine::applyInputState(const InputStateSnapshot &snapshot) {
    fcitx::InputContext *ic = nullptr;
    if (!snapshot.ctx.empty()) {
        ic = findInputContextById(snapshot.ctx);
    }
    if (!ic) {
        ic = resolveTargetInputContext();
    }

    if (snapshot.isChinese.has_value()) {
        globalCnMode_ = *snapshot.isChinese;
    }
    if (snapshot.isFullshape.has_value()) {
        globalFullshape_ = *snapshot.isFullshape;
    }
    if (snapshot.isTraditional.has_value()) {
        globalTraditional_ = *snapshot.isTraditional;
    }
    if (snapshot.isChPunct.has_value()) {
        globalChPunct_ = *snapshot.isChPunct;
    }

    if (ic) {
        if (auto *state = ic->propertyFor(&stateFactory_)) {
            if (snapshot.isChinese.has_value()) {
                state->cnMode = *snapshot.isChinese;
            }
            if (snapshot.isFullshape.has_value()) {
                state->fullshape = *snapshot.isFullshape;
            }
            if (snapshot.isTraditional.has_value()) {
                state->traditional = *snapshot.isTraditional;
            }
            if (snapshot.isChPunct.has_value()) {
                state->chPunct = *snapshot.isChPunct;
            }
            ic->updateProperty(&stateFactory_);
        }
        updateActionTexts(ic);
        ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
    } else {
        updateActionTexts(nullptr);
    }
}

void DoubaoEngine::applyStatusResult(const BackendStatus &status) {
    status_ = status;
    InputStateSnapshot snap;
    snap.isChinese = status.isChinese;
    snap.isFullshape = status.isFullshape;
    snap.isTraditional = status.isTraditional;
    snap.isChPunct = status.isChPunct;
    applyInputState(snap);
}

void DoubaoEngine::armPendingKeyWatchdog() {
    if (pendingKeyTimer_ || pendingKeys_.empty()) {
        return;
    }
    pendingKeyTimer_ = instance_->eventLoop().addTimeEvent(
        CLOCK_MONOTONIC,
        fcitx::now(CLOCK_MONOTONIC) + kKeyTimeoutMs * 1000ULL, 10000,
        [this](fcitx::EventSourceTime *, std::uint64_t) {
            pendingKeyTimer_.reset();
            onPendingKeyWatchdog();
            return true;
        });
}

void DoubaoEngine::onPendingKeyWatchdog() {
    if (pendingKeys_.empty()) {
        return;
    }
    const std::uint64_t nowMs = steadyNowMs();
    bool anyExpired = false;
    for (const auto &[id, pk] : pendingKeys_) {
        if (nowMs >= pk.sentAtMs && (nowMs - pk.sentAtMs) >= kKeyTimeoutMs) {
            anyExpired = true;
            break;
        }
    }
    if (anyExpired) {
        FCITX_WARN() << "fcitx5-doubao: backend key_event timed out (>"
                     << kKeyTimeoutMs
                     << "ms); failing open and scheduling reconnect";
        failOpenAllPendingKeys();
        if (backendClient_) {
            backendClient_->forceReconnect();
        }
        return;
    }
    armPendingKeyWatchdog();
}

void DoubaoEngine::failOpenAllPendingKeys() {
    pendingKeyTimer_.reset();
    if (pendingKeys_.empty()) {
        return;
    }
    std::vector<std::pair<std::uint64_t, PendingKey>> ordered(
        pendingKeys_.begin(), pendingKeys_.end());
    pendingKeys_.clear();
    std::sort(ordered.begin(), ordered.end(),
              [](const auto &a, const auto &b) { return a.first < b.first; });
    for (auto &[id, pk] : ordered) {
        if (auto *ic = pk.ic.get()) {
            ic->forwardKey(pk.rawKey, pk.isRelease, pk.time);
        }
    }
}

void DoubaoEngine::startClipboardWatcher() {
#ifdef DOUBAO_HAS_FCITX_CLIPBOARD
    // Lightweight in-process timer reading Fcitx5's native Wayland/X11 clipboard
    // cache (zero external wl-paste processes, zero extra Wayland surfaces, zero Dock bounce).
    clipboardTimer_ = instance_->eventLoop().addTimeEvent(
        CLOCK_MONOTONIC, fcitx::now(CLOCK_MONOTONIC) + 1500000ULL, 100000,
        [this](fcitx::EventSourceTime *src, std::uint64_t) {
            pollFcitxClipboard();
            src->setNextInterval(1500000ULL);
            src->setOneShot();
            return true;
        });
#endif
}

void DoubaoEngine::pollFcitxClipboard() {
#ifdef DOUBAO_HAS_FCITX_CLIPBOARD
    if (!backendClient_ || !backendClient_->isConnected()) {
        return;
    }
    auto *cbAddon = instance_->addonManager().addon("clipboard", false);
    if (!cbAddon) {
        return;
    }
    std::string text = cbAddon->call<fcitx::IClipboard::clipboard>(nullptr);
    if (text.empty()) {
        if (auto *ic = resolveTargetInputContext()) {
            text = cbAddon->call<fcitx::IClipboard::clipboard>(ic);
        }
    }
    if (text.empty() || text.size() > 32768 || text == lastClipboardText_) {
        return;
    }
    lastClipboardText_ = text;
    backendClient_->sendNotification(
        "clipboard_action",
        nlohmann::json{{"action", "add"}, {"text", std::move(text)}});
#endif
}

bool DoubaoEngine::handleVoiceEvent(const VoiceEvent &event,
                                    std::string &replyMessage) {
    auto *ic = voiceTargetIc_.get();
    if (!ic || !ic->hasFocus()) {
        ic = resolveTargetInputContext();
    }

    if (event.op == "voice_start") {
        voiceClearTimer_.reset();
        voiceActive_ = true;
        voiceProcessing_ = false;
        activeVoiceSession_ = event.sessionId;
        if (ic) {
            voiceTargetIc_ = ic->watch();
            auto &panel = ic->inputPanel();
            panel.reset();
            panel.setAuxUp(
                fcitx::Text("🎤 正在聆听（松开右Alt上屏，Esc取消）",
                            fcitx::TextFormatFlag::Bold));
            ic->updatePreedit();
            ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel,
                                    true);
            updateActionTexts(ic);
            ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
        }
        replyMessage = "voice_started";
        return true;
    }

    if (event.op == "voice_partial") {
        voiceClearTimer_.reset();
        if (ic) {
            auto &panel = ic->inputPanel();
            panel.setAuxUp(fcitx::Text("🎤 " + event.text));
            ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel,
                                    true);
        }
        replyMessage = "partial_updated";
        return true;
    }

    if (event.op == "voice_stop") {
        voiceActive_ = false;
        if (event.reason == "cancel") {
            voiceProcessing_ = false;
            activeVoiceSession_.clear();
            if (ic) {
                clearVoiceOverlay(ic);
                updateActionTexts(ic);
                ic->updateUserInterface(
                    fcitx::UserInterfaceComponent::StatusArea);
            }
            replyMessage = "voice_cancelled";
            return true;
        }
        voiceProcessing_ = true;
        if (ic) {
            ic->inputPanel().setAuxUp(
                fcitx::Text("✨ 豆包识别与整理中...",
                            fcitx::TextFormatFlag::Bold));
            ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel,
                                    true);
            scheduleVoiceClearTimer(kVoiceProcessingTimeoutMs);
            updateActionTexts(ic);
            ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
        }
        replyMessage = "voice_stopped";
        return true;
    }

    if (event.op == "voice_cancel" || event.op == "voice_done") {
        voiceClearTimer_.reset();
        voiceActive_ = false;
        voiceProcessing_ = false;
        activeVoiceSession_.clear();
        if (ic) {
            clearVoiceOverlay(ic);
            updateActionTexts(ic);
            ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
        }
        replyMessage =
            (event.op == "voice_cancel") ? "voice_cancelled" : "voice_done";
        return true;
    }

    if (event.op == "voice_commit") {
        voiceClearTimer_.reset();
        voiceActive_ = false;
        voiceProcessing_ = false;
        activeVoiceSession_.clear();
        if (!ic) {
            replyMessage = "no_focused_input_context";
            return false;
        }
        clearVoiceOverlay(ic);
        if (!event.text.empty()) {
            ic->commitString(event.text);
        }
        updateActionTexts(ic);
        ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
        replyMessage = "committed";
        return true;
    }

    if (event.op == "voice_error") {
        voiceActive_ = false;
        voiceProcessing_ = false;
        activeVoiceSession_.clear();
        if (ic) {
            const std::string msg =
                event.message.empty() ? event.code : event.message;
            ic->inputPanel().reset();
            ic->inputPanel().setAuxUp(fcitx::Text("🎤 语音错误: " + msg));
            ic->updatePreedit();
            ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel,
                                    true);
            scheduleVoiceClearTimer(kVoiceErrorDisplayMs);
            updateActionTexts(ic);
            ic->updateUserInterface(fcitx::UserInterfaceComponent::StatusArea);
        }
        replyMessage = "error_displayed";
        return true;
    }

    replyMessage = "unknown_voice_op";
    return false;
}

void DoubaoEngine::clearVoiceOverlay(fcitx::InputContext *ic) {
    if (!ic) {
        return;
    }
    ic->inputPanel().reset();
    ic->updatePreedit();
    ic->updateUserInterface(fcitx::UserInterfaceComponent::InputPanel, true);
}

void DoubaoEngine::scheduleVoiceClearTimer(std::uint64_t delayMs) {
    voiceClearTimer_ = instance_->eventLoop().addTimeEvent(
        CLOCK_MONOTONIC, fcitx::now(CLOCK_MONOTONIC) + delayMs * 1000ULL, 10000,
        [this](fcitx::EventSourceTime *, std::uint64_t) {
            voiceClearTimer_.reset();
            if (!voiceActive_) {
                voiceProcessing_ = false;
                activeVoiceSession_.clear();
                if (auto *ic = voiceTargetIc_.get()) {
                    clearVoiceOverlay(ic);
                    updateActionTexts(ic);
                    ic->updateUserInterface(
                        fcitx::UserInterfaceComponent::StatusArea);
                }
            }
            return true;
        });
}

fcitx::InputContext *DoubaoEngine::resolveTargetInputContext() {
    auto &icMgr = instance_->inputContextManager();
    if (auto *ic = icMgr.lastFocusedInputContext()) {
        return ic;
    }
    return icMgr.mostRecentInputContext();
}

fcitx::InputContext *DoubaoEngine::findInputContextById(
    const std::string &icId) {
    fcitx::ICUUID uuid{};
    if (!hexToUuid(icId, uuid)) {
        return nullptr;
    }
    return instance_->inputContextManager().findByUUID(uuid);
}

std::string DoubaoEngine::uuidToHex(const fcitx::ICUUID &uuid) {
    static constexpr char kHex[] = "0123456789abcdef";
    std::string out;
    out.reserve(uuid.size() * 2);
    for (std::uint8_t byte : uuid) {
        out.push_back(kHex[(byte >> 4) & 0x0f]);
        out.push_back(kHex[byte & 0x0f]);
    }
    return out;
}

bool DoubaoEngine::hexToUuid(const std::string &hex, fcitx::ICUUID &out) {
    if (hex.size() != out.size() * 2) {
        return false;
    }
    auto nibble = [](char c) -> int {
        if (c >= '0' && c <= '9') {
            return c - '0';
        }
        if (c >= 'a' && c <= 'f') {
            return 10 + (c - 'a');
        }
        if (c >= 'A' && c <= 'F') {
            return 10 + (c - 'A');
        }
        return -1;
    };
    for (std::size_t i = 0; i < out.size(); ++i) {
        int hi = nibble(hex[i * 2]);
        int lo = nibble(hex[i * 2 + 1]);
        if (hi < 0 || lo < 0) {
            return false;
        }
        out[i] = static_cast<std::uint8_t>((hi << 4) | lo);
    }
    return true;
}

} // namespace doubao

#ifdef FCITX_ADDON_FACTORY_V2_BACKWARDS
FCITX_ADDON_FACTORY_V2_BACKWARDS(doubao, doubao::DoubaoEngineFactory)
#else
FCITX_ADDON_FACTORY(doubao::DoubaoEngineFactory)
#endif
