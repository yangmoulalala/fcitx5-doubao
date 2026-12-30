#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="${ROOT_DIR}/build"

DATA_DIR="${HOME}/.local/share/fcitx5-doubao"
WINEPREFIX_DIR="${DATA_DIR}/wineprefix"
APP_SRC_DIR="${DATA_DIR}/app"
USER_BIN_DIR="${HOME}/.local/bin"
USER_FCITX_LIB_DIR="${HOME}/.local/lib/fcitx5"
USER_FCITX_ADDON_DIR="${HOME}/.local/share/fcitx5/addon"
USER_FCITX_IM_DIR="${HOME}/.local/share/fcitx5/inputmethod"
USER_FCITX_THEMES_DIR="${HOME}/.local/share/fcitx5/themes"
USER_ICONS_DIR="${HOME}/.local/share/icons/hicolor/128x128/apps"
USER_SCALABLE_ICONS_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
USER_APPS_DIR="${HOME}/.local/share/applications"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"

INSTALLER_PATH=""
BRIDGE_EXE_OVERRIDE=""
FORCE_EXTRACT=0
NO_EXTRACT=0
SKIP_WEBVIEW2=0
DO_ENABLE=0
GITHUB_REPO="${FCITX5_DOUBAO_GITHUB_REPO:-yangmoulalala/fcitx5-doubao}"

usage() {
    cat <<EOF
Usage: $0 [options]
  --installer <path>    Path to DoubaoIME_Installer_*.exe (auto-detected in ~/Downloads if omitted)
  --bridge-exe <path>   Use an existing prebuilt doubao-wine-bridge.exe (no mingw-w64 required)
  --force-extract       Re-extract installer into ${WINEPREFIX_DIR} even if already deployed
  --no-extract          Skip Wine prefix extraction (adapter-only update or first-run GUI setup)
  --skip-webview2       Skip extracting bundled WebView2Runtime (~332 MiB)
  --enable              Enable & start systemd --user services, back up & add 'doubao' to ~/.config/fcitx5/profile, and reload fcitx5
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --installer)
            INSTALLER_PATH="$2"
            shift 2
            ;;
        --bridge-exe)
            BRIDGE_EXE_OVERRIDE="$2"
            shift 2
            ;;
        --force-extract)
            FORCE_EXTRACT=1
            shift
            ;;
        --no-extract)
            NO_EXTRACT=1
            shift
            ;;
        --skip-webview2)
            SKIP_WEBVIEW2=1
            shift
            ;;
        --enable)
            DO_ENABLE=1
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

echo "[install] 1/5 Building native CMake targets (libdoubao.so, doubao-voice-daemon, callfilter.so) ..."
cmake -S "${ROOT_DIR}" -B "${BUILD_DIR}" -G Ninja
cmake --build "${BUILD_DIR}"

# Resolve Windows bridge EXE: explicit override -> local MinGW build -> GitHub Release prebuilt download.
BRIDGE_SRC="${ROOT_DIR}/src/wine-bridge/doubao_wine_bridge.c"
BRIDGE_BIN="${BUILD_DIR}/doubao-wine-bridge.exe"
if [[ -n "${BRIDGE_EXE_OVERRIDE}" && -f "${BRIDGE_EXE_OVERRIDE}" ]]; then
    BRIDGE_BIN="${BRIDGE_EXE_OVERRIDE}"
elif [[ -f "${BRIDGE_SRC}" && ( ! -f "${BRIDGE_BIN}" || "${BRIDGE_SRC}" -nt "${BRIDGE_BIN}" ) ]]; then
    if command -v x86_64-w64-mingw32-gcc >/dev/null 2>&1; then
        echo "[install] Building doubao-wine-bridge.exe via x86_64-w64-mingw32-gcc ..."
        x86_64-w64-mingw32-gcc -O2 -Wall "${BRIDGE_SRC}" -o "${BRIDGE_BIN}" -lole32 -luuid
    elif [[ -f "${DATA_DIR}/bin/doubao-wine-bridge.exe" ]]; then
        echo "[install] mingw-w64 not found; reusing installed ${DATA_DIR}/bin/doubao-wine-bridge.exe"
        BRIDGE_BIN="${DATA_DIR}/bin/doubao-wine-bridge.exe"
    else
        PREBUILT_URL="https://github.com/${GITHUB_REPO}/releases/latest/download/doubao-wine-bridge.exe"
        echo "[install] mingw-w64 not found; downloading prebuilt doubao-wine-bridge.exe from ${PREBUILT_URL} ..."
        if command -v curl >/dev/null 2>&1 && curl -fsSL "${PREBUILT_URL}" -o "${BRIDGE_BIN}"; then
            echo "[install] Downloaded prebuilt doubao-wine-bridge.exe"
        else
            echo "[install] Warning: could not build or download doubao-wine-bridge.exe; install gcc-mingw-w64-x86-64 or pass --bridge-exe" >&2
        fi
    fi
