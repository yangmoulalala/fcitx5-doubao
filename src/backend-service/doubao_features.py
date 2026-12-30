#!/usr/bin/env python3
"""
Rich Windows-parity productivity features for fcitx5-doubao:
  - VModeEngine: V-mode calculator, Chinese uppercase numbers/currency, multi-format
    date & time, and symbol quick-picker (v12+34, v128.5, vrq, vsj, vfh).
  - PhraseStore: Persistent custom common phrases with trigger codes, pin/sort, CRUD,
    JSON/TXT import & export, and live typing candidate injection.
  - ClipboardHistoryManager: Opt-in Wayland/X11 clipboard history watcher (`wl-paste` /
    `xclip`), deduplicated, searchable, pinnable, promotable to common phrases.
  - FcitxThemeHelper: Applies Doubao Light / Dark Fcitx5 themes + font levels live
    without restarting Fcitx5.
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import json
import logging
import math
import operator
import os
import pathlib
import re
import shutil
import subprocess
import time
import uuid
from typing import Any

LOG = logging.getLogger("doubao-features")


# ---------------------------------------------------------------------------
# 1. V-Mode Engine (Calculator, Chinese Uppercase/Currency, Date/Time, Symbols)
# ---------------------------------------------------------------------------

_SAFE_BINOPS: dict[type, Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARYOPS: dict[type, Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_CN_DIGITS_LOWER = "零一二三四五六七八九"
_CN_DIGITS_UPPER = "零壹贰叁肆伍陆柒捌玖"
_CN_UNITS_LOWER = ["", "十", "百", "千"]
_CN_UNITS_UPPER = ["", "拾", "佰", "仟"]
_CN_BIG = ["", "万", "亿", "兆"]
_WEEKDAYS_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

_SYMBOL_GROUPS: dict[str, list[str]] = {
    "fh": ["→", "←", "↑", "↓", "✓", "✗", "★", "☆", "•", "℃", "￥", "€", "—", "…", "「」", "【】", "±", "×", "÷", "≈", "≠", "≤", "≥"],
    "jt": ["→", "←", "↑", "↓", "↔", "⇒", "⇐", "↗", "↘", "↩"],
    "sx": ["±", "×", "÷", "≈", "≠", "≤", "≥", "∞", "∑", "√", "π", "°", "‰", "²", "³"],
    "xh": ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"],
}


def _safe_eval_expr(expr: str) -> float | int | None:
    expr = expr.strip().replace("×", "*").replace("÷", "/").replace("^", "**")
    if not expr or len(expr) > 80:
        return None
    if not re.fullmatch(r"[0-9+\-*/().%\s]+", expr):
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _eval(node: ast.AST) -> float | int:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BINOPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 100:
                raise ValueError("exponent too large")
            return _SAFE_BINOPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARYOPS:
            return _SAFE_UNARYOPS[type(node.op)](_eval(node.operand))
        raise ValueError("unsupported AST node")

    try:
        val = _eval(tree)
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        return val
    except Exception:
        return None


def _int_to_cn(n: int, upper: bool = False) -> str:
    digits = _CN_DIGITS_UPPER if upper else _CN_DIGITS_LOWER
    units = _CN_UNITS_UPPER if upper else _CN_UNITS_LOWER
    if n == 0:
        return digits[0]
    neg = n < 0
    n = abs(n)
    if n >= 10**16:
        return str(n)

    def _sec(v: int) -> str:
        s = ""
        zero_pending = False
        for i in range(4):
            d = v % 10
            v //= 10
            if d == 0:
                if s:
                    zero_pending = True
            else:
                if zero_pending:
                    s = digits[0] + s
                    zero_pending = False
                s = digits[d] + units[i] + s
        return s

    parts: list[str] = []
    unit_idx = 0
    need_zero = False
    while n > 0:
        sec = n % 10000
        if sec == 0:
            if parts:
                need_zero = True
        else:
            sec_s = _sec(sec)
            if need_zero:
                parts.append(digits[0])
                need_zero = False
            parts.append(sec_s + _CN_BIG[unit_idx])
            if sec < 1000 and n >= 10000:
                need_zero = True
        n //= 10000
        unit_idx += 1

    out = "".join(reversed(parts))
    if not upper and out.startswith("一十"):
        out = out[1:]
    return ("负" if neg else "") + out


def _num_to_rmb(val: float) -> str | None:
    if val < 0 or val >= 10**13:
        return None
    cents = round(val * 100)
    yuan = cents // 100
    jiao = (cents % 100) // 10
    fen = cents % 10
    res = _int_to_cn(yuan, upper=True) + "元"
    if jiao == 0 and fen == 0:
        return res + "整"
    if jiao > 0:
        res += _CN_DIGITS_UPPER[jiao] + "角"
    elif yuan > 0:
        res += "零"
    if fen > 0:
        res += _CN_DIGITS_UPPER[fen] + "分"
    return res


def _format_num(val: float | int) -> str:
    if isinstance(val, int):
        return str(val)
    if abs(val - round(val)) < 1e-10:
        return str(int(round(val)))
    return f"{val:.6f}".rstrip("0").rstrip(".")


class VModeEngine:
    """Interactive V-mode session (v12+34, v128.5, vrq, vsj, vfh) with Left/Right/Up/Down selection."""

    def __init__(self) -> None:
        self.active = False
        self.buf = ""
        self.page = 0
        self.selection = 0
        self.page_size = 5
        self._candidates: list[dict[str, str]] = []

    def reset(self) -> None:
        self.active = False
        self.buf = ""
        self.page = 0
        self.selection = 0
        self._candidates = []

    def compute_candidates(self) -> list[dict[str, str]]:
        if not self.active or not self.buf.lower().startswith("v"):
            return []
        body = self.buf[1:]
        now = datetime.datetime.now()
        cands: list[dict[str, str]] = []

        def add(text: str, comment: str = "") -> None:
            if text and not any(c["text"] == text for c in cands):
                cands.append({"text": text, "comment": comment})

        if not body:
            add("v", "继续输入: v12+34计算 / vrq日期 / vsj时间 / vfh符号")
            add(now.strftime("%Y年%m月%d日"), "今日日期")
            add(now.strftime("%Y-%m-%d"), "ISO日期")
            add(now.strftime("%H:%M"), "当前时间")
            add(_WEEKDAYS_CN[now.weekday()], "星期")
            return cands

        low = body.lower()

        # Date & Time shortcuts
        if low in ("rq", "date", "riqi", "d"):
            add(now.strftime("%Y年%m月%d日"), "中文日期")
            add(now.strftime("%Y-%m-%d"), "短横线")
            add(now.strftime("%Y/%m/%d"), "斜杠")
            add(f"{now.strftime('%Y年%m月%d日')} {_WEEKDAYS_CN[now.weekday()]}", "含星期")
            add(now.strftime("%Y.%m.%d"), "点分")
            add(_WEEKDAYS_CN[now.weekday()], "星期")
            return cands

        if low in ("sj", "time", "shijian", "t"):
            add(now.strftime("%H:%M"), "时:分")
            add(now.strftime("%H:%M:%S"), "时:分:秒")
            add(now.strftime("%Y-%m-%d %H:%M"), "日期+时间")
            add(now.strftime("%Y年%m月%d日 %H:%M"), "中文完整")
            add(now.strftime("%Y%m%d_%H%M%S"), "时间戳")
            return cands

        if low in ("xq", "week", "xingqi"):
            add(_WEEKDAYS_CN[now.weekday()], "星期")
            add(now.strftime("%A"), "English")
            add(f"周{'一二三四五六日'[now.weekday()]}", "简写")
            return cands

        # Symbol picker
        if low in _SYMBOL_GROUPS:
            for sym in _SYMBOL_GROUPS[low]:
                add(sym, "符号")
            return cands

        # Numeric & Calculator evaluation
        if re.fullmatch(r"[0-9+\-*/().%\s]+", body):
            has_op = any(ch in body for ch in "+-*/%()")
            val = _safe_eval_expr(body)
            if val is not None:
                fmt = _format_num(val)
                if has_op:
                    add(fmt, "计算结果")
                    add(f"{body}={fmt}", "含算式")
                else:
                    add(fmt, "数字")
                if isinstance(val, int) or abs(val - round(val)) < 1e-10:
                    ival = int(round(val))
                    if abs(ival) < 10**13:
                        add(_int_to_cn(ival, upper=False), "中文小写")
                        add(_int_to_cn(ival, upper=True), "中文大写")
                rmb = _num_to_rmb(float(val))
                if rmb:
                    add(rmb, "大写金额")
                if not has_op and len(body) == 4 and body.isdigit():
                    yr = "".join("〇一二三四五六七八九"[int(d)] for d in body)
                    add(f"{yr}年", "年份")
            else:
                add(body, "继续输入表达式...")
            return cands

        # Fallback literal
        add(body, "V模式原样输出")
        return cands

    def handle_key(self, keysym: int, state: int, is_release: bool) -> dict[str, Any] | None:
        if is_release:
            return None
        has_mod = (state & ((1 << 2) | (1 << 3))) != 0  # Ctrl / Alt
        if has_mod:
            return None

        # Start V-mode on 'v' when idle (caller checks not composing)
        if not self.active:
            if keysym == ord("v"):
                self.active = True
                self.buf = "v"
                self.page = 0
                self.selection = 0
                self._candidates = self.compute_candidates()
                return self._snapshot(handled=True)
            return None

        # Active V-mode handling
        if keysym == 0xFF1B:  # Escape
            self.reset()
            return self._snapshot(handled=True)

        if keysym == 0xFF08:  # BackSpace
            self.buf = self.buf[:-1]
            if not self.buf:
                self.reset()
            else:
                self.page = 0
                self.selection = 0
                self._candidates = self.compute_candidates()
            return self._snapshot(handled=True)

        if keysym in (0xFF0D, 0xFF8D):  # Return / KP_Enter -> commit raw or highlighted if user moved cursor
            if self.selection > 0 and self.selection < len(self._candidates):
                commit = self._candidates[self.selection]["text"]
            else:
                commit = self.buf[1:] if len(self.buf) > 1 else self.buf
            self.reset()
            return self._snapshot(handled=True, commit=commit)

        if keysym == 0x20:  # Space -> commit highlighted candidate
            idx = self.selection if 0 <= self.selection < len(self._candidates) else (self.page * self.page_size)
            commit = self._candidates[idx]["text"] if idx < len(self._candidates) else self.buf[1:]
            self.reset()
            return self._snapshot(handled=True, commit=commit)

        if keysym in (0xFF51, 0xFF52):  # Left / Up -> previous candidate (auto page turn)
            if self._candidates:
                self.selection = (self.selection - 1) % len(self._candidates)
                self.page = self.selection // self.page_size
            return self._snapshot(handled=True)

        if keysym in (0xFF53, 0xFF54, 0xFF09):  # Right / Down / Tab -> next candidate (auto page turn)
            if self._candidates:
                self.selection = (self.selection + 1) % len(self._candidates)
                self.page = self.selection // self.page_size
            return self._snapshot(handled=True)

        if keysym == 0xFF55:  # Page_Up
            return self.turn_page(-1)
        if keysym == 0xFF56:  # Page_Down
            return self.turn_page(1)

        if 0x21 <= keysym <= 0x7E:
            ch = chr(keysym)
            # In symbol/date/time V-mode (non-numeric), digits 1..9 select candidate!
            body = self.buf[1:]
            is_numeric_body = (not body) or bool(re.fullmatch(r"[0-9+\-*/().%\s]+", body))
            if not is_numeric_body and "1" <= ch <= "9":
                rel = ord(ch) - ord("1")
                return self.select_candidate(rel, global_idx=False)
            self.buf += ch
            self.page = 0
            self.selection = 0
            self._candidates = self.compute_candidates()
            return self._snapshot(handled=True)

        return self._snapshot(handled=False)

    def turn_page(self, delta: int) -> dict[str, Any]:
        total = len(self._candidates)
        total_pages = max(1, (total + self.page_size - 1) // self.page_size)
        self.page = max(0, min(total_pages - 1, self.page + delta))
        self.selection = min(max(0, total - 1), self.page * self.page_size)
        return self._snapshot(handled=True)

    def select_candidate(self, index: int, global_idx: bool = False) -> dict[str, Any]:
        target = index if global_idx else (self.page * self.page_size + index)
        if 0 <= target < len(self._candidates):
            commit = self._candidates[target]["text"]
            self.reset()
            return self._snapshot(handled=True, commit=commit)
        return self._snapshot(handled=True)

    def _snapshot(self, handled: bool, commit: str = "") -> dict[str, Any]:
        total = len(self._candidates)
        start = self.page * self.page_size
        end = min(total, start + self.page_size)
        rel_sel = max(0, min(max(0, end - start - 1), self.selection - start))
        page_items = [
            {
                "index": i - start,
                "label": str(i - start + 1),
                "text": self._candidates[i]["text"],
                "comment": self._candidates[i].get("comment", ""),
            }
            for i in range(start, end)
        ]
        return {
            "ok": True,
            "consumed": handled,
            "handled": handled,
            "commit": commit,
            "preedit": self.buf if self.active else "",
            "cursor": len(self.buf) if self.active else -1,
            "candidates": page_items,
            "selection": rel_sel,
            "has_prev": self.page > 0,
            "has_next": end < total,
            "aux_up": "V 模式 · 左右键选择 / 空格上屏 / Esc退出" if self.active else "",
            "is_chinese": True,
        }


# ---------------------------------------------------------------------------
# 2. Custom Common Phrases Store (常用短语)
# ---------------------------------------------------------------------------

DEFAULT_PHRASES = [
    {"id": "p-demo-1", "code": "shijian", "text": "好的，收到，我马上处理。", "category": "工作常用", "pinned": True},
    {"id": "p-demo-2", "code": "xie", "text": "非常感谢您的支持与配合！", "category": "礼貌用语", "pinned": False},
    {"id": "p-demo-3", "code": "kaihui", "text": "我正在开会，稍后回复您。", "category": "工作常用", "pinned": False},
]


class PhraseStore:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.items = [x for x in data if isinstance(x, dict) and x.get("text")]
                    return
            except (OSError, json.JSONDecodeError) as exc:
                LOG.warning("Failed to load phrases from %s: %s", self.path, exc)
        self.items = [dict(x) for x in DEFAULT_PHRASES]
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def list_items(self, query: str = "") -> list[dict[str, Any]]:
        q = query.strip().lower()
        res = [
            item
            for item in self.items
            if not q
            or q in str(item.get("code", "")).lower()
            or q in str(item.get("text", "")).lower()
            or q in str(item.get("category", "")).lower()
        ]
        res.sort(key=lambda x: (not bool(x.get("pinned")), str(x.get("code", "")), str(x.get("id", ""))))
        return res

    def upsert(self, item: dict[str, Any]) -> dict[str, Any]:
        pid = str(item.get("id") or f"p-{uuid.uuid4().hex[:8]}")
        code = str(item.get("code") or "").strip().lower()
        text = str(item.get("text") or "").strip()
        if not text:
            raise ValueError("phrase text cannot be empty")
        entry = {
            "id": pid,
            "code": code,
            "text": text,
            "category": str(item.get("category") or "默认").strip() or "默认",
            "pinned": bool(item.get("pinned", False)),
            "updated_at": int(time.time()),
        }
        for i, existing in enumerate(self.items):
            if existing.get("id") == pid:
                self.items[i] = entry
                break
        else:
            self.items.insert(0, entry)
        self._save()
        return entry

    def delete(self, pid: str) -> bool:
        before = len(self.items)
        self.items = [x for x in self.items if x.get("id") != pid]
        if len(self.items) != before:
            self._save()
            return True
        return False

    def match_preedit(self, preedit: str) -> list[dict[str, str]]:
        """Match normalized raw pinyin/code (stripping Doubao apostrophes) against phrase trigger codes."""
        raw = preedit.replace("'", "").replace(" ", "").lower()
        if not raw or len(raw) < 2:
            return []
        matches = []
        for item in self.items:
            code = str(item.get("code") or "").strip().lower()
            if code and code == raw:
                matches.append({"text": str(item["text"]), "comment": "常用语"})
        return matches[:3]


# ---------------------------------------------------------------------------
# 3. Clipboard History Watcher (剪贴板历史)
# ---------------------------------------------------------------------------

class ClipboardHistoryManager:
    MAX_ITEMS = 200
    MAX_TEXT_LEN = 32768

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.enabled = True
        self.items: list[dict[str, Any]] = []
        self._watch_proc: asyncio.subprocess.Process | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._last_text = ""
        self._load()

    def _load(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.enabled = bool(data.get("enabled", True))
                    if isinstance(data.get("items"), list):
                        self.items = [x for x in data["items"] if isinstance(x, dict) and x.get("text")]
                    return
            except (OSError, json.JSONDecodeError) as exc:
                LOG.warning("Failed to load clipboard history: %s", exc)
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"enabled": self.enabled, "items": self.items[: self.MAX_ITEMS]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def add_text(self, text: str) -> None:
        if not self.enabled:
            return
        cleaned = text.strip("\x00")
        if not cleaned or not cleaned.strip():
            return
        if len(cleaned) > self.MAX_TEXT_LEN:
            cleaned = cleaned[: self.MAX_TEXT_LEN]
        if cleaned == self._last_text and self.items and self.items[0].get("text") == cleaned:
            return
        self._last_text = cleaned

        pinned = False
        kept = []
        for it in self.items:
            if it.get("text") == cleaned:
                pinned = pinned or bool(it.get("pinned", False))
            else:
                kept.append(it)

        entry = {
            "id": f"cb-{uuid.uuid4().hex[:8]}",
            "text": cleaned,
            "ts": int(time.time()),
            "pinned": pinned,
        }
        self.items = [entry] + kept
        # Enforce max items while retaining pinned entries
        if len(self.items) > self.MAX_ITEMS:
            pinned_items = [x for x in self.items if x.get("pinned")]
            normal_items = [x for x in self.items if not x.get("pinned")]
            self.items = pinned_items + normal_items[: max(10, self.MAX_ITEMS - len(pinned_items))]
        self._save()

    def list_items(self, query: str = "", limit: int = 80) -> list[dict[str, Any]]:
        q = query.strip().lower()
        res = [x for x in self.items if not q or q in str(x.get("text", "")).lower()]
        res.sort(key=lambda x: (not bool(x.get("pinned")), -int(x.get("ts", 0))))
        return res[:limit]

    def toggle_pin(self, cid: str) -> bool:
        for it in self.items:
            if it.get("id") == cid:
                it["pinned"] = not bool(it.get("pinned", False))
                self._save()
                return True
        return False

    def delete(self, cid: str) -> bool:
        before = len(self.items)
        self.items = [x for x in self.items if x.get("id") != cid]
        if len(self.items) != before:
            self._save()
            return True
        return False

    def clear_unpinned(self) -> int:
        before = len(self.items)
        self.items = [x for x in self.items if x.get("pinned")]
        self._save()
        return before - len(self.items)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self._save()

    async def start_watcher(self, desktop_env: dict[str, str]) -> None:
        if self._watch_task is not None:
            return
        self._watch_task = asyncio.create_task(self._watch_loop(desktop_env))

    async def stop_watcher(self) -> None:
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except asyncio.CancelledError:
                pass
            self._watch_task = None
        if self._watch_proc is not None and self._watch_proc.returncode is None:
            try:
                self._watch_proc.terminate()
            except ProcessLookupError:
                pass
            self._watch_proc = None

    async def _watch_loop(self, desktop_env: dict[str, str]) -> None:
        """
        Monitor system clipboard via X11/XWayland (`xclip` / `xsel`) without spawning
        Wayland top-level surfaces (GNOME Mutter mirrors both Wayland & X11 Ctrl+C
        into XWayland CLIPBOARD). Falls back to `wl-paste` only on non-GNOME pure
        Wayland compositors where DISPLAY is unavailable.
        """
        xclip = shutil.which("xclip")
        xsel = shutil.which("xsel")
        wl_paste = shutil.which("wl-paste")
        has_x11 = bool(desktop_env.get("DISPLAY"))
        is_gnome = "gnome" in str(desktop_env.get("XDG_CURRENT_DESKTOP", "")).lower()

        while True:
            try:
                if self.enabled:
                    text = ""
                    if has_x11 and xclip:
                        for cmd in (
                            [xclip, "-o", "-selection", "clipboard", "-t", "UTF8_STRING"],
                            [xclip, "-o", "-selection", "clipboard"],
                        ):
                            proc = await asyncio.create_subprocess_exec(
                                *cmd,
                                env=desktop_env,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.DEVNULL,
                            )
                            out, _ = await asyncio.wait_for(proc.communicate(), timeout=1.2)
                            if proc.returncode == 0 and out:
                                text = out.decode("utf-8", errors="ignore")
                                break
                    elif has_x11 and xsel:
                        proc = await asyncio.create_subprocess_exec(
                            xsel,
                            "-ob",
                            env=desktop_env,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                        out, _ = await asyncio.wait_for(proc.communicate(), timeout=1.2)
                        if proc.returncode == 0 and out:
                            text = out.decode("utf-8", errors="ignore")
                    elif not is_gnome and wl_paste and desktop_env.get("WAYLAND_DISPLAY"):
                        proc = await asyncio.create_subprocess_exec(
                            wl_paste,
                            "--no-newline",
                            "--type",
                            "text/plain",
                            env=desktop_env,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                        out, _ = await asyncio.wait_for(proc.communicate(), timeout=1.2)
                        if proc.returncode == 0 and out:
                            text = out.decode("utf-8", errors="ignore")

                    if text and text != self._last_text:
                        self.add_text(text)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.9)


# ---------------------------------------------------------------------------
# 4. Fcitx5 Doubao Theme Applier (Live reload via DBus)
# ---------------------------------------------------------------------------

FONT_LEVEL_PT = {1: 11, 2: 12, 3: 13, 4: 15, 5: 17}


def apply_fcitx5_doubao_theme(theme_mode: str, font_level: int = 3) -> dict[str, Any]:
    """
    Configure ~/.config/fcitx5/conf/classicui.conf to use doubao-light / doubao-dark
    and trigger live DBus ReloadAddonConfig("classicui") with zero fcitx5 restart.
    """
    conf_dir = pathlib.Path.home() / ".config" / "fcitx5" / "conf"
    conf_dir.mkdir(parents=True, exist_ok=True)
    conf_path = conf_dir / "classicui.conf"

    mode = (theme_mode or "system").lower()
    if mode == "dark":
        theme_name = "doubao-dark"
        dark_theme = "doubao-dark"
        use_dark = "False"
    elif mode == "light":
        theme_name = "doubao-light"
        dark_theme = "doubao-light"
        use_dark = "False"
    else:
        theme_name = "doubao-light"
        dark_theme = "doubao-dark"
        use_dark = "True"

    pt = FONT_LEVEL_PT.get(int(font_level or 3), 13)
    font_str = f"Noto Sans CJK SC {pt}"

    kv: dict[str, str] = {}
    if conf_path.is_file():
        for raw_line in conf_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            kv[k.strip()] = v.strip()

    kv["Vertical Candidate List"] = "False"
    kv["WheelForPaging"] = "True"
    kv["Font"] = f'"{font_str}"'
    kv["MenuFont"] = f'"Noto Sans CJK SC {max(10, pt - 1)}"'
    kv["TrayFont"] = '"Noto Sans CJK SC Bold 10"'
    kv["Theme"] = theme_name
    kv["DarkTheme"] = dark_theme
    kv["UseDarkTheme"] = use_dark
    kv["EnableFractionalScale"] = "True"

    lines = [f"{k}={v}" for k, v in kv.items()]
    conf_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    reloaded = False
    gdbus = shutil.which("gdbus")
    if gdbus:
        try:
            r = subprocess.run(
                [
                    gdbus,
                    "call",
                    "--session",
                    "--dest",
                    "org.fcitx.Fcitx5",
                    "--object-path",
                    "/controller",
                    "--method",
                    "org.fcitx.Fcitx.Controller1.ReloadAddonConfig",
                    "classicui",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            reloaded = r.returncode == 0
        except OSError:
            pass

    return {
        "ok": True,
        "theme": theme_name,
        "dark_theme": dark_theme,
        "use_dark": use_dark == "True",
        "font": font_str,
        "reloaded": reloaded,
    }


# ---------------------------------------------------------------------------
# 5. Official Doubao AI Smart Text Organize (Lossless UTF-8 via CP1252 bridge)
# ---------------------------------------------------------------------------

def _utf8_to_cp1252_passthrough(text: str) -> str:
    """
    Encode UTF-8 bytes so Wine's en_US (CP1252) ANSI CRT argv round-trips
    every single byte 0x00..0xFF losslessly back into ImeService.exe's UTF-8 main(argc, argv).
    """
    raw = text.encode("utf-8")
    out: list[str] = []
    for b in raw:
        try:
            out.append(bytes([b]).decode("cp1252"))
        except UnicodeDecodeError:
            out.append(chr(b))
    return "".join(out)


async def run_smart_organize(
    text: str,
    ime_exe: pathlib.Path,
    wine_env: dict[str, str],
    timeout_s: float = 16.0,
) -> dict[str, Any]:
    """Run official ImeService.exe --test-smart-organize asynchronously without blocking typing."""
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return {"ok": False, "code": "empty_text", "message": "请输入需要整理的文本"}
    if not ime_exe.is_file():
        return {"ok": False, "code": "ime_missing", "message": f"ImeService.exe not found: {ime_exe}"}

    wine = shutil.which("wine") or "/usr/bin/wine"
    env = dict(wine_env)
    env["LANG"] = "en_US.UTF-8"
    env["LC_ALL"] = "en_US.UTF-8"
    env["OIME_APPLOG_ENABLE"] = "1"
    env["WINEDEBUG"] = "-all"

    encoded_arg = _utf8_to_cp1252_passthrough(cleaned)
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        wine,
        str(ime_exe),
        "--test-smart-organize",
        "--warmup-ms",
        "1200",
        "--result-timeout-ms",
        "10000",
        "--text",
        encoded_arg,
        cwd=str(ime_exe.parent),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return {"ok": False, "code": "timeout", "message": "AI 文字整理请求超时"}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    out_text = raw_out.decode("utf-8", errors="replace")

    lines = out_text.splitlines()
    verdict_ok = any(ln.strip() == "verdict=SUCCESS" for ln in lines)
    no_rewrite = any("no_rewrite=1" in ln for ln in lines) and not any("no_rewrite=0" in ln for ln in lines)

    result_lines: list[str] = []
    capturing = False
    for ln in lines:
        if ln.startswith("result="):
            result_lines = [ln[7:]]
            capturing = True
            continue
        if capturing:
            if ln.startswith("[") or ln.startswith("verdict="):
                capturing = False
            else:
                result_lines.append(ln)

    organized = "\n".join(result_lines).strip()
    if not organized and not verdict_ok:
        return {
            "ok": False,
            "code": "smart_organize_failed",
            "message": "豆包 AI 服务未返回整理结果，请检查网络连接",
            "elapsed_ms": elapsed_ms,
        }
    return {
        "ok": True,
        "result": organized or cleaned,
        "no_rewrite": bool(no_rewrite and not organized),
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# 6. Global Desktop & Quick-Assist Shortcut Manager (GNOME gsettings sync)
# ---------------------------------------------------------------------------

DEFAULT_SHORTCUTS: dict[str, str] = {
    "clipboard": "<Control><Alt>v",
    "phrases": "<Control><Alt>p",
    "ai_organize": "<Control><Alt>o",
}

_GNOME_KB_BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"
_GNOME_KB_SPECS: dict[str, tuple[str, str, str]] = {
    "clipboard": ("fcitx5-doubao-clipboard", "豆包剪贴板历史", "--clipboard"),
    "phrases": ("fcitx5-doubao-phrases", "豆包常用短语", "--phrases"),
    "ai_organize": ("fcitx5-doubao-ai", "豆包 AI 文字整理", "--ai-organize"),
}


def format_accel_human(accel: str) -> str:
    """Convert GTK/GNOME accelerator like '<Control><Alt>v' to 'Ctrl + Alt + V'."""
    if not accel or not accel.strip():
        return "未设置"
    s = accel.strip()
    parts: list[str] = []
    for tok, label in [
        ("<Control>", "Ctrl"),
        ("<Primary>", "Ctrl"),
        ("<Alt>", "Alt"),
        ("<Shift>", "Shift"),
        ("<Super>", "Super"),
    ]:
        if tok.lower() in s.lower():
            parts.append(label)
            s = re.sub(re.escape(tok), "", s, flags=re.IGNORECASE)
    key = s.strip()
    if key:
        parts.append(key.upper() if len(key) == 1 else key)
    return " + ".join(parts) if parts else "未设置"


class ShortcutManager:
    """Persists custom quick-assist hotkeys and syncs them cleanly into GNOME custom-keybindings."""

    def __init__(self, path: pathlib.Path, ui_bin: str) -> None:
        self.path = path
        self.ui_bin = ui_bin
        self.bindings: dict[str, str] = dict(DEFAULT_SHORTCUTS)
        self._load()

    def _load(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for k in DEFAULT_SHORTCUTS:
                        if k in data and isinstance(data[k], str):
                            self.bindings[k] = data[k].strip()
                    return
            except (OSError, json.JSONDecodeError) as exc:
                LOG.warning("Failed to load shortcuts from %s: %s", self.path, exc)
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.bindings, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def get_all(self) -> dict[str, Any]:
        return {
            "ok": True,
            "bindings": dict(self.bindings),
            "labels": {k: format_accel_human(v) for k, v in self.bindings.items()},
        }

    def set_binding(self, action: str, accel: str) -> dict[str, Any]:
        if action not in DEFAULT_SHORTCUTS:
            return {"ok": False, "code": "unknown_shortcut", "message": f"unknown action: {action}"}
        self.bindings[action] = accel.strip()
        self._save()
        synced = self.sync_gnome()
        res = self.get_all()
        res["gnome_synced"] = synced
        return res

    def sync_gnome(self) -> bool:
        """Register / update GNOME global custom-keybindings without disturbing existing user shortcuts."""
        gsettings = shutil.which("gsettings")
        if not gsettings:
            return False
        schema_root = "org.gnome.settings-daemon.plugins.media-keys"
        try:
            r = subprocess.run(
                [gsettings, "get", schema_root, "custom-keybindings"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if r.returncode != 0:
                return False
            existing = re.findall(r"'([^']+)'", r.stdout)
        except OSError:
            return False

        # Preserve every non-doubao custom keybinding the user already has
        doubao_paths = {f"{_GNOME_KB_BASE}/{slug}/" for slug, _, _ in _GNOME_KB_SPECS.values()}
        kept = [p for p in existing if p not in doubao_paths]

        for action, (slug, title, flag) in _GNOME_KB_SPECS.items():
            accel = self.bindings.get(action, "").strip()
            path = f"{_GNOME_KB_BASE}/{slug}/"
            if not accel:
                continue
            cmd = f"{self.ui_bin} {flag}"
            item_schema = f"{schema_root}.custom-keybinding:{path}"
            try:
                subprocess.run([gsettings, "set", item_schema, "name", title], timeout=2, check=False)
                subprocess.run([gsettings, "set", item_schema, "command", cmd], timeout=2, check=False)
                subprocess.run([gsettings, "set", item_schema, "binding", accel], timeout=2, check=False)
                kept.append(path)
            except OSError:
                return False

        arr_lit = "[" + ", ".join(f"'{p}'" for p in kept) + "]" if kept else "@as []"
        try:
            w = subprocess.run(
                [gsettings, "set", schema_root, "custom-keybindings", arr_lit],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return w.returncode == 0
        except OSError:
            return False
