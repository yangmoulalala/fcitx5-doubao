# fcitx5-doubao

[![CI](https://github.com/yangmoulalala/fcitx5-doubao/actions/workflows/ci.yml/badge.svg)](https://github.com/yangmoulalala/fcitx5-doubao/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Ubuntu / Linux](https://img.shields.io/badge/Platform-Linux%20Wayland%20%2F%20X11-2E6CF6.svg)](#)

**豆包输入法 Linux 满血原生适配（方案 A：Fcitx5 + Wine 11.0 无头核心 + GTK4 / libadwaita 1.5）**

在 Linux（Ubuntu / GNOME Wayland & X11）上复用官方 Windows 安装包内的原生 C++/Rust 引擎（`ImeService.exe`、`doubaoime-rpc-new.dll`、`audioeffect-mt.dll` SAMICore、`DoubaoIme.Settings.NativeRuntime.dll`），以前端完全原生化实现“无感、低延迟、高审美”的打字、语音、账号云同步与 AI 文字整理体验。

> **免责声明**：本仓库仅包含开源的 Linux 适配层代码，不包含也不分发任何字节跳动闭源二进制文件；安装时需由用户自行提供官方 Windows 安装包 `DoubaoIME_Installer_*.exe`。

---

## 核心特性

- **原生打字核心 (`src/fcitx5-addon/libdoubao.so`)**：
  - 全拼 / **全部 8 种双拼**（小鹤、自然码、微软、搜狗、智能 ABC、紫光、拼音加加、国标） / **五笔 86 & 98**。
  - 云端大模型候选、随打随纠错、Emoji/颜文字联想、**全部 15 组官方模糊音**、`/` 输出顿号、数字后自动英文标点。
  - 极简任务栏体验：主图标为豆包头像，下拉菜单仅保留 **中 / 英** 与 **豆包设置**；内置 Fcitx5 原生剪贴板模块对接（零弹窗、零 Dock 弹跳）。
- **V 模式超级输入**：
  - `v12+34` 计算器（结果/算式/中文大小写）、`v128.5` 大写金额（`壹佰贰拾捌元伍角`）、`vrq`/`vsj`/`vxq` 日期时间星期、`vfh`/`vjt`/`vsx`/`vxh` 符号速选。
  - 支持 **方向键 `←`/`→`/`↑`/`↓` 与 `Tab` 高亮选词**、`PageUp`/`PageDown` 翻页、`Space` 上屏选中项、`Esc` 退出。
- **双模式全局语音输入 (`src/voice-daemon/`)**：
  - **长按 右 Alt**（≥150ms）按住说话、松手直出光标；**双击 右 Alt**（≤360ms）免提持续说、再按结束；**Esc** 随时取消。
  - 支持实时出字 / 沉浸整理模式、AI 口语整理、PipeWire 麦克风选择、60fps Cairo 实时波形检测与设置页在线试说。
- **剪贴板历史、常用短语 & 官方 AI 文字整理**：
  - **全局快捷键随时拉出**（支持在设置中心自定义录制任意组合键，自动同步至 GNOME 全局快捷键）：
    - `Ctrl + Alt + V`：快速拉出 **剪贴板历史浮窗**（通过 Fcitx5 原生模块静默收录，点击直接复制并上屏）
    - `Ctrl + Alt + P`：快速拉出 **常用短语浮窗**（支持自定义简码注入候选框首页与 JSON 导入/导出）
    - `Ctrl + Alt + O`：快速拉出 **豆包 AI 文字整理浮窗**（异步非阻塞直连官方云端模型，不卡打字）
- **现代 libadwaita 1.5 设置中心（9 大功能页）与豆包浅/深色主题**：
  - 账号与云同步、语音输入、键盘与打字、快捷键、常用短语、剪贴板历史、AI 文字整理、外观与状态、**关于与更新**。
  - 原创 **豆包浅色 / 豆包深色 / 跟随系统** Fcitx5 矢量候选框皮肤，支持 1–5 档字号实时热加载。
- **版本检查与一键自动更新 (`src/backend-service/doubao_updater.py`)**：
  - 对接 GitHub Releases API 检查最新版本、展示更新日志，并支持通过 Git 快进或 Release 源码包一键拉取、自动编译部署并重启服务。

---

## 快捷键一览

| 功能 | 默认快捷键 | 说明 |
| --- | --- | --- |
| 按住语音输入 | 长按 `右 Alt` | 松手自动智能整理并直出光标 |
| 免提持续语音 | 双击 `右 Alt` | 再次按下结束，说话中按 `Esc` 取消 |
| 剪贴板历史浮窗 | `Ctrl + Alt + V` | 全局可用，可在「豆包设置」自定义录制 |
| 常用短语浮窗 | `Ctrl + Alt + P` | 全局可用，可在「豆包设置」自定义录制 |
| AI 文字整理浮窗 | `Ctrl + Alt + O` | 全局可用，可在「豆包设置」自定义录制 |
| V 模式超级输入 | `v` + 内容 | `←`/`→`/`↑`/`↓` 选择，`Space` 上屏 |
| 简繁 / 全半角 / 标点 | `Ctrl+Shift+F` / `Shift+Space` / `Ctrl+.` | 实时切换 |
| 中英文切换 | 短按 `Shift` | 可在设置中切换为 `Ctrl` |

---

## 依赖与一键安装

### 🤖 方式一：丢给 AI 自动安装（推荐，复制即用）

把下面整段提示词直接复制发给你的 AI 编程助手（如 Antigravity / Claude Code / Cursor / Codex / Gemini CLI），即可全自动完成环境检测、依赖安装、编译部署、服务启动与打字/语音验收：

```text
请帮我在当前 Linux 电脑上完整安装并配置开源项目 https://github.com/yangmoulalala/fcitx5-doubao（豆包输入法 Linux 原生适配，Fcitx5 + Wine 无头核心 + 右 Alt 语音 + 官方登录），按以下步骤执行并逐项验证：

1. 检查系统环境与必要依赖：
   - 确认发行版、桌面环境（Wayland/X11）与是否已安装 fcitx5 (≥5.1)、fcitx5-frontend-all、cmake、ninja-build、g++、pkg-config、libfcitx5core-dev、libfcitx5utils-dev、libfcitx5config-dev、fcitx5-modules-dev、nlohmann-json3-dev、libudev-dev、gcc-mingw-w64-x86-64、wine、xvfb、python3-gi、gir1.2-gtk-4.0、gir1.2-adw-1、gir1.2-webkit-6.0；缺失的按当前发行版包管理器自动补齐。
   - 检查当前用户是否有读取键盘 /dev/input/event* 的权限（用于全局右 Alt 语音快捷键），若不在 input 组请提示我执行 `sudo usermod -aG input $USER`（重新登录后生效）。
2. 拉取代码：将 https://github.com/yangmoulalala/fcitx5-doubao.git 克隆到 ~/fcitx5-doubao（若已存在则 git pull 更新）。
3. 查找官方 Windows 安装包：优先自动扫描 ~/Downloads/DoubaoIME_Installer_*.exe；如果没找到，请先访问官方下载页 https://shurufa.doubao.com/pc 尝试获取 Windows 安装包下载链接并下载到 ~/Downloads（若需要浏览器操作或下载受限，则打开或引导我前往 https://shurufa.doubao.com/pc 下载 Windows 安装包放到 ~/Downloads 目录后再继续）。
4. 编译、测试并零 root 部署：
   - 在仓库根目录运行 `cmake -S . -B build -G Ninja && cmake --build build && ctest --test-dir build --output-on-failure` 确保测试全部通过。
   - 运行 `./scripts/install.sh --installer <找到的安装包路径> --skip-webview2 --enable` 完成无头 Wine 环境解包、Fcitx5 插件、豆包浅/深色主题、systemd --user 服务与 Fcitx5 配置启用（保留原有输入法配置备份）。
5. 端到端实测验收：
   - 确认 `fcitx5-doubao-backend.service`、`fcitx5-doubao-voice.service` 均为 active (running)，`backend.sock` 与 `addon.sock` 均在线。
   - 验证拼音打字（如 nihao -> 你好）、V 模式（v12+34 -> 46）正常返回候选词；确认 GNOME 全局快捷键（Ctrl+Alt+V 剪贴板、Ctrl+Alt+P 常用短语、Ctrl+Alt+O AI 整理）已生效。
   - 最后告诉我如何打开「豆包设置」（`~/.local/bin/fcitx5-doubao-ui --settings`）扫码登录账号以及如何使用长按/双击右 Alt 语音输入。
```

### 🛠 方式二：手动命令行安装

```bash
# 1. 安装构建与运行依赖（Ubuntu 24.04）
sudo apt update
sudo apt install -y \
  fcitx5 fcitx5-frontend-all \
  cmake ninja-build g++ gcc pkg-config \
  libfcitx5core-dev libfcitx5utils-dev libfcitx5config-dev fcitx5-modules-dev \
  nlohmann-json3-dev libudev-dev gcc-mingw-w64-x86-64 \
  wine xvfb python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0

# 2. 克隆仓库并零 root 编译安装（从 https://shurufa.doubao.com/pc 下载 Windows 安装包放到 ~/Downloads）
git clone https://github.com/yangmoulalala/fcitx5-doubao.git
cd fcitx5-doubao
./scripts/install.sh --installer ~/Downloads/DoubaoIME_Installer_1.2.2.15_release.exe --skip-webview2 --enable

# 3. 打开豆包设置（或从应用菜单打开「豆包设置」）
~/.local/bin/fcitx5-doubao-ui --settings
```

## 检查与维护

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