fi

echo "[install] 2/5 Provisioning Doubao IME Wine prefix (${WINEPREFIX_DIR}) ..."
MARKER_FILE="${WINEPREFIX_DIR}/.fcitx5-doubao-installed.json"
if [[ "${NO_EXTRACT}" -eq 1 ]]; then
    echo "[install] Skipping Wine prefix extraction (--no-extract); existing core & account data preserved."
elif [[ "${FORCE_EXTRACT}" -eq 1 || ! -f "${MARKER_FILE}" ]]; then
    if [[ -z "${INSTALLER_PATH}" ]]; then
        for cand in "${HOME}/Downloads"/DoubaoIME_Installer_*.exe; do
            if [[ -f "${cand}" ]]; then
                INSTALLER_PATH="${cand}"
                break
            fi
        done
    fi
    if [[ -z "${INSTALLER_PATH}" || ! -f "${INSTALLER_PATH}" ]]; then
        echo "[install] Note: Doubao Windows installer not found in ~/Downloads."
        echo "[install] Continuing adapter install — open '豆包设置' (fcitx5-doubao-ui --setup) to auto-download or import it!"
    else
        EXTRACT_ARGS=(
            --installer "${INSTALLER_PATH}"
            --dest "${WINEPREFIX_DIR}"
            --callfilter "${BUILD_DIR}/callfilter.so"
        )
        if [[ "${SKIP_WEBVIEW2}" -eq 1 ]]; then
            EXTRACT_ARGS+=(--skip-webview2)
        fi
        python3 "${ROOT_DIR}/scripts/extract_doubao_installer.py" "${EXTRACT_ARGS[@]}"
    fi
else
    echo "[install] Already deployed (${MARKER_FILE}); skipping extraction (use --force-extract to overwrite)."
fi

PKG_VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION" 2>/dev/null || echo '1.1.0')"
echo "[install] 3/5 Installing Fcitx5 addon into user-space (~/.local) ..."
mkdir -p "${USER_FCITX_LIB_DIR}" "${USER_FCITX_ADDON_DIR}" "${USER_FCITX_IM_DIR}"
install -m 0755 "${BUILD_DIR}/src/fcitx5-addon/libdoubao.so" "${USER_FCITX_LIB_DIR}/libdoubao.so"

# Verified rootless Fcitx5 5.1+ loading: absolute Library= path (no root, no FCITX_ADDON_DIRS needed).
sed "s|@PROJECT_VERSION@|${PKG_VERSION}|g; s|@DOUBAO_ADDON_LIBRARY@|${USER_FCITX_LIB_DIR}/libdoubao|g" \
    "${ROOT_DIR}/src/fcitx5-addon/doubao.conf.in" \
    > "${USER_FCITX_ADDON_DIR}/doubao.conf"
install -m 0644 "${ROOT_DIR}/src/fcitx5-addon/doubao-im.conf" "${USER_FCITX_IM_DIR}/doubao.conf"

# Install authentic Doubao Light & Dark Fcitx5 candidate themes
if [[ -d "${ROOT_DIR}/themes" ]]; then
    mkdir -p "${USER_FCITX_THEMES_DIR}"
    for tdir in doubao-light doubao-dark; do
        if [[ -d "${ROOT_DIR}/themes/${tdir}" ]]; then
            rm -rf "${USER_FCITX_THEMES_DIR}/${tdir}"
            cp -a "${ROOT_DIR}/themes/${tdir}" "${USER_FCITX_THEMES_DIR}/${tdir}"
        fi
    done
fi

# Install official Doubao icon, CN/EN status icons & desktop entries
mkdir -p "${USER_ICONS_DIR}" "${USER_SCALABLE_ICONS_DIR}" "${USER_APPS_DIR}"
for png in fcitx-doubao.png fcitx-doubao-cn.png fcitx-doubao-en.png; do
    if [[ -f "${ROOT_DIR}/assets/${png}" ]]; then
        install -m 0644 "${ROOT_DIR}/assets/${png}" "${USER_ICONS_DIR}/${png}"
    fi
done
for svg in fcitx-doubao-cn.svg fcitx-doubao-en.svg; do
    if [[ -f "${ROOT_DIR}/assets/${svg}" ]]; then
        install -m 0644 "${ROOT_DIR}/assets/${svg}" "${USER_SCALABLE_ICONS_DIR}/${svg}"
    fi
