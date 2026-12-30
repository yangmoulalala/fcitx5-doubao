# fcitx5-doubao Linux Frontend Architecture (Ubuntu 24.04 / GNOME Wayland / Fcitx5 5.1.25)

All platform findings below were empirically verified on the target host (`Ubuntu 24.04.5 LTS`, kernel `7.0.0-56-generic`, `XDG_CURRENT_DESKTOP=ubuntu:GNOME`, `XDG_SESSION_TYPE=wayland`, `Fcitx5 5.1.25`, `PipeWire 1.0.5`).

---

## 1. End-to-End Component Diagram

```text
  [Wayland / XWayland Apps]
            │ (text-input-v3 / IBus / Fcitx5 frontend)
            ▼
  ┌──────────────────────────────────────────────────────────┐
  │                 Fcitx5 5.1.25 Daemon                     │
  │  ┌────────────────────────────────────────────────────┐  │
  │  │          fcitx5-doubao Addon (libdoubao.so)        │  │
  │  │  • InputMethodEngineV2 (keyEvent / activate / UI)  │  │
  │  │  • StatusArea SimpleAction + Menu (登录/设置/语音)  │  │
  │  │  • IpcClient  ──(EventLoop::addIOEvent)────────────┼──┼──▶ backend.sock
  │  │  • VoiceServer ◀─(EventLoop::addIOEvent)───────────┼──┼──◀ addon.sock
  │  └────────────────────────────────────────────────────┘  │
  │                 │ InputPanel / StatusArea (DBus)         │
  └─────────────────┼────────────────────────────────────────┘
                    ▼
        [GNOME Shell kimpanel@kde.org]
        (Zero-focus-stealing cursor-anchored candidate & voice popup)

  [/dev/input/event* + libudev]          [PipeWire 1.0.5 DMIC]
            │ (KEY_RIGHTALT=100)                   │ (16kHz s16le mono)
            ▼                                      ▼
  ┌──────────────────────────────────────────────────────────┐
  │               doubao-voice-daemon (C++)                  │
  │  • Multi-keyboard epoll + libudev hotplug                │
  │  • Hold-debounce + AltGr chord cancellation              │
  │  • Pushes voice_start/stop to addon.sock & backend.sock  │
  └──────────────────────────────────────────────────────────┘
```

---

## 2. Fcitx5 5.1.25 C++ APIs & User-Space Addon Loading

### 2.1 Verified Compiler & Header Requirements
- Headers installed in `/usr/include/Fcitx5/{Core,Config,Utils,Module}`.
- CMake config installed in `/usr/lib/x86_64-linux-gnu/cmake/Fcitx5Core/` exporting target `Fcitx5::Core` (transitively linking `Fcitx5::Config` and `Fcitx5::Utils`).
- **Important finding**: Fcitx5 5.1.25 headers (`candidatelist.h`, `standardpaths.h`, `key.h`, `log.h`) use C++20 standard library headers (`<span>`, `<ranges>`, `<source_location>`), matching `Fcitx5CompilerSettings.cmake` (`CMAKE_CXX_STANDARD 20`). Addon compilation therefore requires `-std=c++20`.

### 2.2 Verified User-Space (Rootless) vs System Addon Loading
Empirically verified with `fcitx::StandardPaths::global()` and an isolated `fcitx::AddonManager` test against `libFcitx5Core.so.7`:

- `StandardPathsType::PkgData` search order (always includes user path first):
  1. `$HOME/.local/share/fcitx5`
  2. `/usr/local/share/fcitx5`
  3. `/usr/share/fcitx5`
- `StandardPathsType::Addon` default search list:
  - `/usr/lib/x86_64-linux-gnu/fcitx5` (`userDir` is empty by default).
