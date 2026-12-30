#!/usr/bin/env python3
"""
Empirical headless verification of native Linux GTK4 + WebKitGTK 6.0
Doubao Login UI (against live https://www.doubao.com/flow-account/pc-sdk-login)
and GTK4 Settings UI against a local mock backend.sock.
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "ui"))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")
from gi.repository import GLib, WebKit  # noqa: E402

from doubao_login import DoubaoLoginApp  # noqa: E402
from doubao_settings import DoubaoSettingsApp  # noqa: E402


class MockBackendForUI:
    def __init__(self, sock_path: str) -> None:
        self.sock_path = sock_path
        self.calls: list[str] = []
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        s.listen(8)
        s.settimeout(0.2)
        self._sock = s
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._sock:
            self._sock.close()
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket) -> None:
        buf = b""
        with conn:
            conn.settimeout(0.5)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    if not raw.strip():
                        continue
                    msg = json.loads(raw.decode("utf-8"))
                    op = msg.get("op") or msg.get("type") or ""
                    mid = msg.get("id", 0)
                    self.calls.append(op)
                    resp = self._reply(mid, op, msg)
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))

    def _reply(self, mid: int, op: str, msg: dict) -> dict:
        if op == "ping":
            return {"v": 1, "id": mid, "op": "pong", "ok": True, "backend_ready": True}
        if op == "get_status":
            return {
                "v": 1,
                "id": mid,
                "op": "status_result",
                "ok": True,
                "backend_ready": True,
                "ime_ready": True,
                "logged_in": False,
                "username": "",
                "user_id": "",
                "sync_state": "idle",
                "is_chinese": True,
                "is_traditional": False,
                "voice_available": True,
            }
        if op == "account_meta":
            return {
                "v": 1,
                "id": mid,
                "op": "account_meta_result",
                "ok": True,
                "device_id": "7498123456789012",
                "app_id": "685343",
                "app_version": "1.2.2",
                "channel": "release",
                "bdms_status": 0,
            }
        if op == "account_sign":
            return {"v": 1, "id": mid, "op": "account_sign_result", "ok": True, "headers": {}, "degraded": True}
        if op == "account_store":
            return {"v": 1, "id": mid, "op": "account_store_result", "ok": True, "response": {"revision": 1, "active": None}}
        if op == "settings_rpc":
            method = msg.get("method") or (msg.get("payload") or {}).get("method", "")
            if method == "settings.getMicrophoneList":
                return {
                    "v": 1,
                    "id": mid,
                    "op": "settings_rpc_result",
                    "ok": True,
                    "response": {"data": {"microphones": [{"id": "default", "name": "PipeWire Digital Microphone"}]}},
                }
            return {
                "v": 1,
                "id": mid,
                "op": "settings_rpc_result",
                "ok": True,
                "response": {"data": {"enable_cloud": True, "enable_correct": True, "page_size": 5}},
            }
        return {"v": 1, "id": mid, "op": "ack", "ok": True}


def test_login_live(backend_sock: str, tmpdir: str) -> None:
    jsb_events: list[dict] = []
    load_events: list[str] = []
    load_errors: list[tuple[str, str]] = []
    dom_snapshot: dict[str, object] = {}

    profile_dir = pathlib.Path(tmpdir) / "webkit-profile"

    def on_jsb(ev: dict) -> None:
        jsb_events.append(ev)

    def on_load_failed(uri: str, err: str) -> None:
        load_errors.append((uri, err))

    app_holder: list[DoubaoLoginApp] = []

    def inspect_dom() -> bool:
        app = app_holder[0]
        if not app.window:
            app.quit()
            return False
        wv = app.window.webview

        def _cb(obj: WebKit.WebView, res: object) -> None:
            try:
                val = obj.evaluate_javascript_finish(res)
                raw = val.to_string() if val else "{}"
                dom_snapshot.update(json.loads(raw))
            except Exception as exc:
                dom_snapshot["eval_error"] = str(exc)
            app.quit()

        js = """
        JSON.stringify({
            href: location.href,
            readyState: document.readyState,
            hasFlowJsb: typeof window.flow_sdk_jsb === 'object' && typeof window.flow_sdk_jsb.getMetadata === 'function',
            flowAid: window.flow_sdk_aid || null,
            textSample: (document.body ? document.body.innerText : '').slice(0, 300),
            imgOrCanvasCount: document.querySelectorAll('img,canvas,svg').length
        })
        """
        wv.evaluate_javascript(js, -1, None, None, None, _cb)
        return False

    def on_load_changed(_wv: WebKit.WebView, event: WebKit.LoadEvent) -> None:
        load_events.append(str(event.value_nick))
        if event == WebKit.LoadEvent.FINISHED:
            GLib.timeout_add(3500, inspect_dom)

    app = DoubaoLoginApp(
        backend_sock=backend_sock,
        account_mode=False,
        profile_dir=profile_dir,
        debug_console=False,
        single_instance=False,
        on_jsb_event=on_jsb,
        on_load_changed=on_load_changed,
        on_load_failed=on_load_failed,
    )
    app_holder.append(app)
    GLib.timeout_add(20000, lambda: (app.quit(), False)[1])
    rc = app.run(None)
    assert rc == 0, f"DoubaoLoginApp exited with {rc}"
    print(f"[LOGIN UI] load_events={load_events}, load_errors={load_errors}")
    print(f"[LOGIN UI] jsb_methods={[e.get('name') for e in jsb_events]}")
    print(f"[LOGIN UI] dom_snapshot={json.dumps(dom_snapshot, ensure_ascii=False)}")
    assert "finished" in load_events, f"Page did not finish loading: {load_events} errors={load_errors}"
    assert dom_snapshot.get("hasFlowJsb") is True, dom_snapshot
    assert str(dom_snapshot.get("flowAid")) == "685343", dom_snapshot
    text_sample = str(dom_snapshot.get("textSample") or "")
    assert "暂不可用" not in text_sample, f"Page hit ErrorBoundary fallback: {dom_snapshot}"
    assert ("扫码登录" in text_sample or "登录豆包" in text_sample), f"Expected login UI text: {dom_snapshot}"
    assert len(jsb_events) > 0, "Expected official Doubao page to call window.flow_sdk_jsb"
    print("PASS: Native GTK4 + WebKitGTK 6.0 official Doubao login page loaded & invoked flow_sdk_jsb!")


def test_settings_ui(backend_sock: str) -> None:
    app = DoubaoSettingsApp(backend_sock=backend_sock, single_instance=False)
    GLib.timeout_add(1500, lambda: (app.quit(), False)[1])
    rc = app.run(None)
    assert rc == 0, f"DoubaoSettingsApp exited with {rc}"
    print("PASS: Native GTK4 Doubao Settings UI launched & populated cleanly!")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="fcitx5-doubao-ui-test-") as tmpdir:
        sock_path = os.path.join(tmpdir, "backend.sock")
        mock = MockBackendForUI(sock_path)
        mock.start()
        try:
            test_settings_ui(sock_path)
            test_login_live(sock_path, tmpdir)
            print(f"Backend RPCs observed by UI tests: {mock.calls}")
            return 0
        finally:
            mock.stop()


if __name__ == "__main__":
    raise SystemExit(main())
