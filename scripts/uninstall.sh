#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${HOME}/.local/share/fcitx5-doubao"
USER_BIN_DIR="${HOME}/.local/bin"
USER_FCITX_LIB_DIR="${HOME}/.local/lib/fcitx5"
USER_FCITX_ADDON_DIR="${HOME}/.local/share/fcitx5/addon"
USER_FCITX_IM_DIR="${HOME}/.local/share/fcitx5/inputmethod"
USER_FCITX_THEMES_DIR="${HOME}/.local/share/fcitx5/themes"
USER_ICONS_DIR="${HOME}/.local/share/icons/hicolor/128x128/apps"
USER_SCALABLE_ICONS_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
USER_APPS_DIR="${HOME}/.local/share/applications"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"

PURGE=0

usage() {
    cat <<EOF
Usage: $0 [--purge]
  --purge   Also delete ${DATA_DIR} (Wine prefix, extracted files, and local account/dictionary state)
  -h, --help Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --purge)
            PURGE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

echo "[uninstall] Stopping & disabling systemd --user services ..."
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now fcitx5-doubao-voice.service fcitx5-doubao-backend.service 2>/dev/null || true
fi

rm -f \
    "${SYSTEMD_USER_DIR}/fcitx5-doubao-voice.service" \
    "${SYSTEMD_USER_DIR}/fcitx5-doubao-backend.service"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload || true
fi

echo "[uninstall] Removing user-space Fcitx5 addon and launchers ..."
rm -f \
    "${USER_FCITX_LIB_DIR}/libdoubao.so" \
    "${USER_FCITX_ADDON_DIR}/doubao.conf" \
    "${USER_FCITX_IM_DIR}/doubao.conf" \
    "${USER_ICONS_DIR}/fcitx-doubao.png" \
    "${USER_ICONS_DIR}/fcitx-doubao-cn.png" \
    "${USER_ICONS_DIR}/fcitx-doubao-en.png" \
    "${USER_SCALABLE_ICONS_DIR}/fcitx-doubao-cn.svg" \
    "${USER_SCALABLE_ICONS_DIR}/fcitx-doubao-en.svg" \
    "${USER_APPS_DIR}/fcitx5-doubao-settings.desktop" \
    "${USER_APPS_DIR}/fcitx5-doubao-assist.desktop" \
    "${USER_APPS_DIR}/fcitx5-doubao-ai.desktop" \
    "${USER_BIN_DIR}/fcitx5-doubao-backend" \
    "${USER_BIN_DIR}/fcitx5-doubao-voice" \
    "${USER_BIN_DIR}/fcitx5-doubao-ui"
rm -rf \
    "${USER_FCITX_THEMES_DIR}/doubao-light" \
    "${USER_FCITX_THEMES_DIR}/doubao-dark" \
    "${HOME}/.local/share/gnome-shell/extensions/doubao-cursor-anchor@fcitx5-doubao.local"

if [[ "${PURGE}" -eq 1 ]]; then
    echo "[uninstall] Purging ${DATA_DIR} ..."
    rm -rf "${DATA_DIR}"
else
    rm -rf "${DATA_DIR}/bin" "${DATA_DIR}/app"
    echo "[uninstall] Preserved ${DATA_DIR}/wineprefix (pass --purge to remove)."
fi

echo "[uninstall] Done. Note: ~/.config/fcitx5/profile was not modified; restart fcitx5 if desired."