- **Three verified loading mechanisms**:
  1. **Zero-root, zero-env user install (Recommended for dev & user installs)**:
     - Install `libdoubao.so` to `~/.local/lib/fcitx5/libdoubao.so`.
     - Install `~/.local/share/fcitx5/addon/doubao.conf` with an **absolute** `Library=` path (without `.so`):
       ```ini
       Library=/home/<user>/.local/lib/fcitx5/libdoubao
       ```
     - Install `~/.local/share/fcitx5/inputmethod/doubao.conf`.
     - Empirically verified: `SharedLibraryLoader` loads absolute `Library=` paths directly without root and without setting `FCITX_ADDON_DIRS`.
  2. **Env-var user install**:
     - Relative `Library=libdoubao` with `FCITX_ADDON_DIRS="$HOME/.local/lib/fcitx5:/usr/lib/x86_64-linux-gnu/fcitx5"`.
  3. **System-wide install (packaging / `.deb`)**:
     - `/usr/lib/x86_64-linux-gnu/fcitx5/libdoubao.so`
     - `/usr/share/fcitx5/addon/doubao.conf` (`Library=libdoubao`)
     - `/usr/share/fcitx5/inputmethod/doubao.conf`

### 2.3 Addon Runtime Design
- Inherits `fcitx::InputMethodEngineV2` and exports factory via `FCITX_ADDON_FACTORY_V2(doubao, DoubaoEngineFactory)`.
- Registers per-context state (`DoubaoState : public fcitx::InputContextProperty`) via `InputContextManager::registerProperty`.
- Status bar actions (`SimpleAction` + one-level `Menu`) registered in `UserInterfaceManager` and attached to `StatusGroup::InputMethod` on `activate()`:
  - **中/英切换** (`doubao-mode`): toggles CN/EN mode and updates `subModeLabelImpl`.
  - **豆包菜单** (`doubao-menu`):
    - **登录豆包账号** (`doubao-login`, dynamically shows `豆包账号: <username>` when logged in)
    - **豆包设置** (`doubao-settings`)
    - **语音输入 (右Alt)** (`doubao-voice`)
    - **状态指示** (`doubao-status`)
- Candidate rendering via `fcitx::CommonCandidateList` + `DoubaoCandidateWord : public fcitx::CandidateWord` (`select(InputContext *)` emits `select_candidate` over `backend.sock`).
- Non-blocking socket I/O via `Instance::eventLoop().addIOEvent(...)` and reconnect/heartbeat timers via `EventLoop::addTimeEvent(...)`.
- Voice commit path: `VoiceServer` listens on `$XDG_RUNTIME_DIR/fcitx5-doubao/addon.sock` inside Fcitx5's own event loop and calls `ic->commitString(text)` directly on `inputContextManager().lastFocusedInputContext()` (falling back to `mostRecentInputContext()`). No clipboard writes and no DBus round-trips are required.

---

## 3. GNOME Wayland Non-Focus-Stealing Voice Capsule Strategy

### 3.1 Verified Wayland Compositor Capabilities
Direct `libwayland-client` global enumeration against `WAYLAND_DISPLAY=wayland-0` (GNOME Mutter) returned **27 globals**:
- Present: `wl_compositor (v6)`, `wl_seat (v8)`, `wl_output (v4)`, `xdg_wm_base (v6)`, `gtk_shell1 (v5)`, `zwp_text_input_manager_v3 (v1)`, `xdg_activation_v1 (v1)`, `wp_fractional_scale_manager_v1 (v1)`, etc.
- **Absent**: `zwlr_layer_shell_v1` (GNOME Mutter does not implement layer-shell), `zwp_input_method_v2` (not exposed to unprivileged clients).
- Host GNOME Shell extensions enabled: `kimpanel@kde.org`, `ubuntu-appindicators@ubuntu.com`.
- Active Fcitx5 InputContexts (verified via `fcitx5-diagnose` / `DebugInfo`): all Wayland/XWayland clients (Chrome, Antigravity, Terminator, Nautilus, QQ, Wine) connect with `Preedit | FormattedPreedit` (`cap: 0x12 / 0x52 / 0x100052`) and do **not** set `ClientSideInputPanel`, so Fcitx5 renders `InputPanel` via `kimpanel@kde.org`.

### 3.2 UI Strategy Comparison

