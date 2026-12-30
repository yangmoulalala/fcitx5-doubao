#!/usr/bin/env python3
"""
Live end-to-end integration test for doubao_backend.py + doubao-wine-bridge.exe
against real Doubao ImeService.exe inside an isolated Wine prefix.
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "ui"))
from backend_client import BackendClient  # noqa: E402


class CaptureAddonSocket:
    """Listens on a temporary addon.sock to capture pushed voice events."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.events: list[dict] = []
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if os.path.exists(self.path):
            os.unlink(self.path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        os.chmod(self.path, 0o600)
        s.listen(8)
        s.settimeout(0.2)
        self._sock = s
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._sock:
            self._sock.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    def _run(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1.0)
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(8192)
                    if not chunk:
                        break
                    data += chunk
                if data.strip():
                    ev = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
                    self.events.append(ev)
                    ack = json.dumps({"v": 1, "id": ev.get("id", 0), "op": "ack", "ok": True}) + "\n"
                    conn.sendall(ack.encode("utf-8"))


def main() -> int:
    prefix = pathlib.Path(
        os.environ.get("TEST_WINEPREFIX") or str(ROOT / "work" / "wineprefix")
    )
    bridge_exe = ROOT / "build" / "doubao-wine-bridge.exe"
    backend_py = ROOT / "src" / "backend-service" / "doubao_backend.py"

    assert prefix.is_dir(), f"Wine prefix missing: {prefix}"
    assert bridge_exe.is_file(), f"Bridge EXE missing: {bridge_exe}"

    with tempfile.TemporaryDirectory(prefix="fcitx5-doubao-live-") as tmpdir:
        backend_sock = os.path.join(tmpdir, "backend.sock")
        addon_sock = os.path.join(tmpdir, "addon.sock")

        addon_cap = CaptureAddonSocket(addon_sock)
        addon_cap.start()

        proc = subprocess.Popen(
            [
                sys.executable,
                str(backend_py),
                "--prefix",
                str(prefix),
                "--bridge-exe",
                str(bridge_exe),
                "--backend-sock",
                backend_sock,
                "--addon-sock",
                addon_sock,
                "--verbose",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        client = BackendClient(socket_path=backend_sock, timeout=10.0, client_name="live-test")
        try:
            # 1. Wait for backend_ready
            deadline = time.monotonic() + 35.0
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    raise RuntimeError(f"doubao_backend exited early rc={proc.returncode}\n{out}")
                res = client.ping(timeout=1.5)
                if res.get("ok") and res.get("backend_ready"):
                    ready = True
                    break
                time.sleep(0.4)
            assert ready, "Timed out waiting for backend_ready=true"
            print("[1/7] PASS: ping -> backend_ready=true")

            # 2. get_status & focus_in
            st = client.get_status(timeout=5.0)
            assert st.get("ok") and st.get("backend_ready"), st
            print(f"[2/7] PASS: get_status -> logged_in={st.get('logged_in')}, is_chinese={st.get('is_chinese')}, native_runtime={st.get('native_runtime')}")

            ctx = "testctx01"
            fi = client.call("focus_in", {"ctx": ctx, "app": "google-chrome.desktop", "is_chinese": True})
            assert fi.get("ok"), fi

            # 3. Live typing: nihao + Space -> 你好
            t0 = time.monotonic()
            for ch in "nihao":
                r = client.call("key_event", {"ctx": ctx, "keysym": ord(ch), "keycode": 0, "state": 0, "is_release": False, "app": "google-chrome.desktop"})
                assert r.get("ok") and r.get("consumed"), r
            t_keys = (time.monotonic() - t0) * 1000.0
            print(f"      typed 'nihao' in {t_keys:.1f} ms -> preedit={r.get('preedit')!r}, cands={r.get('candidates')[:5]}")
            assert r.get("preedit") == "ni'hao", r
            assert "你好" in r.get("candidates", []), r

            sp = client.call("key_event", {"ctx": ctx, "keysym": 0x20, "keycode": 0, "state": 0, "is_release": False, "app": "google-chrome.desktop"})
            assert sp.get("ok") and sp.get("commit") == "你好", sp
            print(f"[3/7] PASS: nihao + Space -> commit={sp.get('commit')!r}")

            # 4. Live typing: doubaoshurufa + page_next + page_prev + select_candidate(0) -> 豆包输入法
            for ch in "doubaoshurufa":
                r = client.call("key_event", {"ctx": ctx, "keysym": ord(ch), "keycode": 0, "state": 0, "is_release": False, "app": "google-chrome.desktop"})
                assert r.get("ok") and r.get("consumed"), r
            assert "豆包输入法" in r.get("candidates", []), r
            p1 = client.call("page_next", {"ctx": ctx})
            assert p1.get("ok"), p1
            p0 = client.call("page_prev", {"ctx": ctx})
            assert p0.get("ok"), p0
            sel = client.call("select_candidate", {"ctx": ctx, "index": 0, "global": False})
            assert sel.get("ok") and sel.get("commit") == "豆包输入法", sel
            print(f"[4/7] PASS: doubaoshurufa + paging + select(0) -> commit={sel.get('commit')!r}")

            # 5. Mode switching (CN <-> EN, Trad <-> Simp)
            m_en = client.call("set_input_state", {"ctx": ctx, "input_type": 1, "state": False})
            assert m_en.get("ok") and m_en.get("is_chinese") is False, m_en
            m_cn = client.call("set_input_state", {"ctx": ctx, "input_type": 1, "state": True})
            assert m_cn.get("ok") and m_cn.get("is_chinese") is True, m_cn
            print("[5/7] PASS: set_input_state CN <-> EN roundtrip verified")

            # 6. settings_rpc & account_meta & account_store
            s_get = client.settings_rpc("settings.get", {}, timeout=5.0)
            s_acc = client.settings_rpc("account.getStatus", {}, timeout=5.0)
            s_mic = client.settings_rpc("settings.getMicrophoneList", {}, timeout=5.0)
            meta = client.account_meta(timeout=5.0)
            store = client.account_store({"abi": 1, "op": "read"}, timeout=5.0)
            print(f"      settings.get ok={s_get.get('ok')} keys={list((s_get.get('response') or {}).keys())[:6]}")
            print(f"      account.getStatus ok={s_acc.get('ok')} resp={str(s_acc.get('response'))[:160]}")
            print(f"      getMicrophoneList ok={s_mic.get('ok')} resp={str(s_mic.get('response'))[:160]}")
            print(f"      account_meta ok={meta.get('ok')} did={meta.get('device_id')!r} app_id={meta.get('app_id')!r}")
            print(f"      account_store(read) ok={store.get('ok')} resp={str(store.get('response'))[:160]}")
            assert s_get.get("ok"), s_get
            assert meta.get("ok") and meta.get("app_id") == "685343", meta
            assert store.get("ok"), store
            print("[6/7] PASS: settings_rpc + account_meta + account_store(DPAPI) verified")

            # 7. Live voice_start -> 1.5s -> voice_stop + addon.sock event relay
            vs = client.call("voice_start", {"ctx": ctx, "session_id": "live-voice-1"})
            assert vs.get("ok"), vs
            time.sleep(1.5)
            ve = client.call("voice_stop", {"ctx": ctx, "session_id": "live-voice-1"})
            assert ve.get("ok"), ve

            # Wait up to 6s for voice_done or voice_commit on addon.sock
            v_deadline = time.monotonic() + 6.0
            while time.monotonic() < v_deadline:
                if any(ev.get("op") in ("voice_done", "voice_commit") for ev in addon_cap.events):
                    break
                time.sleep(0.1)
            print(f"[7/7] PASS: live voice_start/voice_stop -> voice_state={vs.get('voice_state')}, addon_events={addon_cap.events}")
            assert any(ev.get("op") in ("voice_done", "voice_commit") for ev in addon_cap.events), (
                f"Expected voice_done/voice_commit on addon.sock, got: {addon_cap.events}"
            )

            print("\nALL 7 LIVE WINE INTEGRATION CHECKS PASSED!")
            return 0
        finally:
            client.close()
            proc.terminate()
            try:
                out, _ = proc.communicate(timeout=8.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, _ = proc.communicate()
            addon_cap.stop()
            # Ensure no stray probe wineserver remains
            env = os.environ.copy()
            env["WINEPREFIX"] = str(prefix)
            subprocess.run(["wineserver", "-k"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


if __name__ == "__main__":
    raise SystemExit(main())
