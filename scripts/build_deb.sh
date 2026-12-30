#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="${ROOT_DIR}/build"
OUT_DIR="${ROOT_DIR}/dist"
DISTRO_TAG="ubuntu24.04"
ARCH="amd64"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --build-dir)
            BUILD_DIR="$2"
            shift 2
            ;;
        --out-dir)
            OUT_DIR="$2"
            shift 2
            ;;
        --distro-tag)
            DISTRO_TAG="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [--build-dir <dir>] [--out-dir <dir>] [--distro-tag <tag>]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

PKG_VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
if [[ -z "${PKG_VERSION}" ]]; then
    echo "Error: VERSION file is empty" >&2
    exit 1
fi

if [[ ! -f "${BUILD_DIR}/src/fcitx5-addon/libdoubao.so" || ! -f "${BUILD_DIR}/src/voice-daemon/doubao-voice-daemon" || ! -f "${BUILD_DIR}/callfilter.so" ]]; then
    echo "[build_deb] Building native targets in ${BUILD_DIR} ..."
    cmake -S "${ROOT_DIR}" -B "${BUILD_DIR}" -G Ninja
    cmake --build "${BUILD_DIR}"
fi

BRIDGE_BIN="${BUILD_DIR}/doubao-wine-bridge.exe"
if [[ ! -f "${BRIDGE_BIN}" ]]; then
    if command -v x86_64-w64-mingw32-gcc >/dev/null 2>&1; then
        echo "[build_deb] Building doubao-wine-bridge.exe ..."
        x86_64-w64-mingw32-gcc -O2 -Wall "${ROOT_DIR}/src/wine-bridge/doubao_wine_bridge.c" -o "${BRIDGE_BIN}" -lole32 -luuid
    else
        echo "[build_deb] Error: ${BRIDGE_BIN} missing and x86_64-w64-mingw32-gcc unavailable" >&2
        exit 1
    fi
fi

STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fcitx5-doubao-deb.XXXXXX")"
trap 'rm -rf "${STAGE_DIR}"' EXIT

mkdir -p \
    "${STAGE_DIR}/DEBIAN" \
    "${STAGE_DIR}/usr/bin" \
    "${STAGE_DIR}/usr/lib/x86_64-linux-gnu/fcitx5" \
    "${STAGE_DIR}/usr/lib/systemd/user" \
    "${STAGE_DIR}/usr/share/fcitx5/addon" \
    "${STAGE_DIR}/usr/share/fcitx5/inputmethod" \
    "${STAGE_DIR}/usr/share/fcitx5/themes" \
    "${STAGE_DIR}/usr/share/fcitx5-doubao/bin" \
    "${STAGE_DIR}/usr/share/fcitx5-doubao/scripts" \
    "${STAGE_DIR}/usr/share/fcitx5-doubao/app" \
    "${STAGE_DIR}/usr/share/icons/hicolor/128x128/apps" \
    "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps" \
    "${STAGE_DIR}/usr/share/applications"

# 1. Native binaries
install -m 0755 "${BUILD_DIR}/src/fcitx5-addon/libdoubao.so" "${STAGE_DIR}/usr/lib/x86_64-linux-gnu/fcitx5/libdoubao.so"
install -m 0755 "${BUILD_DIR}/src/voice-daemon/doubao-voice-daemon" "${STAGE_DIR}/usr/bin/fcitx5-doubao-voice"
install -m 0755 "${BUILD_DIR}/callfilter.so" "${STAGE_DIR}/usr/share/fcitx5-doubao/bin/callfilter.so"
install -m 0755 "${BRIDGE_BIN}" "${STAGE_DIR}/usr/share/fcitx5-doubao/bin/doubao-wine-bridge.exe"

# 2. Fcitx5 addon, IM config & themes
sed "s|@PROJECT_VERSION@|${PKG_VERSION}|g; s|@DOUBAO_ADDON_LIBRARY@|libdoubao|g" \
    "${ROOT_DIR}/src/fcitx5-addon/doubao.conf.in" \
    > "${STAGE_DIR}/usr/share/fcitx5/addon/doubao.conf"
