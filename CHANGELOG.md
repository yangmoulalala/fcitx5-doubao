# Changelog

All notable changes to `fcitx5-doubao` will be documented in this file.

## [1.0.0] - 2026-12-30

### Added
- **Fcitx5 Native C++20 Addon (`libdoubao.so`)**: cursor-following candidate list, Doubao avatar main indicator, minimal CN/EN + Settings tray menu, zero-popup native Fcitx5 `clipboard` module integration, inode-safe `addon.sock` restart handling, and fail-open watchdog.
- **Headless Wine 11.0 Core Bridge (`doubao-wine-bridge.exe` + `doubao_backend.py`)**: drives official `ImeService.exe`, `doubaoime-rpc-new.dll`, `audioeffect-mt.dll` (SAMICore), and `DoubaoIme.Settings.NativeRuntime.dll` inside an isolated private Xvfb sandbox.
- **Hands-Free & Push-to-Talk Voice (`doubao-voice-daemon`)**: Right Alt hold (≥150ms) and double-tap (≤360ms) continuous mode, Esc cancel, PipeWire microphone selection, 60fps Cairo live waveform meter, and built-in Settings voice tryout.
- **V-Mode Super Input**: safe calculator (`v12+34`), Chinese uppercase & RMB currency (`v128.5`), multi-format dates/times (`vrq`/`vsj`/`vxq`), symbol picker (`vfh`/`vjt`/`vsx`/`vxh`), and Left/Right/Up/Down/Tab candidate navigation.
- **Productivity Suite**: Custom Common Phrases (with trigger-code injection & JSON import/export), Clipboard History (`0600` private storage, zero Dock bounce), official async Doubao AI Smart Text Organize, and customizable GNOME global quick-assist shortcuts (`Ctrl+Alt+V` / `Ctrl+Alt+P` / `Ctrl+Alt+O`).
- **Modern libadwaita 1.5 Settings Studio (9 Pages)** + **Doubao Light & Dark Fcitx5 Vector Themes** + **Native WebKitGTK 6.0 Official Account Login & Cloud Sync**.
- **Version Checker & Auto-Updater (`doubao_updater.py`)**: GitHub Releases API check, Git fast-forward / Release tarball one-click self-update, and official Doubao core version tracking.
- **GitHub CI & Release Workflows**: automated build/test CI and tagged release workflow.
