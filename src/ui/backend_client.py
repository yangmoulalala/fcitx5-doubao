#!/usr/bin/env python3
"""
Thread-safe Unix domain socket NDJSON (v1) client for fcitx5-doubao backend.sock.

Handles lazy connection, automatic reconnect on broken pipe/EOF, timeouts,
stream reassembly (ignoring unsolicited id=0 pushes), high-level RPC wrappers
for settings/voice/account/phrases/clipboard/AI/themes, and a lightweight
background push listener for live voice tryout in Settings.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from typing import Any, Callable


PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 4 * 1024 * 1024


def default_runtime_dir() -> str:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return os.path.join(xdg, "fcitx5-doubao")
    return f"/tmp/fcitx5-doubao-{os.getuid()}"


def default_backend_sock_path() -> str:
    env_override = os.environ.get("FCITX5_DOUBAO_BACKEND_SOCK")
    if env_override:
        return env_override
    return os.path.join(default_runtime_dir(), "backend.sock")


def default_addon_sock_path() -> str:
    env_override = os.environ.get("FCITX5_DOUBAO_ADDON_SOCK")
    if env_override:
        return env_override
    return os.path.join(default_runtime_dir(), "addon.sock")


class BackendClient:
    """Synchronous, thread-safe NDJSON client for backend.sock."""

    def __init__(
        self,
        socket_path: str | None = None,
        timeout: float = 5.0,
        client_name: str = "fcitx5-doubao-ui",
    ) -> None:
        self.socket_path = socket_path or default_backend_sock_path()
        self.timeout = float(timeout)
        self.client_name = client_name

        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._recv_buf = bytearray()
        self._next_id = 0

    def __enter__(self) -> "BackendClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._recv_buf.clear()

    def _connect_locked(self, timeout: float) -> socket.socket:
        if self._sock is not None:
            self._sock.settimeout(timeout)
            return self._sock

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._recv_buf.clear()
        return sock

    def _read_line_locked(self, sock: socket.socket, deadline: float) -> bytes:
        while True:
            nl = self._recv_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._recv_buf[:nl])
                del self._recv_buf[: nl + 1]
                return line

            if len(self._recv_buf) > MAX_FRAME_BYTES:
                self._close_locked()
                raise ValueError("NDJSON frame exceeded maximum allowed size")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("timed out waiting for backend response")

            sock.settimeout(remaining)
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionResetError("backend socket closed by peer")
            self._recv_buf.extend(chunk)

    def _request_once_locked(
        self,
        msg_type: str,
        payload: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        sock = self._connect_locked(timeout)
        self._next_id += 1
        req_id = self._next_id
        frame_obj: dict[str, Any] = dict(payload)
        frame_obj["v"] = PROTOCOL_VERSION
        frame_obj["id"] = req_id
        frame_obj["op"] = msg_type
        frame_obj["ts_ms"] = int(time.monotonic() * 1000)
        wire = (
            json.dumps(frame_obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")

        deadline = time.monotonic() + timeout
        sock.settimeout(timeout)
        sock.sendall(wire)

        while True:
            raw_line = self._read_line_locked(sock, deadline)
            if not raw_line.strip():
                continue
            try:
                msg = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"malformed JSON from backend: {exc}") from exc

            if not isinstance(msg, dict):
                continue

            resp_id = msg.get("id")
            if resp_id is not None and resp_id != req_id:
                continue

            return self._normalize_response(msg)

    @staticmethod
    def _normalize_response(msg: dict[str, Any]) -> dict[str, Any]:
        resp_type = str(msg.get("op") or msg.get("type") or "")
        payload = msg.get("payload")
        if isinstance(payload, dict):
            result = dict(payload)
        else:
            result = {
                k: v
                for k, v in msg.items()
                if k not in ("v", "id", "op", "type", "ts_ms")
            }

        if resp_type == "error":
            result["ok"] = False
            result.setdefault("error", result.get("code", "backend_error"))
            result.setdefault("message", "")
        else:
            result.setdefault("ok", True)

        result["_type"] = resp_type
        return result

    def call(
        self,
        msg_type: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        retry: bool = True,
    ) -> dict[str, Any]:
        """Send an NDJSON request and return a normalized dict (never raises on offline)."""
        eff_timeout = self.timeout if timeout is None else float(timeout)
        body = payload if payload is not None else {}

        with self._lock:
            attempts = 2 if retry else 1
            last_exc: Exception | None = None
            for attempt in range(attempts):
                try:
                    return self._request_once_locked(msg_type, body, eff_timeout)
                except (
                    FileNotFoundError,
                    ConnectionRefusedError,
                    PermissionError,
                ) as exc:
                    self._close_locked()
                    return {
                        "ok": False,
                        "offline": True,
                        "error": "backend_unavailable",
                        "message": str(exc),
                    }
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    socket.timeout,
                    OSError,
                    ValueError,
                ) as exc:
                    last_exc = exc
                    self._close_locked()
                    if attempt + 1 < attempts and not isinstance(exc, socket.timeout):
                        continue
                    break

            return {
                "ok": False,
                "offline": isinstance(last_exc, OSError),
                "error": (
                    "timeout"
                    if isinstance(last_exc, socket.timeout)
                    else "transport_error"
                ),
                "message": str(last_exc) if last_exc else "unknown transport error",
            }

    # --- High-level RPC wrappers ---

    def ping(self, timeout: float = 2.0) -> dict[str, Any]:
        return self.call(
            "ping",
            {"client": self.client_name, "version": "0.1.0"},
            timeout=timeout,
        )

    def is_available(self, timeout: float = 1.5) -> bool:
        return bool(self.ping(timeout=timeout).get("ok"))

    def get_status(self, timeout: float | None = None) -> dict[str, Any]:
        res = self.call("get_status", {}, timeout=timeout)
        if res.get("ok"):
            backend_ready = res.get("backend_ready")
            if backend_ready is None:
                backend_ready = res.get("backend_state") == "ready"
            res["backend_ready"] = bool(backend_ready)
            res.setdefault("ime_ready", bool(backend_ready))
            res.setdefault("logged_in", False)
            res.setdefault("username", "")
            res.setdefault("user_id", "")
            res.setdefault("sync_state", "idle")
            res.setdefault("voice_available", False)
        return res

    def account_meta(self, timeout: float | None = None) -> dict[str, Any]:
        return self.call("account_meta", {}, timeout=timeout)

    def account_store(
        self, request: dict[str, Any], timeout: float | None = None
    ) -> dict[str, Any]:
        return self.call("account_store", {"request": request}, timeout=timeout)

    def account_sign(
        self, params: dict[str, Any], timeout: float = 8.0
    ) -> dict[str, Any]:
        return self.call("account_sign", {"params": params}, timeout=timeout)

    def settings_rpc(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "settings_rpc",
            {"method": method, "payload": payload or {}},
            timeout=timeout,
        )

    def manual_sync(self, timeout: float = 15.0) -> dict[str, Any]:
        return self.call("manual_sync", {}, timeout=timeout, retry=False)

    def voice_start(self, session_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if session_id:
            body["session_id"] = session_id
        return self.call("voice_start", body, timeout=4.0, retry=False)

    def voice_stop(self) -> dict[str, Any]:
        return self.call("voice_stop", {}, timeout=4.0, retry=False)

    def voice_cancel(self) -> dict[str, Any]:
        return self.call("voice_cancel", {}, timeout=4.0, retry=False)

    def smart_organize(self, text: str, timeout: float = 18.0) -> dict[str, Any]:
        return self.call("smart_organize", {"text": text}, timeout=timeout, retry=False)

    def commit_text(self, text: str, timeout: float = 3.0) -> dict[str, Any]:
        return self.call("commit_text", {"text": text}, timeout=timeout, retry=False)

    def phrases_list(self, query: str = "", timeout: float = 3.0) -> dict[str, Any]:
        return self.call("phrases_list", {"query": query}, timeout=timeout)

    def phrases_upsert(self, item: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
        return self.call("phrases_upsert", {"item": item}, timeout=timeout)

    def phrases_delete(self, phrase_id: str, timeout: float = 3.0) -> dict[str, Any]:
        return self.call("phrases_delete", {"phrase_id": phrase_id}, timeout=timeout)

    def clipboard_list(self, query: str = "", limit: int = 80, timeout: float = 3.0) -> dict[str, Any]:
        return self.call("clipboard_list", {"query": query, "limit": limit}, timeout=timeout)

    def clipboard_action(
        self,
        action: str,
        *,
        item_id: str = "",
        enabled: bool | None = None,
        text: str = "",
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": action}
        if item_id:
            payload["item_id"] = item_id
        if enabled is not None:
            payload["enabled"] = bool(enabled)
        if text:
            payload["text"] = text
        return self.call("clipboard_action", payload, timeout=timeout)

    def apply_theme(self, theme_mode: str, font_level: int = 3, timeout: float = 4.0) -> dict[str, Any]:
        return self.call(
            "apply_theme",
            {"theme_mode": theme_mode, "font_level": int(font_level)},
            timeout=timeout,
        )

    def shortcuts_get(self, timeout: float = 3.0) -> dict[str, Any]:
        return self.call("shortcuts_get", {}, timeout=timeout)

    def shortcuts_set(self, action: str, accel: str, timeout: float = 4.0) -> dict[str, Any]:
        return self.call("shortcuts_set", {"action": action, "accel": accel}, timeout=timeout)

    def update_info(self, timeout: float = 3.0) -> dict[str, Any]:
        return self.call("update_info", {}, timeout=timeout)

    def update_config(
        self,
        *,
        github_repo: str | None = None,
        auto_check: bool | None = None,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if github_repo is not None:
            body["github_repo"] = github_repo
        if auto_check is not None:
            body["auto_check"] = bool(auto_check)
        return self.call("update_config", body, timeout=timeout)

    def update_check(self, timeout: float = 10.0) -> dict[str, Any]:
        return self.call("update_check", {}, timeout=timeout, retry=False)

    def update_apply(self, timeout: float = 180.0) -> dict[str, Any]:
        return self.call("update_apply", {}, timeout=timeout, retry=False)

    def core_info(self, timeout: float = 4.0) -> dict[str, Any]:
        return self.call("core_info", {}, timeout=timeout)

    def core_check(self, timeout: float = 12.0) -> dict[str, Any]:
        return self.call("core_check", {}, timeout=timeout, retry=False)

    def core_install(
        self, source: str = "official", installer_path: str = "", timeout: float = 5.0
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"source": source}
        if installer_path:
            body["installer_path"] = installer_path
        return self.call("core_install", body, timeout=timeout, retry=False)

    def core_install_status(self, timeout: float = 3.0) -> dict[str, Any]:
        return self.call("core_install_status", {}, timeout=timeout)

    def core_switch(self, version: str, timeout: float = 6.0) -> dict[str, Any]:
        return self.call("core_switch", {"version": version}, timeout=timeout, retry=False)

    def open_login(self) -> dict[str, Any]:
        return self.call("open_login", {})

    def open_settings(self) -> dict[str, Any]:
        return self.call("open_settings", {})

    def open_clipboard(self) -> dict[str, Any]:
        return self.call("open_clipboard", {})

    def open_phrases(self) -> dict[str, Any]:
        return self.call("open_phrases", {})

    def open_ai_organize(self) -> dict[str, Any]:
        return self.call("open_ai_organize", {})

    def start_event_listener(
        self,
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> threading.Thread:
        """Dedicated background Unix socket listener for id=0 broadcast events (voice_partial/commit/done/error)."""

        def _loop() -> None:
            while not stop_event.is_set():
                sock: socket.socket | None = None
                try:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.settimeout(0.5)
                    sock.connect(self.socket_path)
                    buf = bytearray()
                    while not stop_event.is_set():
                        try:
                            chunk = sock.recv(16384)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        buf.extend(chunk)
                        while True:
                            nl = buf.find(b"\n")
                            if nl == -1:
                                break
                            raw = bytes(buf[:nl]).strip()
                            del buf[: nl + 1]
                            if not raw:
                                continue
                            try:
                                msg = json.loads(raw.decode("utf-8"))
                            except (UnicodeDecodeError, json.JSONDecodeError):
                                continue
                            if isinstance(msg, dict):
                                on_event(msg)
                except OSError:
                    stop_event.wait(1.0)
                finally:
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass

        th = threading.Thread(target=_loop, daemon=True)
        th.start()
        return th


def ping_unix_socket(socket_path: str, client_name: str = "fcitx5-doubao-ui") -> dict[str, Any]:
    """Quick one-shot ping against an arbitrary NDJSON socket (e.g. addon.sock)."""
    client = BackendClient(socket_path=socket_path, timeout=1.5, client_name=client_name)
    try:
        return client.ping(timeout=1.5)
    finally:
        client.close()