| Option | Focus Stealing on GNOME Wayland | Cursor Anchoring | Protocol Dependency | Verdict |
| :--- | :--- | :--- | :--- | :--- |
| **(A) Fcitx5 `InputPanel` (`auxUp` + `preedit`) via `kimpanel@kde.org`** | **None (0%)** — rendered by `gnome-shell` itself | **Exact text caret** across Wayland & XWayland | Built into Fcitx5 + already-enabled `kimpanel@kde.org` | **PRIMARY (Implemented)** |
| **(B) Standalone GTK4 `GtkWindow` (`xdg_toplevel`)** | **High risk** — Mutter activates new toplevels even with `set_can_focus(false)`; cannot position window without layer-shell | Impossible (Wayland forbids client positioning) | `xdg_wm_base` only (no `zwlr_layer_shell_v1`) | **Rejected for primary capsule** |
| **(C) Transient `libnotify` (`Notify 0.7`)** | **None** | Top-center notification banner (not cursor) | `org.freedesktop.Notifications` | **Secondary fallback for error alerts when no IC is focused** |

**Conclusion**: Rendering live voice listening status (`🎤 豆包语音聆听中…`), streaming partial ASR (`🎤 <partial text>`), and brief error notices directly through Fcitx5's `InputPanel::setAuxUp()` is the cleanest, zero-focus-stealing solution on GNOME Wayland.

---

## 4. Right Alt `evdev` Listener & PipeWire Audio Verification

### 4.1 Input Devices (`/dev/input/event*`)
- Current user is in the `input` group (`gid=995`), allowing read-only access to `/dev/input/event*` without root.
- Host scan empirically discovered **two** devices advertising `EV_KEY` + `KEY_RIGHTALT` (code `100`):
  - `/dev/input/event3`: `AT Translated Set 2 keyboard` (`phys='isa0060/serio0/input0'`)
  - `/dev/input/event6`: `Logitech G304` (`phys='usb-0000:00:14.0-3/input2:1'`, programmable macro keyboard interface)
- `doubao-voice-daemon` therefore:
  1. Opens **all** devices advertising `EV_KEY` + `KEY_RIGHTALT` in read-only non-blocking mode (never uses `EVIOCGRAB`, so normal desktop input is untouched).
  2. Watches `libudev` netlink `input` events in the same `epoll` loop for automatic USB/Bluetooth keyboard hotplug and unplug cleanup.
  3. Uses a configurable hold threshold (`--hold-ms 120`, default `120 ms`) plus chord cancellation: if any non-`KEY_RIGHTALT` key is pressed before the hold timer fires (e.g., `RightAlt + key` AltGr combo), voice capture is suppressed.
  4. Tracks pressed state per device fd so hotplug or simultaneous devices never leave a stuck active session, and enforces a max session duration guard (`--max-ms 60000`).

### 4.2 PipeWire Audio Capture
- Verified host audio stack: `PipeWire 1.0.5` + `WirePlumber` (`pipewire-0`).
- Default audio source (`@DEFAULT_AUDIO_SOURCE@`):
  - Node `60`: `Alder Lake PCH-P High Definition Audio Controller Digital Microphone` (`alsa_input.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__hw_sofhdadsp_6__source`, ALSA `sof-hda-dsp` device 6 DMIC, volume `0.58`).
  - Alternate source: Node `59` (`Headphones Stereo Microphone`).
- Verified raw capture command:
  ```bash
  pw-record --rate=16000 --channels=1 --format=s16 -
  ```
  Captured `6768` bytes of 16 kHz mono signed 16-bit LE PCM in ~210 ms (`32000 B/s` nominal).
- Note: `wpctl`, `pw-record`, `arecord`, and dev libraries `libpipewire-0.3` / `libpulse-simple` / `alsa` are installed (`pactl` is not installed). Both `pw-record` streaming and native `libpipewire-0.3` capture are viable; `voice-daemon` passes `sample_rate=16000, channels=1, format=s16le` in `voice_start`.
