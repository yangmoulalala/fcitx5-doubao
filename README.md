# fcitx5-doubao

[![CI](https://github.com/yangmoulalala/fcitx5-doubao/actions/workflows/ci.yml/badge.svg)](https://github.com/yangmoulalala/fcitx5-doubao/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Linux](https://img.shields.io/badge/Platform-Linux%20Wayland%20%2F%20X11-2E6CF6.svg)](#)

**豆包输入法 Linux 原生适配（Fcitx5 + Wine 无头核心 + GTK4 / libadwaita）**

在 Linux（Ubuntu / GNOME Wayland & X11）上复用官方 Windows 客户端的原生输入与语音核心引擎（`ImeService.exe`、`doubaoime-rpc-new.dll`、`audioeffect-mt.dll` SAMICore、`DoubaoIme.Settings.NativeRuntime.dll`），结合原生 Fcitx5 前端与 GTK4 / libadwaita 界面，带来流畅、低延迟、高审美的打字、语音、账号云同步与 AI 文字整理体验。

> **免责声明**：本仓库仅包含开源的 Linux 适配层代码，不包含也不分发任何字节跳动闭源二进制文件；安装时需由用户自行从官方渠道下载 Windows 安装包 `DoubaoIME_Installer_*.exe`。

---

## 核心特性

- **原生 Fcitx5 打字前端 (`src/fcitx5-addon/libdoubao.so`)**
  - 支持全拼、**8 种主流双拼**（小鹤、自然码、微软、搜狗、智能 ABC、紫光、拼音加加、国标）及 **五笔 86 / 98**。
  - 支持云端大模型候选、随打随纠错、Emoji 与颜文字联想、**15 组官方模糊音**、`/` 快速输出顿号、数字后自动切换英文标点。
  - 简洁的系统托盘菜单：主图标为豆包头像，下拉菜单提供 **中 / 英切换** 与 **豆包设置**，并自动接入 Fcitx5 原生剪贴板模块。
- **V 模式快捷工具**
  - `v12+34` 实时算式计算器（含结果、算式与中文大小写）、`v128.5` 财务大写金额（如 `壹佰贰拾捌元伍角`）、`vrq`/`vsj`/`vxq` 多格式日期与时间、`vfh`/`vjt`/`vsx`/`vxh` 常用符号速选。
  - 支持方向键 `←`/`→`/`↑`/`↓` 与 `Tab` 高亮选词、`PageUp`/`PageDown` 翻页、`Space` 上屏选中项、`Esc` 退出。
- **双模式全局语音输入 (`src/voice-daemon/`)**
  - **长按 右 Alt**（≥150ms）按住说话、松手自动整理并直出光标；**双击 右 Alt**（≤360ms）免提持续说、再按结束；**Esc** 随时取消。
  - 支持实时出字 / 沉浸整理模式、AI 口语润色、PipeWire 麦克风选择、实时音量波形检测与设置页在线试说。
- **剪贴板历史、常用短语与 AI 文字整理**
  - 支持在任意窗口通过全局快捷键随时呼出快捷面板（均可在设置中心自定义录制，自动同步至 GNOME 全局快捷键）：
    - `Ctrl + Alt + V`：**剪贴板历史**（本地私有存储，支持搜索、置顶、转存短语与点击直接上屏）
    - `Ctrl + Alt + P`：**常用短语**（支持自定义触发简码置顶注入候选框、分类管理与 JSON 导入/导出）
    - `Ctrl + Alt + O`：**豆包 AI 文字整理**（调用官方云端模型去除口语冗余、补全标点与优化排版，一键上屏）
- **现代 GTK4 / libadwaita 设置中心与豆包皮肤**
  - 9 大功能页：账号与云同步、语音输入、键盘与打字、快捷键、常用短语、剪贴板历史、AI 文字整理、外观与状态、关于与更新。
  - 内置 **豆包浅色 / 豆包深色 / 跟随系统** Fcitx5 矢量候选框主题，支持 1–5 档字号实时热切换。
  - 原生 WebKitGTK 6.0 官方登录窗口，支持扫码与短信登录并开启跨端个人词库云同步。
- **双轨独立更新与首次引导部署 (`src/backend-service/doubao_updater.py` + `compat.json`)**
  - **轨道一 · 适配层更新**：对接 GitHub Releases（支持 `.deb`、预编译 `doubao-wine-bridge.exe`、源码包与 Git 快进），一键更新适配层且绝不覆盖豆包核心、账号登录态与词库。
  - **轨道二 · 豆包官方核心升级与一键回退**：直连官方下载接口检测最新 Windows 核心并结合 `compat.json` 兼容清单；支持**首次启动图形化引导一键下载部署**或导入本地 `.exe`，升级前自动执行 PE 导出接口自检，保留历史核心版本支持 1 秒无损回退。

---

## 快捷键一览

| 功能 | 默认快捷键 | 说明 |
| --- | --- | --- |
| 按住语音输入 | 长按 `右 Alt` | 松手自动智能整理并直出光标 |
| 免提持续语音 | 双击 `右 Alt` | 再次按下结束，说话中按 `Esc` 取消 |
| 剪贴板历史浮窗 | `Ctrl + Alt + V` | 全局可用，可在「豆包设置」自定义录制 |
| 常用短语浮窗 | `Ctrl + Alt + P` | 全局可用，可在「豆包设置」自定义录制 |
| AI 文字整理浮窗 | `Ctrl + Alt + O` | 全局可用，可在「豆包设置」自定义录制 |
| V 模式快捷工具 | `v` + 内容 | `←`/`→`/`↑`/`↓` 选择，`Space` 上屏 |
| 简繁 / 全半角 / 标点 | `Ctrl+Shift+F` / `Shift+Space` / `Ctrl+.` | 实时切换 |
| 中英文切换 | 短按 `Shift` | 可在设置中切换为 `Ctrl` |

---

## 依赖与一键安装

### 📦 方式一：预编译 `.deb` 安装（Ubuntu 24.04 推荐，免编译）

从 [GitHub Releases](https://github.com/yangmoulalala/fcitx5-doubao/releases/latest) 下载 `fcitx5-doubao_*_ubuntu24.04_amd64.deb`（约 1 MB，无需安装 `cmake`、`g++` 或 `mingw-w64`）：

```bash
# 1. 安装预编译 .deb 包（自动补齐运行时依赖）
sudo apt update
sudo apt install -y ./fcitx5-doubao_*_ubuntu24.04_amd64.deb

# 2. 启用用户态后台服务
systemctl --user daemon-reload
systemctl --user enable --now fcitx5-doubao-backend.service fcitx5-doubao-voice.service

# 3. 打开首次配置向导，一键从豆包官网下载并部署官方核心（或导入本地安装包）
fcitx5-doubao-ui --setup
```

> **Arch Linux 用户**：可使用仓库内置的 [`packaging/arch/PKGBUILD`](packaging/arch/PKGBUILD) 构建安装（自动复用 Release 预编译的 `doubao-wine-bridge.exe`，无需安装 MinGW）。

### 🤖 方式二：丢给 AI 自动安装（复制即用）

把下面整段提示词直接复制发给你的 AI 编程助手（如 Antigravity / Claude Code / Cursor / Codex / Gemini CLI），即可全自动完成环境检测、安装部署、服务启动与验收：

```text
请帮我在当前 Linux 电脑上完整安装并配置开源项目 https://github.com/yangmoulalala/fcitx5-doubao（豆包输入法 Linux 原生适配，Fcitx5 + Wine 无头核心 + 右 Alt 语音 + 官方登录），按以下步骤执行并逐项验证：

1. 检查系统环境与必要依赖：
   - 确认发行版、桌面环境（Wayland/X11）以及本机 Fcitx5 版本。
   - 若为标准 Ubuntu 24.04（Fcitx5 5.1.7），优先从 https://github.com/yangmoulalala/fcitx5-doubao/releases/latest 下载预编译 `.deb` 包执行 `sudo apt install -y ./fcitx5-doubao_*.deb`（免编译）；若发行版不同或本机 Fcitx5 来自 PPA/更新版本，则按当前发行版包管理器补齐编译与运行依赖（fcitx5、fcitx5-frontend-all、cmake、ninja-build、g++、pkg-config、libfcitx5core-dev、libfcitx5utils-dev、libfcitx5config-dev、fcitx5-modules-dev、nlohmann-json3-dev、libudev-dev、wine、xvfb、xclip、python3-gi、gir1.2-gtk-4.0、gir1.2-adw-1、gir1.2-webkit-6.0；`doubao-wine-bridge.exe` 可直接复用 Release 预编译产物，无需安装 mingw-w64）。
   - 检查当前用户是否有读取键盘 /dev/input/event* 的权限（用于全局右 Alt 语音快捷键），若不在 input 组请提示我执行 `sudo usermod -aG input $USER`（重新登录后生效）。
2. 部署适配层（若未走 .deb 包）：
   - 将 https://github.com/yangmoulalala/fcitx5-doubao.git 克隆到 ~/fcitx5-doubao（若已存在则 git pull 更新）。
   - 运行 `cmake -S . -B build -G Ninja && cmake --build build && ctest --test-dir build --output-on-failure` 确保编译与测试通过。
   - 运行 `./scripts/install.sh --skip-webview2 --enable`（会自动优先使用 ~/Downloads/DoubaoIME_Installer_*.exe，或自动下载预编译 bridge）。
3. 部署官方 Windows 核心（若尚未解包）：
   - 优先扫描 ~/Downloads/DoubaoIME_Installer_*.exe；如果没找到，可通过官方下载接口 `https://shurufa.doubao.com/api/v1/app/download_url?platform=windows` 获取最新 Windows 安装包下载链接（或访问 https://shurufa.doubao.com/pc ）下载到 ~/Downloads，或直接打开 `fcitx5-doubao-ui --setup` 一键下载部署。
4. 端到端实测验收：
   - 确认 `fcitx5-doubao-backend.service`、`fcitx5-doubao-voice.service` 均为 active (running)，`backend.sock` 与 `addon.sock` 均在线。
   - 验证拼音打字（如 nihao -> 你好）、V 模式（v12+34 -> 46）正常返回候选词；确认 GNOME 全局快捷键（Ctrl+Alt+V 剪贴板、Ctrl+Alt+P 常用短语、Ctrl+Alt+O AI 整理）已生效。
   - 最后告诉我如何打开「豆包设置」（`fcitx5-doubao-ui --settings`）扫码登录账号、管理双轨更新以及使用长按/双击右 Alt 语音输入。
```

### 🛠 方式三：从源码手动构建安装

```bash
# 1. 安装构建与运行依赖（Ubuntu 24.04；如需自行编译 Wine 桥接可额外安装 gcc-mingw-w64-x86-64，否则自动复用 Release 预编译版）
sudo apt update
sudo apt install -y \
  fcitx5 fcitx5-frontend-all \
  cmake ninja-build g++ gcc pkg-config \
  libfcitx5core-dev libfcitx5utils-dev libfcitx5config-dev fcitx5-modules-dev \
  nlohmann-json3-dev libudev-dev \
  wine xvfb xclip python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0

# 2. 克隆仓库并编译部署（可提前从 https://shurufa.doubao.com/pc 下载安装包，或安装后在图形向导内一键下载）
git clone https://github.com/yangmoulalala/fcitx5-doubao.git
cd fcitx5-doubao
./scripts/install.sh --skip-webview2 --enable

# 3. 打开豆包设置（或从应用菜单打开「豆包设置」）
~/.local/bin/fcitx5-doubao-ui --settings
```

> **自行打包 `.deb`**：在仓库根目录执行 `./scripts/build_deb.sh` 即可在 `dist/` 下生成标准 `.deb` 安装包。

## 常用维护命令

```bash
# 查看后台服务状态
systemctl --user status fcitx5-doubao-backend.service fcitx5-doubao-voice.service

# 运行单元测试
ctest --test-dir build --output-on-failure

# 卸载（附加 --purge 同时清理 Wine Prefix 与本地账号数据）
./scripts/uninstall.sh
```

## 发布新版本（GitHub Releases）

1. 更新根目录 `VERSION` 与 `CHANGELOG.md`。
2. 提交并打语义化标签推送即可触发 `.github/workflows/release.yml` 自动构建与发布：
   ```bash
   git tag -a v1.0.1 -m "Release v1.0.1"
   git push origin main --tags
   ```

## License

[MIT](LICENSE)
