#!/usr/bin/env python3
"""
fcitx5-doubao Linux Backend Supervisor Daemon.

Manages:
  1. An isolated private Xvfb display (never touching the user's Wayland/X11 desktop).
  2. Official Doubao IME native C++/Rust core (`ImeService.exe`) inside an isolated
     Wine 11.0 prefix, with host PipeWire/PulseAudio microphone access preserved.
  3. Our MinGW x64 Wine bridge (`doubao-wine-bridge.exe`) communicating over binary
     NDJSON stdin/stdout pipes (zero TCP exposure).
  4. The Linux AF_UNIX server `$XDG_RUNTIME_DIR/fcitx5-doubao/backend.sock` (mode 0600,
     SO_PEERCRED same-UID verification) implementing docs/IPC_PROTOCOL.md v1.
  5. Live voice event forwarding (`voice_partial`, `voice_commit`, `voice_done`,
     `voice_error`) to `$XDG_RUNTIME_DIR/fcitx5-doubao/addon.sock` and subscribed clients.
  6. On-demand native GTK4 + WebKitGTK 6.0 login / settings UI launching.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from typing import Any

try:
    from doubao_features import (
        ClipboardHistoryManager,
        PhraseStore,
        ShortcutManager,
        VModeEngine,
        apply_fcitx5_doubao_theme,
        run_smart_organize,
    )
    from doubao_updater import DoubaoUpdater
except ImportError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from doubao_features import (
        ClipboardHistoryManager,
        PhraseStore,
        ShortcutManager,
        VModeEngine,
        apply_fcitx5_doubao_theme,
        run_smart_organize,
    )
    from doubao_updater import DoubaoUpdater

LOG = logging.getLogger("doubao-backend")

PROTOCOL_VERSION = 1
VERSION_STR = "0.1.0"
DEFAULT_DOUBAO_VER_DIR = r"C:\Program Files\DoubaoIME\versions\v1.2.2.15"
SO_PEERCRED = 17  # Linux x86_64


def default_runtime_dir() -> pathlib.Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return pathlib.Path(xdg) / "fcitx5-doubao"
    return pathlib.Path(f"/tmp/fcitx5-doubao-{os.getuid()}")


def default_data_dir() -> pathlib.Path:
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return pathlib.Path(xdg_data) / "fcitx5-doubao"
    return pathlib.Path.home() / ".local" / "share" / "fcitx5-doubao"


def verify_peer_same_uid(sock: socket.socket) -> bool:
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid == os.geteuid()
    except OSError:
        return False


def encode_ndjson(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def now_ms() -> int:
    return int(time.monotonic() * 1000)


class XvfbManager:
    """Private headless Xvfb server with auto-allocated display via -displayfd."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.display: str | None = None

    def start(self) -> str:
        if self.proc is not None and self.proc.poll() is None and self.display:
            return self.display

        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise RuntimeError("Xvfb not found in PATH")

        r_fd, w_fd = os.pipe()
        os.set_inheritable(w_fd, True)
        try:
            self.proc = subprocess.Popen(
                [
                    xvfb,
                    "-displayfd",
                    str(w_fd),
                    "-screen",
                    "0",
                    "1280x800x24",
                    "-nolisten",
                    "tcp",
                    "-noreset",
                ],
                pass_fds=(w_fd,),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        finally:
            os.close(w_fd)

        buf = b""
        deadline = time.monotonic() + 8.0
        try:
            os.set_blocking(r_fd, False)
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"Xvfb exited early with rc={self.proc.returncode}")
                try:
                    chunk = os.read(r_fd, 64)
                    if chunk:
                        buf += chunk
                        if b"\n" in buf:
                            break
                except BlockingIOError:
                    time.sleep(0.05)
        finally:
            os.close(r_fd)

        disp_num = buf.decode("ascii", errors="ignore").strip()
        if not disp_num.isdigit():
            self.stop()
            raise RuntimeError(f"Xvfb did not report display number (got {buf!r})")
        self.display = f":{disp_num}"
        LOG.info("Started private headless Xvfb on DISPLAY=%s (pid=%d)", self.display, self.proc.pid)
        return self.display

    def stop(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
            except OSError:
                pass
            self.proc = None
        self.display = None


class AddonNotifier:
    """Async fire-and-forget client that pushes voice events to addon.sock."""

    def __init__(self, addon_sock_path: pathlib.Path) -> None:
        self.addon_sock_path = addon_sock_path
        self._lock = asyncio.Lock()
        self._next_id = 1

    async def send(self, op: str, fields: dict[str, Any]) -> bool:
        if not self.addon_sock_path.exists():
            return False
        async with self._lock:
            msg = dict(fields)
            msg["v"] = PROTOCOL_VERSION
            msg["id"] = self._next_id
            self._next_id += 1
            msg["op"] = op
            msg["ts_ms"] = now_ms()
            data = encode_ndjson(msg)

            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(self.addon_sock_path)),
                    timeout=0.5,
                )
                writer.write(data)
                await asyncio.wait_for(writer.drain(), timeout=0.5)
                try:
                    await asyncio.wait_for(reader.readline(), timeout=0.3)
                except asyncio.TimeoutError:
                    pass
                return True
            except OSError:
                return False
            finally:
                if writer is not None:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except OSError:
                        pass