done
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" 2>/dev/null || true
fi

# Install optional GNOME Shell cursor-anchor extension so the clipboard popup opens
# right next to the live mouse cursor on every Wayland & XWayland window.
GNOME_EXT_UUID="doubao-cursor-anchor@fcitx5-doubao.local"
GNOME_EXT_SRC="${ROOT_DIR}/gnome-extension/${GNOME_EXT_UUID}"
GNOME_EXT_DST="${HOME}/.local/share/gnome-shell/extensions/${GNOME_EXT_UUID}"
if [[ -d "${GNOME_EXT_SRC}" ]] && command -v gnome-shell >/dev/null 2>&1; then
    mkdir -p "${GNOME_EXT_DST}"
    cp -a "${GNOME_EXT_SRC}/." "${GNOME_EXT_DST}/"
    if command -v gsettings >/dev/null 2>&1; then
        python3 - "${GNOME_EXT_UUID}" <<'PYEOF'
import re, subprocess, sys
uuid = sys.argv[1]
r = subprocess.run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"], capture_output=True, text=True)
if r.returncode != 0:
    sys.exit(0)
cur = re.findall(r"'([^']+)'", r.stdout)
if uuid not in cur:
    cur.append(uuid)
    arr = "[" + ", ".join(f"'{x}'" for x in cur) + "]"
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", arr], check=False)
PYEOF
    fi
fi
# Install ONLY a single clean "豆包设置" desktop entry (remove any legacy extra launchers)
rm -f \
    "${USER_APPS_DIR}/fcitx5-doubao-login.desktop" \
    "${USER_APPS_DIR}/fcitx5-doubao-assist.desktop" \
    "${USER_APPS_DIR}/fcitx5-doubao-ai.desktop"
cat > "${USER_APPS_DIR}/fcitx5-doubao-settings.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=豆包设置
GenericName=Doubao Input Method Settings
Comment=豆包输入法设置中心（账号云同步、语音输入、键盘方案、常用短语、剪贴板与 AI 文字整理）
Exec=${USER_BIN_DIR}/fcitx5-doubao-ui --settings
Icon=fcitx-doubao
Terminal=false
Categories=Settings;Utility;
Keywords=doubao;ime;fcitx5;voice;pinyin;
EOF

echo "[install] 4/5 Installing binaries, runtime payload, and launchers (~/.local/bin) ..."
mkdir -p "${USER_BIN_DIR}" "${DATA_DIR}/bin" "${DATA_DIR}/scripts" "${APP_SRC_DIR}"
install -m 0755 "${BUILD_DIR}/src/voice-daemon/doubao-voice-daemon" "${USER_BIN_DIR}/fcitx5-doubao-voice"
if [[ -f "${BUILD_DIR}/callfilter.so" ]]; then
    install -m 0755 "${BUILD_DIR}/callfilter.so" "${DATA_DIR}/bin/callfilter.so"
fi
if [[ -f "${BRIDGE_BIN}" && "${BRIDGE_BIN}" != "${DATA_DIR}/bin/doubao-wine-bridge.exe" ]]; then
    install -m 0755 "${BRIDGE_BIN}" "${DATA_DIR}/bin/doubao-wine-bridge.exe"
fi
install -m 0755 "${ROOT_DIR}/scripts/extract_doubao_installer.py" "${DATA_DIR}/scripts/extract_doubao_installer.py"
if [[ -f "${ROOT_DIR}/compat.json" ]]; then
    install -m 0644 "${ROOT_DIR}/compat.json" "${APP_SRC_DIR}/compat.json"
fi

if [[ -d "${ROOT_DIR}/src/backend-service" ]]; then
    rm -rf "${APP_SRC_DIR}/backend-service"
    cp -a "${ROOT_DIR}/src/backend-service" "${APP_SRC_DIR}/backend-service"
    if [[ -f "${ROOT_DIR}/VERSION" ]]; then
        install -m 0644 "${ROOT_DIR}/VERSION" "${APP_SRC_DIR}/backend-service/VERSION"
    fi
fi
if [[ -d "${ROOT_DIR}/src/ui" ]]; then
    rm -rf "${APP_SRC_DIR}/ui"
    cp -a "${ROOT_DIR}/src/ui" "${APP_SRC_DIR}/ui"
fi

