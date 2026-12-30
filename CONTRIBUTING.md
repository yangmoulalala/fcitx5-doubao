# Contributing to fcitx5-doubao

Thank you for helping improve Doubao Input Method on Linux!

## Repository Layout

- `src/fcitx5-addon/` — C++20 Fcitx5 5.1+ InputMethodEngineV2 frontend (`libdoubao.so`)
- `src/voice-daemon/` — C++20 `evdev` + `libudev` global Right-Alt voice monitor (`doubao-voice-daemon`)
- `src/wine-bridge/` — MinGW-w64 x86_64 Windows IPC bridge (`doubao-wine-bridge.exe`)
- `src/backend-service/` — Python asyncio supervisor, V-mode, phrases, clipboard, shortcuts, and GitHub updater
- `src/ui/` — GTK4 + libadwaita 1.5 Settings Studio, Quick-Assist popup, and WebKitGTK 6.0 official login window
- `themes/` — Authentic Doubao Light & Dark Fcitx5 vector candidate themes
- `scripts/` — Installer (`install.sh`), uninstaller (`uninstall.sh`), and Inno Setup 6.7.0 extractor
- `tests/` — Automated IPC end-to-end harness & headless UI render tests

## Development & Verification

```bash
cmake -S . -B build -G Ninja
cmake --build build
ctest --test-dir build --output-on-failure
python3 -m py_compile src/backend-service/*.py src/ui/*.py
bash -n scripts/install.sh scripts/uninstall.sh
```

## Rules

- Do not commit proprietary ByteDance binaries, Wine prefixes, cookies, or personal user data.
- Keep all IPC sockets user-private (`0600` / `0700`) with `SO_PEERCRED` same-UID checks.
- Test changes under both Wayland (GNOME) and headless `xvfb-run` before opening a PR.