chmod 0644 "${STAGE_DIR}/usr/share/fcitx5/addon/doubao.conf"
install -m 0644 "${ROOT_DIR}/src/fcitx5-addon/doubao-im.conf" "${STAGE_DIR}/usr/share/fcitx5/inputmethod/doubao.conf"

for tdir in doubao-light doubao-dark; do
    if [[ -d "${ROOT_DIR}/themes/${tdir}" ]]; then
        cp -a "${ROOT_DIR}/themes/${tdir}" "${STAGE_DIR}/usr/share/fcitx5/themes/${tdir}"
    fi
done

# 3. Backend, UI, extractor, metadata
cp -a "${ROOT_DIR}/src/backend-service" "${STAGE_DIR}/usr/share/fcitx5-doubao/app/backend-service"
cp -a "${ROOT_DIR}/src/ui" "${STAGE_DIR}/usr/share/fcitx5-doubao/app/ui"
find "${STAGE_DIR}/usr/share/fcitx5-doubao/app" -type d -name '__pycache__' -exec rm -rf {} +
find "${STAGE_DIR}/usr/share/fcitx5-doubao/app" -type f -name '*.py[co]' -delete

install -m 0755 "${ROOT_DIR}/scripts/extract_doubao_installer.py" "${STAGE_DIR}/usr/share/fcitx5-doubao/scripts/extract_doubao_installer.py"
install -m 0644 "${ROOT_DIR}/VERSION" "${STAGE_DIR}/usr/share/fcitx5-doubao/VERSION"
install -m 0644 "${ROOT_DIR}/VERSION" "${STAGE_DIR}/usr/share/fcitx5-doubao/app/backend-service/VERSION"
install -m 0644 "${ROOT_DIR}/compat.json" "${STAGE_DIR}/usr/share/fcitx5-doubao/compat.json"

# 4. System launcher wrappers (/usr/bin)
cat > "${STAGE_DIR}/usr/bin/fcitx5-doubao-backend" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export FCITX5_DOUBAO_WINEPREFIX="${FCITX5_DOUBAO_WINEPREFIX:-${HOME}/.local/share/fcitx5-doubao/wineprefix}"
export FCITX5_DOUBAO_BRIDGE_EXE="${FCITX5_DOUBAO_BRIDGE_EXE:-/usr/share/fcitx5-doubao/bin/doubao-wine-bridge.exe}"
export FCITX5_DOUBAO_UI_BIN="${FCITX5_DOUBAO_UI_BIN:-/usr/bin/fcitx5-doubao-ui}"
export OIME_APPLOG_ENABLE="${OIME_APPLOG_ENABLE:-1}"
exec python3 /usr/share/fcitx5-doubao/app/backend-service/doubao_backend.py "$@"
EOF
chmod 0755 "${STAGE_DIR}/usr/bin/fcitx5-doubao-backend"

cat > "${STAGE_DIR}/usr/bin/fcitx5-doubao-ui" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export FCITX5_DOUBAO_WINEPREFIX="${FCITX5_DOUBAO_WINEPREFIX:-${HOME}/.local/share/fcitx5-doubao/wineprefix}"
exec python3 /usr/share/fcitx5-doubao/app/ui/doubao_ui.py "$@"
EOF
chmod 0755 "${STAGE_DIR}/usr/bin/fcitx5-doubao-ui"

# 5. Systemd user units (installed under /usr/lib/systemd/user)
sed 's|%h/.local/bin/fcitx5-doubao-backend|/usr/bin/fcitx5-doubao-backend|g' \
    "${ROOT_DIR}/systemd/fcitx5-doubao-backend.service" \
    > "${STAGE_DIR}/usr/lib/systemd/user/fcitx5-doubao-backend.service"
sed 's|%h/.local/bin/fcitx5-doubao-voice|/usr/bin/fcitx5-doubao-voice|g' \
    "${ROOT_DIR}/systemd/fcitx5-doubao-voice.service" \
    > "${STAGE_DIR}/usr/lib/systemd/user/fcitx5-doubao-voice.service"
