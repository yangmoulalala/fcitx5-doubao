#!/usr/bin/env python3
"""
Shared Doubao Brand Aesthetic, libadwaita CSS, Helpers & Custom Cairo Widgets.

Provides:
  - Authentic ByteDance Doubao color palette & modern libadwaita 1.5 styling
  - Adw.StyleManager color scheme syncing (system / light / dark)
  - Official Doubao emblem loader
  - Safe clipboard writer (wl-copy / xclip / Gdk.Clipboard fallback)
  - MicWaveformWidget: 60fps spring-damped multi-bar Cairo audio equalizer
  - CandidateThemePreview: crisp vector miniature preview of Doubao Fcitx5 themes
"""

from __future__ import annotations

import math
import os
import pathlib
import shutil
import subprocess
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402


DOUBAO_CSS = """
/* Harmonize libadwaita accent with authentic Doubao Brand Blue (overrides Yaru orange) */
@define-color accent_bg_color #2E6CF6;
@define-color accent_color #2563EB;
@define-color accent_fg_color #FFFFFF;

/* Brand accent polish */
.doubao-sidebar-brand {
    padding: 14px 14px 8px 14px;
}
.doubao-brand-name {
    font-size: 16px;
    font-weight: 800;
    letter-spacing: -0.2px;
}
.doubao-brand-ver {
    font-size: 11px;
    opacity: 0.62;
}

/* Sidebar navigation list */
.doubao-nav-list {
    background: transparent;
    padding: 4px 8px 12px 8px;
}
.doubao-nav-list row {
    border-radius: 10px;
    margin: 1px 0;
    padding: 6px 12px;
    min-height: 36px;
    transition: background-color 150ms ease;
}
.doubao-nav-list row:selected {
    background-color: alpha(#2E6CF6, 0.14);
    color: #2E6CF6;
    font-weight: 700;
}

/* Hero Account Card */
.doubao-hero-card {
    background: linear-gradient(135deg, #2563EB 0%, #3B82F6 52%, #6366F1 100%);
    color: #FFFFFF;
    border-radius: 18px;
    padding: 22px 24px;
    box-shadow: 0 10px 28px rgba(37, 99, 235, 0.22);
}
.doubao-hero-card-guest {
    background: linear-gradient(135deg, #334155 0%, #475569 55%, #3B82F6 100%);
    color: #FFFFFF;
    border-radius: 18px;
    padding: 22px 24px;
    box-shadow: 0 8px 24px rgba(15, 23, 42, 0.18);
}
.doubao-hero-title {
    font-size: 20px;
    font-weight: 800;
    color: #FFFFFF;
}
.doubao-hero-sub {
    font-size: 13px;
    color: rgba(255, 255, 255, 0.86);
}
.doubao-hero-btn-primary {
    background: #FFFFFF;
    color: #1D4ED8;
    font-weight: 700;
    border-radius: 999px;
    padding: 7px 18px;
    border: none;
}
.doubao-hero-btn-primary:hover {
    background: rgba(255, 255, 255, 0.92);
}
.doubao-hero-btn-glass {
    background: rgba(255, 255, 255, 0.18);
    color: #FFFFFF;
    font-weight: 600;
    border-radius: 999px;
    padding: 7px 16px;
    border: 1px solid rgba(255, 255, 255, 0.28);
}
.doubao-hero-btn-glass:hover {
    background: rgba(255, 255, 255, 0.28);
}
.doubao-hero-btn-danger {
    background: rgba(239, 68, 68, 0.24);
    color: #FEE2E2;
    font-weight: 600;
    border-radius: 999px;
    padding: 7px 16px;
    border: 1px solid rgba(254, 202, 202, 0.35);
}
.doubao-hero-btn-danger:hover {
    background: rgba(239, 68, 68, 0.40);
}
.doubao-logo-frame {
    background: rgba(255, 255, 255, 0.95);
    border-radius: 16px;
    padding: 5px;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.14);
}

/* Status pills & badges */
.doubao-pill-ok {
    background: rgba(16, 185, 129, 0.22);
    color: #D1FAE5;
    border: 1px solid rgba(110, 231, 183, 0.40);
    border-radius: 999px;
    padding: 3px 11px;
    font-size: 12px;
    font-weight: 700;
}
.doubao-pill-warn {
    background: rgba(245, 158, 11, 0.24);
    color: #FEF3C7;
    border: 1px solid rgba(253, 230, 138, 0.40);
    border-radius: 999px;
    padding: 3px 11px;
    font-size: 12px;
    font-weight: 700;
}
.doubao-badge-blue {
    background: alpha(#2E6CF6, 0.13);
    color: #2E6CF6;
    border-radius: 7px;
    padding: 2px 9px;
    font-size: 12px;
    font-weight: 700;
    font-family: monospace;
}
.doubao-badge-muted {
    background: alpha(@window_fg_color, 0.08);
    border-radius: 7px;
    padding: 2px 8px;
    font-size: 11px;
    opacity: 0.80;
}
.doubao-badge-green {
    background: alpha(#10B981, 0.15);
    color: #059669;
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 700;
}
.doubao-badge-amber {
    background: alpha(#F59E0B, 0.15);
    color: #D97706;
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 700;
}
.doubao-badge-red {
    background: alpha(#EF4444, 0.15);
    color: #DC2626;
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 700;
}

/* Interactive selection cards (Voice Mode & Theme Picker) */
.doubao-select-card {
    background: @card_bg_color;
    border: 2px solid alpha(@window_fg_color, 0.10);
    border-radius: 14px;
    padding: 14px 16px;
    transition: all 150ms ease;
}
.doubao-select-card:hover {
    border-color: alpha(#2E6CF6, 0.45);
}
.doubao-select-card-active {
    background: alpha(#2E6CF6, 0.07);
    border: 2px solid #2E6CF6;
    border-radius: 14px;
    padding: 14px 16px;
}

/* Fuzzy Pinyin tactile toggle chips */
.doubao-fuzzy-chip {
    border-radius: 10px;
    padding: 6px 12px;
    font-size: 13px;
    font-weight: 600;
    min-width: 96px;
    border: 1px solid alpha(@window_fg_color, 0.14);
    background: @card_bg_color;
    transition: all 120ms ease;
}
.doubao-fuzzy-chip:checked {
    background: #2E6CF6;
    color: #FFFFFF;
    border-color: #2E6CF6;
}

/* Shortcut keycap badge */
.doubao-kbd {
    background: alpha(@window_fg_color, 0.08);
    border: 1px solid alpha(@window_fg_color, 0.18);
    border-bottom-width: 2px;
    border-radius: 7px;
    padding: 3px 9px;
    font-size: 12px;
    font-weight: 700;
    font-family: monospace;
}

/* AI Studio & Text Editor Boxes */
.doubao-editor-frame {
    background: @card_bg_color;
    border: 1px solid alpha(@window_fg_color, 0.14);
    border-radius: 14px;
    padding: 8px;
}
.doubao-editor-frame textview,
.doubao-editor-frame textview text {
    background: transparent;
    font-size: 14px;
}
.doubao-ai-output-frame {
    background: alpha(#2E6CF6, 0.05);
    border: 1.5px solid alpha(#2E6CF6, 0.30);
    border-radius: 14px;
    padding: 10px;
}
.doubao-ai-output-frame textview,
.doubao-ai-output-frame textview text {
    background: transparent;
    font-size: 14px;
}
.doubao-accent-pill {
    background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
    color: #FFFFFF;
    font-weight: 700;
    border-radius: 999px;
    padding: 8px 20px;
    border: none;
}
.doubao-accent-pill:hover {
    filter: brightness(1.06);
}
.doubao-voice-rec-btn {
    background: linear-gradient(135deg, #EF4444 0%, #F97316 100%);
    color: #FFFFFF;
    font-weight: 700;
    border-radius: 999px;
    padding: 8px 20px;
    border: none;
}

/* List entry cards (Phrases & Clipboard) */
.doubao-item-card {
    background: @card_bg_color;
    border: 1px solid alpha(@window_fg_color, 0.09);
    border-radius: 12px;
    padding: 10px 14px;
    margin-bottom: 6px;
}
.doubao-item-card:hover {
    border-color: alpha(#2E6CF6, 0.38);
}
.doubao-item-card button label {
    font-weight: 400;
}
.doubao-status-dot-ok {
    color: #10B981;
    font-weight: 700;
}
.doubao-status-dot-err {
    color: #EF4444;
    font-weight: 700;
}
.doubao-caption {
    font-size: 12px;
    opacity: 0.68;
}
.doubao-section-hint {
    background: alpha(#2E6CF6, 0.07);
    border: 1px solid alpha(#2E6CF6, 0.18);
    border-radius: 12px;
    padding: 12px 14px;
}
"""

