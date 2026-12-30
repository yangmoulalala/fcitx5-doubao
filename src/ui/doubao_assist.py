#!/usr/bin/env python3
"""
Compact Floating Quick-Assist Popup for fcitx5-doubao (libadwaita 1.5 + GTK4).

Accessible directly from the Fcitx5 tray menu (`📋 剪贴板历史`, `⚡ 常用短语`,
`✨ AI 文字整理`) or desktop launcher:
  - 3 segmented tabs via Adw.ViewSwitcher (`剪贴板` / `常用短语` / `AI 整理`)
  - Instant search, one-click direct cursor commit (`commit_text` + clipboard fallback)
  - Esc dismisses cleanly
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable


def _gnome_cursor_dbus_available() -> bool:
    """Check if our GNOME Shell cursor-anchor extension DBus service is active."""
    gdbus = shutil.which("gdbus")
    if not gdbus:
        return False
    try:
        r = subprocess.run(
            [
                gdbus,
                "call",
                "--session",
                "--dest",
                "org.fcitx.DoubaoCursor",
                "--object-path",
                "/org/fcitx/DoubaoCursor",
                "--method",
                "org.fcitx.DoubaoCursor.GetPointer",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=0.35,
            check=False,
        )
        return r.returncode == 0
    except OSError:
        return False


_HAS_GNOME_CURSOR_EXT = _gnome_cursor_dbus_available()

# If the GNOME Shell cursor extension is active, stay on crisp native Wayland
# (Mutter itself anchors the window to global.get_pointer() on every window).
# Otherwise, on X11/XWayland desktops with DISPLAY, use X11 positioning fallback.
if (
    not _HAS_GNOME_CURSOR_EXT
    and os.environ.get("DISPLAY")
    and not os.environ.get("FCITX5_DOUBAO_KEEP_GDK_BACKEND")
):
    os.environ["GDK_BACKEND"] = "x11"

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("GdkX11", "4.0")
    from gi.repository import GdkX11  # noqa: E402
except Exception:
    GdkX11 = None  # type: ignore[assignment]

try:
    from .backend_client import BackendClient, default_backend_sock_path
    from .doubao_style import (
        apply_doubao_css,
        copy_to_clipboard,
        create_logo_widget,
    )
except ImportError:
    from backend_client import BackendClient, default_backend_sock_path
    from doubao_style import (
        apply_doubao_css,
        copy_to_clipboard,
        create_logo_widget,
    )

LOG = logging.getLogger("doubao-assist")

POPUP_DEFAULT_W = 460
POPUP_DEFAULT_H = 540


class _X11Positioner:
    """Minimal libX11 helper to place the popup near the live mouse pointer."""

    _USPosition = 1 << 0
    _PPosition = 1 << 2

    class _XSizeHints(ctypes.Structure):
        _fields_ = [
            ("flags", ctypes.c_long),
            ("x", ctypes.c_int),
            ("y", ctypes.c_int),
            ("width", ctypes.c_int),
            ("height", ctypes.c_int),
            ("min_width", ctypes.c_int),
            ("min_height", ctypes.c_int),
            ("max_width", ctypes.c_int),
            ("max_height", ctypes.c_int),
            ("width_inc", ctypes.c_int),
            ("height_inc", ctypes.c_int),
            ("min_aspect_x", ctypes.c_int),
            ("min_aspect_y", ctypes.c_int),
            ("max_aspect_x", ctypes.c_int),
            ("max_aspect_y", ctypes.c_int),
            ("base_width", ctypes.c_int),
            ("base_height", ctypes.c_int),
            ("win_gravity", ctypes.c_int),
        ]

    def __init__(self) -> None:
        self._lib: ctypes.CDLL | None = None
        if os.environ.get("DISPLAY"):
            try:
                lib = ctypes.CDLL("libX11.so.6")
                lib.XOpenDisplay.restype = ctypes.c_void_p
                lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
                lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
                lib.XDefaultRootWindow.restype = ctypes.c_ulong
                lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
                lib.XDefaultScreen.restype = ctypes.c_int
                lib.XDefaultScreen.argtypes = [ctypes.c_void_p]
                lib.XDisplayWidth.restype = ctypes.c_int
                lib.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
                lib.XDisplayHeight.restype = ctypes.c_int
                lib.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
                lib.XMoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
                lib.XFlush.argtypes = [ctypes.c_void_p]
                lib.XSetWMNormalHints.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(self._XSizeHints)]
                lib.XFetchName.restype = ctypes.c_int
                lib.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
                lib.XFree.argtypes = [ctypes.c_void_p]
                self._lib = lib
            except OSError:
                self._lib = None

    def _is_mutter_guard(self, dpy: int, wid: int) -> bool:
        if not wid or self._lib is None:
            return False
        name_ptr = ctypes.c_char_p()
        try:
            if self._lib.XFetchName(dpy, wid, ctypes.byref(name_ptr)) and name_ptr.value:
                name = name_ptr.value.decode("utf-8", errors="ignore").lower()
                return "mutter guard" in name
        finally:
            if name_ptr:
                self._lib.XFree(name_ptr)
        return False

    def compute_target_near_pointer(self, win_w: int, win_h: int) -> tuple[int, int] | None:
        if self._lib is None:
            return None
        disp_name = os.environ.get("DISPLAY", "").encode("utf-8")
        dpy = self._lib.XOpenDisplay(disp_name if disp_name else None)
        if not dpy:
            return None
        try:
            root = self._lib.XDefaultRootWindow(dpy)
            scr = self._lib.XDefaultScreen(dpy)
            sw = self._lib.XDisplayWidth(dpy, scr)
            sh = self._lib.XDisplayHeight(dpy, scr)

            wr, wc = ctypes.c_ulong(), ctypes.c_ulong()
            rx, ry, wx, wy = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
            mask = ctypes.c_uint()
            ok = self._lib.XQueryPointer(
                ctypes.c_void_p(dpy),
                ctypes.c_ulong(root),
                ctypes.byref(wr),
                ctypes.byref(wc),
                ctypes.byref(rx),
                ctypes.byref(ry),
                ctypes.byref(wx),
                ctypes.byref(wy),
                ctypes.byref(mask),
            )
            if not ok:
                return None

            csd_pad = 48
            # Under GNOME Wayland without the Shell cursor extension, XWayland's
            # XQueryPointer freezes when the cursor is over a native Wayland window
            # (child window is "mutter guard window"). Center cleanly instead of
            # jumping to stale coordinates from an unrelated X11 app.
            is_wayland = os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
            if is_wayland and self._is_mutter_guard(dpy, int(wc.value)):
                vis_x = max(72, (sw - win_w) // 2)
                vis_y = max(60, (sh - win_h) // 2)
                return int(vis_x - csd_pad), int(vis_y - csd_pad)

            px, py = rx.value, ry.value
            margin_left = 72  # Keep clear of left Dock if present
            margin_right = 16
            margin_top = 42   # Keep clear of GNOME top bar
            margin_bottom = 24
            offset = 14

            # Place visible card near pointer; flip cleanly near right/bottom edges
            vis_x = px + offset
            if vis_x + win_w > sw - margin_right:
                vis_x = px - win_w - offset
            vis_x = max(margin_left, min(sw - win_w - margin_right, vis_x))

            vis_y = py + offset
            if vis_y + win_h > sh - margin_bottom:
                vis_y = py - win_h - offset
            vis_y = max(margin_top, min(sh - win_h - margin_bottom, vis_y))
            return int(vis_x - csd_pad), int(vis_y - csd_pad)
        finally:
            self._lib.XCloseDisplay(dpy)

    def move_window(self, win: Gtk.Window, tx: int, ty: int, set_hints: bool = False) -> bool:
        if self._lib is None or GdkX11 is None:
            return False
        surf = win.get_surface()
        if surf is None or not isinstance(surf, GdkX11.X11Surface):
            return False
        xid = int(surf.get_xid())
        if not xid:
            return False
        disp_name = os.environ.get("DISPLAY", "").encode("utf-8")
        dpy = self._lib.XOpenDisplay(disp_name if disp_name else None)
        if not dpy:
            return False
        try:
            if set_hints:
                hints = self._XSizeHints()
                hints.flags = self._USPosition | self._PPosition
                hints.x = tx
                hints.y = ty
                self._lib.XSetWMNormalHints(dpy, xid, ctypes.byref(hints))
            self._lib.XMoveWindow(dpy, xid, tx, ty)
            self._lib.XFlush(dpy)
            return True
        finally:
            self._lib.XCloseDisplay(dpy)


_X11_POS = _X11Positioner()


def _run_bg(fn: Callable[[], Any], on_done: Callable[[Any], None]) -> None:
    def _worker() -> None:
        try:
            res = fn()
        except Exception as exc:
            res = {"ok": False, "error": "exception", "message": str(exc)}
        GLib.idle_add(on_done, res)

    threading.Thread(target=_worker, daemon=True).start()


def _fmt_time(ts: int) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(ts)
        return dt.strftime("%H:%M") if dt.date() == datetime.datetime.now().date() else dt.strftime("%m-%d %H:%M")
    except (OSError, ValueError):
        return ""


class DoubaoAssistWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, backend: BackendClient, initial_tab: str = "clipboard") -> None:
        super().__init__(application=app, title="豆包快捷助手")
        self.backend = backend
        self._pending_pos: tuple[int, int] | None = None
        self.set_default_size(POPUP_DEFAULT_W, POPUP_DEFAULT_H)
        self.set_size_request(420, 440)
        apply_doubao_css(self.get_display())

        self.connect("realize", self._on_realize_position)
        self.connect("map", self._on_map_position)

        # Esc to dismiss cleanly
        esc_ctrl = Gtk.EventControllerKey()
        esc_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(esc_ctrl)

        self.toast_overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()

        hb = Adw.HeaderBar()
        hb.pack_start(create_logo_widget(24, framed=False))

        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.view_stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        hb.set_title_widget(switcher)

        btn_settings = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        btn_settings.set_tooltip_text("打开完整设置中心")
        btn_settings.connect("clicked", self._open_full_settings)
        hb.pack_end(btn_settings)
        tv.add_top_bar(hb)

        p_clip = self.view_stack.add_titled_with_icon(
            self._build_clipboard_tab(), "clipboard", "剪贴板", "edit-paste-symbolic"
        )
        p_phr = self.view_stack.add_titled_with_icon(
            self._build_phrases_tab(), "phrases", "短语", "format-text-rich-symbolic"
        )
        p_ai = self.view_stack.add_titled_with_icon(
            self._build_ai_tab(), "ai", "AI 整理", "starred-symbolic"
        )
        _ = (p_clip, p_phr, p_ai)

        self.view_stack.connect("notify::visible-child-name", self._on_tab_changed)

        tv.set_content(self.view_stack)
        self.toast_overlay.set_child(tv)
        self.set_content(self.toast_overlay)

        self.select_tab(initial_tab)

    def _compute_popup_size(self) -> tuple[int, int]:
        scale = max(1, int(self.get_scale_factor() or 1))
        w = self.get_width() or POPUP_DEFAULT_W
        h = self.get_height() or POPUP_DEFAULT_H
        return w * scale, h * scale

    def position_near_cursor(self) -> None:
        if _HAS_GNOME_CURSOR_EXT:
            try:
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                bus.call(
                    "org.fcitx.DoubaoCursor",
                    "/org/fcitx/DoubaoCursor",
                    "org.fcitx.DoubaoCursor",
                    "PositionAssistWindow",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    500,
                    None,
                    None,
                )
            except Exception:
                pass
            return
        w, h = self._compute_popup_size()
        target = _X11_POS.compute_target_near_pointer(w, h)
        if target is None:
            return
        self._pending_pos = target
        _X11_POS.move_window(self, target[0], target[1], set_hints=True)

    def _on_realize_position(self, _win: Gtk.Window) -> None:
        if not _HAS_GNOME_CURSOR_EXT:
            self.position_near_cursor()

    def _on_map_position(self, _win: Gtk.Window) -> None:
        if _HAS_GNOME_CURSOR_EXT:
            self.position_near_cursor()
            return
        if self._pending_pos is None:
            self.position_near_cursor()
        else:
            tx, ty = self._pending_pos
            _X11_POS.move_window(self, tx, ty, set_hints=False)
            GLib.timeout_add(30, lambda: _X11_POS.move_window(self, tx, ty, set_hints=False) and False)

    def select_tab(self, tab: str) -> None:
        if tab not in ("clipboard", "phrases", "ai"):
            tab = "clipboard"
        self.view_stack.set_visible_child_name(tab)
        if tab == "clipboard":
            self._reload_clipboard()
            self.ent_clip.grab_focus()
        elif tab == "phrases":
            self._reload_phrases()
            self.ent_phrase.grab_focus()

    def _on_tab_changed(self, stack: Adw.ViewStack, _pspec: Any) -> None:
        name = stack.get_visible_child_name()
        if name == "clipboard":
            self._reload_clipboard()
        elif name == "phrases":
            self._reload_phrases()

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _kc: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def toast(self, msg: str) -> None:
        t = Adw.Toast.new(msg)
        t.set_timeout(2)
        self.toast_overlay.add_toast(t)

    @staticmethod
    def _clear_box(box: Gtk.Box) -> None:
        c = box.get_first_child()
        while c is not None:
            n = c.get_next_sibling()
            box.remove(c)
            c = n

    # ---- Tab 1: Clipboard ----

    def _build_clipboard_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.ent_clip = Gtk.SearchEntry()
        self.ent_clip.set_placeholder_text("搜索剪贴板（点击条目直接复制并上屏，Esc 退出）")
        self.ent_clip.set_hexpand(True)
        self.ent_clip.connect("search-changed", lambda *_: self._reload_clipboard())
        top.append(self.ent_clip)

        b_clr = Gtk.Button.new_from_icon_name("edit-clear-all-symbolic")
        b_clr.set_tooltip_text("清空未置顶记录")
        b_clr.connect("clicked", lambda *_: _run_bg(lambda: self.backend.clipboard_action("clear"), lambda _r: self._reload_clipboard() or False))
        top.append(b_clr)
        box.append(top)

        self.clip_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        sw.set_child(self.clip_box)
        box.append(sw)
        return box

    def _reload_clipboard(self) -> None:
        q = self.ent_clip.get_text().strip()
        _run_bg(lambda: self.backend.clipboard_list(q, limit=60), lambda r: self._render_clipboard(r) or False)

    def _render_clipboard(self, res: dict[str, Any]) -> None:
        self._clear_box(self.clip_box)
        items = res.get("items") if isinstance(res.get("items"), list) else []
        if not items:
            self.clip_box.append(Adw.StatusPage(icon_name="edit-paste-symbolic", title="暂无剪贴板历史"))
            return
        for item in items:
            raw_txt = str(item.get("text") or "")
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            card.add_css_class("doubao-item-card")

            btn_pick = Gtk.Button()
            btn_pick.add_css_class("flat")
            btn_pick.set_hexpand(True)
            v = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            meta = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            if item.get("pinned"):
                p = Gtk.Label(label="★")
                p.add_css_class("doubao-badge-amber")
                meta.append(p)
            tm = Gtk.Label(label=_fmt_time(int(item.get("ts", 0))))
            tm.add_css_class("doubao-caption")
            meta.append(tm)
            v.append(meta)

            preview = raw_txt if len(raw_txt) <= 130 else raw_txt[:130] + "…"
            lbl = Gtk.Label(label=preview, xalign=0.0)
            lbl.set_wrap(True)
            lbl.set_lines(3)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            v.append(lbl)
            btn_pick.set_child(v)
            btn_pick.connect("clicked", lambda _b, t=raw_txt: self._insert_and_close(t))
            card.append(btn_pick)

            b_pin = Gtk.Button.new_from_icon_name("starred-symbolic" if item.get("pinned") else "non-starred-symbolic")
            b_pin.add_css_class("flat")
            b_pin.set_valign(Gtk.Align.CENTER)
            b_pin.connect(
                "clicked",
                lambda _b, cid=str(item["id"]): _run_bg(
                    lambda: self.backend.clipboard_action("pin", item_id=cid),
                    lambda _r: self._reload_clipboard() or False,
                ),
            )
            card.append(b_pin)
            self.clip_box.append(card)

    # ---- Tab 2: Common Phrases ----

    def _build_phrases_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        self.ent_phrase = Gtk.SearchEntry()
        self.ent_phrase.set_placeholder_text("搜索简码或常用短语（点击直接上屏）")
        self.ent_phrase.connect("search-changed", lambda *_: self._reload_phrases())
        box.append(self.ent_phrase)

        self.phrase_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        sw.set_child(self.phrase_box)
        box.append(sw)
        return box

    def _reload_phrases(self) -> None:
        q = self.ent_phrase.get_text().strip()
        _run_bg(lambda: self.backend.phrases_list(q), lambda r: self._render_phrases(r) or False)

    def _render_phrases(self, res: dict[str, Any]) -> None:
        self._clear_box(self.phrase_box)
        items = res.get("items") if isinstance(res.get("items"), list) else []
        if not items:
            self.phrase_box.append(Adw.StatusPage(icon_name="format-text-rich-symbolic", title="暂无匹配的常用短语"))
            return
        for item in items:
            raw_txt = str(item.get("text") or "")
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.add_css_class("doubao-item-card")
            v = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            meta = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            if item.get("code"):
                cb = Gtk.Label(label=str(item["code"]))
                cb.add_css_class("doubao-badge-blue")
                meta.append(cb)
            if item.get("category"):
                cat = Gtk.Label(label=str(item["category"]))
                cat.add_css_class("doubao-badge-muted")
                meta.append(cat)
            v.append(meta)
            lbl = Gtk.Label(label=raw_txt, xalign=0.0)
            lbl.set_wrap(True)
            lbl.set_lines(3)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            v.append(lbl)
            btn.set_child(v)
            btn.connect("clicked", lambda _b, t=raw_txt: self._insert_and_close(t))
            self.phrase_box.append(btn)

    # ---- Tab 3: AI Smart Organize ----

    def _build_ai_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        in_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        in_frame.add_css_class("doubao-editor-frame")
        sw1 = Gtk.ScrolledWindow()
        sw1.set_min_content_height(130)
        self.tv_in = Gtk.TextView()
        self.tv_in.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw1.set_child(self.tv_in)
        in_frame.append(sw1)
        box.append(in_frame)

        mid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.btn_go = Gtk.Button(label="✨ 豆包 AI 智能整理")
        self.btn_go.add_css_class("doubao-accent-pill")
        self.btn_go.connect("clicked", self._run_ai)

        b_paste = Gtk.Button(label="粘贴剪贴板")
        b_paste.add_css_class("pill")
        b_paste.connect("clicked", self._paste_latest_clip)

        self.spinner = Gtk.Spinner()
        mid.append(self.btn_go)
        mid.append(b_paste)
        mid.append(self.spinner)
        box.append(mid)

        out_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        out_frame.add_css_class("doubao-ai-output-frame")
        out_frame.set_vexpand(True)
        sw2 = Gtk.ScrolledWindow()
        sw2.set_min_content_height(140)
        sw2.set_vexpand(True)
        self.tv_out = Gtk.TextView()
        self.tv_out.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw2.set_child(self.tv_out)
        out_frame.append(sw2)
        box.append(out_frame)

        bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.lbl_meta = Gtk.Label(label="", xalign=0.0)
        self.lbl_meta.add_css_class("doubao-caption")
        self.lbl_meta.set_hexpand(True)

        b_ins = Gtk.Button(label="直接上屏")
        b_ins.add_css_class("suggested-action")
        b_ins.add_css_class("pill")
        b_ins.connect("clicked", self._commit_ai_out)

        b_cp = Gtk.Button(label="复制")
        b_cp.add_css_class("pill")
        b_cp.connect("clicked", self._copy_ai_out)

        bot.append(self.lbl_meta)
        bot.append(b_cp)
        bot.append(b_ins)
        box.append(bot)
        return box

    def _paste_latest_clip(self, _btn: Gtk.Button) -> None:
        def _do() -> dict[str, Any]:
            r = self.backend.clipboard_list("", limit=1)
            items = r.get("items") or []
            return {"text": str(items[0].get("text", "")) if items else ""}

        _run_bg(
            _do,
            lambda r: (self.tv_in.get_buffer().set_text(r["text"]) if r.get("text") else self.toast("剪贴板为空"))
            and False,
        )

    def _run_ai(self, _btn: Gtk.Button) -> None:
        buf = self.tv_in.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        if not txt:
            self.toast("请先输入或粘贴需要整理的文本")
            return
        self.btn_go.set_sensitive(False)
        self.spinner.start()
        self.lbl_meta.set_label("豆包 AI 整理中...")

        def _done(res: dict[str, Any]) -> bool:
            self.btn_go.set_sensitive(True)
            self.spinner.stop()
            if res.get("ok"):
                self.tv_out.get_buffer().set_text(str(res.get("result") or txt))
                self.lbl_meta.set_label(f"✓ 耗时 {res.get('elapsed_ms', 0)} ms")
            else:
                self.lbl_meta.set_label(f"失败：{res.get('message', '')}")
            return False

        _run_bg(lambda: self.backend.smart_organize(txt), _done)

    def _commit_ai_out(self, _btn: Gtk.Button) -> None:
        buf = self.tv_out.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        if txt:
            self._insert_and_close(txt)

    def _copy_ai_out(self, _btn: Gtk.Button) -> None:
        buf = self.tv_out.get_buffer()
        txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        if txt:
            copy_to_clipboard(txt, self)
            self.toast("已复制整理结果")

    def _insert_and_close(self, text: str) -> None:
        copy_to_clipboard(text, self)
        self.set_visible(False)

        def _commit_after_refocus() -> None:
            # Give compositor a brief beat to return focus to the user's previous app
            time.sleep(0.09)
            self.backend.commit_text(text)
            GLib.idle_add(self.close)

        threading.Thread(target=_commit_after_refocus, daemon=True).start()

    def _open_full_settings(self, _btn: Gtk.Button) -> None:
        cur = self.view_stack.get_visible_child_name() or "account"
        settings_py = pathlib.Path(__file__).resolve().parent / "doubao_settings.py"
        try:
            subprocess.Popen(
                [sys.executable, str(settings_py), "--page", cur, "--backend-sock", self.backend.socket_path],
                start_new_session=True,
            )
            self.close()
        except OSError as exc:
            self.toast(f"打开设置失败：{exc}")


class DoubaoAssistApp(Adw.Application):
    def __init__(self, backend_sock: str | None = None, single_instance: bool = True, tab: str = "clipboard") -> None:
        use_unique = single_instance and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        flags = Gio.ApplicationFlags.FLAGS_NONE if use_unique else Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id="org.fcitx.Fcitx5.DoubaoAssist", flags=flags)
        self.backend = BackendClient(
            socket_path=backend_sock or default_backend_sock_path(),
            client_name="doubao-assist",
        )
        self.initial_tab = tab
        self.win: DoubaoAssistWindow | None = None

    def do_activate(self) -> None:
        if self.win is None:
            self.win = DoubaoAssistWindow(self, self.backend, initial_tab=self.initial_tab)
            self.win.connect("destroy", lambda *_: setattr(self, "win", None))
        else:
            self.win.select_tab(self.initial_tab)
            self.win.position_near_cursor()
        self.win.present()

    def do_shutdown(self) -> None:
        try:
            self.backend.close()
        finally:
            Adw.Application.do_shutdown(self)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Compact Quick-Assist popup for fcitx5-doubao")
    parser.add_argument("--tab", default="clipboard", choices=["clipboard", "phrases", "ai"])
    parser.add_argument("--backend-sock", default=None)
    parser.add_argument("--no-single-instance", action="store_true")
    args = parser.parse_args(argv)
    app = DoubaoAssistApp(
        backend_sock=args.backend_sock,
        single_instance=not bool(args.no_single_instance),
        tab=args.tab,
    )
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