class DoubaoBackendSupervisor:
    """Supervises Xvfb, ImeService.exe, doubao-wine-bridge.exe, and backend.sock."""

    def __init__(
        self,
        wineprefix: pathlib.Path,
        bridge_exe: pathlib.Path,
        backend_sock: pathlib.Path,
        addon_sock: pathlib.Path,
        ui_cmd: list[str],
        applog_enable: str = "1",
    ) -> None:
        self.wineprefix = wineprefix
        self.bridge_exe = bridge_exe
        self.backend_sock = backend_sock
        self.addon_sock = addon_sock
        self.ui_cmd = ui_cmd
        self.applog_enable = applog_enable

        self.xvfb = XvfbManager()
        self.addon_notifier = AddonNotifier(addon_sock)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.server: asyncio.AbstractServer | None = None

        self.ime_proc: asyncio.subprocess.Process | None = None
        self.bridge_proc: asyncio.subprocess.Process | None = None
        self._bridge_reader_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None

        self._bridge_ready = asyncio.Event()
        self._bridge_write_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_bridge_id = 1

        self._clients: set[asyncio.StreamWriter] = set()
        self._shutdown = asyncio.Event()
        self._core_wakeup = asyncio.Event()
        self.setup_required = False

        # Cached state
        self.is_chinese = True
        self.is_fullshape = False
        self.is_traditional = False
        self.is_ch_punct = True
        self.voice_active = False
        self.native_runtime_ready = False
        self.last_app = "fcitx5"
        self.last_ctx = ""
        self.last_preedit = ""
        self.enable_v_mode = True
        self.vmode = VModeEngine()
        data_root = default_data_dir()
        self.phrases = PhraseStore(data_root / "phrases.json")
        self.clipboard = ClipboardHistoryManager(data_root / "clipboard.json")
        ui_bin_str = ui_cmd[0] if ui_cmd else str(pathlib.Path.home() / ".local/bin/fcitx5-doubao-ui")
        self.shortcuts = ShortcutManager(data_root / "shortcuts.json", ui_bin=ui_bin_str)
        self.updater = DoubaoUpdater(data_root / "updater.json", self.wineprefix)
        self._injected_phrases: list[dict[str, str]] = []
        self._wine_version_dir = self._detect_version_dir()

    def _detect_version_dir(self) -> pathlib.Path:
        resolved = self.updater.resolve_active_version_dir()
        if resolved is not None:
            return resolved
        return self.wineprefix / "drive_c" / "Program Files" / "DoubaoIME" / "versions" / "v1.2.2.15"

    def _wine_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["WINEPREFIX"] = str(self.wineprefix)
        env["WINEARCH"] = "win64"
        env["WINEDEBUG"] = env.get("FCITX5_DOUBAO_WINEDEBUG", "-all")
        env["OIME_APPLOG_ENABLE"] = self.applog_enable
        # Keep headless Wine strictly on private Xvfb, never on user's Wayland desktop.
        env.pop("WAYLAND_DISPLAY", None)
        if self.xvfb.display:
            env["DISPLAY"] = self.xvfb.display
        # Preserve PipeWire/PulseAudio environment for live microphone capture.
        if "XDG_RUNTIME_DIR" not in env:
            env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        return env

    def _desktop_env(self) -> dict[str, str]:
        """Environment for launching native Linux GTK4/WebKitGTK UI windows."""
        env = os.environ.copy()
        env["FCITX5_DOUBAO_BACKEND_SOCK"] = str(self.backend_sock)
        env["FCITX5_DOUBAO_WINEPREFIX"] = str(self.wineprefix)
        return env

    def _ensure_prefix_config(self) -> None:
        """Ensure config.json suppresses Windows floating statusbar and registry is populated."""
        user = os.environ.get("USER") or pathlib.Path.home().name
        users_dir = self.wineprefix / "drive_c" / "users"
        local_appdata = users_dir / user / "AppData" / "Local" / "DoubaoIme"
        local_appdata.mkdir(parents=True, exist_ok=True)
        cfg_path = local_appdata / "config.json"
        cfg: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except (OSError, json.JSONDecodeError):
                cfg = {}
        if cfg.get("appearance_show_status") is not False:
            cfg["appearance_show_status"] = False
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

        # Ensure HKLM\SOFTWARE\DoubaoIme\VersionDir and HKCU Privacy AgreementVersion=1
        ver_win = rf"C:\Program Files\DoubaoIME\versions\{self._wine_version_dir.name}"
        wine = shutil.which("wine") or "/usr/bin/wine"
        env = self._wine_env()
        reg_cmds = [
            [wine, "reg", "add", r"HKLM\SOFTWARE\DoubaoIme", "/v", "VersionDir", "/t", "REG_SZ", "/d", ver_win, "/f"],
            [wine, "reg", "add", r"HKCU\Software\DoubaoIme\Privacy", "/v", "AgreementVersion", "/t", "REG_DWORD", "/d", "1", "/f"],
        ]
        for cmd in reg_cmds:
            try:
                subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                LOG.warning("Registry init command failed (%s): %s", cmd[2:], exc)

    async def _start_wine_stack_once(self) -> None:
        self._bridge_ready.clear()
        self._wine_version_dir = self._detect_version_dir()
        ime_exe = self._wine_version_dir / "ImeService.exe"
        if not ime_exe.is_file():
            raise FileNotFoundError(f"ImeService.exe not found at {ime_exe}")
        if not self.bridge_exe.is_file():
            raise FileNotFoundError(f"doubao-wine-bridge.exe not found at {self.bridge_exe}")

        self.xvfb.start()
        await asyncio.to_thread(self._ensure_prefix_config)

        wine = shutil.which("wine") or "/usr/bin/wine"
        env = self._wine_env()

        LOG.info("Starting ImeService.exe from %s", self._wine_version_dir)
        self.ime_proc = await asyncio.create_subprocess_exec(
            wine,
            str(ime_exe),
            cwd=str(self._wine_version_dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

        # Give ImeService a short head-start before bridge starts polling the named pipe.
        await asyncio.sleep(1.2)

        LOG.info("Starting doubao-wine-bridge.exe (%s)", self.bridge_exe)
        self.bridge_proc = await asyncio.create_subprocess_exec(
            wine,
            str(self.bridge_exe),
            cwd=str(self._wine_version_dir),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024,
            start_new_session=True,
        )

        self._bridge_reader_task = asyncio.create_task(self._read_bridge_stdout())
        asyncio.create_task(self._drain_bridge_stderr())

        try:
            await asyncio.wait_for(self._bridge_ready.wait(), timeout=25.0)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("Timed out waiting for doubao-wine-bridge.exe ready banner") from exc

        LOG.info(
            "Wine stack ready (is_chinese=%s, native_runtime=%s)",
            self.is_chinese,
            self.native_runtime_ready,
        )

    async def _drain_bridge_stderr(self) -> None:
        proc = self.bridge_proc
        if not proc or not proc.stderr:
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                LOG.debug("[bridge stderr] %s", text)

    async def _read_bridge_stdout(self) -> None:
        proc = self.bridge_proc
        if not proc or not proc.stdout:
            return
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning("Malformed JSON from bridge: %s", line[:200])
                    continue
                if not isinstance(msg, dict):
                    continue

                if "event" in msg:
                    await self._handle_bridge_event(msg)
                elif "id" in msg:
                    req_id = int(msg["id"])
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.exception("Bridge stdout reader error: %s", exc)
        finally:
            self._bridge_ready.clear()
            for _rid, fut in list(self._pending.items()):
                if not fut.done():
                    fut.set_exception(ConnectionResetError("Wine bridge exited"))
            self._pending.clear()

    async def _handle_bridge_event(self, ev: dict[str, Any]) -> None:
        etype = str(ev.get("event", ""))
        if etype == "ready":
            self.is_chinese = bool(ev.get("is_chinese", True))
            self.is_fullshape = bool(ev.get("is_fullshape", False))
            self.is_traditional = bool(ev.get("is_traditional", False))
            self.is_ch_punct = bool(ev.get("is_ch_punct", True))
            self.native_runtime_ready = bool(ev.get("native_runtime", False))
            self._bridge_ready.set()
            return

        if etype == "fatal":
            LOG.error("Wine bridge fatal event: %s", ev)
            return

        if etype == "voice_partial":
            fields = {
                "session_id": str(ev.get("session_id", "")),
                "text": str(ev.get("text", "")),
                "duration_ms": int(ev.get("duration_ms", 0)),
            }
            await self._broadcast_voice("voice_partial", fields)
        elif etype == "voice_commit":
            self.voice_active = False
            fields = {
                "session_id": str(ev.get("session_id", "")),
                "text": str(ev.get("text", "")),
            }
            await self._broadcast_voice("voice_commit", fields)
        elif etype == "voice_done":
            self.voice_active = False
            fields = {
                "session_id": str(ev.get("session_id", "")),
            }
            await self._broadcast_voice("voice_done", fields)
        elif etype == "voice_error":
            self.voice_active = False
            fields = {
                "session_id": str(ev.get("session_id", "")),
                "code": str(ev.get("code", "voice_error")),
                "message": str(ev.get("message", "")),
            }
            await self._broadcast_voice("voice_error", fields)

    async def _broadcast_voice(self, op: str, fields: dict[str, Any]) -> None:
        # 1. Push directly to addon.sock for instant cursor HUD & commitString()
        await self.addon_notifier.send(op, fields)
        # 2. Push to connected backend.sock clients as unsolicited id=0 frame
        frame = encode_ndjson(
            {"v": PROTOCOL_VERSION, "id": 0, "op": op, "ts_ms": now_ms(), **fields}
        )
        dead: list[asyncio.StreamWriter] = []
        for writer in list(self._clients):
            try:
                writer.write(frame)
            except OSError:
                dead.append(writer)
        for w in dead:
            self._clients.discard(w)

    async def _stop_wine_stack(self) -> None:
        self._bridge_ready.clear()
        if self._bridge_reader_task is not None:
            self._bridge_reader_task.cancel()
            try:
                await self._bridge_reader_task
            except asyncio.CancelledError:
                pass
            self._bridge_reader_task = None

        if self.bridge_proc is not None and self.bridge_proc.returncode is None:
            try:
                if self.bridge_proc.stdin:
                    self.bridge_proc.stdin.write(b'{"id":0,"op":"quit"}\n')
                    await asyncio.wait_for(self.bridge_proc.stdin.drain(), timeout=0.5)
                await asyncio.wait_for(self.bridge_proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self.bridge_proc.terminate()
                except ProcessLookupError:
                    pass
        self.bridge_proc = None

        if self.ime_proc is not None and self.ime_proc.returncode is None:
            try:
                self.ime_proc.terminate()
                await asyncio.wait_for(self.ime_proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self.ime_proc.kill()
                except ProcessLookupError:
                    pass
        self.ime_proc = None

        wineserver = shutil.which("wineserver") or "/usr/bin/wineserver"
        env = self._wine_env()
        try:
            await asyncio.to_thread(
                subprocess.run,
                [wineserver, "-k"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass

    async def _supervisor_loop(self) -> None:
        backoff = 1.0
        while not self._shutdown.is_set():
            resolved = self.updater.resolve_active_version_dir()
            if resolved is None:
                self.setup_required = True
                self._bridge_ready.clear()
                self._core_wakeup.clear()
                LOG.info("Doubao Windows core not yet provisioned in %s; waiting for Setup Wizard.", self.wineprefix)
                wake_task = asyncio.create_task(self._core_wakeup.wait())
                shut_task = asyncio.create_task(self._shutdown.wait())
                done, pending = await asyncio.wait(
                    {wake_task, shut_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
                if self._shutdown.is_set():
                    break
                self.setup_required = False
                backoff = 1.0
                continue

            self.setup_required = False
            try:
                await self._start_wine_stack_once()
                backoff = 1.0
                assert self.bridge_proc is not None
                rc = await self.bridge_proc.wait()
                if self._shutdown.is_set():
                    break
                LOG.warning("doubao-wine-bridge.exe exited (rc=%s); restarting in %.1fs", rc, backoff)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._shutdown.is_set():
                    break
                LOG.error("Wine stack startup failed: %s; retrying in %.1fs", exc, backoff)

            await self._stop_wine_stack()
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                backoff = min(backoff * 2.0, 10.0)

    async def call_bridge(self, op: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        if not self._bridge_ready.is_set() or self.bridge_proc is None or self.bridge_proc.stdin is None:
            return {"ok": False, "code": "bridge_not_ready", "message": "Wine bridge is starting or unavailable"}

        assert self.loop is not None
        req_id = self._next_bridge_id
        self._next_bridge_id += 1
        fut: asyncio.Future[dict[str, Any]] = self.loop.create_future()
        self._pending[req_id] = fut

        payload = dict(params or {})
        payload["id"] = req_id
        payload["op"] = op
        raw = encode_ndjson(payload)

        try:
            async with self._bridge_write_lock:
                self.bridge_proc.stdin.write(raw)
                await asyncio.wait_for(self.bridge_proc.stdin.drain(), timeout=min(timeout, 2.0))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            return {"ok": False, "code": "timeout", "message": f"bridge op '{op}' timed out"}
        except Exception as exc:
            self._pending.pop(req_id, None)
            return {"ok": False, "code": "bridge_error", "message": str(exc)}

    def _launch_ui(self, mode_flag: str) -> tuple[bool, str]:
        cmd = [*self.ui_cmd, mode_flag, "--backend-sock", str(self.backend_sock)]
        try:
            subprocess.Popen(
                cmd,
                env=self._desktop_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, f"launched {mode_flag}"
        except OSError as exc:
            LOG.error("Failed to launch UI %s: %s", cmd, exc)
            return False, str(exc)

    def _format_typing_reply(self, req_id: int, ctx: str, br: dict[str, Any]) -> dict[str, Any]:
        if not br.get("ok"):
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "key_result",
                "ok": False,
                "ctx": ctx,
                "consumed": False,
                "handled": False,
                "commit": "",
                "preedit": "",
                "cursor": -1,
                "candidates": [],
                "selection": 0,
                "has_prev": False,
                "has_next": False,
                "is_chinese": self.is_chinese,
                "error": br.get("code", "bridge_error"),
                "message": br.get("message", ""),
            }
        handled = bool(br.get("handled", False))
        is_cn = bool(br.get("is_chinese", self.is_chinese))
        self.is_chinese = is_cn
        return {
            "v": PROTOCOL_VERSION,
            "id": req_id,
            "op": "key_result",
            "ok": True,
            "ctx": ctx,
            "consumed": handled,
            "handled": handled,
            "commit": str(br.get("commit", "")),
            "preedit": str(br.get("preedit", "")),
            "cursor": int(br.get("preedit_cursor", -1)),
            "preedit_cursor": int(br.get("preedit_cursor", -1)),
            "candidates": br.get("candidates", []),
            "selection": int(br.get("selection", 0)),
            "cursor_index": int(br.get("selection", 0)),
            "page": int(br.get("page", 0)),
            "total_pages": int(br.get("total_pages", 1)),
            "has_prev": bool(br.get("has_prev", False)),
            "has_next": bool(br.get("has_next", False)),
            "aux_up": "",
            "aux_down": "",
            "is_chinese": is_cn,
            "cn_mode": is_cn,
        }

    async def _build_status(self, req_id: int) -> dict[str, Any]:
        ready = self._bridge_ready.is_set()
        logged_in = False
        username = ""
        user_id = ""
        sync_state = "offline" if not ready else "idle"

        if ready:
            # Refresh input states
            st = await self.call_bridge("get_input_state", {}, timeout=2.0)
            if st.get("ok"):
                self.is_chinese = bool(st.get("is_chinese", self.is_chinese))
                self.is_fullshape = bool(st.get("is_fullshape", self.is_fullshape))
                self.is_traditional = bool(st.get("is_traditional", self.is_traditional))
                self.is_ch_punct = bool(st.get("is_ch_punct", self.is_ch_punct))

            # Query ImeService account.getStatus
            acc_rpc = await self.call_bridge(
                "settings_rpc", {"method": "account.getStatus", "payload": {}}, timeout=2.5
            )
            if acc_rpc.get("ok") and isinstance(acc_rpc.get("response"), dict):
                resp = acc_rpc["response"]
                data = resp.get("payload") or resp.get("data") or resp
                if isinstance(data, dict):
                    bstate = str(data.get("business_state") or "").lower()
                    logged_in = bool(
                        bstate in ("logged_in", "ready", "active", "authenticated")
                        or data.get("loggedIn")
                        or data.get("logged_in")
                        or data.get("isLoggedIn")
                        or data.get("is_logged_in")
                        or data.get("active")
                    )
                    username = str(
                        data.get("nickname")
                        or data.get("screen_name")
                        or data.get("username")
                        or data.get("name")
                        or data.get("mobile")
                        or ""
                    )
                    user_id = str(data.get("userId") or data.get("user_id") or "")
                    dic = data.get("dictionary") if isinstance(data.get("dictionary"), dict) else {}
                    if data.get("syncState") or data.get("sync_state"):
                        sync_state = str(data.get("syncState") or data.get("sync_state"))
                    elif dic.get("cloud_sync_enabled"):
                        sync_state = "synced"
                    elif logged_in:
                        sync_state = "ready"

            # Authoritative fallback / enrichment from DPAPI account_store read
            if self.native_runtime_ready and (not logged_in or not user_id):
                st_res = await self.call_bridge(
                    "account_store", {"request": {"abi": 1, "op": "read"}}, timeout=2.5
                )
                if st_res.get("ok") and isinstance(st_res.get("response"), dict):
                    store = st_res["response"]
                    is_active = bool(store.get("active", False))
                    uid = str(store.get("user_id") or "")
                    local_logout = bool(store.get("local_logout", False))
                    if is_active and uid and not local_logout:
                        logged_in = True
                        user_id = uid
                        if not username:
                            username = uid
                        if sync_state in ("idle", "offline"):
                            sync_state = "synced"

        return {
            "v": PROTOCOL_VERSION,
            "id": req_id,
            "op": "status_result",
            "ok": True,
            "backend_ready": ready,
            "ime_ready": ready,
            "setup_required": self.setup_required,
            "backend_state": "ready" if ready else ("setup_required" if self.setup_required else "starting"),
            "logged_in": logged_in,
            "username": username,
            "user_id": user_id,
            "sync_state": sync_state,
            "is_chinese": self.is_chinese,
            "cn_mode": self.is_chinese,
            "is_fullshape": self.is_fullshape,
            "is_traditional": self.is_traditional,
            "is_ch_punct": self.is_ch_punct,
            "voice_active": self.voice_active,
            "voice_available": ready,
            "native_runtime": self.native_runtime_ready,
        }

    async def handle_request(self, raw_msg: dict[str, Any]) -> dict[str, Any]:
        req_id = int(raw_msg.get("id", 0) or 0)
        op = str(raw_msg.get("op") or raw_msg.get("type") or "")

        # Merge legacy {"payload": {...}} with flat top-level fields.
        body: dict[str, Any] = {}
        if isinstance(raw_msg.get("payload"), dict):
            body.update(raw_msg["payload"])
        for k, v in raw_msg.items():
            if k not in ("v", "id", "op", "type", "ts_ms", "payload"):
                body[k] = v

        ctx = str(body.get("ctx") or body.get("ic_id") or self.last_ctx)
        if ctx:
            self.last_ctx = ctx

        if op == "ping":
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "pong",
                "ok": True,
                "server": "doubao-backend",
                "version": VERSION_STR,
                "backend_ready": self._bridge_ready.is_set(),
            }

        if op == "get_status":
            return await self._build_status(req_id)

        if op == "focus_in":
            app = str(body.get("app") or body.get("program") or self.last_app or "fcitx5")
            self.last_app = app
            params: dict[str, Any] = {"app": app}
            if "is_chinese" in body:
                params["cn_mode"] = bool(body["is_chinese"])
            elif "cn_mode" in body:
                params["cn_mode"] = bool(body["cn_mode"])
            br = await self.call_bridge("focus_in", params, timeout=2.0)
            if br.get("ok") and "is_chinese" in br:
                self.is_chinese = bool(br["is_chinese"])
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "ack",
                "ok": bool(br.get("ok", False)),
                "ctx": ctx,
                "is_chinese": self.is_chinese,
                "message": "" if br.get("ok") else str(br.get("message", "")),
            }

        if op == "focus_out":
            self.vmode.reset()
            self.last_preedit = ""
            self._injected_phrases = []
            br = await self.call_bridge("focus_out", {}, timeout=2.0)
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "ack",
                "ok": bool(br.get("ok", False)),
                "ctx": ctx,
            }

        if op == "key_event":
            app = str(body.get("app") or self.last_app or "fcitx5")
            self.last_app = app
            keysym = int(body.get("keysym", 0))
            state_bits = int(body.get("state", 0))
            is_release = bool(body.get("is_release", False))

            # 1. Interactive V-mode (calculator, Chinese uppercase/currency, date/time, symbols)
            if self.enable_v_mode and self.is_chinese and (self.vmode.active or (not self.last_preedit and keysym == ord("v"))):
                vres = self.vmode.handle_key(keysym, state_bits, is_release)
                if vres is not None:
                    self.last_preedit = vres.get("preedit", "")
                    vres["v"] = PROTOCOL_VERSION
                    vres["id"] = req_id
                    vres["op"] = "key_result"
                    vres["ctx"] = ctx
                    return vres

            # 2. If custom phrases were injected on page 0 and user presses digit 1..len(injected), commit phrase directly
            if (
                not is_release
                and self._injected_phrases
                and (state_bits & ((1 << 2) | (1 << 3))) == 0
                and ord("1") <= keysym <= ord("9")
            ):
                digit_idx = keysym - ord("1")
                if digit_idx < len(self._injected_phrases):
                    commit_txt = self._injected_phrases[digit_idx]["text"]
                    self._injected_phrases = []
                    self.last_preedit = ""
                    await self.call_bridge("reset", {}, timeout=1.5)
                    return {
                        "v": PROTOCOL_VERSION,
                        "id": req_id,
                        "op": "key_result",
                        "ok": True,
                        "ctx": ctx,
                        "consumed": True,
                        "handled": True,
                        "commit": commit_txt,
                        "preedit": "",
                        "cursor": -1,
                        "candidates": [],
                        "selection": 0,
                        "has_prev": False,
                        "has_next": False,
                        "is_chinese": self.is_chinese,
                    }
                # Adjust digit for engine candidates shifted down by injected phrases
                shifted_idx = digit_idx - len(self._injected_phrases)
                self._injected_phrases = []
                br = await self.call_bridge(
                    "select_candidate", {"index": shifted_idx, "global": False}, timeout=2.0
                )
                reply = self._format_typing_reply(req_id, ctx, br)
                self.last_preedit = reply.get("preedit", "")
                return reply

            br = await self.call_bridge(
                "key_event",
                {
                    "keysym": keysym,
                    "keycode": int(body.get("keycode", 0)),
                    "state": state_bits,
                    "is_release": is_release,
                    "app": app,
                },
                timeout=2.0,
            )
            reply = self._format_typing_reply(req_id, ctx, br)
            self.last_preedit = reply.get("preedit", "")

            # Inject custom common phrases matching current preedit on page 0
            self._injected_phrases = []
            if self.last_preedit and int(reply.get("page", 0)) == 0:
                matched = self.phrases.match_preedit(self.last_preedit)
                if matched:
                    self._injected_phrases = matched
                    orig_cands = reply.get("candidates", [])
                    merged: list[dict[str, Any]] = []
                    for idx, m in enumerate(matched):
                        merged.append({"index": idx, "label": str(idx + 1), "text": m["text"], "comment": m["comment"]})
                    for j, citem in enumerate(orig_cands):
                        if len(merged) >= 9:
                            break
                        txt = citem["text"] if isinstance(citem, dict) else str(citem)
                        if any(x["text"] == txt for x in merged):
                            continue
                        merged.append({"index": len(merged), "label": str(len(merged) + 1), "text": txt, "comment": ""})
                    reply["candidates"] = merged
            return reply

        if op == "select_candidate":
            idx = int(body.get("index", 0))
            is_global = bool(body.get("global", False))
            if self.vmode.active:
                vres = self.vmode.select_candidate(idx, global_idx=is_global)
                self.last_preedit = vres.get("preedit", "")
                vres["v"] = PROTOCOL_VERSION
                vres["id"] = req_id
                vres["op"] = "key_result"
                vres["ctx"] = ctx
                return vres
            if not is_global and self._injected_phrases:
                if idx < len(self._injected_phrases):
                    commit_txt = self._injected_phrases[idx]["text"]
                    self._injected_phrases = []
                    self.last_preedit = ""
                    await self.call_bridge("reset", {}, timeout=1.5)
                    return {
                        "v": PROTOCOL_VERSION,
                        "id": req_id,
                        "op": "key_result",
                        "ok": True,
                        "ctx": ctx,
                        "consumed": True,
                        "handled": True,
                        "commit": commit_txt,
                        "preedit": "",
                        "cursor": -1,
                        "candidates": [],
                        "selection": 0,
                        "has_prev": False,
                        "has_next": False,
                        "is_chinese": self.is_chinese,
                    }
                idx = idx - len(self._injected_phrases)
                self._injected_phrases = []
            br = await self.call_bridge(
                "select_candidate",
                {"index": idx, "global": is_global},
                timeout=2.0,
            )
            reply = self._format_typing_reply(req_id, ctx, br)
            self.last_preedit = reply.get("preedit", "")
            return reply

        if op in ("page_next", "page_prev"):
            if self.vmode.active:
                vres = self.vmode.turn_page(1 if op == "page_next" else -1)
                vres["v"] = PROTOCOL_VERSION
                vres["id"] = req_id
                vres["op"] = "key_result"
                vres["ctx"] = ctx
                return vres
            self._injected_phrases = []
            br = await self.call_bridge(op, {}, timeout=2.0)
            return self._format_typing_reply(req_id, ctx, br)

        if op == "reset":
            self.vmode.reset()
            self.last_preedit = ""
            self._injected_phrases = []
            br = await self.call_bridge("reset", {}, timeout=2.0)
            return self._format_typing_reply(req_id, ctx, br)

        if op in ("set_mode_cn_en", "set_input_state"):
            if op == "set_mode_cn_en":
                input_type = 1
                if "chinese" in body:
                    state = bool(body["chinese"])
                elif "is_chinese" in body:
                    state = bool(body["is_chinese"])
                elif "cn_mode" in body:
                    state = bool(body["cn_mode"])
                else:
                    state = bool(body.get("state", True))
            else:
                input_type = int(body.get("input_type", 1))
                state = bool(body.get("state", True))

            br = await self.call_bridge(
                "set_input_state", {"input_type": input_type, "state": state}, timeout=2.0
            )
            readback = bool(br.get("state", state))
            if input_type == 1:
                self.is_chinese = readback
            elif input_type == 2:
                self.is_fullshape = readback
            elif input_type == 3:
                self.is_traditional = readback
            elif input_type == 4:
                self.is_ch_punct = readback

            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "input_state",
                "ok": bool(br.get("ok", False)),
                "ctx": ctx,
                "input_type": input_type,
                "state": readback,
                "is_chinese": self.is_chinese,
                "cn_mode": self.is_chinese,
                "is_fullshape": self.is_fullshape,
                "is_traditional": self.is_traditional,
                "is_ch_punct": self.is_ch_punct,
            }

        if op == "get_input_state":
            br = await self.call_bridge("get_input_state", {}, timeout=2.0)
            if br.get("ok"):
                self.is_chinese = bool(br.get("is_chinese", self.is_chinese))
                self.is_fullshape = bool(br.get("is_fullshape", self.is_fullshape))
                self.is_traditional = bool(br.get("is_traditional", self.is_traditional))
                self.is_ch_punct = bool(br.get("is_ch_punct", self.is_ch_punct))
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "input_state",
                "ok": bool(br.get("ok", False)),
                "ctx": ctx,
                "is_chinese": self.is_chinese,
                "cn_mode": self.is_chinese,
                "is_fullshape": self.is_fullshape,
                "is_traditional": self.is_traditional,
                "is_ch_punct": self.is_ch_punct,
            }

        if op == "voice_start":
            sid = str(body.get("session_id") or f"v-{now_ms()}")
            br = await self.call_bridge("voice_start", {"session_id": sid}, timeout=3.0)
            if br.get("ok"):
                self.voice_active = True
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "ack",
                "ok": bool(br.get("ok", False)),
                "session_id": sid,
                "voice_state": br.get("voice_state", 0),
                "message": "" if br.get("ok") else str(br.get("message", "")),
            }

        if op == "voice_stop":
            br = await self.call_bridge("voice_stop", {}, timeout=3.0)
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "ack",
                "ok": bool(br.get("ok", False)),
                "message": "" if br.get("ok") else str(br.get("message", "")),
            }

        if op == "voice_cancel":
            self.voice_active = False
            br = await self.call_bridge("voice_cancel", {}, timeout=3.0)
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "ack",
                "ok": bool(br.get("ok", False)),
                "message": "" if br.get("ok") else str(br.get("message", "")),
            }

        if op == "open_login":
            ok, msg = self._launch_ui("--login")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok, "message": msg}

        if op == "open_account":
            ok, msg = self._launch_ui("--account")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok, "message": msg}

        if op == "open_settings":
            ok, msg = self._launch_ui("--settings")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok, "message": msg}

        if op == "open_clipboard":
            ok, msg = self._launch_ui("--clipboard")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok, "message": msg}

        if op == "open_phrases":
            ok, msg = self._launch_ui("--phrases")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok, "message": msg}

        if op == "open_ai_organize":
            ok, msg = self._launch_ui("--ai-organize")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok, "message": msg}

        if op == "commit_text":
            txt = str(body.get("text") or "")
            ok_sent = False
            if txt:
                ok_sent = await self.addon_notifier.send(
                    "voice_commit", {"session_id": f"direct-{now_ms()}", "text": txt}
                )
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok_sent}

        if op == "smart_organize":
            txt = str(body.get("text") or "").strip()
            if not txt:
                return {"v": PROTOCOL_VERSION, "id": req_id, "op": "error", "ok": False, "code": "empty_text", "message": "请输入需要整理的文本"}
            ime_exe = self._wine_version_dir / "ImeService.exe"
            res = await run_smart_organize(txt, ime_exe, self._wine_env(), timeout_s=16.0)
            if not res.get("ok"):
                return {
                    "v": PROTOCOL_VERSION,
                    "id": req_id,
                    "op": "error",
                    "ok": False,
                    "code": res.get("code", "smart_organize_failed"),
                    "message": res.get("message", ""),
                }
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "smart_organize_result",
                "ok": True,
                "result": str(res.get("result") or txt),
                "no_rewrite": bool(res.get("no_rewrite", False)),
                "elapsed_ms": int(res.get("elapsed_ms", 0)),
            }

        if op == "phrases_list":
            q = str(body.get("query") or "")
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "phrases_result", "ok": True, "items": self.phrases.list_items(q)}

        if op == "phrases_upsert":
            try:
                entry = self.phrases.upsert(body.get("item") if isinstance(body.get("item"), dict) else body)
                return {"v": PROTOCOL_VERSION, "id": req_id, "op": "phrases_result", "ok": True, "item": entry}
            except ValueError as exc:
                return {"v": PROTOCOL_VERSION, "id": req_id, "op": "error", "ok": False, "code": "invalid_phrase", "message": str(exc)}

        if op == "phrases_delete":
            deleted = self.phrases.delete(str(body.get("id") or body.get("phrase_id") or ""))
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": deleted}

        if op == "clipboard_list":
            q = str(body.get("query") or "")
            limit = int(body.get("limit", 80))
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "clipboard_result",
                "ok": True,
                "enabled": self.clipboard.enabled,
                "items": self.clipboard.list_items(q, limit=limit),
            }

        if op == "clipboard_action":
            act = str(body.get("action") or "")
            cid = str(body.get("item_id") or "")
            if act == "pin":
                ok_a = self.clipboard.toggle_pin(cid)
            elif act == "delete":
                ok_a = self.clipboard.delete(cid)
            elif act == "clear":
                self.clipboard.clear_unpinned()
                ok_a = True
            elif act == "set_enabled":
                self.clipboard.set_enabled(bool(body.get("enabled", True)))
                ok_a = True
            elif act == "add":
                self.clipboard.add_text(str(body.get("text") or ""))
                ok_a = True
            else:
                ok_a = False
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": ok_a, "enabled": self.clipboard.enabled}

        if op == "apply_theme":
            theme_mode = str(body.get("theme_mode") or "system")
            font_level = int(body.get("font_level", 3))
            res = await asyncio.to_thread(apply_fcitx5_doubao_theme, theme_mode, font_level)
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "theme_result", **res}

        if op == "shortcuts_get":
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "shortcuts_result", **self.shortcuts.get_all()}

        if op == "shortcuts_set":
            action = str(body.get("action") or "")
            accel = str(body.get("accel") or "")
            res = await asyncio.to_thread(self.shortcuts.set_binding, action, accel)
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "shortcuts_result", **res}

        if op == "update_info":
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "update_info_result", **self.updater.get_info()}

        if op == "update_config":
            repo = body.get("github_repo")
            auto_chk = body.get("auto_check")
            res = self.updater.set_config(
                github_repo=str(repo) if repo is not None else None,
                auto_check=bool(auto_chk) if auto_chk is not None else None,
            )
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "update_info_result", **res}

        if op == "update_check":
            res = await self.updater.check_update()
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "update_check_result", **res}

        if op == "update_apply":
            res = await self.updater.perform_update()
            if res.get("ok"):
                asyncio.create_task(self._schedule_self_restart())
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "update_apply_result", **res}

        if op == "core_info":
            res = await asyncio.to_thread(self.updater.get_core_info)
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "core_info_result", **res}

        if op == "core_check":
            res = await self.updater.check_official_core()
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "core_check_result", **res}

        if op == "core_install":
            source = str(body.get("source") or "official")
            inst_path = str(body.get("installer_path") or "")

            def _on_core_ready() -> None:
                if self.loop is not None:
                    self.loop.call_soon_threadsafe(self._trigger_core_reload)

            res = self.updater.start_core_install(
                source=source, installer_path=inst_path, on_ready=_on_core_ready
            )
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "core_install_result", **res}

        if op == "core_install_status":
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "core_install_status_result", "ok": True, "job": self.updater.get_core_job_status()}

        if op == "core_switch":
            ver = str(body.get("version") or "")
            res = await asyncio.to_thread(self.updater.switch_core_version, ver)
            if res.get("ok"):
                self._trigger_core_reload()
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "core_switch_result", **res}

        if op == "manual_sync":
            br = await self.call_bridge(
                "settings_rpc", {"method": "manualSync.start", "payload": {}}, timeout=10.0
            )
            ok = bool(br.get("ok", False))
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "sync_result",
                "ok": ok,
                "sync_state": "synced" if ok else "error",
                "result": br.get("response"),
                "message": "词库同步已触发" if ok else str(br.get("message", "同步失败")),
            }

        if op == "settings_rpc":
            method = str(body.get("method", ""))
            payload = body.get("payload", {})
            br = await self.call_bridge(
                "settings_rpc", {"method": method, "payload": payload}, timeout=8.0
            )
            if not br.get("ok"):
                return {
                    "v": PROTOCOL_VERSION,
                    "id": req_id,
                    "op": "error",
                    "ok": False,
                    "code": br.get("code", "settings_rpc_failed"),
                    "message": br.get("message", ""),
                }
            if method == "settings.update" and isinstance(payload, dict):
                patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else {}
                kb_patch = patch.get("keyboard") if isinstance(patch.get("keyboard"), dict) else {}
                if "enableVMode" in kb_patch:
                    self.enable_v_mode = bool(kb_patch["enableVMode"])
                cb_patch = patch.get("clipboard") if isinstance(patch.get("clipboard"), dict) else {}
                if "historyEnabled" in cb_patch:
                    self.clipboard.set_enabled(bool(cb_patch["historyEnabled"]))
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "settings_rpc_result",
                "ok": True,
                "response": br.get("response"),
            }

        if op == "account_store":
            req_obj = body.get("request", {"abi": 1, "op": "read"})
            br = await self.call_bridge("account_store", {"request": req_obj}, timeout=6.0)
            if not br.get("ok"):
                return {
                    "v": PROTOCOL_VERSION,
                    "id": req_id,
                    "op": "error",
                    "ok": False,
                    "code": br.get("code", "account_store_failed"),
                    "message": br.get("message", ""),
                }
            # After commit/revoke, ask ImeService to refresh config/account state and push updated status to Fcitx5.
            if isinstance(req_obj, dict) and req_obj.get("op") in ("commit", "revoke"):
                await self.call_bridge("reload_config", {"flag": 0}, timeout=2.0)
                asyncio.create_task(self._broadcast_status())
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "account_store_result",
                "ok": True,
                "code": br.get("code", 0),
                "response": br.get("response"),
            }

        if op == "account_meta":
            br = await self.call_bridge("account_meta", {}, timeout=5.0)
            if not br.get("ok"):
                return {
                    "v": PROTOCOL_VERSION,
                    "id": req_id,
                    "op": "error",
                    "ok": False,
                    "code": br.get("code", "account_meta_failed"),
                    "message": br.get("message", ""),
                }
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "account_meta_result",
                "ok": True,
                "device_id": br.get("device_id", ""),
                "app_id": br.get("app_id", "685343"),
                "app_version": br.get("app_version", "1.2.2"),
                "channel": br.get("channel", "release"),
                "bdms_status": br.get("bdms_status", -1),
            }

        if op == "account_sign":
            br = await self.call_bridge("account_sign", {"params": body.get("params", {})}, timeout=5.0)
            return {
                "v": PROTOCOL_VERSION,
                "id": req_id,
                "op": "account_sign_result",
                "ok": True,
                "headers": br.get("headers", {}),
                "degraded": bool(br.get("degraded", True)),
            }

        if op == "reload_config":
            br = await self.call_bridge("reload_config", {"flag": int(body.get("flag", 0))}, timeout=3.0)
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": bool(br.get("ok", False))}

        if op == "restart_backend":
            asyncio.create_task(self._restart_wine_stack())
            return {"v": PROTOCOL_VERSION, "id": req_id, "op": "ack", "ok": True, "message": "restarting"}

        return {
            "v": PROTOCOL_VERSION,
            "id": req_id,
            "op": "error",
            "ok": False,
            "code": "unknown_op",
            "message": f"unsupported op: {op}",
        }

    async def _broadcast_status(self) -> None:
        await asyncio.sleep(0.3)
        st = await self._build_status(0)
        st["ts_ms"] = now_ms()
        frame = encode_ndjson(st)
        dead: list[asyncio.StreamWriter] = []
        for writer in list(self._clients):
            try:
                writer.write(frame)
            except OSError:
                dead.append(writer)
        for w in dead:
            self._clients.discard(w)

    async def _restart_wine_stack(self) -> None:
        LOG.info("Restarting Wine stack on request...")
        self.setup_required = False
        self._core_wakeup.set()
        if self.bridge_proc is not None and self.bridge_proc.returncode is None:
            try:
                self.bridge_proc.terminate()
            except ProcessLookupError:
                pass

    def _trigger_core_reload(self) -> None:
        self.setup_required = False
        self._core_wakeup.set()
        asyncio.create_task(self._restart_wine_stack())

    async def _schedule_self_restart(self) -> None:
        await asyncio.sleep(1.0)
        systemctl = shutil.which("systemctl")
        if systemctl:
            try:
                subprocess.Popen(
                    [systemctl, "--user", "restart", "fcitx5-doubao-backend.service", "fcitx5-doubao-voice.service"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                pass

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None and not verify_peer_same_uid(sock):
            LOG.warning("Rejected backend.sock peer with mismatched UID")
            writer.close()
            await writer.wait_closed()
            return

        self._clients.add(writer)
        try:
            while not self._shutdown.is_set():
                try:
                    raw = await reader.readline()
                except asyncio.LimitOverrunError:
                    err = {
                        "v": PROTOCOL_VERSION,
                        "id": 0,
                        "op": "error",
                        "ok": False,
                        "code": "frame_too_large",
                        "message": "NDJSON frame exceeded buffer limit",
                    }
                    writer.write(encode_ndjson(err))
                    await writer.drain()
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as exc:
                    reply = {
                        "v": PROTOCOL_VERSION,
                        "id": 0,
                        "op": "error",
                        "ok": False,
                        "code": "invalid_json",
                        "message": str(exc),
                    }
                else:
                    if not isinstance(req, dict):
                        reply = {
                            "v": PROTOCOL_VERSION,
                            "id": 0,
                            "op": "error",
                            "ok": False,
                            "code": "invalid_request",
                            "message": "root must be JSON object",
                        }
                    else:
                        reply = await self.handle_request(req)
                reply.setdefault("ts_ms", now_ms())
                writer.write(encode_ndjson(reply))
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            LOG.exception("Client handler error: %s", exc)
        finally:
            self._clients.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    async def run(self) -> int:
        self.loop = asyncio.get_running_loop()

        # Prepare secure socket directory & remove stale socket file
        self.backend_sock.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.backend_sock.parent, 0o700)
        if self.backend_sock.exists():
            self.backend_sock.unlink()

        self.server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.backend_sock),
            limit=4 * 1024 * 1024,
        )
        os.chmod(self.backend_sock, 0o600)
        LOG.info("Listening on %s (mode 0600)", self.backend_sock)

        self._supervisor_task = asyncio.create_task(self._supervisor_loop())
        await self.clipboard.start_watcher(self._desktop_env())
        await asyncio.to_thread(self.shortcuts.sync_gnome)

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self.loop.add_signal_handler(sig, self._shutdown.set)
            except NotImplementedError:
                pass

        await self._shutdown.wait()
        LOG.info("Shutting down fcitx5-doubao backend supervisor...")

        for w in list(self._clients):
            try:
                w.close()
            except OSError:
                pass
        self._clients.clear()

        if self.server is not None:
            self.server.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass

        await self.clipboard.stop_watcher()
        await self._stop_wine_stack()
        self.xvfb.stop()
        try:
            self.backend_sock.unlink(missing_ok=True)
        except OSError:
            pass
        return 0