_CSS_INSTALLED = False


def apply_doubao_css(display: Gdk.Display | None = None) -> None:
    global _CSS_INSTALLED
    if _CSS_INSTALLED:
        return
    disp = display or Gdk.Display.get_default()
    if disp is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(DOUBAO_CSS.encode("utf-8"))
    Gtk.StyleContext.add_provider_for_display(
        disp, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _CSS_INSTALLED = True


def apply_adw_color_scheme(theme_mode: str) -> None:
    mgr = Adw.StyleManager.get_default()
    mode = (theme_mode or "system").lower()
    if mode == "dark":
        mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    elif mode == "light":
        mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    else:
        mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)


def find_doubao_logo_path() -> pathlib.Path | None:
    here = pathlib.Path(__file__).resolve()
    candidates = [
        pathlib.Path.home() / ".local/share/icons/hicolor/128x128/apps/fcitx-doubao.png",
        pathlib.Path("/usr/share/icons/hicolor/128x128/apps/fcitx-doubao.png"),
        here.parent.parent.parent / "assets/fcitx-doubao.png",
        pathlib.Path.home()
        / ".local/share/fcitx5-doubao/wineprefix/drive_c/Program Files/DoubaoIME/versions/v1.2.2.15/skin/default/light/status_wnd/logo.png",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def create_logo_widget(size: int = 44, framed: bool = False) -> Gtk.Widget:
    logo = find_doubao_logo_path()
    if logo is not None:
        img = Gtk.Image.new_from_file(str(logo))
        img.set_pixel_size(size)
    else:
        img = Gtk.Image.new_from_icon_name("input-keyboard-symbolic")
        img.set_pixel_size(size)
    if framed:
        box = Gtk.Box()
        box.add_css_class("doubao-logo-frame")
        box.set_valign(Gtk.Align.CENTER)
        box.append(img)
        return box
    return img


def copy_to_clipboard(text: str, widget: Gtk.Widget | None = None) -> bool:
    """Copy UTF-8 text to clipboard so it persists even after short-lived popups close."""
    if not text:
        return False
    # Prefer xclip (persists after popup exit & mirrors seamlessly across XWayland/Wayland)
    xclip = shutil.which("xclip")
    if xclip and os.environ.get("DISPLAY"):
        try:
            p = subprocess.Popen(
                [xclip, "-selection", "clipboard"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            if p.stdin:
                p.stdin.write(text.encode("utf-8"))
                p.stdin.close()
            return True
        except OSError:
            pass
    if widget is not None:
        try:
            widget.get_clipboard().set(text)
            return True
        except Exception:
            pass
    wl_copy = shutil.which("wl-copy")
    if wl_copy:
        try:
            p = subprocess.Popen(
                [wl_copy],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            if p.stdin:
                p.stdin.write(text.encode("utf-8"))
                p.stdin.close()
            return True
        except OSError:
            pass
    return False


class MicWaveformWidget(Gtk.DrawingArea):
    """60fps Cairo animated multi-bar microphone waveform meter."""

    BAR_COUNT = 28

    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(56)
        self.set_hexpand(True)
        self._target_amp = 0.0
        self._smooth_amp = 0.0
        self._phase = 0.0
        self._active = False
        self._bars = [0.08] * self.BAR_COUNT
        self._tick_id = 0
        self.set_draw_func(self._on_draw)

    def set_amplitude(self, amp: float) -> None:
        self._target_amp = max(0.0, min(1.0, float(amp)))

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if self._active and not self._tick_id:
            self._tick_id = GLib.timeout_add(33, self._on_tick)
        elif not self._active and self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0
            self._target_amp = 0.0
            self._smooth_amp = 0.0
            self._bars = [0.08] * self.BAR_COUNT
            self.queue_draw()

    def stop(self) -> None:
        self.set_active(False)

    def _on_tick(self) -> bool:
        if not self._active:
            self._tick_id = 0
            return False
        self._phase += 0.22
        # Amplify quiet microphone levels perceptually with sqrt curve
        boosted = min(1.0, math.sqrt(max(0.0, self._target_amp) * 2.2))
        self._smooth_amp = self._smooth_amp * 0.65 + boosted * 0.35
        center = (self.BAR_COUNT - 1) / 2.0
        for i in range(self.BAR_COUNT):
            dist = abs(i - center) / max(1.0, center)
            envelope = max(0.18, math.cos(dist * math.pi * 0.48))
            wave = 0.5 + 0.5 * math.sin(self._phase + i * 0.55)
            wave2 = 0.5 + 0.5 * math.cos(self._phase * 1.3 - i * 0.38)
            idle_h = 0.10 + 0.06 * wave * envelope
            live_h = (0.14 + 0.86 * (0.55 * wave + 0.45 * wave2)) * self._smooth_amp * envelope
            target = max(idle_h, live_h)
            self._bars[i] = self._bars[i] * 0.55 + target * 0.45
        self.queue_draw()
        return True

    def _on_draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        if width <= 4 or height <= 4:
            return
        # Soft rounded backdrop track
        radius = 12.0
        self._rounded_rect(cr, 0.5, 0.5, width - 1, height - 1, radius)
        is_dark = Adw.StyleManager.get_default().get_dark()
        if is_dark:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.05)
        else:
            cr.set_source_rgba(0.18, 0.42, 0.96, 0.05)
        cr.fill_preserve()
        cr.set_source_rgba(0.18, 0.42, 0.96, 0.22 if self._active else 0.10)
        cr.set_line_width(1.0)
        cr.stroke()

        pad_x = 18.0
        usable_w = max(20.0, width - pad_x * 2)
        step = usable_w / self.BAR_COUNT
        bar_w = max(3.0, min(6.0, step * 0.52))
        max_h = height - 18.0
        mid_y = height / 2.0

        for i, level in enumerate(self._bars):
            bh = max(4.0, max_h * level)
            x = pad_x + i * step + (step - bar_w) / 2.0
            y = mid_y - bh / 2.0
            t = i / max(1, self.BAR_COUNT - 1)
            # Doubao signature gradient: #2563EB -> #4F46E5 -> #38BDF8
            r = 0.15 + 0.18 * math.sin(t * math.pi)
            g = 0.39 + 0.30 * t
            b = 0.94 + 0.04 * (1.0 - t)
            alpha = (0.45 + 0.55 * level) if self._active else 0.25
            cr.set_source_rgba(r, g, b, alpha)
            self._rounded_rect(cr, x, y, bar_w, bh, bar_w / 2.0)
            cr.fill()

    @staticmethod
    def _rounded_rect(cr: Any, x: float, y: float, w: float, h: float, r: float) -> None:
        r = min(r, w / 2.0, h / 2.0)
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()


class CandidateThemePreview(Gtk.DrawingArea):
    """Crisp miniature vector preview of Doubao Fcitx5 Light / Dark / System candidate popup."""

    def __init__(self, mode: str = "light") -> None:
        super().__init__()
        self.mode = mode
        self.set_content_width(188)
        self.set_content_height(84)
        self.set_draw_func(self._on_draw)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: Any, w: int, h: int) -> None:
        if self.mode == "system":
            # Left half light, right half dark!
            cr.save()
            cr.rectangle(0, 0, w / 2.0, h)
            cr.clip()
            self._draw_panel(cr, w, h, dark=False)
            cr.restore()

            cr.save()
            cr.rectangle(w / 2.0, 0, w / 2.0, h)
            cr.clip()
            self._draw_panel(cr, w, h, dark=True)
            cr.restore()

            # Diagonal/vertical crisp split divider
            cr.set_source_rgba(0.18, 0.42, 0.96, 0.55)
            cr.set_line_width(1.5)
            cr.move_to(w / 2.0, 4)
            cr.line_to(w / 2.0, h - 4)
            cr.stroke()
        else:
            self._draw_panel(cr, w, h, dark=(self.mode == "dark"))

    def _draw_panel(self, cr: Any, w: int, h: int, dark: bool) -> None:
        # Canvas background tint
        MicWaveformWidget._rounded_rect(cr, 0, 0, w, h, 10)
        if dark:
            cr.set_source_rgb(0.08, 0.09, 0.13)
        else:
            cr.set_source_rgb(0.93, 0.95, 0.98)
        cr.fill()

        # Candidate popup card
        px, py, pw, ph = 10, 12, w - 20, h - 24
        MicWaveformWidget._rounded_rect(cr, px, py, pw, ph, 10)
        if dark:
            cr.set_source_rgb(0.11, 0.12, 0.15)  # #1C1E26
        else:
            cr.set_source_rgb(1.0, 1.0, 1.0)     # #FFFFFF
        cr.fill_preserve()
        if dark:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.12)
        else:
            cr.set_source_rgba(0.08, 0.14, 0.28, 0.10)
        cr.set_line_width(1.0)
        cr.stroke()

        # Preedit text ("ni'hao")
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(10.5)
        if dark:
            cr.set_source_rgb(0.68, 0.72, 0.80)
        else:
            cr.set_source_rgb(0.32, 0.37, 0.45)
        cr.move_to(px + 10, py + 17)
        cr.show_text("ni'hao")

        # Highlighted selection pill ("1 你好")
        MicWaveformWidget._rounded_rect(cr, px + 8, py + 24, 52, 24, 6)
        if dark:
            cr.set_source_rgb(0.14, 0.20, 0.35)  # #233459
        else:
            cr.set_source_rgb(0.92, 0.95, 1.00)  # #EAF2FF
        cr.fill()

        cr.set_font_size(11.5)
        if dark:
            cr.set_source_rgb(0.43, 0.63, 1.0)   # #6EA0FF
        else:
            cr.set_source_rgb(0.18, 0.42, 0.96)  # #2E6CF6
        cr.move_to(px + 14, py + 40)
        cr.show_text("1 你好")

        # Other candidates ("2 拟好  3 霓")
        if dark:
            cr.set_source_rgb(0.86, 0.89, 0.94)
        else:
            cr.set_source_rgb(0.16, 0.19, 0.24)
        cr.move_to(px + 66, py + 40)
        cr.show_text("2 拟好  3 霓")