cat > "${USER_BIN_DIR}/fcitx5-doubao-backend" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export FCITX5_DOUBAO_WINEPREFIX="\${FCITX5_DOUBAO_WINEPREFIX:-${WINEPREFIX_DIR}}"
export FCITX5_DOUBAO_BRIDGE_EXE="\${FCITX5_DOUBAO_BRIDGE_EXE:-${DATA_DIR}/bin/doubao-wine-bridge.exe}"
export FCITX5_DOUBAO_UI_BIN="\${FCITX5_DOUBAO_UI_BIN:-${USER_BIN_DIR}/fcitx5-doubao-ui}"
export OIME_APPLOG_ENABLE="\${OIME_APPLOG_ENABLE:-1}"
exec python3 "${APP_SRC_DIR}/backend-service/doubao_backend.py" "\$@"
EOF
chmod 0755 "${USER_BIN_DIR}/fcitx5-doubao-backend"

cat > "${USER_BIN_DIR}/fcitx5-doubao-ui" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export FCITX5_DOUBAO_WINEPREFIX="\${FCITX5_DOUBAO_WINEPREFIX:-${WINEPREFIX_DIR}}"
if [[ -f "${APP_SRC_DIR}/ui/doubao_ui.py" ]]; then
    exec python3 "${APP_SRC_DIR}/ui/doubao_ui.py" "\$@"
elif [[ -f "${APP_SRC_DIR}/ui/doubao_login.py" ]]; then
    exec python3 "${APP_SRC_DIR}/ui/doubao_login.py" "\$@"
else
    echo "fcitx5-doubao UI entrypoint not found in ${APP_SRC_DIR}/ui" >&2
    exit 1
fi
EOF
chmod 0755 "${USER_BIN_DIR}/fcitx5-doubao-ui"

echo "[install] 5/5 Installing systemd --user units ..."
mkdir -p "${SYSTEMD_USER_DIR}"
install -m 0644 "${ROOT_DIR}/systemd/fcitx5-doubao-backend.service" "${SYSTEMD_USER_DIR}/fcitx5-doubao-backend.service"
install -m 0644 "${ROOT_DIR}/systemd/fcitx5-doubao-voice.service" "${SYSTEMD_USER_DIR}/fcitx5-doubao-voice.service"
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload || true
fi

if [[ "${DO_ENABLE}" -eq 1 ]]; then
    echo "[install] Enabling systemd --user services ..."
    systemctl --user enable --now fcitx5-doubao-backend.service fcitx5-doubao-voice.service

    PROFILE_FILE="${HOME}/.config/fcitx5/profile"
    if [[ -f "${PROFILE_FILE}" ]]; then
        BACKUP_FILE="${PROFILE_FILE}.bak.$(date +%Y%m%d-%H%M%S)"
        cp -a "${PROFILE_FILE}" "${BACKUP_FILE}"
        echo "[install] Backed up Fcitx5 profile to ${BACKUP_FILE}"
    fi

    # Stop running fcitx5 before editing profile so exit-save does not overwrite our entry.
    if pgrep -x fcitx5 >/dev/null 2>&1; then
        fcitx5-remote -e 2>/dev/null || pkill -TERM -x fcitx5 || true
        for _ in $(seq 1 20); do
            pgrep -x fcitx5 >/dev/null 2>&1 || break
            sleep 0.1
        done
    fi

    if [[ -f "${PROFILE_FILE}" ]]; then
        python3 - "${PROFILE_FILE}" <<'PYEOF'
import pathlib, re, sys

p = pathlib.Path(sys.argv[1])
text = p.read_text(encoding="utf-8")
if re.search(r"^Name=doubao\s*$", text, re.MULTILINE):
    print("[install] 'doubao' already present in ~/.config/fcitx5/profile")
    sys.exit(0)

indices = [int(m.group(1)) for m in re.finditer(r"^\[Groups/0/Items/(\d+)\]", text, re.MULTILINE)]
next_idx = (max(indices) + 1) if indices else 0
snippet = f"\n[Groups/0/Items/{next_idx}]\n# Name\nName=doubao\n# Layout\nLayout=\n"

order_pos = text.find("[GroupOrder]")
if order_pos != -1:
    updated = text[:order_pos].rstrip() + "\n" + snippet + "\n" + text[order_pos:]
else:
    updated = text.rstrip() + "\n" + snippet
p.write_text(updated, encoding="utf-8")
print(f"[install] Added 'doubao' as Groups/0/Items/{next_idx} in {p}")
PYEOF
    fi

    echo "[install] Starting Fcitx5 ..."
    fcitx5 -d
else
    echo ""
    echo "[install] Installation complete (dry activation: active fcitx5 and ~/.config/fcitx5 were NOT modified)."
    echo "[install] To enable services and activate Doubao in Fcitx5, run:"
    echo "    $0 --enable"
    echo "  or manually:"
    echo "    systemctl --user enable --now fcitx5-doubao-backend.service fcitx5-doubao-voice.service"
    echo "    fcitx5 -r -d"
fi
