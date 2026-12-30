#!/usr/bin/env python3
"""
Modern libadwaita 1.5 + GTK4 Settings Studio for fcitx5-doubao.

Full Windows Doubao IME feature parity with authentic ByteDance Doubao aesthetics:
  1. 账号与云同步 (Hero Account Card, Live DPAPI & Cloud Sync Telemetry)
  2. 语音输入 (Mode Cards, Smart Text, Mic Picker, 60fps Cairo Waveform, Live Tryout)
  3. 键盘与打字 (Pinyin/8-Shuangpin/Wubi 86&98, Smart Switches, V-Mode, 15-Bit Fuzzy Grid)
  4. 快捷键 (Language Switch, Page Turn Keys, Hotkey Switches & Keycap Reference)
  5. 常用短语 (Search, Pin, Add/Edit Dialog, JSON Import/Export, Direct Commit)
  6. 剪贴板历史 (Live Watcher Toggle, Search, Pin, Promote to Phrase, Direct Commit)
  7. AI 文字整理 (Official Doubao Smart Organize Studio with Direct Commit)
  8. 外观与状态 (Visual Light/Dark/System Candidate Preview Cards + Health Dashboard)
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

try:
    from .backend_client import (
        BackendClient,
        default_addon_sock_path,
        default_backend_sock_path,
        ping_unix_socket,
    )
    from .doubao_style import (
        CandidateThemePreview,
        MicWaveformWidget,
        apply_adw_color_scheme,
        apply_doubao_css,
        copy_to_clipboard,
        create_logo_widget,
    )
except ImportError:
    from backend_client import (
        BackendClient,
        default_addon_sock_path,
        default_backend_sock_path,
        ping_unix_socket,
    )
    from doubao_style import (
        CandidateThemePreview,
        MicWaveformWidget,
        apply_adw_color_scheme,
        apply_doubao_css,
        copy_to_clipboard,
        create_logo_widget,
    )

LOG = logging.getLogger("doubao-settings")

KEYBOARD_TYPES = [
    ("pinyin", "全拼输入"),
    ("shuangpin", "双拼输入"),
    ("wubi", "五笔输入"),
]

SHUANGPIN_SCHEMES = [
    ("xiaohe", "小鹤双拼"),
    ("ziran", "自然码双拼"),
    ("ms", "微软双拼"),
    ("sogou", "搜狗双拼"),
    ("abc", "智能 ABC 双拼"),
    ("ziguang", "紫光双拼"),
    ("pinyinjiajia", "拼音加加"),
    ("guobiao", "国标双拼"),
]

WUBI_SCHEMES = [
    ("86", "五笔 86 版"),
    ("98", "五笔 98 版"),
]

GLOBAL_VOICE_MODES = [
    ("continuous", "持续语音（多句连续）"),
    ("temporary", "单句临时（说完结束）"),
]

PUNCT_MODES = [
    ("keep_all", "智能保留全部标点"),
    ("remove_trailing", "自动去除句末标点"),
    ("space_replace", "用空格替换标点"),
]

LANG_SWITCH_KEYS = [
    ("shift", "Shift 键切换中英文"),
    ("ctrl", "Ctrl 键切换中英文"),
]

# Exact 15 official fuzzyFlags bitmasks extracted from DoubaoIme.Settings.ViewModels.dll
FUZZY_PAIRS: list[tuple[int, str]] = [
    (0x0001, "z = zh"),
    (0x0002, "c = ch"),
    (0x0004, "s = sh"),
    (0x0008, "l = n"),
    (0x0010, "f = h"),
    (0x0020, "r = l"),
    (0x0040, "an = ang"),
    (0x0080, "en = eng"),
    (0x0100, "in = ing"),
    (0x0200, "ian = iang"),
    (0x0400, "uan = uang"),
    (0x0800, "un = ong"),
    (0x1000, "hui = fei"),
    (0x2000, "huang = wang"),
    (0x4000, "eng = ong"),
]
DEFAULT_FUZZY_MASK = 455  # z=zh, c=ch, s=sh, an=ang, en=eng, in=ing

NAV_PAGES: list[tuple[str, str, str]] = [
    ("account", "avatar-default-symbolic", "账号与云同步"),
    ("voice", "audio-input-microphone-symbolic", "语音输入"),
    ("keyboard", "input-keyboard-symbolic", "键盘与打字"),
    ("shortcuts", "preferences-desktop-keyboard-shortcuts-symbolic", "快捷键"),
    ("phrases", "format-text-rich-symbolic", "常用短语"),
    ("clipboard", "edit-paste-symbolic", "剪贴板历史"),
    ("ai", "starred-symbolic", "AI 文字整理"),
    ("appearance", "preferences-desktop-appearance-symbolic", "外观与状态"),
    ("about", "software-update-available-symbolic", "关于与更新"),
]

GLOBAL_SHORTCUT_SPECS: list[tuple[str, str, str]] = [
    ("clipboard", "快速拉出剪贴板历史浮窗", "在任意桌面应用中全局呼出剪贴板历史并一键上屏"),
    ("phrases", "快速拉出常用短语浮窗", "在任意应用中全局搜索并插入常用短语"),
    ("ai_organize", "快速拉出 AI 文字整理浮窗", "在任意应用中全局呼出豆包 AI 文本润色工具"),
]


def _run_bg(fn: Callable[[], Any], on_done: Callable[[Any], None]) -> None:
    def _worker() -> None:
        try:
            res = fn()
        except Exception as exc:
            res = {"ok": False, "error": "exception", "message": str(exc)}
        GLib.idle_add(on_done, res)

    threading.Thread(target=_worker, daemon=True).start()


def _extract_payload(rpc_wrap: Any) -> dict[str, Any]:
    if not isinstance(rpc_wrap, dict):
        return {}
    resp = rpc_wrap.get("response")
    if not isinstance(resp, dict):
        return {}
    payload = resp.get("payload") or resp.get("data") or resp
    return payload if isinstance(payload, dict) else {}


def _format_ts(ts: int) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(ts)
        now = datetime.datetime.now()
        if dt.date() == now.date():
            return dt.strftime("今天 %H:%M")
        return dt.strftime("%m-%d %H:%M")
    except (OSError, ValueError):
        return ""


def _index_of(pairs: list[tuple[str, str]], key: str, default: int = 0) -> int:
    for idx, (k, _) in enumerate(pairs):
        if k == key:
            return idx
    return default


class PhraseEditorWindow(Adw.Window):
    """Modal dialog for creating or editing a custom common phrase."""

    def __init__(
        self,
        parent: Gtk.Window,
        item: dict[str, Any] | None,
        on_save: Callable[[dict[str, Any]], None],
    ) -> None:
        super().__init__(transient_for=parent, modal=True, title="编辑常用短语" if item else "新建常用短语")
        self.set_default_size(460, 390)
        self._item = dict(item) if item else {}
        self._on_save = on_save

        toolbar = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        btn_cancel = Gtk.Button(label="取消")
        btn_cancel.connect("clicked", lambda *_: self.close())
        hb.pack_start(btn_cancel)

        btn_save = Gtk.Button(label="保存")
        btn_save.add_css_class("suggested-action")
        btn_save.connect("clicked", self._save)
        hb.pack_end(btn_save)
        toolbar.add_top_bar(hb)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        body.set_margin_top(16)
        body.set_margin_bottom(18)
        body.set_margin_start(18)
        body.set_margin_end(18)

        grp = Adw.PreferencesGroup()
        self.row_code = Adw.EntryRow(title="触发简码（输入拼音时优先联想，如 shijian）")
        self.row_code.set_text(str(self._item.get("code") or ""))
        grp.add(self.row_code)

        self.row_cat = Adw.EntryRow(title="分类标签")
        self.row_cat.set_text(str(self._item.get("category") or "工作常用"))
        grp.add(self.row_cat)

        self.row_pin = Adw.SwitchRow(title="置顶显示", subtitle="在快捷面板和短语列表顶部优先显示")
        self.row_pin.set_active(bool(self._item.get("pinned", False)))
        grp.add(self.row_pin)
        body.append(grp)

        lbl_txt = Gtk.Label(label="短语正文内容", xalign=0.0)
        lbl_txt.add_css_class("heading")
        body.append(lbl_txt)

        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame.add_css_class("doubao-editor-frame")
        frame.set_vexpand(True)
        sw = Gtk.ScrolledWindow()
        sw.set_min_content_height(110)
        sw.set_vexpand(True)
        self.tv_text = Gtk.TextView()
        self.tv_text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.tv_text.get_buffer().set_text(str(self._item.get("text") or ""))
        sw.set_child(self.tv_text)
        frame.append(sw)
        body.append(frame)

        toolbar.set_content(body)
        self.set_content(toolbar)

    def _save(self, _btn: Gtk.Button) -> None:
        buf = self.tv_text.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        if not text:
            return
        payload = {
            "id": self._item.get("id") or "",
            "code": self.row_code.get_text().strip().lower(),
            "category": self.row_cat.get_text().strip() or "默认",
            "pinned": bool(self.row_pin.get_active()),
            "text": text,
        }
        self._on_save(payload)
        self.close()


class ShortcutRecorderWindow(Adw.Window):
    """Interactive modal key-combination recorder for global GNOME/Doubao shortcuts."""

    _MOD_KEYS = {
        Gdk.KEY_Control_L,
        Gdk.KEY_Control_R,
        Gdk.KEY_Shift_L,
        Gdk.KEY_Shift_R,
        Gdk.KEY_Alt_L,
        Gdk.KEY_Alt_R,
        Gdk.KEY_Super_L,
        Gdk.KEY_Super_R,
        Gdk.KEY_Meta_L,
        Gdk.KEY_Meta_R,
        Gdk.KEY_ISO_Level3_Shift,
    }

    def __init__(
        self,
        parent: Gtk.Window,
        title: str,
        current_label: str,
        on_recorded: Callable[[str], None],
    ) -> None:
        super().__init__(transient_for=parent, modal=True, title=f"设置快捷键 · {title}")
        self.set_default_size(420, 230)
        self.set_resizable(False)
        self._on_recorded = on_recorded

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        btn_cancel = Gtk.Button(label="取消")
        btn_cancel.connect("clicked", lambda *_: self.close())
        hb.pack_start(btn_cancel)
        btn_clear = Gtk.Button(label="清除快捷键")
        btn_clear.add_css_class("destructive-action")
        btn_clear.connect("clicked", self._clear)
        hb.pack_end(btn_clear)
        tv.add_top_bar(hb)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(22)
        box.set_margin_bottom(22)
        box.set_margin_start(22)
        box.set_margin_end(22)
        box.set_valign(Gtk.Align.CENTER)

        lbl_main = Gtk.Label(label="请直接按下新的组合键")
        lbl_main.add_css_class("title-3")
        lbl_cur = Gtk.Label(label=f"当前快捷键：{current_label}")
        lbl_cur.add_css_class("doubao-kbd")
        lbl_cur.set_halign(Gtk.Align.CENTER)
        lbl_tip = Gtk.Label(
            label="推荐使用 Ctrl + Alt + 字母（如 Ctrl+Alt+V），按 BackSpace 清空，按 Esc 取消",
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        lbl_tip.add_css_class("doubao-caption")

        box.append(lbl_main)
        box.append(lbl_cur)
        box.append(lbl_tip)
        tv.set_content(box)
        self.set_content(tv)

        kc = Gtk.EventControllerKey()
        kc.connect("key-pressed", self._on_key_pressed)
        self.add_controller(kc)

    def _clear(self, _btn: Gtk.Button) -> None:
        self._on_recorded("")
        self.close()

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        if keyval in self._MOD_KEYS:
            return True
        mods = state & (
            Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK
            | Gdk.ModifierType.SHIFT_MASK
            | Gdk.ModifierType.SUPER_MASK
        )
        if keyval == Gdk.KEY_BackSpace and mods == 0:
            self._on_recorded("")
            self.close()
            return True
        # Require at least one modifier or a Function key (F1..F12) so regular typing isn't hijacked
        is_fn = Gdk.KEY_F1 <= keyval <= Gdk.KEY_F12
        if mods == 0 and not is_fn:
            return True
        low_keyval = Gdk.keyval_to_lower(keyval)
        accel = Gtk.accelerator_name(low_keyval, mods)
        if accel:
            # Normalize <Primary> to <Control> for GNOME gsettings compatibility
            accel = accel.replace("<Primary>", "<Control>")
            self._on_recorded(accel)
            self.close()
        return True


class CoreSetupWizardWindow(Adw.Window):
    """First-run guided deployment wizard for official Doubao Windows core."""

    def __init__(
        self,
        parent: Gtk.Window,
        backend: BackendClient,
        on_completed: Callable[[], None],
    ) -> None:
        super().__init__(transient_for=parent, modal=True, title="部署豆包官方输入法核心")
        self.set_default_size(560, 440)
        self.set_resizable(False)
        self.backend = backend
        self._on_completed = on_completed
        self._poll_id = 0
        self._busy = False

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        btn_later = Gtk.Button(label="稍后配置")
        btn_later.connect("clicked", lambda *_: self.close())
        hb.pack_start(btn_later)
        tv.add_top_bar(hb)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        body.set_margin_top(18)
        body.set_margin_bottom(22)
        body.set_margin_start(24)
        body.set_margin_end(24)

        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        hero.add_css_class("doubao-hero-card")
        hero.append(create_logo_widget(52, framed=True))
        hcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        hcol.set_hexpand(True)
        hcol.set_valign(Gtk.Align.CENTER)
        ht = Gtk.Label(label="欢迎使用豆包输入法 Linux 版", xalign=0.0)
        ht.add_css_class("doubao-hero-title")
        hs = Gtk.Label(
            label="开源适配层已就绪。为尊重版权，本安装包不包含字节跳动闭源核心；请一键从豆包官网获取官方 Windows 核心并自动完成沙盒部署。",
            xalign=0.0,
        )
        hs.add_css_class("doubao-hero-sub")
        hs.set_wrap(True)
        hcol.append(ht)
        hcol.append(hs)
        hero.append(hcol)
        body.append(hero)

        self.lbl_official = Gtk.Label(label="正在从豆包官网检测最新官方 Windows 安装包...", xalign=0.0)
        self.lbl_official.set_wrap(True)
        self.lbl_official.add_css_class("doubao-section-hint")
        body.append(self.lbl_official)

        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_visible(False)
        body.append(self.progress)

        self.lbl_stage = Gtk.Label(label="", xalign=0.0)
        self.lbl_stage.add_css_class("doubao-caption")
        self.lbl_stage.set_wrap(True)
        body.append(self.lbl_stage)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btns.set_halign(Gtk.Align.CENTER)
        btns.set_margin_top(6)

        self.btn_auto = Gtk.Button(label="从豆包官网自动下载并部署")
        self.btn_auto.add_css_class("doubao-accent-pill")
        self.btn_auto.connect("clicked", self._on_auto_download)

        self.btn_local = Gtk.Button(label="导入本地安装包 (.exe)")
        self.btn_local.add_css_class("pill")
        self.btn_local.connect("clicked", self._on_pick_local)

        btns.append(self.btn_auto)
        btns.append(self.btn_local)
        body.append(btns)

        tv.set_content(body)
        self.set_content(tv)
        self.connect("close-request", self._on_close)

        _run_bg(lambda: self.backend.core_check(), lambda res: self._on_checked(res) or False)

    def _on_close(self, _w: Gtk.Window) -> bool:
        if self._poll_id:
            GLib.source_remove(self._poll_id)
            self._poll_id = 0
        return False

    def _on_checked(self, res: dict[str, Any]) -> None:
        if res.get("ok") and res.get("latest_version"):
            v = res["latest_version"]
            dt = res.get("release_date") or ""
            compat = "已验证兼容" if res.get("compat_status") == "verified" else "自动接口校验"
            self.lbl_official.set_label(
                f"官网最新版本：豆包输入法 Windows v{v}（发布于 {dt} · {compat}）\n"
                "下载与解包全程在本地完成，完成后立即启用打字、语音与账号登录。"
            )
        else:
            self.lbl_official.set_label(
                f"暂无法直连官网检测版本（{res.get('message', '')}），你仍可从 https://shurufa.doubao.com/pc 下载后点击右侧导入本地安装包。"
            )

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.btn_auto.set_sensitive(not busy)
        self.btn_local.set_sensitive(not busy)
        self.progress.set_visible(busy)

    def _on_auto_download(self, _btn: Gtk.Button) -> None:
        self._start_install("official", "")

    def _on_pick_local(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.FileDialog(title="选择豆包输入法 Windows 安装包 (DoubaoIME_Installer_*.exe)")

        def _done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = d.open_finish(res)
            except GLib.Error:
                return
            if gfile and gfile.get_path():
                self._start_install("local", gfile.get_path())

        dlg.open(self, None, _done)

    def _start_install(self, source: str, path: str) -> None:
        self._set_busy(True)
        self.progress.set_fraction(0.05)
        self.progress.set_text("5%")
        self.lbl_stage.set_label("正在启动豆包核心部署任务...")

        def _started(res: dict[str, Any]) -> bool:
            if not res.get("ok"):
                self._set_busy(False)
                self.lbl_stage.set_label(f"启动失败：{res.get('message', '')}")
                return False
            if not self._poll_id:
                self._poll_id = GLib.timeout_add(350, self._poll)
            return False

        _run_bg(lambda: self.backend.core_install(source=source, installer_path=path), _started)

    def _poll(self) -> bool:
        def _got(res: dict[str, Any]) -> bool:
            job = res.get("job") if isinstance(res.get("job"), dict) else {}
            pct = max(0, min(100, int(job.get("percent", 0) or 0)))
            self.progress.set_fraction(pct / 100.0)
            self.progress.set_text(f"{pct}%")
            self.lbl_stage.set_label(str(job.get("message") or ""))
            if not job.get("running"):
                if self._poll_id:
                    GLib.source_remove(self._poll_id)
                    self._poll_id = 0
                self._set_busy(False)
                if job.get("phase") == "done" and job.get("ok"):
                    self._on_completed()
                    self.close()
                else:
                    self.progress.set_visible(False)
            return False

        _run_bg(lambda: self.backend.core_install_status(), _got)
        return True


class DoubaoSettingsWindow(Adw.ApplicationWindow):
    def __init__(
        self,
        app: Adw.Application,
        backend: BackendClient,
        initial_page: str = "account",
    ) -> None:
        super().__init__(application=app, title="豆包输入法设置")
        self.backend = backend
        self._loading = False
        self._current_page = initial_page if any(p[0] == initial_page for p in NAV_PAGES) else "account"
        self._snapshot: dict[str, Any] = {}
        self._mic_ids: list[str] = []
        self._fuzzy_flags = DEFAULT_FUZZY_MASK
        self._fuzzy_buttons: dict[int, Gtk.ToggleButton] = {}
        self._theme_mode = "system"
        self._font_level = 3
        self._voice_input_mode = "realtime"
        self._shortcut_labels: dict[str, Gtk.Label] = {}
        self._shortcut_bindings: dict[str, str] = {}
        self._latest_release_url = "https://github.com/yangmoulalala/fcitx5-doubao/releases"
        self._core_poll_id = 0
        self._setup_wizard_shown = False

        # Live mic meter state
        self._mic_meter_running = False
        self._mic_poll_id = 0
        self._mic_poll_inflight = False

        # Live voice tryout state
        self._tryout_active = False
        self._event_stop = threading.Event()
        self._event_thread: threading.Thread | None = None

        self.set_default_size(980, 680)
        self.set_size_request(760, 520)
        apply_doubao_css(self.get_display())

        self.toast_overlay = Adw.ToastOverlay()
        self.split = Adw.NavigationSplitView()
        self.split.set_min_sidebar_width(216)
        self.split.set_max_sidebar_width(250)
        self.split.set_sidebar_width_fraction(0.24)

        # ---- Sidebar ----
        sidebar_tv = Adw.ToolbarView()
        sb_hb = Adw.HeaderBar()
        sb_hb.set_show_title(False)
        sb_hb.set_show_end_title_buttons(False)
        sidebar_tv.add_top_bar(sb_hb)

        sb_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        brand_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        brand_row.add_css_class("doubao-sidebar-brand")
        brand_row.append(create_logo_widget(34, framed=False))
        brand_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        brand_txt.set_valign(Gtk.Align.CENTER)
        lbl_bname = Gtk.Label(label="豆包输入法", xalign=0.0)
        lbl_bname.add_css_class("doubao-brand-name")
        lbl_bver = Gtk.Label(label="Linux 原生适配 · v1.2.2.15", xalign=0.0)
        lbl_bver.add_css_class("doubao-brand-ver")
        brand_txt.append(lbl_bname)
        brand_txt.append(lbl_bver)
        brand_row.append(brand_txt)
        sb_box.append(brand_row)

        self.nav_list = Gtk.ListBox()
        self.nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.nav_list.add_css_class("doubao-nav-list")
        self._nav_rows: dict[str, Gtk.ListBoxRow] = {}
        for page_id, icon_name, label_txt in NAV_PAGES:
            row = Gtk.ListBoxRow()
            row._page_id = page_id  # type: ignore[attr-defined]
            row._page_title = label_txt  # type: ignore[attr-defined]
            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            ic = Gtk.Image.new_from_icon_name(icon_name)
            ic.set_pixel_size(18)
            lbl = Gtk.Label(label=label_txt, xalign=0.0)
            lbl.set_hexpand(True)
            hbox.append(ic)
            hbox.append(lbl)
            row.set_child(hbox)
            self.nav_list.append(row)
            self._nav_rows[page_id] = row

        self.nav_list.connect("row-selected", self._on_nav_selected)

        nav_sw = Gtk.ScrolledWindow()
        nav_sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        nav_sw.set_vexpand(True)
        nav_sw.set_child(self.nav_list)
        sb_box.append(nav_sw)

        # Sidebar footer live status badge
        sb_footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sb_footer.set_margin_top(8)
        sb_footer.set_margin_bottom(12)
        sb_footer.set_margin_start(14)
        sb_footer.set_margin_end(14)
        self.lbl_sb_status = Gtk.Label(label="● 检测中...", xalign=0.0)
        self.lbl_sb_status.add_css_class("doubao-caption")
        self.lbl_sb_status.set_hexpand(True)
        sb_footer.append(self.lbl_sb_status)

        btn_assist = Gtk.Button.new_from_icon_name("view-grid-symbolic")
        btn_assist.add_css_class("flat")
        btn_assist.set_tooltip_text("打开快捷浮窗（剪贴板 / 短语 / AI 整理）")
        btn_assist.connect("clicked", lambda *_: self._spawn_assist("clipboard"))
        sb_footer.append(btn_assist)
        sb_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        sb_box.append(sb_footer)

        sidebar_tv.set_content(sb_box)
        self.split.set_sidebar(Adw.NavigationPage.new(sidebar_tv, "豆包输入法"))

        # ---- Content Area ----
        content_tv = Adw.ToolbarView()
        c_hb = Adw.HeaderBar()
        self.win_title = Adw.WindowTitle.new("账号与云同步", "")
        c_hb.set_title_widget(self.win_title)

        btn_refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        btn_refresh.set_tooltip_text("刷新最新状态与配置")
        btn_refresh.connect("clicked", lambda *_: self.refresh_all())
        c_hb.pack_end(btn_refresh)
        content_tv.add_top_bar(c_hb)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(150)

        self.stack.add_named(self._build_account_page(), "account")
        self.stack.add_named(self._build_voice_page(), "voice")
        self.stack.add_named(self._build_keyboard_page(), "keyboard")
        self.stack.add_named(self._build_shortcuts_page(), "shortcuts")
        self.stack.add_named(self._build_phrases_page(), "phrases")
        self.stack.add_named(self._build_clipboard_page(), "clipboard")
        self.stack.add_named(self._build_ai_page(), "ai")
        self.stack.add_named(self._build_appearance_page(), "appearance")
        self.stack.add_named(self._build_about_page(), "about")

        content_tv.set_content(self.stack)
        self.content_page = Adw.NavigationPage.new(content_tv, "设置")
        self.split.set_content(self.content_page)

        self.toast_overlay.set_child(self.split)
        self.set_content(self.toast_overlay)

        self.connect("close-request", self._on_close_request)
        self.connect("notify::is-active", self._on_window_active_changed)

        # Start event listener for Voice Tryout live partial/commit updates
        self._event_thread = self.backend.start_event_listener(
            self._on_backend_push, self._event_stop
        )

        # Select initial page
        self.select_page(self._current_page)
        self.refresh_all()

    def toast(self, message: str, timeout: int = 2) -> None:
        t = Adw.Toast.new(message)
        t.set_timeout(timeout)
        self.toast_overlay.add_toast(t)

    def select_page(self, page_id: str) -> None:
        row = self._nav_rows.get(page_id)
        if row is not None:
            self.nav_list.select_row(row)

    def _on_nav_selected(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        page_id = getattr(row, "_page_id", "account")
        title = getattr(row, "_page_title", "设置")
        if self._current_page == "voice" and page_id != "voice":
            self._stop_mic_meter()
        self._current_page = page_id
        self.stack.set_visible_child_name(page_id)
        self.win_title.set_title(title)
        if page_id == "phrases":
            self._reload_phrases()
        elif page_id == "clipboard":
            self._reload_clipboard()
            self._reload_shortcuts()
        elif page_id == "shortcuts":
            self._reload_shortcuts()
        elif page_id == "about":
            self._reload_update_info()
            self._reload_core_info()

    def _on_window_active_changed(self, _win: Gtk.Window, _pspec: Any) -> None:
        if self.is_active() and self._current_page == "clipboard":
            self._reload_clipboard()

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self._stop_mic_meter()
        if self._core_poll_id:
            GLib.source_remove(self._core_poll_id)
            self._core_poll_id = 0
        if self._tryout_active:
            self._tryout_active = False
            threading.Thread(target=self.backend.voice_cancel, daemon=True).start()
        self._event_stop.set()
        return False

    # =========================================================================
    # Page 1: Account & Cloud Sync
    # =========================================================================

    def _build_account_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Hero Banner Group
        hero_grp = Adw.PreferencesGroup()
        self.hero_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.hero_box.add_css_class("doubao-hero-card")

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        top_row.append(create_logo_widget(48, framed=True))

        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        info_col.set_hexpand(True)
        info_col.set_valign(Gtk.Align.CENTER)

        title_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.lbl_hero_title = Gtk.Label(label="豆包账号检测中...", xalign=0.0)
        self.lbl_hero_title.add_css_class("doubao-hero-title")
        self.lbl_hero_pill = Gtk.Label(label="检测中")
        self.lbl_hero_pill.add_css_class("doubao-pill-warn")
        self.lbl_hero_pill.set_valign(Gtk.Align.CENTER)
        title_line.append(self.lbl_hero_title)
        title_line.append(self.lbl_hero_pill)

        self.lbl_hero_sub = Gtk.Label(label="正在连接豆包原生核心与云同步服务...", xalign=0.0)
        self.lbl_hero_sub.add_css_class("doubao-hero-sub")
        self.lbl_hero_sub.set_wrap(True)

        info_col.append(title_line)
        info_col.append(self.lbl_hero_sub)
        top_row.append(info_col)
        self.hero_box.append(top_row)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.btn_login = Gtk.Button(label="登录豆包账号")
        self.btn_login.add_css_class("doubao-hero-btn-primary")
        self.btn_login.connect("clicked", lambda *_: self._spawn_login(False))

        self.btn_account_mgr = Gtk.Button(label="账号管理")
        self.btn_account_mgr.add_css_class("doubao-hero-btn-glass")
        self.btn_account_mgr.connect("clicked", lambda *_: self._spawn_login(True))

        self.btn_logout = Gtk.Button(label="退出登录")
        self.btn_logout.add_css_class("doubao-hero-btn-danger")
        self.btn_logout.connect("clicked", self._on_logout)

        for b in (self.btn_login, self.btn_account_mgr, self.btn_logout):
            btn_row.append(b)
        self.hero_box.append(btn_row)
        hero_grp.add(self.hero_box)
        page.add(hero_grp)

        # Cloud Dictionary Sync Switches
        sync_grp = Adw.PreferencesGroup(
            title="云端词库与个性化同步",
            description="登录后由官方 ImeService.exe 自动与豆包云端双向同步词库，无需手动触发。",
        )
        self.sw_dict_sync = Adw.SwitchRow(
            title="开启账号词库云同步",
            subtitle="跨设备同步个人输入习惯、词频模型与自定义词库",
        )
        self.sw_dict_sync.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"dictionarySync": {"enabled": r.get_active()}}),
        )
        sync_grp.add(self.sw_dict_sync)

        self.sw_personal_dict = Adw.SwitchRow(
            title="个人词库自动记忆",
            subtitle="根据日常输入自动学习人名、专业术语与高频词组",
        )
        self.sw_personal_dict.connect(
            "notify::active",
            lambda r, _: self._patch_setting(
                {"dictionarySync": {"personalDictionaryEnabled": r.get_active()}}
            ),
        )
        sync_grp.add(self.sw_personal_dict)

        self.sw_sync_phrases = Adw.SwitchRow(
            title="常用语云端同步",
            subtitle="与豆包账号关联常用语配置",
        )
        self.sw_sync_phrases.connect(
            "notify::active",
            lambda r, _: self._patch_setting(
                {"dictionarySync": {"commonPhraseEnabled": r.get_active()}}
            ),
        )
        sync_grp.add(self.sw_sync_phrases)

        self.row_sync_telemetry = Adw.ActionRow(
            title="实时同步通道状态",
            subtitle="等待检测...",
        )
        self.lbl_sync_badge = Gtk.Label(label="待检测")
        self.lbl_sync_badge.add_css_class("doubao-badge-muted")
        self.lbl_sync_badge.set_valign(Gtk.Align.CENTER)
        self.row_sync_telemetry.add_suffix(self.lbl_sync_badge)
        sync_grp.add(self.row_sync_telemetry)

        page.add(sync_grp)
        return page

    # =========================================================================
    # Page 2: Voice Input
    # =========================================================================

    def _build_voice_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Visual Voice Mode Cards
        mode_grp = Adw.PreferencesGroup(
            title="语音输入体验模式",
            description="基于 PipeWire 16kHz 采集与官方 SAMICore 大模型语音引擎，识别结果直出当前光标。",
        )
        cards_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        cards_row.set_homogeneous(True)

        self._voice_mode_cards: dict[str, Gtk.Button] = {}
        mode_specs = [
            (
                "realtime",
                "⚡ 实时出字模式",
                "边说边实时展示识别内容，松手即完成智能整理并上屏，日常聊天最流畅。",
            ),
            (
                "immersive",
                "✨ 沉浸整理模式",
                "专注一口气说完长段内容，结束后由豆包大模型统一润色标点与逻辑结构。",
            ),
        ]
        for key, title, desc in mode_specs:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.add_css_class("doubao-select-card")
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            lbl_t = Gtk.Label(label=title, xalign=0.0)
            lbl_t.add_css_class("heading")
            lbl_d = Gtk.Label(label=desc, xalign=0.0)
            lbl_d.add_css_class("doubao-caption")
            lbl_d.set_wrap(True)
            inner.append(lbl_t)
            inner.append(lbl_d)
            btn.set_child(inner)
            btn.connect("clicked", lambda _b, k=key: self._select_voice_mode(k))
            self._voice_mode_cards[key] = btn
            cards_row.append(btn)

        mode_grp.add(cards_row)

        # Right Alt Gesture Tip Banner
        tip_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        tip_box.add_css_class("doubao-section-hint")
        tip_box.set_margin_top(10)
        tip_ic = Gtk.Image.new_from_icon_name("audio-input-microphone-symbolic")
        tip_ic.set_pixel_size(22)
        tip_lbl = Gtk.Label(
            label="快捷键手势：长按 右 Alt 说话（松手自动上屏） · 双击 右 Alt 免提持续说（再按结束） · 说话中按 Esc 取消",
            xalign=0.0,
        )
        tip_lbl.set_wrap(True)
        tip_lbl.set_hexpand(True)
        tip_box.append(tip_ic)
        tip_box.append(tip_lbl)
        mode_grp.add(tip_box)
        page.add(mode_grp)

        # Voice Processing Settings
        proc_grp = Adw.PreferencesGroup(title="智能润色与标点")
        self.sw_voice_smart_text = Adw.SwitchRow(
            title="语音 AI 智能文字整理",
            subtitle="自动去除“嗯、啊、那个”等口语停顿词并优化断句排版",
        )
        self.sw_voice_smart_text.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"voice": {"smartTextEnabled": r.get_active()}}),
        )
        proc_grp.add(self.sw_voice_smart_text)

        self.row_global_voice = Adw.ComboRow(
            title="全局语音模式",
            subtitle="控制免提长语音时的断句行为",
            model=Gtk.StringList.new([lbl for _, lbl in GLOBAL_VOICE_MODES]),
        )
        self.row_global_voice.connect("notify::selected", self._on_global_voice_changed)
        proc_grp.add(self.row_global_voice)

        self.row_punct_mode = Adw.ComboRow(
            title="标点后处理策略",
            subtitle="决定语音识别结果末尾及句中标点的保留方式",
            model=Gtk.StringList.new([lbl for _, lbl in PUNCT_MODES]),
        )
        self.row_punct_mode.connect("notify::selected", self._on_punct_mode_changed)
        proc_grp.add(self.row_punct_mode)

        self.sw_zh_num_space = Adw.SwitchRow(
            title="中文与数字/英文之间自动加空格",
            subtitle="例如将“今天是2026年”优化为“今天是 2026 年”",
        )
        self.sw_zh_num_space.connect(
            "notify::active",
            lambda r, _: self._patch_setting(
                {"voice": {"enableSpaceBetweenZhAndNum": r.get_active()}}
            ),
        )
        proc_grp.add(self.sw_zh_num_space)

        self.sw_space_newline = Adw.SwitchRow(
            title="换行处智能保留空格",
            subtitle="多段口述换行时自动保持清晰排版间距",
        )
        self.sw_space_newline.connect(
            "notify::active",
            lambda r, _: self._patch_setting(
                {"voice": {"spaceAtNewline": 1 if r.get_active() else 0}}
            ),
        )
        proc_grp.add(self.sw_space_newline)
        page.add(proc_grp)

        # Microphone Picker + 60fps Live Waveform Meter
        mic_grp = Adw.PreferencesGroup(title="麦克风设备与实时音量监测")
        self.row_mic = Adw.ComboRow(
            title="音频输入设备",
            subtitle="实时枚举 PipeWire / PulseAudio 录音设备",
            model=Gtk.StringList.new(["自动检测（系统默认）"]),
        )
        self.row_mic.connect("notify::selected", self._on_mic_changed)
        mic_grp.add(self.row_mic)

        meter_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        meter_card.set_margin_top(10)
        self.mic_waveform = MicWaveformWidget()
        meter_card.append(self.mic_waveform)

        meter_ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.lbl_mic_level = Gtk.Label(label="点击右侧按钮测试麦克风电平", xalign=0.0)
        self.lbl_mic_level.add_css_class("doubao-caption")
        self.lbl_mic_level.set_hexpand(True)
        self.btn_mic_test = Gtk.Button(label="开始检测麦克风")
        self.btn_mic_test.add_css_class("pill")
        self.btn_mic_test.connect("clicked", self._on_toggle_mic_meter)
        meter_ctrl.append(self.lbl_mic_level)
        meter_ctrl.append(self.btn_mic_test)
        meter_card.append(meter_ctrl)
        mic_grp.add(meter_card)
        page.add(mic_grp)

        # Live Voice Tryout Card
        try_grp = Adw.PreferencesGroup(
            title="豆包语音在线试说",
            description="无需切出窗口，直接测试完整麦克风录音 → 豆包云端识别 → 智能整理全链路。",
        )
        try_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        try_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        try_frame.add_css_class("doubao-ai-output-frame")
        self.lbl_tryout_text = Gtk.Label(
            label="点击“开始试说”，对着麦克风说一句话（例如：明天上午十点开会讨论项目进度）...",
            xalign=0.0,
        )
        self.lbl_tryout_text.set_wrap(True)
        self.lbl_tryout_text.set_selectable(True)
        self.lbl_tryout_text.set_margin_top(6)
        self.lbl_tryout_text.set_margin_bottom(6)
        self.lbl_tryout_text.set_margin_start(6)
        self.lbl_tryout_text.set_margin_end(6)
        try_frame.append(self.lbl_tryout_text)
        try_box.append(try_frame)

        try_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.btn_tryout = Gtk.Button(label="🎙 开始试说")
        self.btn_tryout.add_css_class("doubao-accent-pill")
        self.btn_tryout.connect("clicked", self._on_toggle_tryout)

        btn_try_copy = Gtk.Button(label="复制识别结果")
        btn_try_copy.add_css_class("pill")
        btn_try_copy.connect("clicked", self._on_copy_tryout)

        try_btns.append(self.btn_tryout)
        try_btns.append(btn_try_copy)
        try_box.append(try_btns)
        try_grp.add(try_box)
        page.add(try_grp)

        return page

    # =========================================================================
    # Page 3: Keyboard & Typing
    # =========================================================================

    def _build_keyboard_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Scheme group
        scheme_grp = Adw.PreferencesGroup(title="输入方案")
        self.row_kb_type = Adw.ComboRow(
            title="键盘模式",
            subtitle="自由切换全拼、双拼与五笔核心引擎",
            model=Gtk.StringList.new([lbl for _, lbl in KEYBOARD_TYPES]),
        )
        self.row_kb_type.connect("notify::selected", self._on_kb_type_changed)
        scheme_grp.add(self.row_kb_type)

        self.row_shuangpin = Adw.ComboRow(
            title="双拼方案",
            subtitle="支持小鹤、自然码、微软、搜狗等全部 8 种主流双拼方案",
            model=Gtk.StringList.new([lbl for _, lbl in SHUANGPIN_SCHEMES]),
        )
        self.row_shuangpin.connect("notify::selected", self._on_shuangpin_changed)
        scheme_grp.add(self.row_shuangpin)

        self.row_wubi = Adw.ComboRow(
            title="五笔编码版本",
            subtitle="在五笔模式下切换 86 版或 98 版字根方案",
            model=Gtk.StringList.new([lbl for _, lbl in WUBI_SCHEMES]),
        )
        self.row_wubi.connect("notify::selected", self._on_wubi_scheme_changed)
        scheme_grp.add(self.row_wubi)

        exp_wubi = Adw.ExpanderRow(
            title="五笔高级选项",
            subtitle="五笔拼音混输、编码提示与四码/五码自动上屏",
        )
        self.sw_wb_mix = Adw.SwitchRow(title="五笔拼音混输", subtitle="忘记拆字时可直接输拼音")
        self.sw_wb_mix.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"keyboard": {"enableWubiPinyinMix": r.get_active()}}),
        )
        self.sw_wb_hint = Adw.SwitchRow(title="候选词显示五笔编码提示")
        self.sw_wb_hint.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"keyboard": {"showWubiCandidateHint": r.get_active()}}),
        )
        self.sw_wb_4th = Adw.SwitchRow(title="四码唯一自动上屏")
        self.sw_wb_4th.connect(
            "notify::active",
            lambda r, _: self._patch_setting(
                {"keyboard": {"enableWubiFourthCodeUniqueAutoCommit": r.get_active()}}
            ),
        )
        self.sw_wb_5th = Adw.SwitchRow(title="第五码顶字上屏")
        self.sw_wb_5th.connect(
            "notify::active",
            lambda r, _: self._patch_setting(
                {"keyboard": {"enableWubiFifthCodeAutoCommit": r.get_active()}}
            ),
        )
        for sw in (self.sw_wb_mix, self.sw_wb_hint, self.sw_wb_4th, self.sw_wb_5th):
            exp_wubi.add_row(sw)
        scheme_grp.add(exp_wubi)
        page.add(scheme_grp)

        # Default States
        def_grp = Adw.PreferencesGroup(title="默认状态与输出模式")
        self.sw_def_cn = Adw.SwitchRow(title="默认中文输入状态")
        self.sw_def_cn.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"keyboard": {"defaultChinese": r.get_active()}}),
        )
        self.sw_def_trad = Adw.SwitchRow(title="繁体中文输出", subtitle="同时切换当前实时繁简状态")
        self.sw_def_trad.connect("notify::active", self._on_trad_toggled)

        self.sw_def_full = Adw.SwitchRow(title="全角字符模式", subtitle="同时切换当前全/半角状态")
        self.sw_def_full.connect("notify::active", self._on_fullshape_toggled)

        for sw in (self.sw_def_cn, self.sw_def_trad, self.sw_def_full):
            def_grp.add(sw)
        page.add(def_grp)

        # Smart Typing Features
        smart_grp = Adw.PreferencesGroup(title="智能打字增强与 V 模式")
        self._kb_switches: dict[str, Adw.SwitchRow] = {}
        kb_switch_specs = [
            ("enableCloudCandidate", "云端大模型候选", "利用豆包云端语义模型提升长句、流行词与专业词汇准确率"),
            ("enableCorrect", "随打随纠错", "智能纠正误按邻键和拼音顺序颠倒"),
            ("enableEmoji", "Emoji 表情联想", "在候选词中自动联想对应 Emoji 表情"),
            ("enableKaomoji", "颜文字联想", "输入情绪词汇时推荐可爱颜文字"),
            ("enableVMode", "V 模式快捷工具", "输入 v12+34 计算、v128.5 大写金额、vrq 日期、vsj 时间、vfh 符号"),
            ("enableSmartCalculator", "智能算式计算", "输入数学算式自动在候选中呈现计算结果"),
            ("enableInlinePreedit", "行内嵌入式拼音预览", "在光标处直接预览正在输入的拼音串"),
            ("enableEnglishMode", "英文混合联想", "中文模式下流畅输入英文单词并联想补全"),
            ("enablePuncDirectAfterDigit", "数字后自动输入英文标点", "输入小数点 3.14 或时间 10:30 时自动切换为半角标点"),
            ("useSlashToDunhao", "斜杠 / 直接输出顿号、", "在中文状态下按 / 键快速输出中文顿号"),
        ]
        for key, title, sub in kb_switch_specs:
            row = Adw.SwitchRow(title=title, subtitle=sub)
            row.connect(
                "notify::active",
                lambda r, _p, k=key: self._patch_setting({"keyboard": {k: r.get_active()}}),
            )
            self._kb_switches[key] = row
            smart_grp.add(row)

        self.sw_assoc_phrase = Adw.SwitchRow(
            title="常用短语候选注入",
            subtitle="打字匹配到常用短语简码时自动置顶展示在候选框首页",
        )
        self.sw_assoc_phrase.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"association": {"commonPhraseEnabled": r.get_active()}}),
        )
        smart_grp.add(self.sw_assoc_phrase)

        v_hint = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        v_hint.add_css_class("doubao-section-hint")
        v_hint.set_margin_top(8)
        v_lbl = Gtk.Label(
            label="💡 V 模式口诀：v12+34*2（计算器） · v128.5（壹佰贰拾捌元伍角） · vrq（日期） · vsj（时间） · vfh（符号） · 方向键 ←/→/↑/↓ 选择，空格上屏",
            xalign=0.0,
        )
        v_lbl.set_wrap(True)
        v_hint.append(v_lbl)
        smart_grp.add(v_hint)
        page.add(smart_grp)

        # 15-item Official Fuzzy Pinyin Grid
        fuzzy_grp = Adw.PreferencesGroup(
            title="模糊音设置（全部 15 组官方规则）",
            description="勾选需要互通识别的声母与韵母组合，即时写入 ImeService.exe 原生 fuzzyFlags。",
        )
        self.sw_fuzzy = Adw.SwitchRow(title="启用模糊音")
        self.sw_fuzzy.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"keyboard": {"enableFuzzy": r.get_active()}}),
        )
        fuzzy_grp.add(self.sw_fuzzy)

        self.sw_smart_fuzzy = Adw.SwitchRow(
            title="智能模糊音自适应",
            subtitle="根据历史习惯自动权衡精确音与模糊音排序",
        )
        self.sw_smart_fuzzy.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"keyboard": {"enableSmartFuzzy": r.get_active()}}),
        )
        fuzzy_grp.add(self.sw_smart_fuzzy)

        fuzzy_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        fuzzy_card.set_margin_top(8)

        preset_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl_f = Gtk.Label(label="模糊音映射表", xalign=0.0)
        lbl_f.add_css_class("doubao-caption")
        lbl_f.set_hexpand(True)
        preset_row.append(lbl_f)

        for label_txt, mask in [("常用预设", DEFAULT_FUZZY_MASK), ("全选", 0x7FFF), ("清空", 0)]:
            b = Gtk.Button(label=label_txt)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, m=mask: self._apply_fuzzy_mask(m))
            preset_row.append(b)
        fuzzy_card.append(preset_row)

        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_max_children_per_line(5)
        flow.set_min_children_per_line(3)
        flow.set_row_spacing(8)
        flow.set_column_spacing(8)
        flow.set_homogeneous(True)

        for bit, label_txt in FUZZY_PAIRS:
            tb = Gtk.ToggleButton(label=label_txt)
            tb.add_css_class("doubao-fuzzy-chip")
            tb.connect("toggled", self._on_fuzzy_chip_toggled, bit)
            self._fuzzy_buttons[bit] = tb
            flow.append(tb)

        fuzzy_card.append(flow)
        fuzzy_grp.add(fuzzy_card)
        page.add(fuzzy_grp)

        return page

    # =========================================================================
    # Page 4: Shortcuts
    # =========================================================================

    def _build_shortcuts_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Global Quick-Assist Custom Shortcuts (GNOME gsettings synced)
        g_grp = Adw.PreferencesGroup(
            title="全局快捷面板热键（任意桌面窗口随时呼出）",
            description="直接同步至 GNOME 全局快捷键，点击「修改」即可录制任意组合键（如 Ctrl+Alt+V）。",
        )
        for action, title, sub in GLOBAL_SHORTCUT_SPECS:
            row = Adw.ActionRow(title=title, subtitle=sub)
            kbd = Gtk.Label(label="读取中...")
            kbd.add_css_class("doubao-kbd")
            kbd.set_valign(Gtk.Align.CENTER)
            self._shortcut_labels[action] = kbd

            btn_edit = Gtk.Button(label="修改")
            btn_edit.add_css_class("pill")
            btn_edit.set_valign(Gtk.Align.CENTER)
            btn_edit.connect("clicked", lambda _b, a=action, t=title: self._open_shortcut_recorder(a, t))

            row.add_suffix(kbd)
            row.add_suffix(btn_edit)
            g_grp.add(row)
        page.add(g_grp)

        grp = Adw.PreferencesGroup(title="中英文切换与候选翻页")
        self.row_lang_key = Adw.ComboRow(
            title="中英文快速切换键",
            subtitle="单按并松开即可在中文与英文输入状态间瞬间切换",
            model=Gtk.StringList.new([lbl for _, lbl in LANG_SWITCH_KEYS]),
        )
        self.row_lang_key.connect("notify::selected", self._on_lang_key_changed)
        grp.add(self.row_lang_key)

        self.sw_tp_comma = Adw.SwitchRow(title="使用 , / . 翻页", subtitle="逗号上一页、句号下一页")
        self.sw_tp_minus = Adw.SwitchRow(title="使用 - / = 翻页", subtitle="减号上一页、等号下一页")
        self.sw_tp_brack = Adw.SwitchRow(title="使用 [ / ] 翻页", subtitle="左方括号上一页、右方括号下一页")
        for sw in (self.sw_tp_comma, self.sw_tp_minus, self.sw_tp_brack):
            sw.connect("notify::active", lambda *_: self._on_turn_page_keys_changed())
            grp.add(sw)
        page.add(grp)

        hk_grp = Adw.PreferencesGroup(title="功能快捷键开关")
        self._hk_switches: dict[str, Adw.SwitchRow] = {}
        for key, title, sub in [
            ("enableJianfanHotkey", "启用简繁切换快捷键", "按下 Ctrl + Shift + F 实时切换简体/繁体"),
            ("enableFullHalfHotkey", "启用全/半角切换快捷键", "按下 Shift + Space 实时切换全角/半角"),
            ("enablePunctuationHotkey", "启用中英标点切换快捷键", "按下 Ctrl + . 实时切换中文/英文标点"),
            ("selectCandidateByPunctuation", "标点键直接上屏首选词", "打字时直接按标点，先上屏首候选词再输入该标点"),
            ("selectCandidateByCtrl", "Ctrl + 数字键选择候选词", "支持组合键快速选择指定序号候选词"),
        ]:
            sw = Adw.SwitchRow(title=title, subtitle=sub)
            sw.connect(
                "notify::active",
                lambda r, _p, k=key: self._patch_setting({"keyboard": {k: r.get_active()}}),
            )
            self._hk_switches[key] = sw
            hk_grp.add(sw)
        page.add(hk_grp)

        ref_grp = Adw.PreferencesGroup(title="快捷键速查表")
        for title, sub, keys in [
            ("按住语音输入", "长按说话，松手自动整理并直出到光标", "长按 右 Alt"),
            ("免提持续语音", "双击开始自由说，再次点击结束", "双击 右 Alt"),
            ("取消当前语音", "说话过程中随时放弃本次录音", "Esc"),
            ("V 模式超级工具", "计算器 / 大写金额 / 日期时间 / 特殊符号", "v + 内容"),
            ("简体 / 繁体切换", "立即切换 OpenCC 繁简模式", "Ctrl + Shift + F"),
            ("全角 / 半角切换", "立即切换字符全半角模式", "Shift + Space"),
            ("中文 / 英文标点", "立即切换中英文标点映射", "Ctrl + ."),
        ]:
            row = Adw.ActionRow(title=title, subtitle=sub)
            kbd = Gtk.Label(label=keys)
            kbd.add_css_class("doubao-kbd")
            kbd.set_valign(Gtk.Align.CENTER)
            row.add_suffix(kbd)
            ref_grp.add(row)
        page.add(ref_grp)
        return page

    # =========================================================================
    # Page 5: Common Phrases
    # =========================================================================

    def _build_phrases_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(22)
        box.set_margin_end(22)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.ent_phrase_search = Gtk.SearchEntry()
        self.ent_phrase_search.set_placeholder_text("搜索简码、分类或短语正文...")
        self.ent_phrase_search.set_hexpand(True)
        self.ent_phrase_search.connect("search-changed", lambda *_: self._reload_phrases())
        toolbar.append(self.ent_phrase_search)

        btn_add = Gtk.Button(label="+ 新建短语")
        btn_add.add_css_class("doubao-accent-pill")
        btn_add.connect("clicked", lambda *_: self._open_phrase_editor(None))
        toolbar.append(btn_add)

        btn_imp = Gtk.Button(label="导入")
        btn_imp.add_css_class("pill")
        btn_imp.connect("clicked", self._on_import_phrases)
        toolbar.append(btn_imp)

        btn_exp = Gtk.Button(label="导出")
        btn_exp.add_css_class("pill")
        btn_exp.connect("clicked", self._on_export_phrases)
        toolbar.append(btn_exp)
        box.append(toolbar)

        hint = Gtk.Label(
            label="提示：为短语设置简码（如 shijian）后，在任何输入框中打出该简码时，短语将直接出现在候选框第一位。",
            xalign=0.0,
        )
        hint.add_css_class("doubao-caption")
        hint.set_wrap(True)
        box.append(hint)

        self.phrases_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        sw.set_child(self.phrases_list_box)
        box.append(sw)

        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=640)
        clamp.set_child(box)
        return clamp

    # =========================================================================
    # Page 6: Clipboard History
    # =========================================================================

    def _build_clipboard_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(22)
        box.set_margin_end(22)

        top_grp = Adw.PreferencesGroup()
        self.sw_clip_enabled = Adw.SwitchRow(
            title="开启剪贴板历史记录",
            subtitle="自动记录系统剪贴板文本（本地私有存储，权限 0600，最多 200 条）",
        )
        self.sw_clip_enabled.connect("notify::active", self._on_clip_enabled_toggled)
        top_grp.add(self.sw_clip_enabled)

        self.row_clip_shortcut = Adw.ActionRow(
            title="快速呼出剪贴板浮窗快捷键",
            subtitle="在任意应用中按下此快捷键即可随时拉出剪贴板历史并一键上屏",
        )
        self.lbl_clip_kbd = Gtk.Label(label="Ctrl + Alt + V")
        self.lbl_clip_kbd.add_css_class("doubao-kbd")
        self.lbl_clip_kbd.set_valign(Gtk.Align.CENTER)

        btn_clip_rec = Gtk.Button(label="修改快捷键")
        btn_clip_rec.add_css_class("pill")
        btn_clip_rec.set_valign(Gtk.Align.CENTER)
        btn_clip_rec.connect("clicked", lambda *_: self._open_shortcut_recorder("clipboard", "剪贴板历史浮窗"))

        btn_clip_pop = Gtk.Button(label="立即弹出")
        btn_clip_pop.add_css_class("suggested-action")
        btn_clip_pop.add_css_class("pill")
        btn_clip_pop.set_valign(Gtk.Align.CENTER)
        btn_clip_pop.connect("clicked", lambda *_: self._spawn_assist("clipboard"))

        self.row_clip_shortcut.add_suffix(self.lbl_clip_kbd)
        self.row_clip_shortcut.add_suffix(btn_clip_rec)
        self.row_clip_shortcut.add_suffix(btn_clip_pop)
        top_grp.add(self.row_clip_shortcut)
        box.append(top_grp)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.ent_clip_search = Gtk.SearchEntry()
        self.ent_clip_search.set_placeholder_text("搜索剪贴板历史内容...")
        self.ent_clip_search.set_hexpand(True)
        self.ent_clip_search.connect("search-changed", lambda *_: self._reload_clipboard())
        toolbar.append(self.ent_clip_search)

        btn_ref = Gtk.Button(label="读取当前剪贴板")
        btn_ref.add_css_class("pill")
        btn_ref.set_tooltip_text("将系统当前剪贴板内容收录到历史列表")
        btn_ref.connect("clicked", self._on_clip_capture_current)
        toolbar.append(btn_ref)

        btn_clear = Gtk.Button(label="清空未置顶")
        btn_clear.add_css_class("destructive-action")
        btn_clear.add_css_class("pill")
        btn_clear.connect("clicked", self._on_clip_clear)
        toolbar.append(btn_clear)
        box.append(toolbar)

        self.clip_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        sw.set_child(self.clip_list_box)
        box.append(sw)

        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=640)
        clamp.set_child(box)
        return clamp

    # =========================================================================
    # Page 7: AI Smart Text Organize
    # =========================================================================

    def _build_ai_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(22)
        box.set_margin_end(22)

        banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        banner.add_css_class("doubao-section-hint")
        banner.append(create_logo_widget(28, framed=False))
        blbl = Gtk.Label(
            label="直连官方豆包大模型文字整理能力（ImeService Smart Organize）：一键去除口语冗余、补全标点、梳理语序与排版。",
            xalign=0.0,
        )
        blbl.set_wrap(True)
        blbl.set_hexpand(True)
        banner.append(blbl)
        box.append(banner)

        # Input Editor
        in_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl_in = Gtk.Label(label="原始文本", xalign=0.0)
        lbl_in.add_css_class("heading")
        lbl_in.set_hexpand(True)
        in_hdr.append(lbl_in)

        btn_paste = Gtk.Button(label="粘贴剪贴板")
        btn_paste.add_css_class("flat")
        btn_paste.connect("clicked", self._on_ai_paste)
        btn_demo = Gtk.Button(label="填入示例")
        btn_demo.add_css_class("flat")
        btn_demo.connect("clicked", self._on_ai_fill_demo)
        btn_clr = Gtk.Button(label="清空")
        btn_clr.add_css_class("flat")
        btn_clr.connect("clicked", lambda *_: self.tv_ai_in.get_buffer().set_text(""))
        for b in (btn_paste, btn_demo, btn_clr):
            in_hdr.append(b)
        box.append(in_hdr)

        in_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        in_frame.add_css_class("doubao-editor-frame")
        sw_in = Gtk.ScrolledWindow()
        sw_in.set_min_content_height(140)
        self.tv_ai_in = Gtk.TextView()
        self.tv_ai_in.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw_in.set_child(self.tv_ai_in)
        in_frame.append(sw_in)
        box.append(in_frame)

        # Action row
        act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.btn_ai_run = Gtk.Button(label="✨ 豆包 AI 智能整理")
        self.btn_ai_run.add_css_class("doubao-accent-pill")
        self.btn_ai_run.connect("clicked", self._on_ai_run)

        self.ai_spinner = Gtk.Spinner()
        self.lbl_ai_meta = Gtk.Label(label="", xalign=0.0)
        self.lbl_ai_meta.add_css_class("doubao-caption")
        self.lbl_ai_meta.set_hexpand(True)

        act_row.append(self.btn_ai_run)
        act_row.append(self.ai_spinner)
        act_row.append(self.lbl_ai_meta)
        box.append(act_row)

        # Output Editor
        out_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl_out = Gtk.Label(label="整理结果", xalign=0.0)
        lbl_out.add_css_class("heading")
        lbl_out.set_hexpand(True)
        out_hdr.append(lbl_out)

        btn_ai_commit = Gtk.Button(label="直接上屏")
        btn_ai_commit.add_css_class("pill")
        btn_ai_commit.connect("clicked", self._on_ai_commit)

        btn_ai_copy = Gtk.Button(label="复制结果")
        btn_ai_copy.add_css_class("pill")
        btn_ai_copy.connect("clicked", self._on_ai_copy)

        btn_ai_save = Gtk.Button(label="存为短语")
        btn_ai_save.add_css_class("flat")
        btn_ai_save.connect("clicked", self._on_ai_save_phrase)
        for b in (btn_ai_commit, btn_ai_copy, btn_ai_save):
            out_hdr.append(b)
        box.append(out_hdr)

        out_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        out_frame.add_css_class("doubao-ai-output-frame")
        out_frame.set_vexpand(True)
        sw_out = Gtk.ScrolledWindow()
        sw_out.set_min_content_height(150)
        sw_out.set_vexpand(True)
        self.tv_ai_out = Gtk.TextView()
        self.tv_ai_out.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw_out.set_child(self.tv_ai_out)
        out_frame.append(sw_out)
        box.append(out_frame)

        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=640)
        clamp.set_child(box)
        return clamp

    # =========================================================================
    # Page 8: Appearance & Runtime Health Dashboard
    # =========================================================================

    def _build_appearance_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Theme visual cards
        theme_grp = Adw.PreferencesGroup(
            title="外观主题与 Fcitx5 候选框皮肤",
            description="一键实时同步切换设置中心与桌面 Fcitx5 候选框（doubao-light / doubao-dark），无需重启输入法。",
        )
        cards = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        cards.set_homogeneous(True)
        self._theme_cards: dict[str, Gtk.Button] = {}
        for mode, title, sub in [
            ("system", "跟随系统", "自动适配浅色/深色"),
            ("light", "豆包浅色", "纯净白 · 豆包蓝"),
            ("dark", "豆包深色", "深邃夜 · 冰河蓝"),
        ]:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.add_css_class("doubao-select-card")
            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            vbox.set_halign(Gtk.Align.CENTER)
            preview = CandidateThemePreview(mode)
            lbl_t = Gtk.Label(label=title)
            lbl_t.add_css_class("heading")
            lbl_s = Gtk.Label(label=sub)
            lbl_s.add_css_class("doubao-caption")
            vbox.append(preview)
            vbox.append(lbl_t)
            vbox.append(lbl_s)
            btn.set_child(vbox)
            btn.connect("clicked", lambda _b, m=mode: self._select_theme_mode(m))
            self._theme_cards[mode] = btn
            cards.append(btn)
        theme_grp.add(cards)

        self.row_font_level = Adw.SpinRow.new_with_range(1, 5, 1)
        self.row_font_level.set_title("候选框字号等级")
        self.row_font_level.set_subtitle("1 (11pt) 至 5 (17pt)，修改后立即热更新 Fcitx5 候选框字号")
        self.row_font_level.set_value(3)
        self.row_font_level.connect("notify::value", self._on_font_level_changed)
        page.add(theme_grp)

        font_grp = Adw.PreferencesGroup(title="字体与排版")
        font_grp.add(self.row_font_level)
        page.add(font_grp)

        # Runtime Health Dashboard
        st_grp = Adw.PreferencesGroup(title="服务运行健康状态")
        self._status_badges: dict[str, Gtk.Label] = {}
        self._status_rows: dict[str, Adw.ActionRow] = {}
        for key, title, sub in [
            ("backend", "后端守护服务 (doubao_backend)", f"Socket: {self.backend.socket_path}"),
            ("ime", "豆包原生核心 (ImeService.exe · Wine 11.0)", "Headless Xvfb 沙盒运行"),
            ("voice", "语音输入通道 (PipeWire + SAMICore)", "支持长按与双击 右 Alt"),
            ("addon", "Fcitx5 桌面前端 (libdoubao.so)", f"Socket: {default_addon_sock_path()}"),
            ("did", "设备标识 (Device ID)", "等待读取..."),
        ]:
            row = Adw.ActionRow(title=title, subtitle=sub)
            badge = Gtk.Label(label="检测中")
            badge.add_css_class("doubao-badge-muted")
            badge.set_valign(Gtk.Align.CENTER)
            row.add_suffix(badge)
            self._status_rows[key] = row
            self._status_badges[key] = badge
            st_grp.add(row)

        act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        act_row.set_margin_top(12)
        btn_restart = Gtk.Button(label="重启豆包 Wine 核心引擎")
        btn_restart.add_css_class("pill")
        btn_restart.connect("clicked", self._on_restart_backend)

        btn_quick = Gtk.Button(label="打开快捷浮窗")
        btn_quick.add_css_class("pill")
        btn_quick.connect("clicked", lambda *_: self._spawn_assist("clipboard"))

        act_row.append(btn_restart)
        act_row.append(btn_quick)
        st_grp.add(act_row)
        page.add(st_grp)

        return page

    # =========================================================================
    # Page 9: About & Dual-Track Auto-Update (Adapter Layer + Doubao Core)
    # =========================================================================

    def _build_about_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # ---- Track A: Open-Source Adapter Layer ----
        hero_grp = Adw.PreferencesGroup(
            title="轨道一 · Linux 适配层（fcitx5-doubao）",
            description="开源适配层更新仅升级插件、语音守护、桥接程序与原生界面，绝不触碰豆包核心、账号登录态与词库。",
        )
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        hero.add_css_class("doubao-hero-card")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        top.append(create_logo_widget(48, framed=True))

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        col.set_hexpand(True)
        col.set_valign(Gtk.Align.CENTER)
        trow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.lbl_upd_title = Gtk.Label(label="fcitx5-doubao v1.1.0", xalign=0.0)
        self.lbl_upd_title.add_css_class("doubao-hero-title")
        self.lbl_upd_pill = Gtk.Label(label="版本检测中")
        self.lbl_upd_pill.add_css_class("doubao-pill-ok")
        self.lbl_upd_pill.set_valign(Gtk.Align.CENTER)
        trow.append(self.lbl_upd_title)
        trow.append(self.lbl_upd_pill)

        self.lbl_upd_sub = Gtk.Label(
            label="豆包输入法 Linux 原生适配（Fcitx5 + Wine 无头核心 + GTK4/libadwaita）",
            xalign=0.0,
        )
        self.lbl_upd_sub.add_css_class("doubao-hero-sub")
        self.lbl_upd_sub.set_wrap(True)
        col.append(trow)
        col.append(self.lbl_upd_sub)
        top.append(col)
        hero.append(top)

        brow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.btn_upd_check = Gtk.Button(label="检查适配层更新")
        self.btn_upd_check.add_css_class("doubao-hero-btn-primary")
        self.btn_upd_check.connect("clicked", self._on_check_update)

        self.btn_upd_apply = Gtk.Button(label="一键更新并重启")
        self.btn_upd_apply.add_css_class("doubao-hero-btn-glass")
        self.btn_upd_apply.set_sensitive(False)
        self.btn_upd_apply.connect("clicked", self._on_apply_update)

        self.btn_upd_github = Gtk.Button(label="GitHub 仓库")
        self.btn_upd_github.add_css_class("doubao-hero-btn-glass")
        self.btn_upd_github.connect("clicked", self._on_open_github)

        self.upd_spinner = Gtk.Spinner()
        for w in (self.btn_upd_check, self.btn_upd_apply, self.btn_upd_github, self.upd_spinner):
            brow.append(w)
        hero.append(brow)
        hero_grp.add(hero)
        page.add(hero_grp)

        # ---- Track B: Official Doubao Windows Core (Upgrade + ABI Pre-Check + Rollback) ----
        core_grp = Adw.PreferencesGroup(
            title="轨道二 · 豆包官方输入法核心（独立升级与一键回退）",
            description="官方核心按版本隔离存放，升级前自动执行 DLL 导出接口兼容性自检，保留历史版本支持 1 秒无损回退。",
        )
        self.row_core_active = Adw.ActionRow(
            title="当前运行核心：检测中...",
            subtitle="正在读取 Wine 沙盒版本目录与接口健康状态...",
        )
        self.lbl_core_compat_badge = Gtk.Label(label="检测中")
        self.lbl_core_compat_badge.add_css_class("doubao-badge-muted")
        self.lbl_core_compat_badge.set_valign(Gtk.Align.CENTER)
        self.lbl_core_abi_badge = Gtk.Label(label="自检中")
        self.lbl_core_abi_badge.add_css_class("doubao-badge-muted")
        self.lbl_core_abi_badge.set_valign(Gtk.Align.CENTER)
        self.row_core_active.add_suffix(self.lbl_core_compat_badge)
        self.row_core_active.add_suffix(self.lbl_core_abi_badge)
        core_grp.add(self.row_core_active)

        core_ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        core_ctrl.set_margin_top(10)
        self.btn_core_check = Gtk.Button(label="检查官网新版")
        self.btn_core_check.add_css_class("pill")
        self.btn_core_check.connect("clicked", self._on_core_check)

        self.btn_core_download = Gtk.Button(label="从官网下载并部署")
        self.btn_core_download.add_css_class("suggested-action")
        self.btn_core_download.add_css_class("pill")
        self.btn_core_download.connect("clicked", lambda *_: self._start_core_install("official", ""))

        self.btn_core_import = Gtk.Button(label="导入本地安装包 (.exe)")
        self.btn_core_import.add_css_class("pill")
        self.btn_core_import.connect("clicked", self._on_core_import_local)

        self.core_spinner = Gtk.Spinner()
        for w in (self.btn_core_check, self.btn_core_download, self.btn_core_import, self.core_spinner):
            core_ctrl.append(w)
        core_grp.add(core_ctrl)

        self.core_progress = Gtk.ProgressBar()
        self.core_progress.set_show_text(True)
        self.core_progress.set_margin_top(8)
        self.core_progress.set_visible(False)
        core_grp.add(self.core_progress)

        self.lbl_core_status = Gtk.Label(
            label="点击「检查官网新版」从 shurufa.doubao.com 获取最新官方 Windows 版本与 compat.json 兼容状态。",
            xalign=0.0,
        )
        self.lbl_core_status.add_css_class("doubao-caption")
        self.lbl_core_status.set_wrap(True)
        self.lbl_core_status.set_margin_top(6)
        core_grp.add(self.lbl_core_status)

        self.core_versions_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.core_versions_box.set_margin_top(10)
        core_grp.add(self.core_versions_box)
        page.add(core_grp)

        # Update Policy & GitHub Repo Group
        cfg_grp = Adw.PreferencesGroup(
            title="更新源与策略设置",
            description="支持 GitHub Releases（.deb / 预编译桥接 / 源码包）及 Git 仓库快进更新。",
        )
        self.sw_auto_check_upd = Adw.SwitchRow(
            title="启动时自动检查 GitHub 新版本",
            subtitle="定期查询配置仓库的最新 Release，发现新版时提示升级",
        )
        self.sw_auto_check_upd.connect(
            "notify::active",
            lambda r, _: self._save_update_config(auto_check=r.get_active()),
        )
        cfg_grp.add(self.sw_auto_check_upd)

        self.sw_ime_auto_upd = Adw.SwitchRow(
            title="豆包官方核心自动更新策略",
            subtitle="同步写入官方 ImeService.exe 的 update.automaticUpdateEnabled 选项",
        )
        self.sw_ime_auto_upd.connect(
            "notify::active",
            lambda r, _: self._patch_setting({"update": {"automaticUpdateEnabled": r.get_active()}}),
        )
        cfg_grp.add(self.sw_ime_auto_upd)

        self.row_github_repo = Adw.EntryRow(title="GitHub 仓库（owner/repo 或完整链接）")
        btn_save_repo = Gtk.Button(label="保存")
        btn_save_repo.add_css_class("pill")
        btn_save_repo.set_valign(Gtk.Align.CENTER)
        btn_save_repo.connect(
            "clicked",
            lambda *_: self._save_update_config(github_repo=self.row_github_repo.get_text()),
        )
        self.row_github_repo.add_suffix(btn_save_repo)
        cfg_grp.add(self.row_github_repo)
        page.add(cfg_grp)

        # Release Notes / Status Detail
        notes_grp = Adw.PreferencesGroup(title="适配层检查结果与更新日志")
        notes_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        notes_frame.add_css_class("doubao-editor-frame")
        self.lbl_upd_notes = Gtk.Label(
            label="点击上方「检查适配层更新」获取最新版本号与更新日志。",
            xalign=0.0,
        )
        self.lbl_upd_notes.set_wrap(True)
        self.lbl_upd_notes.set_selectable(True)
        self.lbl_upd_notes.set_margin_top(6)
        self.lbl_upd_notes.set_margin_bottom(6)
        self.lbl_upd_notes.set_margin_start(6)
        self.lbl_upd_notes.set_margin_end(6)
        notes_frame.append(self.lbl_upd_notes)
        notes_grp.add(notes_frame)
        page.add(notes_grp)

        return page

    # =========================================================================
    # Async Refresh & Binding
    # =========================================================================

    def _set_badge(self, lbl: Gtk.Label, text: str, level: str) -> None:
        for cls in ("doubao-badge-green", "doubao-badge-amber", "doubao-badge-red", "doubao-badge-muted"):
            lbl.remove_css_class(cls)
        lbl.add_css_class(f"doubao-badge-{level}")
        lbl.set_label(text)

    def _update_voice_card_styles(self) -> None:
        for k, btn in self._voice_mode_cards.items():
            btn.remove_css_class("doubao-select-card")
            btn.remove_css_class("doubao-select-card-active")
            btn.add_css_class(
                "doubao-select-card-active" if k == self._voice_input_mode else "doubao-select-card"
            )

    def _update_theme_card_styles(self) -> None:
        for m, btn in self._theme_cards.items():
            btn.remove_css_class("doubao-select-card")
            btn.remove_css_class("doubao-select-card-active")
            btn.add_css_class(
                "doubao-select-card-active" if m == self._theme_mode else "doubao-select-card"
            )

    def refresh_all(self) -> None:
        def _fetch() -> dict[str, Any]:
            st = self.backend.get_status(timeout=3.0)
            ok = bool(st.get("ok"))
            meta = self.backend.account_meta(timeout=3.0) if ok else {}
            cfg = self.backend.settings_rpc("settings.get", {}, timeout=3.0) if ok else {}
            acc = self.backend.settings_rpc("account.getStatus", {}, timeout=3.0) if ok else {}
            mics = self.backend.settings_rpc("settings.getMicrophoneList", {}, timeout=3.0) if ok else {}
            clip = self.backend.clipboard_list("", limit=1, timeout=3.0) if ok else {}
            addon = ping_unix_socket(default_addon_sock_path(), client_name="doubao-settings")
            return {
                "status": st,
                "meta": meta,
                "settings": cfg,
                "account": acc,
                "mics": mics,
                "clip": clip,
                "addon": addon,
            }

        def _apply(bundle: dict[str, Any]) -> bool:
            self._loading = True
            try:
                st = bundle.get("status", {})
                meta = bundle.get("meta", {})
                addon = bundle.get("addon", {})
                acc_pl = _extract_payload(bundle.get("account"))
                cfg_pl = _extract_payload(bundle.get("settings"))
                mics_pl = _extract_payload(bundle.get("mics"))
                snap = cfg_pl.get("snapshot") if isinstance(cfg_pl.get("snapshot"), dict) else cfg_pl
                self._snapshot = snap if isinstance(snap, dict) else {}

                if not st.get("ok"):
                    self.lbl_sb_status.set_label("● 后端离线")
                    self.lbl_sb_status.remove_css_class("doubao-status-dot-ok")
                    self.lbl_sb_status.add_css_class("doubao-status-dot-err")
                    self.lbl_hero_title.set_label("豆包后端未连接")
                    self.lbl_hero_pill.set_label("服务离线")
                    self.lbl_hero_sub.set_label("请检查 systemctl --user status fcitx5-doubao-backend.service")
                    self._set_badge(self._status_badges["backend"], "未运行", "red")
                    self._set_badge(self._status_badges["ime"], "离线", "red")
                    self._set_badge(self._status_badges["voice"], "不可用", "red")
                    return False

                ready = bool(st.get("backend_ready", False))
                did = str(meta.get("device_id") or "未分配")
                logged = bool(st.get("logged_in", False))
                uname = str(st.get("username") or st.get("user_id") or "")
                uid = str(st.get("user_id") or "")

                self.lbl_sb_status.set_label("● 引擎就绪" if ready else "● 启动中...")
                self.lbl_sb_status.remove_css_class("doubao-status-dot-err")
                if ready:
                    self.lbl_sb_status.add_css_class("doubao-status-dot-ok")

                # Account Hero Card
                self.hero_box.remove_css_class("doubao-hero-card")
                self.hero_box.remove_css_class("doubao-hero-card-guest")
                self.lbl_hero_pill.remove_css_class("doubao-pill-ok")
                self.lbl_hero_pill.remove_css_class("doubao-pill-warn")

                dic_info = acc_pl.get("dictionary") if isinstance(acc_pl.get("dictionary"), dict) else {}
                sync_info = dic_info.get("sync") if isinstance(dic_info.get("sync"), dict) else {}
                net_info = sync_info.get("network") if isinstance(sync_info.get("network"), dict) else {}

                if logged:
                    self.hero_box.add_css_class("doubao-hero-card")
                    self.lbl_hero_pill.add_css_class("doubao-pill-ok")
                    self.lbl_hero_title.set_label(f"已登录 · {uname or uid}")
                    cloud_on = bool(dic_info.get("cloud_sync_enabled", True))
                    self.lbl_hero_pill.set_label("云端同步中" if cloud_on else "已登录")
                    self.lbl_hero_sub.set_label(
                        f"账号 UID：{uid or uname}  ·  设备 ID：{did}\n"
                        f"账号词库：{dic_info.get('owner_kind', 'logged_in')} ({dic_info.get('phase', 'ready')})"
                    )
                    self.btn_login.set_label("切换账号")
                    self.btn_account_mgr.set_sensitive(True)
                    self.btn_logout.set_sensitive(True)
                else:
                    self.hero_box.add_css_class("doubao-hero-card-guest")
                    self.lbl_hero_pill.add_css_class("doubao-pill-warn")
                    self.lbl_hero_title.set_label("未登录豆包账号")
                    self.lbl_hero_pill.set_label("访客模式")
                    self.lbl_hero_sub.set_label(
                        f"登录后可跨端同步个人词库、输入习惯与常用语（本地打字与基础语音免登录也可用）\n设备 ID：{did}"
                    )
                    self.btn_login.set_label("立即登录")
                    self.btn_account_mgr.set_sensitive(False)
                    self.btn_logout.set_sensitive(False)

                # Sync Telemetry Row
                http_code = net_info.get("last_http_status")
                elapsed = net_info.get("elapsed_ms")
                dl_bytes = net_info.get("download_bytes")
                if logged and http_code == 200:
                    self.row_sync_telemetry.set_subtitle(
                        f"官方云同步正常 · HTTP {http_code} · 延迟 {elapsed}ms · 同步载荷 {dl_bytes}B"
                    )
                    self._set_badge(self.lbl_sync_badge, "已同步", "green")
                elif logged:
                    self.row_sync_telemetry.set_subtitle("已建立账号词库，等待下次云端心跳同步")
                    self._set_badge(self.lbl_sync_badge, "就绪", "green")
                else:
                    self.row_sync_telemetry.set_subtitle("登录豆包账号后自动开启跨端词库云同步")
                    self._set_badge(self.lbl_sync_badge, "未登录", "amber")

                # Dictionary Sync section
                ds = snap.get("dictionarySync") if isinstance(snap.get("dictionarySync"), dict) else {}
                self.sw_dict_sync.set_active(bool(ds.get("enabled", True)))
                self.sw_personal_dict.set_active(bool(ds.get("personalDictionaryEnabled", True)))
                self.sw_sync_phrases.set_active(bool(ds.get("commonPhraseEnabled", True)))

                # Voice section
                vc = snap.get("voice") if isinstance(snap.get("voice"), dict) else {}
                self._voice_input_mode = str(vc.get("inputMode") or "realtime")
                self._update_voice_card_styles()
                self.sw_voice_smart_text.set_active(bool(vc.get("smartTextEnabled", False)))
                self.row_global_voice.set_selected(
                    _index_of(GLOBAL_VOICE_MODES, str(vc.get("globalVoiceMode") or "continuous"))
                )
                self.row_punct_mode.set_selected(
                    _index_of(PUNCT_MODES, str(vc.get("punctuationPostProcessMode") or "keep_all"))
                )
                self.sw_zh_num_space.set_active(bool(vc.get("enableSpaceBetweenZhAndNum", False)))
                self.sw_space_newline.set_active(int(vc.get("spaceAtNewline", 1) or 0) != 0)

                # Microphones
                devices = mics_pl.get("devices") if isinstance(mics_pl.get("devices"), list) else []
                sel_mic = str(mics_pl.get("selectedMicrophoneId") or vc.get("selectedMicrophoneId") or "")
                if devices:
                    labels: list[str] = []
                    ids: list[str] = []
                    sel_idx = 0
                    for idx, dev in enumerate(devices):
                        if not isinstance(dev, dict):
                            continue
                        did_str = str(dev.get("id") or "")
                        name = str(dev.get("name") or did_str or "未知设备")
                        if dev.get("isDefault"):
                            name = f"{name}（系统默认）"
                        ids.append(did_str)
                        labels.append(name)
                        if sel_mic and did_str == sel_mic:
                            sel_idx = len(ids) - 1
                        elif not sel_mic and did_str == "ime_auto_detect_microphone_id":
                            sel_idx = len(ids) - 1
                    if labels:
                        self._mic_ids = ids
                        self.row_mic.set_model(Gtk.StringList.new(labels))
                        self.row_mic.set_selected(sel_idx)

                # Keyboard section
                kb = snap.get("keyboard") if isinstance(snap.get("keyboard"), dict) else {}
                kb_type = str(kb.get("keyboardType_v3") or kb.get("keyboardType") or "pinyin")
                self.row_kb_type.set_selected(_index_of(KEYBOARD_TYPES, kb_type))
                sp = str(kb.get("shuangpinScheme_v3") or kb.get("shuangpinScheme") or "xiaohe")
                self.row_shuangpin.set_selected(_index_of(SHUANGPIN_SCHEMES, sp))
                wb = str(kb.get("wubiScheme") or "86")
                self.row_wubi.set_selected(_index_of(WUBI_SCHEMES, wb))

                self.sw_wb_mix.set_active(bool(kb.get("enableWubiPinyinMix", True)))
                self.sw_wb_hint.set_active(bool(kb.get("showWubiCandidateHint", True)))
                self.sw_wb_4th.set_active(bool(kb.get("enableWubiFourthCodeUniqueAutoCommit", True)))
                self.sw_wb_5th.set_active(bool(kb.get("enableWubiFifthCodeAutoCommit", False)))

                self.sw_def_cn.set_active(bool(kb.get("defaultChinese", True)))
                self.sw_def_trad.set_active(bool(st.get("is_traditional", kb.get("defaultTraditional", False))))
                self.sw_def_full.set_active(bool(st.get("is_fullshape", kb.get("defaultFullShape", False))))

                for key, sw in self._kb_switches.items():
                    sw.set_active(bool(kb.get(key, True)))
                assoc = snap.get("association") if isinstance(snap.get("association"), dict) else {}
                self.sw_assoc_phrase.set_active(bool(assoc.get("commonPhraseEnabled", True)))

                # Fuzzy flags
                self.sw_fuzzy.set_active(bool(kb.get("enableFuzzy", False)))
                self.sw_smart_fuzzy.set_active(bool(kb.get("enableSmartFuzzy", True)))
                self._fuzzy_flags = int(kb.get("fuzzyFlags", DEFAULT_FUZZY_MASK) or 0)
                for bit, btn in self._fuzzy_buttons.items():
                    btn.set_active(bool(self._fuzzy_flags & bit))

                # Shortcuts
                lkey = str(kb.get("languageSwitchKey") or "shift")
                self.row_lang_key.set_selected(_index_of(LANG_SWITCH_KEYS, lkey))
                tp = set(kb.get("turnPageKeys") or ["comma_period", "minus_equal", "brackets"])
                self.sw_tp_comma.set_active("comma_period" in tp)
                self.sw_tp_minus.set_active("minus_equal" in tp)
                self.sw_tp_brack.set_active("brackets" in tp)
                for key, sw in self._hk_switches.items():
                    sw.set_active(bool(kb.get(key, False)))

                # Clipboard (authoritative state comes from local clipboard.json via clipboard_list)
                clip_res = bundle.get("clip") if isinstance(bundle.get("clip"), dict) else {}
                if clip_res.get("ok") and "enabled" in clip_res:
                    self.sw_clip_enabled.set_active(bool(clip_res.get("enabled", True)))
                else:
                    self.sw_clip_enabled.set_active(True)

                # Official update policy
                upd_snap = snap.get("update") if isinstance(snap.get("update"), dict) else {}
                self.sw_ime_auto_upd.set_active(bool(upd_snap.get("automaticUpdateEnabled", True)))

                # Refresh custom global shortcuts & dual-track updater metadata
                self._reload_shortcuts()
                self._reload_update_info()
                self._reload_core_info()

                if st.get("setup_required") and not self._setup_wizard_shown:
                    self._setup_wizard_shown = True
                    GLib.idle_add(self.open_setup_wizard)

                # Appearance
                app_snap = snap.get("appearance") if isinstance(snap.get("appearance"), dict) else {}
                self._theme_mode = str(app_snap.get("themeMode") or "system").lower()
                self._font_level = max(1, min(5, int(app_snap.get("fontLevel", 3) or 3)))
                self._update_theme_card_styles()
                apply_adw_color_scheme(self._theme_mode)
                self.row_font_level.set_value(self._font_level)

                # Health dashboard
                self._set_badge(self._status_badges["backend"], "运行中", "green")
                self._set_badge(
                    self._status_badges["ime"],
                    "已就绪" if ready else "启动中",
                    "green" if ready else "amber",
                )
                self._set_badge(
                    self._status_badges["voice"],
                    "可用" if st.get("voice_available") else "离线",
                    "green" if st.get("voice_available") else "amber",
                )
                self._set_badge(
                    self._status_badges["addon"],
                    "已连接" if addon.get("ok") else "未连接",
                    "green" if addon.get("ok") else "amber",
                )
                self._status_rows["did"].set_subtitle(did)
                self._set_badge(
                    self._status_badges["did"],
                    "已分配" if did and did != "未分配" else "待分配",
                    "green" if did and did != "未分配" else "amber",
                )
            finally:
                self._loading = False
            return False

        _run_bg(_fetch, _apply)

    # =========================================================================
    # Settings Mutations
    # =========================================================================

    def _patch_setting(self, patch: dict[str, Any], toast_msg: str = "设置已保存") -> None:
        if self._loading:
            return

        def _do() -> dict[str, Any]:
            return self.backend.settings_rpc("settings.update", {"patch": patch}, timeout=4.0)

        def _done(res: dict[str, Any]) -> bool:
            if res.get("ok"):
                self.toast(toast_msg, timeout=1)
            else:
                self.toast(f"保存失败：{res.get('message', res.get('error', ''))}", timeout=3)
            return False

        _run_bg(_do, _done)

    def _select_voice_mode(self, mode: str) -> None:
        self._voice_input_mode = mode
        self._update_voice_card_styles()
        self._patch_setting({"voice": {"inputMode": mode}}, f"已切换至{'实时出字' if mode == 'realtime' else '沉浸整理'}模式")

    def _on_global_voice_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(GLOBAL_VOICE_MODES):
            self._patch_setting({"voice": {"globalVoiceMode": GLOBAL_VOICE_MODES[idx][0]}})

    def _on_punct_mode_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(PUNCT_MODES):
            self._patch_setting({"voice": {"punctuationPostProcessMode": PUNCT_MODES[idx][0]}})

    def _on_mic_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading or not self._mic_ids:
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._mic_ids):
            mic_id = self._mic_ids[idx]
            self._patch_setting({"voice": {"selectedMicrophoneId": mic_id}}, "麦克风设备已更新")
            if self._mic_meter_running:
                self._stop_mic_meter()
                self._start_mic_meter()

    # ---- Live 60fps Mic Meter ----

    def _on_toggle_mic_meter(self, _btn: Gtk.Button) -> None:
        if self._mic_meter_running:
            self._stop_mic_meter()
        else:
            self._start_mic_meter()

    def _start_mic_meter(self) -> None:
        if self._mic_meter_running:
            return
        self._mic_meter_running = True
        self.btn_mic_test.set_label("停止检测")
        self.lbl_mic_level.set_label("正在采集麦克风音频...")
        self.mic_waveform.set_active(True)

        sel_id = ""
        idx = self.row_mic.get_selected()
        if 0 <= idx < len(self._mic_ids):
            sel_id = self._mic_ids[idx]
            if sel_id == "ime_auto_detect_microphone_id":
                sel_id = ""

        def _start() -> dict[str, Any]:
            return self.backend.settings_rpc("settings.startMicMeter", {"deviceId": sel_id}, timeout=4.0)

        def _started(res: dict[str, Any]) -> bool:
            if not self._mic_meter_running:
                return False
            if not res.get("ok"):
                self.toast("启动麦克风监测失败")
                self._stop_mic_meter()
                return False
            self._mic_poll_id = GLib.timeout_add(75, self._poll_mic_level)
            return False

        _run_bg(_start, _started)

    def _poll_mic_level(self) -> bool:
        if not self._mic_meter_running:
            self._mic_poll_id = 0
            return False
        if self._mic_poll_inflight:
            return True
        self._mic_poll_inflight = True

        def _get() -> dict[str, Any]:
            return self.backend.settings_rpc("settings.getMicLevel", {}, timeout=1.5)

        def _got(res: dict[str, Any]) -> bool:
            self._mic_poll_inflight = False
            if not self._mic_meter_running:
                return False
            pl = _extract_payload(res)
            amp = float(pl.get("amplitude", 0.0) or 0.0)
            self.mic_waveform.set_amplitude(amp)
            pct = min(100, int(round(amp * 100)))
            self.lbl_mic_level.set_label(f"实时输入音量：{pct}%（对着麦克风说话以观察波形）")
            return False

        _run_bg(_get, _got)
        return True

    def _stop_mic_meter(self) -> None:
        if not self._mic_meter_running:
            return
        self._mic_meter_running = False
        if self._mic_poll_id:
            GLib.source_remove(self._mic_poll_id)
            self._mic_poll_id = 0
        self.mic_waveform.stop()
        self.btn_mic_test.set_label("开始检测麦克风")
        self.lbl_mic_level.set_label("麦克风监测已停止")
        threading.Thread(
            target=lambda: self.backend.settings_rpc("settings.stopMicMeter", {}, timeout=2.0),
            daemon=True,
        ).start()

    # ---- Live Voice Tryout ----

    def _on_toggle_tryout(self, _btn: Gtk.Button) -> None:
        if not self._tryout_active:
            self._tryout_active = True
            self.btn_tryout.set_label("⏹ 结束并整理")
            self.btn_tryout.remove_css_class("doubao-accent-pill")
            self.btn_tryout.add_css_class("doubao-voice-rec-btn")
            self.lbl_tryout_text.set_label("🎙 正在聆听，请对着麦克风说话...")
            self._start_mic_meter()
            _run_bg(
                lambda: self.backend.voice_start(),
                lambda res: self._on_tryout_started(res) or False,
            )
        else:
            self._tryout_active = False
            self.btn_tryout.set_label("⏳ 正在智能整理...")
            self.btn_tryout.set_sensitive(False)
            self._stop_mic_meter()
            _run_bg(
                lambda: self.backend.voice_stop(),
                lambda _res: self._on_tryout_stopped() or False,
            )

    def _on_tryout_started(self, res: dict[str, Any]) -> None:
        if not res.get("ok"):
            self._tryout_active = False
            self._reset_tryout_button()
            self._stop_mic_meter()
            self.lbl_tryout_text.set_label(f"启动语音试说失败：{res.get('message', '')}")

    def _on_tryout_stopped(self) -> None:
        GLib.timeout_add(1800, self._reset_tryout_button)

    def _reset_tryout_button(self) -> bool:
        self.btn_tryout.set_sensitive(True)
        self.btn_tryout.set_label("🎙 开始试说")
        self.btn_tryout.remove_css_class("doubao-voice-rec-btn")
        self.btn_tryout.add_css_class("doubao-accent-pill")
        return False

    def _on_backend_push(self, msg: dict[str, Any]) -> None:
        op = str(msg.get("op") or "")
        if op not in ("voice_partial", "voice_commit", "voice_done", "voice_error"):
            return

        def _ui() -> bool:
            if op == "voice_partial":
                txt = str(msg.get("text") or "")
                if txt:
                    self.lbl_tryout_text.set_label(f"🎙 识别中：{txt}")
            elif op == "voice_commit":
                txt = str(msg.get("text") or "")
                self._tryout_active = False
                self._stop_mic_meter()
                self._reset_tryout_button()
                if txt:
                    self.lbl_tryout_text.set_label(txt)
                    self.toast("语音识别完成")
            elif op == "voice_done":
                self._tryout_active = False
                self._stop_mic_meter()
                self._reset_tryout_button()
            elif op == "voice_error":
                self._tryout_active = False
                self._stop_mic_meter()
                self._reset_tryout_button()
                self.lbl_tryout_text.set_label(f"语音提示：{msg.get('message', '识别中断')}")
            return False

        GLib.idle_add(_ui)

    def _on_copy_tryout(self, _btn: Gtk.Button) -> None:
        txt = self.lbl_tryout_text.get_label().strip()
        if txt and not txt.startswith("点击“开始试说”"):
            copy_to_clipboard(txt, self)
            self.toast("已复制语音识别结果")

    # ---- Keyboard & Fuzzy Callbacks ----

    def _on_kb_type_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(KEYBOARD_TYPES):
            val = KEYBOARD_TYPES[idx][0]
            self._patch_setting({"keyboard": {"keyboardType": val, "keyboardType_v3": val}})

    def _on_shuangpin_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(SHUANGPIN_SCHEMES):
            val = SHUANGPIN_SCHEMES[idx][0]
            self._patch_setting({"keyboard": {"shuangpinScheme": val, "shuangpinScheme_v3": val}})

    def _on_wubi_scheme_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(WUBI_SCHEMES):
            self._patch_setting({"keyboard": {"wubiScheme": WUBI_SCHEMES[idx][0]}})

    def _on_trad_toggled(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if self._loading:
            return
        val = row.get_active()
        self._patch_setting({"keyboard": {"defaultTraditional": val}})
        _run_bg(
            lambda: self.backend.call("set_input_state", {"input_type": 3, "state": val}),
            lambda _r: False,
        )

    def _on_fullshape_toggled(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if self._loading:
            return
        val = row.get_active()
        self._patch_setting({"keyboard": {"defaultFullShape": val}})
        _run_bg(
            lambda: self.backend.call("set_input_state", {"input_type": 2, "state": val}),
            lambda _r: False,
        )

    def _on_fuzzy_chip_toggled(self, btn: Gtk.ToggleButton, bit: int) -> None:
        if self._loading:
            return
        if btn.get_active():
            self._fuzzy_flags |= bit
        else:
            self._fuzzy_flags &= ~bit
        self._patch_setting({"keyboard": {"fuzzyFlags": self._fuzzy_flags}}, "模糊音配置已更新")

    def _apply_fuzzy_mask(self, mask: int) -> None:
        self._loading = True
        try:
            self._fuzzy_flags = mask
            for bit, btn in self._fuzzy_buttons.items():
                btn.set_active(bool(mask & bit))
        finally:
            self._loading = False
        self._patch_setting({"keyboard": {"fuzzyFlags": self._fuzzy_flags}}, "已更新模糊音预设")

    # ---- Shortcuts Callbacks ----

    def _on_lang_key_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        if self._loading:
            return
        idx = row.get_selected()
        if 0 <= idx < len(LANG_SWITCH_KEYS):
            val = LANG_SWITCH_KEYS[idx][0]
            self._patch_setting(
                {
                    "keyboard": {
                        "languageSwitchKey": val,
                        "useShift": val == "shift",
                        "useCtrl": val == "ctrl",
                    }
                }
            )

    def _on_turn_page_keys_changed(self) -> None:
        if self._loading:
            return
        keys: list[str] = []
        if self.sw_tp_comma.get_active():
            keys.append("comma_period")
        if self.sw_tp_minus.get_active():
            keys.append("minus_equal")
        if self.sw_tp_brack.get_active():
            keys.append("brackets")
        self._patch_setting({"keyboard": {"turnPageKeys": keys}})

    # =========================================================================
    # Phrases CRUD, Import & Export
    # =========================================================================

    def _clear_box(self, box: Gtk.Box) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _reload_phrases(self) -> None:
        q = self.ent_phrase_search.get_text().strip()
        _run_bg(
            lambda: self.backend.phrases_list(q),
            lambda res: self._render_phrases(res) or False,
        )

    def _render_phrases(self, res: dict[str, Any]) -> None:
        self._clear_box(self.phrases_list_box)
        items = res.get("items") if isinstance(res.get("items"), list) else []
        if not items:
            empty = Adw.StatusPage(
                icon_name="format-text-rich-symbolic",
                title="暂无匹配的常用短语",
                description="点击右上角“新建短语”添加常用回复、邮箱或代码片段",
            )
            self.phrases_list_box.append(empty)
            return

        for item in items:
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            card.add_css_class("doubao-item-card")

            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            left.set_hexpand(True)

            meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            if item.get("pinned"):
                pin_lbl = Gtk.Label(label="★ 置顶")
                pin_lbl.add_css_class("doubao-badge-amber")
                meta_row.append(pin_lbl)
            code = str(item.get("code") or "")
            if code:
                c_lbl = Gtk.Label(label=code)
                c_lbl.add_css_class("doubao-badge-blue")
                meta_row.append(c_lbl)
            cat = str(item.get("category") or "默认")
            cat_lbl = Gtk.Label(label=cat)
            cat_lbl.add_css_class("doubao-badge-muted")
            meta_row.append(cat_lbl)
            left.append(meta_row)

            body_lbl = Gtk.Label(label=str(item.get("text") or ""), xalign=0.0)
            body_lbl.set_wrap(True)
            body_lbl.set_lines(3)
            body_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            left.append(body_lbl)
            card.append(left)

            btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            btns.set_valign(Gtk.Align.CENTER)

            b_ins = Gtk.Button(label="上屏")
            b_ins.add_css_class("flat")
            b_ins.connect("clicked", lambda _b, t=str(item["text"]): self._direct_commit(t))

            b_cp = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
            b_cp.add_css_class("flat")
            b_cp.set_tooltip_text("复制")
            b_cp.connect("clicked", lambda _b, t=str(item["text"]): self._copy_with_toast(t))

            b_pin = Gtk.Button.new_from_icon_name(
                "starred-symbolic" if item.get("pinned") else "non-starred-symbolic"
            )
            b_pin.add_css_class("flat")
            b_pin.set_tooltip_text("置顶 / 取消置顶")
            b_pin.connect("clicked", lambda _b, it=dict(item): self._toggle_phrase_pin(it))

            b_ed = Gtk.Button.new_from_icon_name("document-edit-symbolic")
            b_ed.add_css_class("flat")
            b_ed.set_tooltip_text("编辑")
            b_ed.connect("clicked", lambda _b, it=dict(item): self._open_phrase_editor(it))

            b_del = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            b_del.add_css_class("flat")
            b_del.set_tooltip_text("删除")
            b_del.connect("clicked", lambda _b, pid=str(item["id"]): self._delete_phrase(pid))

            for b in (b_ins, b_cp, b_pin, b_ed, b_del):
                btns.append(b)
            card.append(btns)
            self.phrases_list_box.append(card)

    def _open_phrase_editor(self, item: dict[str, Any] | None) -> None:
        def _save(payload: dict[str, Any]) -> None:
            _run_bg(
                lambda: self.backend.phrases_upsert(payload),
                lambda res: (
                    self.toast("短语已保存" if res.get("ok") else f"保存失败：{res.get('message', '')}"),
                    self._reload_phrases(),
                )
                and False,
            )

        dlg = PhraseEditorWindow(self, item, _save)
        dlg.present()

    def _toggle_phrase_pin(self, item: dict[str, Any]) -> None:
        item["pinned"] = not bool(item.get("pinned", False))
        _run_bg(
            lambda: self.backend.phrases_upsert(item),
            lambda _r: self._reload_phrases() or False,
        )

    def _delete_phrase(self, pid: str) -> None:
        _run_bg(
            lambda: self.backend.phrases_delete(pid),
            lambda _r: (self.toast("已删除短语"), self._reload_phrases()) and False,
        )

    def _on_export_phrases(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.FileDialog(title="导出常用短语 (JSON)")
        dlg.set_initial_name("doubao-phrases.json")

        def _done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = d.save_finish(res)
            except GLib.Error:
                return
            if not gfile or not gfile.get_path():
                return
            out_path = pathlib.Path(gfile.get_path())

            def _do() -> dict[str, Any]:
                r = self.backend.phrases_list("")
                items = r.get("items") or []
                out_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
                return {"ok": True, "count": len(items)}

            _run_bg(_do, lambda r: self.toast(f"已导出 {r.get('count', 0)} 条常用短语") or False)

        dlg.save(self, None, _done)

    def _on_import_phrases(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.FileDialog(title="导入常用短语 (JSON)")

        def _done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = d.open_finish(res)
            except GLib.Error:
                return
            if not gfile or not gfile.get_path():
                return
            in_path = pathlib.Path(gfile.get_path())

            def _do() -> dict[str, Any]:
                data = json.loads(in_path.read_text(encoding="utf-8"))
                count = 0
                if isinstance(data, list):
                    for it in data:
                        if isinstance(it, dict) and it.get("text"):
                            self.backend.phrases_upsert(it)
                            count += 1
                return {"ok": True, "count": count}

            _run_bg(
                _do,
                lambda r: (self.toast(f"已导入 {r.get('count', 0)} 条短语"), self._reload_phrases()) and False,
            )

        dlg.open(self, None, _done)

    # =========================================================================
    # Clipboard History
    # =========================================================================

    def _on_clip_enabled_toggled(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if self._loading:
            return
        en = row.get_active()
        _run_bg(
            lambda: self.backend.clipboard_action("set_enabled", enabled=en),
            lambda res: self.toast(
                ("已开启剪贴板历史记录" if en else "已关闭剪贴板历史记录")
                if res.get("ok")
                else "保存剪贴板设置失败"
            )
            or False,
        )

    def _reload_clipboard(self) -> None:
        q = self.ent_clip_search.get_text().strip()
        _run_bg(
            lambda: self.backend.clipboard_list(q),
            lambda res: self._render_clipboard(res) or False,
        )

    def _render_clipboard(self, res: dict[str, Any]) -> None:
        if res.get("ok") and "enabled" in res:
            prev_loading = self._loading
            self._loading = True
            try:
                self.sw_clip_enabled.set_active(bool(res.get("enabled", True)))
            finally:
                self._loading = prev_loading
        self._clear_box(self.clip_list_box)
        items = res.get("items") if isinstance(res.get("items"), list) else []
        if not items:
            empty = Adw.StatusPage(
                icon_name="edit-paste-symbolic",
                title="剪贴板历史为空",
                description="复制任意文本后将自动记录在此处，支持搜索、置顶与一键直出光标",
            )
            self.clip_list_box.append(empty)
            return

        for item in items:
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            card.add_css_class("doubao-item-card")

            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            left.set_hexpand(True)

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            if item.get("pinned"):
                p = Gtk.Label(label="★ 已置顶")
                p.add_css_class("doubao-badge-amber")
                top.append(p)
            ts_lbl = Gtk.Label(label=_format_ts(int(item.get("ts", 0))))
            ts_lbl.add_css_class("doubao-caption")
            top.append(ts_lbl)
            len_lbl = Gtk.Label(label=f"{len(str(item.get('text', '')))} 字")
            len_lbl.add_css_class("doubao-badge-muted")
            top.append(len_lbl)
            left.append(top)

            raw_txt = str(item.get("text") or "")
            preview = raw_txt if len(raw_txt) <= 180 else raw_txt[:180] + "…"
            body_lbl = Gtk.Label(label=preview, xalign=0.0)
            body_lbl.set_wrap(True)
            body_lbl.set_lines(3)
            body_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            left.append(body_lbl)
            card.append(left)

            btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            btns.set_valign(Gtk.Align.CENTER)

            b_ins = Gtk.Button(label="上屏")
            b_ins.add_css_class("flat")
            b_ins.connect("clicked", lambda _b, t=raw_txt: self._direct_commit(t))

            b_cp = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
            b_cp.add_css_class("flat")
            b_cp.set_tooltip_text("复制到剪贴板")
            b_cp.connect("clicked", lambda _b, t=raw_txt: self._copy_with_toast(t))

            b_ph = Gtk.Button.new_from_icon_name("list-add-symbolic")
            b_ph.add_css_class("flat")
            b_ph.set_tooltip_text("存为常用短语")
            b_ph.connect("clicked", lambda _b, t=raw_txt: self._promote_to_phrase(t))

            b_pin = Gtk.Button.new_from_icon_name(
                "starred-symbolic" if item.get("pinned") else "non-starred-symbolic"
            )
            b_pin.add_css_class("flat")
            b_pin.set_tooltip_text("置顶 / 取消置顶")
            b_pin.connect("clicked", lambda _b, cid=str(item["id"]): self._clip_act("pin", cid))

            b_del = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            b_del.add_css_class("flat")
            b_del.set_tooltip_text("删除")
            b_del.connect("clicked", lambda _b, cid=str(item["id"]): self._clip_act("delete", cid))

            for b in (b_ins, b_cp, b_ph, b_pin, b_del):
                btns.append(b)
            card.append(btns)
            self.clip_list_box.append(card)

    def _clip_act(self, action: str, cid: str) -> None:
        _run_bg(
            lambda: self.backend.clipboard_action(action, item_id=cid),
            lambda _r: self._reload_clipboard() or False,
        )

    def _on_clip_capture_current(self, _btn: Gtk.Button) -> None:
        cb = self.get_clipboard()

        def _got(clipboard: Gdk.Clipboard, res: Gio.AsyncResult) -> None:
            try:
                txt = clipboard.read_text_finish(res)
            except GLib.Error:
                txt = ""
            if txt and txt.strip():
                _run_bg(
                    lambda: self.backend.clipboard_action("add", text=txt),
                    lambda _r: (self.toast("已收录当前剪贴板内容"), self._reload_clipboard()) and False,
                )
            else:
                self._reload_clipboard()

        cb.read_text_async(None, _got)

    def _on_clip_clear(self, _btn: Gtk.Button) -> None:
        _run_bg(
            lambda: self.backend.clipboard_action("clear"),
            lambda _r: (self.toast("已清空未置顶剪贴板记录"), self._reload_clipboard()) and False,
        )

    def _promote_to_phrase(self, text: str) -> None:
        self._open_phrase_editor({"text": text, "category": "剪贴板收藏", "code": ""})

    # =========================================================================
    # AI Smart Organize Studio
    # =========================================================================

    def _on_ai_paste(self, _btn: Gtk.Button) -> None:
        def _read_cb() -> dict[str, Any]:
            r = self.backend.clipboard_list("", limit=1)
            items = r.get("items") or []
            return {"text": str(items[0].get("text", "")) if items else ""}

        def _done(r: dict[str, Any]) -> bool:
            txt = r.get("text", "")
            if txt:
                self.tv_ai_in.get_buffer().set_text(txt)
            else:
                self.toast("剪贴板暂无文本内容")
            return False

        _run_bg(_read_cb, _done)

    def _on_ai_fill_demo(self, _btn: Gtk.Button) -> None:
        self.tv_ai_in.get_buffer().set_text(
            "嗯那个明天上午十点我们开个产品评审会吧主要就是讨论一下那个Linux豆包输入法的UI设计还有语音输入体验然后大家提前准备好PPT"
        )

    def _on_ai_run(self, _btn: Gtk.Button) -> None:
        buf = self.tv_ai_in.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        if not txt:
            self.toast("请先输入需要整理的文本")
            return
        self.btn_ai_run.set_sensitive(False)
        self.ai_spinner.start()
        self.lbl_ai_meta.set_label("正在调用官方豆包 AI 整理引擎...")

        def _done(res: dict[str, Any]) -> bool:
            self.btn_ai_run.set_sensitive(True)
            self.ai_spinner.stop()
            if res.get("ok"):
                out = str(res.get("result") or txt)
                ms = int(res.get("elapsed_ms", 0))
                self.tv_ai_out.get_buffer().set_text(out)
                note = "（原文已足够清晰，无需改写）" if res.get("no_rewrite") else ""
                self.lbl_ai_meta.set_label(f"✓ 整理完成 · 耗时 {ms} ms {note}")
            else:
                self.lbl_ai_meta.set_label(f"整理失败：{res.get('message', res.get('error', ''))}")
                self.toast("AI 文字整理失败", timeout=3)
            return False

        _run_bg(lambda: self.backend.smart_organize(txt), _done)

    def _get_ai_out_text(self) -> str:
        buf = self.tv_ai_out.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()

    def _on_ai_commit(self, _btn: Gtk.Button) -> None:
        txt = self._get_ai_out_text()
        if txt:
            self._direct_commit(txt)

    def _on_ai_copy(self, _btn: Gtk.Button) -> None:
        txt = self._get_ai_out_text()
        if txt:
            self._copy_with_toast(txt)

    def _on_ai_save_phrase(self, _btn: Gtk.Button) -> None:
        txt = self._get_ai_out_text()
        if txt:
            self._open_phrase_editor({"text": txt, "category": "AI 整理", "code": ""})

    # =========================================================================
    # Theme & System Actions
    # =========================================================================

    def _select_theme_mode(self, mode: str) -> None:
        self._theme_mode = mode
        self._update_theme_card_styles()
        apply_adw_color_scheme(mode)
        self._patch_setting({"appearance": {"themeMode": mode}}, "已保存外观主题")
        _run_bg(
            lambda: self.backend.apply_theme(mode, self._font_level),
            lambda r: self.toast(
                f"Fcitx5 候选框皮肤已切换为 {r.get('theme', mode)}"
                if r.get("ok")
                else "应用 Fcitx5 主题失败"
            )
            or False,
        )

    def _on_font_level_changed(self, row: Adw.SpinRow, _pspec: Any) -> None:
        if self._loading:
            return
        lvl = max(1, min(5, int(round(row.get_value()))))
        self._font_level = lvl
        self._patch_setting({"appearance": {"fontLevel": lvl}}, "字号等级已保存")
        _run_bg(
            lambda: self.backend.apply_theme(self._theme_mode, lvl),
            lambda _r: False,
        )

    def _direct_commit(self, text: str) -> None:
        copy_to_clipboard(text, self)
        _run_bg(
            lambda: self.backend.commit_text(text),
            lambda r: self.toast(
                "已发送到当前输入框并复制" if r.get("ok") else "已复制到剪贴板（可直接 Ctrl+V 粘贴）"
            )
            or False,
        )

    def _copy_with_toast(self, text: str) -> None:
        copy_to_clipboard(text, self)
        self.toast("已复制到剪贴板")

    def _spawn_login(self, account_mode: bool) -> None:
        login_py = pathlib.Path(__file__).resolve().parent / "doubao_login.py"
        cmd = [sys.executable, str(login_py), "--backend-sock", self.backend.socket_path]
        if account_mode:
            cmd.append("--account")
        try:
            subprocess.Popen(cmd, start_new_session=True)
            self.toast("已打开豆包官方登录窗口")
        except OSError as exc:
            self.toast(f"启动登录窗口失败：{exc}")

    def _spawn_assist(self, tab: str) -> None:
        assist_py = pathlib.Path(__file__).resolve().parent / "doubao_assist.py"
        cmd = [sys.executable, str(assist_py), "--tab", tab, "--backend-sock", self.backend.socket_path]
        try:
            subprocess.Popen(cmd, start_new_session=True)
        except OSError as exc:
            self.toast(f"打开快捷浮窗失败：{exc}")

    def _on_logout(self, _btn: Gtk.Button) -> None:
        self.toast("正在退出豆包账号...")

        def _do() -> dict[str, Any]:
            cur = self.backend.account_store({"abi": 1, "op": "read"}, timeout=4.0)
            gen = ""
            if cur.get("ok") and isinstance(cur.get("response"), dict):
                gen = str(cur["response"].get("generation") or "")
            return self.backend.account_store({"abi": 1, "op": "revoke", "generation": gen}, timeout=4.0)

        def _done(res: dict[str, Any]) -> bool:
            self.toast("已退出登录" if res.get("ok") else f"退出失败：{res.get('message', '')}")
            self.refresh_all()
            return False

        _run_bg(_do, _done)

    def _on_restart_backend(self, _btn: Gtk.Button) -> None:
        self._set_toast_compat("正在重启豆包 Wine 引擎...")
        _run_bg(
            lambda: self.backend.call("restart_backend", {}, timeout=3.0),
            lambda _r: self.toast("重启指令已发送，数秒后自动恢复") or False,
        )

    def _set_toast_compat(self, msg: str) -> None:
        self.toast(msg)

    # =========================================================================
    # Global Shortcut Recording & Sync
    # =========================================================================

    def _reload_shortcuts(self) -> None:
        _run_bg(
            lambda: self.backend.shortcuts_get(),
            lambda res: self._apply_shortcuts(res) or False,
        )

    def _apply_shortcuts(self, res: dict[str, Any]) -> None:
        if not res.get("ok"):
            return
        self._shortcut_bindings = dict(res.get("bindings") or {})
        labels = res.get("labels") or {}
        for action, lbl in self._shortcut_labels.items():
            lbl.set_label(str(labels.get(action) or "未设置"))
        if hasattr(self, "lbl_clip_kbd"):
            self.lbl_clip_kbd.set_label(str(labels.get("clipboard") or "未设置"))

    def _open_shortcut_recorder(self, action: str, title: str) -> None:
        cur_lbl = (
            self._shortcut_labels[action].get_label()
            if action in self._shortcut_labels
            else "Ctrl + Alt + V"
        )

        def _on_rec(accel: str) -> None:
            def _do() -> dict[str, Any]:
                return self.backend.shortcuts_set(action, accel)

            def _done(res: dict[str, Any]) -> bool:
                if res.get("ok"):
                    self._apply_shortcuts(res)
                    human = (res.get("labels") or {}).get(action, "已清除")
                    synced = res.get("gnome_synced", False)
                    suffix = "（已同步 GNOME 全局生效）" if synced else "（已保存）"
                    self.toast(f"快捷键已更新为 {human} {suffix}")
                else:
                    self.toast(f"设置快捷键失败：{res.get('message', '')}")
                return False

            _run_bg(_do, _done)

        dlg = ShortcutRecorderWindow(self, title, cur_lbl, _on_rec)
        dlg.present()

    # =========================================================================
    # Version Check & Auto-Update (GitHub Releases + Git)
    # =========================================================================

    def _reload_update_info(self) -> None:
        _run_bg(
            lambda: self.backend.update_info(),
            lambda res: self._apply_update_info(res) or False,
        )

    def _apply_update_info(self, res: dict[str, Any]) -> None:
        if not res.get("ok"):
            return
        cur_ver = str(res.get("current_version") or "1.0.0")
        core_ver = str(res.get("doubao_core_version") or "1.2.2.15")
        repo = str(res.get("github_repo") or "yangmoulalala/fcitx5-doubao")
        commit = str(res.get("git_commit") or "")
        branch = str(res.get("git_branch") or "")
        git_suffix = f" · {branch}@{commit}" if commit else ""

        mode_map = {"deb": ".deb 系统包", "git": "Git 源码", "user": "用户态安装"}
        mode_lbl = mode_map.get(str(res.get("install_mode") or "user"), "用户态安装")
        core_display = f"v{core_ver}" if core_ver else "未部署"

        self.lbl_upd_title.set_label(f"fcitx5-doubao v{cur_ver}")
        self.lbl_upd_sub.set_label(
            f"适配层：v{cur_ver}（{mode_lbl}{git_suffix}）  ·  豆包核心：{core_display}\n"
            f"GitHub 仓库：{repo}"
        )
        self._latest_release_url = f"https://github.com/{repo}"

        prev_loading = self._loading
        self._loading = True
        try:
            self.sw_auto_check_upd.set_active(bool(res.get("auto_check", True)))
            if self.row_github_repo.get_text().strip() != repo:
                self.row_github_repo.set_text(repo)
        finally:
            self._loading = prev_loading

        last = res.get("last_result")
        if isinstance(last, dict):
            self._render_update_check_result(last)
        else:
            self.lbl_upd_pill.set_label(f"v{cur_ver}")
            has_remote = bool(res.get("git_remote"))
            self.btn_upd_apply.set_sensitive(has_remote)

    def _render_update_check_result(self, res: dict[str, Any]) -> None:
        avail = bool(res.get("update_available", False))
        status = str(res.get("status") or "")
        msg = str(res.get("message") or "")
        notes = str(res.get("release_notes") or "")
        if res.get("release_url"):
            self._latest_release_url = str(res["release_url"])

        self.lbl_upd_pill.remove_css_class("doubao-pill-ok")
        self.lbl_upd_pill.remove_css_class("doubao-pill-warn")
        if avail:
            self.lbl_upd_pill.add_css_class("doubao-pill-warn")
            self.lbl_upd_pill.set_label(f"发现新版 v{res.get('latest_version', '')}")
            self.btn_upd_apply.set_sensitive(True)
        elif status == "up_to_date":
            self.lbl_upd_pill.add_css_class("doubao-pill-ok")
            self.lbl_upd_pill.set_label("已是最新版")
            self.btn_upd_apply.set_sensitive(False)
        else:
            self.lbl_upd_pill.add_css_class("doubao-pill-ok")
            self.lbl_upd_pill.set_label(f"本地 v{res.get('current_version', '1.0.0')}")
            self.btn_upd_apply.set_sensitive(bool(res.get("tarball_url")))

        display_txt = msg
        if notes:
            display_txt = f"{msg}\n\n{notes}"
        self.lbl_upd_notes.set_label(display_txt or "暂无更新说明")

    def _save_update_config(
        self, *, github_repo: str | None = None, auto_check: bool | None = None
    ) -> None:
        if self._loading:
            return
        _run_bg(
            lambda: self.backend.update_config(github_repo=github_repo, auto_check=auto_check),
            lambda res: (
                self._apply_update_info(res),
                self.toast("更新配置已保存"),
            )
            and False,
        )

    def _on_check_update(self, _btn: Gtk.Button) -> None:
        self.btn_upd_check.set_sensitive(False)
        self.upd_spinner.start()
        self.lbl_upd_notes.set_label("正在连接 GitHub Releases 检查最新版本...")

        def _done(res: dict[str, Any]) -> bool:
            self.btn_upd_check.set_sensitive(True)
            self.upd_spinner.stop()
            if res.get("ok"):
                self._render_update_check_result(res)
                self.toast("版本检查完成")
            else:
                self.lbl_upd_notes.set_label(f"检查失败：{res.get('message', '')}")
            return False

        _run_bg(lambda: self.backend.update_check(), _done)

    def _on_apply_update(self, _btn: Gtk.Button) -> None:
        self.btn_upd_apply.set_sensitive(False)
        self.upd_spinner.start()
        self.lbl_upd_notes.set_label("正在拉取更新并重新编译安装，请稍候...")

        def _done(res: dict[str, Any]) -> bool:
            self.upd_spinner.stop()
            if res.get("ok"):
                self.lbl_upd_notes.set_label(str(res.get("message") or "更新完成，正在重启服务..."))
                self.toast("更新完成，后台服务将自动重启", timeout=4)
            else:
                self.btn_upd_apply.set_sensitive(True)
                self.lbl_upd_notes.set_label(f"更新未完成：{res.get('message', '')}")
                self.toast("更新失败", timeout=3)
            return False

        _run_bg(lambda: self.backend.update_apply(), _done)

    def _on_open_github(self, _btn: Gtk.Button) -> None:
        try:
            subprocess.Popen(["xdg-open", self._latest_release_url], start_new_session=True)
        except OSError:
            copy_to_clipboard(self._latest_release_url, self)
            self.toast(f"已复制链接：{self._latest_release_url}")

    # =========================================================================
    # Track B: Official Doubao Core Upgrade, ABI Verify, Rollback & Setup Wizard
    # =========================================================================

    def open_setup_wizard(self) -> bool:
        dlg = CoreSetupWizardWindow(
            self,
            self.backend,
            on_completed=lambda: (self.toast("豆包官方核心部署完成，正在启动引擎"), self.refresh_all()),
        )
        dlg.present()
        return False

    def _reload_core_info(self) -> None:
        _run_bg(
            lambda: self.backend.core_info(),
            lambda res: self._apply_core_info(res) or False,
        )

    def _apply_core_info(self, res: dict[str, Any]) -> None:
        if not res.get("ok"):
            return
        installed = bool(res.get("installed"))
        active_ver = str(res.get("active_version") or "")
        abi = res.get("abi") if isinstance(res.get("abi"), dict) else {}
        compat_st = str(res.get("compat_status") or "missing")

        if installed:
            self.row_core_active.set_title(f"当前运行核心：豆包 Windows v{active_ver}")
            self.row_core_active.set_subtitle(
                f"目录：{res.get('active_dir', '')} · 保留历史版本数：{len(res.get('versions') or [])}"
            )
            if compat_st == "verified":
                self._set_badge(self.lbl_core_compat_badge, "已验证兼容", "green")
            else:
                self._set_badge(self.lbl_core_compat_badge, "未收录清单", "amber")

            if abi.get("ok"):
                self._set_badge(self.lbl_core_abi_badge, str(abi.get("summary") or "接口正常"), "green")
            else:
                self._set_badge(self.lbl_core_abi_badge, str(abi.get("summary") or "接口异常"), "red")
        else:
            self.row_core_active.set_title("当前运行核心：尚未部署")
            self.row_core_active.set_subtitle("请点击「从官网下载并部署」或「导入本地安装包」完成首次初始化")
            self._set_badge(self.lbl_core_compat_badge, "待部署", "amber")
            self._set_badge(self.lbl_core_abi_badge, "未检测", "muted")

        last_chk = res.get("last_core_check")
        if isinstance(last_chk, dict) and last_chk.get("message"):
            note = str(last_chk.get("compat_notes") or "")
            txt = str(last_chk["message"]) + (f"\n兼容说明：{note}" if note else "")
            self.lbl_core_status.set_label(txt)

        # Render retained local versions list for 1-click switch / rollback
        self._clear_box(self.core_versions_box)
        versions = res.get("versions") if isinstance(res.get("versions"), list) else []
        for item in versions:
            ver = str(item.get("version") or "")
            is_act = bool(item.get("active"))
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            card.add_css_class("doubao-item-card")

            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            col.set_hexpand(True)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl_v = Gtk.Label(label=f"豆包核心 v{ver}", xalign=0.0)
            lbl_v.add_css_class("heading")
            top.append(lbl_v)
            if is_act:
                p = Gtk.Label(label="当前使用")
                p.add_css_class("doubao-badge-green")
                top.append(p)
            sz_lbl = Gtk.Label(label=f"{item.get('size_mb', 0)} MB")
            sz_lbl.add_css_class("doubao-badge-muted")
            top.append(sz_lbl)
            col.append(top)

            sub_lbl = Gtk.Label(label=str(item.get("abi_summary") or ""), xalign=0.0)
            sub_lbl.add_css_class("doubao-caption")
            col.append(sub_lbl)
            card.append(col)

            if not is_act:
                btn_sw = Gtk.Button(label="切换 / 回退")
                btn_sw.add_css_class("pill")
                btn_sw.set_valign(Gtk.Align.CENTER)
                btn_sw.connect("clicked", lambda _b, v=ver: self._on_core_switch(v))
                card.append(btn_sw)
            self.core_versions_box.append(card)

        job = res.get("job") if isinstance(res.get("job"), dict) else {}
        if job.get("running") and not self._core_poll_id:
            self._set_core_busy(True)
            self._core_poll_id = GLib.timeout_add(350, self._poll_core_job)

    def _set_core_busy(self, busy: bool) -> None:
        self.btn_core_check.set_sensitive(not busy)
        self.btn_core_download.set_sensitive(not busy)
        self.btn_core_import.set_sensitive(not busy)
        self.core_progress.set_visible(busy)
        if busy:
            self.core_spinner.start()
        else:
            self.core_spinner.stop()

    def _on_core_check(self, _btn: Gtk.Button) -> None:
        self.btn_core_check.set_sensitive(False)
        self.core_spinner.start()
        self.lbl_core_status.set_label("正在查询豆包官网最新 Windows 版本与 compat.json 兼容清单...")

        def _done(res: dict[str, Any]) -> bool:
            self.btn_core_check.set_sensitive(True)
            self.core_spinner.stop()
            msg = str(res.get("message") or "")
            note = str(res.get("compat_notes") or "")
            self.lbl_core_status.set_label(msg + (f"\n兼容说明：{note}" if note else ""))
            if res.get("ok"):
                self.toast("豆包官方核心版本检查完成")
            else:
                self.toast("查询官网版本失败", timeout=3)
            return False

        _run_bg(lambda: self.backend.core_check(), _done)

    def _on_core_import_local(self, _btn: Gtk.Button) -> None:
        dlg = Gtk.FileDialog(title="选择豆包输入法 Windows 安装包 (DoubaoIME_Installer_*.exe)")

        def _done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = d.open_finish(res)
            except GLib.Error:
                return
            if gfile and gfile.get_path():
                self._start_core_install("local", gfile.get_path())

        dlg.open(self, None, _done)

    def _start_core_install(self, source: str, path: str) -> None:
        self._set_core_busy(True)
        self.core_progress.set_fraction(0.05)
        self.core_progress.set_text("5%")
        self.lbl_core_status.set_label("正在启动豆包核心部署任务...")

        def _started(res: dict[str, Any]) -> bool:
            if not res.get("ok"):
                self._set_core_busy(False)
                self.lbl_core_status.set_label(f"启动失败：{res.get('message', '')}")
                self.toast("无法启动部署任务", timeout=3)
                return False
            if not self._core_poll_id:
                self._core_poll_id = GLib.timeout_add(350, self._poll_core_job)
            return False

        _run_bg(lambda: self.backend.core_install(source=source, installer_path=path), _started)

    def _poll_core_job(self) -> bool:
        def _got(res: dict[str, Any]) -> bool:
            job = res.get("job") if isinstance(res.get("job"), dict) else {}
            pct = max(0, min(100, int(job.get("percent", 0) or 0)))
            self.core_progress.set_fraction(pct / 100.0)
            self.core_progress.set_text(f"{pct}%")
            self.lbl_core_status.set_label(str(job.get("message") or ""))
            if not job.get("running"):
                if self._core_poll_id:
                    GLib.source_remove(self._core_poll_id)
                    self._core_poll_id = 0
                self._set_core_busy(False)
                if job.get("phase") == "done" and job.get("ok"):
                    self.toast("豆包官方核心部署成功，引擎正在重启", timeout=3)
                    self._reload_core_info()
                    self._reload_update_info()
                else:
                    self.toast("豆包核心部署未完成", timeout=3)
            return False

        _run_bg(lambda: self.backend.core_install_status(), _got)
        return True

    def _on_core_switch(self, version: str) -> None:
        self.toast(f"正在切换至豆包核心 v{version}...")

        def _done(res: dict[str, Any]) -> bool:
            if res.get("ok"):
                self.toast(str(res.get("message") or f"已切换至 v{version}"), timeout=3)
                self._reload_core_info()
                self._reload_update_info()
            else:
                self.toast(f"切换失败：{res.get('message', '')}", timeout=3)
            return False

        _run_bg(lambda: self.backend.core_switch(version), _done)


class DoubaoSettingsApp(Adw.Application):
    def __init__(
        self,
        backend_sock: str | None = None,
        single_instance: bool = True,
        initial_page: str = "account",
        open_setup: bool = False,
    ) -> None:
        use_unique = single_instance and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        flags = Gio.ApplicationFlags.FLAGS_NONE if use_unique else Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id="org.fcitx.Fcitx5.DoubaoSettings", flags=flags)
        self.backend = BackendClient(
            socket_path=backend_sock or default_backend_sock_path(),
            client_name="doubao-settings",
        )
        self.initial_page = initial_page
        self.open_setup = open_setup
        self.win: DoubaoSettingsWindow | None = None

    def do_activate(self) -> None:
        if self.win is None:
            self.win = DoubaoSettingsWindow(self, self.backend, initial_page=self.initial_page)
            self.win.connect("destroy", lambda *_: setattr(self, "win", None))
            if self.open_setup:
                GLib.idle_add(self.win.open_setup_wizard)
        else:
            self.win.select_page(self.initial_page)
            if self.open_setup:
                self.win.open_setup_wizard()
        self.win.present()

    def do_shutdown(self) -> None:
        try:
            self.backend.close()
        finally:
            Adw.Application.do_shutdown(self)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Modern libadwaita Settings Studio for fcitx5-doubao")
    parser.add_argument("--backend-sock", default=None, help="Path to backend.sock")
    parser.add_argument("--page", default="account", help="Initial settings page")
    parser.add_argument("--setup", action="store_true", help="Open Doubao core setup wizard immediately")
    parser.add_argument("--no-single-instance", action="store_true", help="Disable DBus unique instance")
    args = parser.parse_args(argv)
    app = DoubaoSettingsApp(
        backend_sock=args.backend_sock,
        single_instance=not bool(args.no_single_instance),
        initial_page=args.page,
        open_setup=bool(args.setup),
    )
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
