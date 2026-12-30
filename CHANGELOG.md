# Changelog

All notable changes to `fcitx5-doubao` will be documented in this file.

## [1.1.0] - 2026-12-30

### Added
- **Prebuilt Distribution Packaging**:
  - Added `scripts/build_deb.sh` to build clean Ubuntu 24.04 `.deb` packages (`fcitx5-doubao_<ver>_ubuntu24.04_amd64.deb`) with full runtime dependencies and zero proprietary ByteDance binaries.
  - Published universal prebuilt `doubao-wine-bridge.exe` in GitHub Releases and upgraded `scripts/install.sh` (`--no-extract`, `--bridge-exe`, automatic prebuilt download fallback) so source builds no longer require `mingw-w64`.
  - Added Arch Linux / AUR recipe in `packaging/arch/PKGBUILD`.
- **First-Run Guided Core Setup Wizard (`fcitx5-doubao-ui --setup`)**:
  - Backend now enters a clean `setup_required` standby mode on fresh `.deb`/AUR installations until the official Doubao Windows core is provisioned.
  - Added GTK4 / libadwaita Setup Wizard supporting one-click download from ByteDance's official API (`shurufa.doubao.com/api/v1/app/download_url?platform=windows`) with live progress bar, or local `.exe` import.
- **Dual-Track Independent Updates & Lossless Core Rollback**:
  - Added `compat.json` compatibility matrix and a pure-Python PE32/PE32+ export table ABI verifier (`doubaoime-rpc-new.dll` & `DoubaoIme.Settings.NativeRuntime.dll`).
  - Split "关于与更新" into two independent tracks: Adapter Layer updates (GitHub Releases `.deb` / prebuilt bridge / Git) that never touch user data or `wineprefix`, and Official Doubao Core version management with multi-version retention and 1-click rollback (`core_info`, `core_check`, `core_install`, `core_install_status`, `core_switch`).

## [1.0.0] - 2026-12-30

### Added
- **Fcitx5 Native C++20 Addon (`libdoubao.so`)**: compatible with Fcitx5 5.1.7+, cursor-following candidate list, Doubao avatar tray icon with minimal CN/EN + Settings menu, native Fcitx5 `clipboard` module integration, and fail-open watchdog.
- **Headless Wine Core Bridge (`doubao-wine-bridge.exe` + `doubao_backend.py`)**: drives official `ImeService.exe`, `doubaoime-rpc-new.dll`, `audioeffect-mt.dll` (SAMICore), and `DoubaoIme.Settings.NativeRuntime.dll` inside an isolated private Xvfb sandbox.
- **Hands-Free & Push-to-Talk Voice (`doubao-voice-daemon`)**: Right Alt hold (≥150ms) and double-tap (≤360ms) continuous mode, Esc cancel, PipeWire microphone selection, 60fps Cairo live waveform meter, and built-in Settings voice tryout.
- **V-Mode Super Input**: safe calculator (`v12+34`), Chinese uppercase & RMB currency (`v128.5`), multi-format dates/times (`vrq`/`vsj`/`vxq`), symbol picker (`vfh`/`vjt`/`vsx`/`vxh`), and Left/Right/Up/Down/Tab candidate navigation.
- **Productivity Suite**: Custom Common Phrases (with trigger-code injection & JSON import/export), Clipboard History (`0600` private storage), async official Doubao AI Smart Text Organize, and customizable GNOME global quick-assist shortcuts (`Ctrl+Alt+V` / `Ctrl+Alt+P` / `Ctrl+Alt+O`).
- **Modern GTK4 / libadwaita Settings Studio (9 Pages)** + **Doubao Light & Dark Fcitx5 Vector Themes** + **Native WebKitGTK 6.0 Official Account Login & Cloud Sync**.
- **Version Checker & Auto-Updater (`doubao_updater.py`)**: GitHub Releases API check, Git / Release tarball one-click self-update, and Doubao core version tracking.
- **GitHub CI & Release Workflows**: automated build/test CI and tagged release workflow on Ubuntu 24.04.