def build_arg_parser() -> argparse.ArgumentParser:
    root = pathlib.Path(__file__).resolve().parent.parent.parent
    data = default_data_dir()
    runtime = default_runtime_dir()

    default_prefix = os.environ.get("FCITX5_DOUBAO_WINEPREFIX") or str(data / "wineprefix")
    default_bridge = os.environ.get("FCITX5_DOUBAO_BRIDGE_EXE")
    if not default_bridge:
        for cand in (
            data / "bin" / "doubao-wine-bridge.exe",
            pathlib.Path("/usr/share/fcitx5-doubao/bin/doubao-wine-bridge.exe"),
            root / "build" / "doubao-wine-bridge.exe",
        ):
            if cand.is_file():
                default_bridge = str(cand)
                break
        if not default_bridge:
            default_bridge = str(data / "bin" / "doubao-wine-bridge.exe")

    default_ui = os.environ.get("FCITX5_DOUBAO_UI_BIN") or ""

    p = argparse.ArgumentParser(description="fcitx5-doubao Wine backend supervisor")
    p.add_argument("--prefix", default=default_prefix, help="Isolated Wine prefix path")
    p.add_argument("--bridge-exe", default=default_bridge, help="Path to doubao-wine-bridge.exe")
    p.add_argument(
        "--backend-sock",
        default=os.environ.get("FCITX5_DOUBAO_BACKEND_SOCK") or str(runtime / "backend.sock"),
        help="Unix socket path to serve",
    )
    p.add_argument(
        "--addon-sock",
        default=os.environ.get("FCITX5_DOUBAO_ADDON_SOCK") or str(runtime / "addon.sock"),
        help="Fcitx5 addon Unix socket path for voice push events",
    )
    p.add_argument("--ui-bin", default=default_ui, help="Executable for native UI launcher")
    p.add_argument(
        "--applog-enable",
        default=os.environ.get("OIME_APPLOG_ENABLE", "1"),
        help="OIME_APPLOG_ENABLE env for ImeService (1 recommended for DID/account/voice)",
    )
    p.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.ui_bin:
        ui_cmd = [args.ui_bin]
    else:
        ui_py = pathlib.Path(__file__).resolve().parent.parent / "ui" / "doubao_ui.py"
        ui_cmd = [sys.executable, str(ui_py)]

    sup = DoubaoBackendSupervisor(
        wineprefix=pathlib.Path(args.prefix),
        bridge_exe=pathlib.Path(args.bridge_exe),
        backend_sock=pathlib.Path(args.backend_sock),
        addon_sock=pathlib.Path(args.addon_sock),
        ui_cmd=ui_cmd,
        applog_enable=str(args.applog_enable),
    )
    return asyncio.run(sup.run())


if __name__ == "__main__":
    raise SystemExit(main())