chmod 0644 "${STAGE_DIR}/usr/lib/systemd/user/"*.service

# 6. Icons & single desktop entry
for png in fcitx-doubao.png fcitx-doubao-cn.png fcitx-doubao-en.png; do
    if [[ -f "${ROOT_DIR}/assets/${png}" ]]; then
        install -m 0644 "${ROOT_DIR}/assets/${png}" "${STAGE_DIR}/usr/share/icons/hicolor/128x128/apps/${png}"
    fi
done
for svg in fcitx-doubao-cn.svg fcitx-doubao-en.svg; do
    if [[ -f "${ROOT_DIR}/assets/${svg}" ]]; then
        install -m 0644 "${ROOT_DIR}/assets/${svg}" "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps/${svg}"
    fi
done

cat > "${STAGE_DIR}/usr/share/applications/fcitx5-doubao-settings.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=豆包设置
GenericName=Doubao Input Method Settings
Comment=豆包输入法设置中心（账号云同步、语音输入、键盘方案、常用短语、剪贴板、AI 文字整理与更新管理）
Exec=/usr/bin/fcitx5-doubao-ui --settings
Icon=fcitx-doubao
Terminal=false
Categories=Settings;Utility;
Keywords=doubao;ime;fcitx5;voice;pinyin;
EOF
chmod 0644 "${STAGE_DIR}/usr/share/applications/fcitx5-doubao-settings.desktop"

# 7. DEBIAN control & maintainer scripts
INSTALLED_KB="$(du -sk "${STAGE_DIR}/usr" | awk '{print $1}')"
cat > "${STAGE_DIR}/DEBIAN/control" <<EOF
Package: fcitx5-doubao
Version: ${PKG_VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Installed-Size: ${INSTALLED_KB}
Maintainer: fcitx5-doubao contributors <https://github.com/yangmoulalala/fcitx5-doubao>
Homepage: https://github.com/yangmoulalala/fcitx5-doubao
Depends: fcitx5 (>= 5.1.7), libfcitx5core7, libfcitx5utils2, libudev1, wine | wine64 | wine-stable, xvfb, xclip, python3 (>= 3.10), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-webkit-6.0
Recommends: fcitx5-frontend-all, wl-clipboard, fonts-noto-cjk
Description: Native Linux Fcitx5 adaptation for Doubao Input Method
 Open-source Fcitx5 5.1+ frontend, Right-Alt voice daemon, headless Wine IPC
 bridge, and GTK4/libadwaita Settings Studio for Doubao Input Method.
 .
 Proprietary ByteDance Windows binaries are NOT redistributed in this package;
 open "豆包设置" (fcitx5-doubao-ui --settings) on first run to download or import
 the official Windows installer automatically.
EOF

cat > "${STAGE_DIR}/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
cat <<'MSG'

[fcitx5-doubao] 安装完成！请以普通用户身份执行以下两步完成首次启用：
  1. 启动后台服务：
     systemctl --user daemon-reload && systemctl --user enable --now fcitx5-doubao-backend.service fcitx5-doubao-voice.service
  2. 打开「豆包设置」一键下载并部署豆包官方核心（或导入本地安装包）：
     fcitx5-doubao-ui --setup
  提示：如需使用全局右 Alt 语音快捷键，请确保当前用户已加入 input 组（sudo usermod -aG input $USER）。

MSG
EOF
chmod 0755 "${STAGE_DIR}/DEBIAN/postinst"

cat > "${STAGE_DIR}/DEBIAN/postrm" <<'EOF'
#!/usr/bin/env bash
set -e
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
EOF
chmod 0755 "${STAGE_DIR}/DEBIAN/postrm"

mkdir -p "${OUT_DIR}"
DEB_PATH="${OUT_DIR}/fcitx5-doubao_${PKG_VERSION}_${DISTRO_TAG}_${ARCH}.deb"
dpkg-deb --build --root-owner-group "${STAGE_DIR}" "${DEB_PATH}"
echo "[build_deb] Built ${DEB_PATH} ($(du -h "${DEB_PATH}" | awk '{print $1}'))"
