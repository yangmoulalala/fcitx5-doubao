#!/usr/bin/env python3
"""
End-to-end IPC protocol test & mock Doubao backend for fcitx5-doubao (flat NDJSON v1).
"""

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time


PROTOCOL_VERSION = 1


def make_frame(msg_id: int, op: str, fields: dict) -> bytes:
    obj = dict(fields)
    obj["v"] = PROTOCOL_VERSION
    obj["op"] = op
    obj["ts_ms"] = int(time.monotonic() * 1000)
    if msg_id:
        obj["id"] = msg_id
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class MockDoubaoBackend:
    def __init__(self, socket_path: str, chunked: bool = False):
        self.socket_path = socket_path
        self.chunked = chunked
        self.seen_ops: list[str] = []
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        path = pathlib.Path(self.socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if path.exists():
            path.unlink()

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.socket_path)
        os.chmod(self.socket_path, 0o600)
        srv.listen(8)
        srv.settimeout(0.2)
        self._sock = srv
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3.0)
        if self._sock:
            self._sock.close()
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _send(self, conn: socket.socket, data: bytes) -> None:
        if not self.chunked:
            conn.sendall(data)
            return
        for i in range(0, len(data), 11):
            conn.sendall(data[i : i + 11])
            time.sleep(0.002)

    def _handle_client(self, conn: socket.socket) -> None:
        buf = b""
        cn_mode = True
        page = 0
        with conn:
            conn.settimeout(0.5)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    if not raw_line.strip():
                        continue
                    msg = json.loads(raw_line.decode("utf-8"))
                    assert msg.get("v") == PROTOCOL_VERSION, f"bad version: {msg}"
                    op = msg.get("op") or msg.get("type")
                    mid = msg.get("id", 0)
                    self.seen_ops.append(op)

                    reply = self._dispatch(op, mid, msg, cn_mode, page)
                    if op == "set_input_state" and msg.get("input_type") == 1:
                        cn_mode = bool(msg.get("state", True))
                    elif op == "page_next":
                        page += 1
                    elif op == "page_prev":
                        page = max(0, page - 1)
                    elif op in ("select_candidate", "reset"):
                        page = 0

                    if reply is not None:
                        self._send(conn, reply)

    def _dispatch(
        self, op: str, mid: int, msg: dict, cn_mode: bool, page: int
    ) -> bytes | None:
        ctx = msg.get("ctx", "")
        if op == "ping":
            return make_frame(
                mid,
                "pong",
                {"ok": True, "server": "mock-doubao-backend", "version": "0.1.0", "backend_ready": True},
            )
        if op == "get_status":
            return make_frame(
                mid,
                "status_result",
                {
                    "ok": True,
                    "logged_in": True,
                    "username": "doubao_tester",
                    "user_id": "u_42",
                    "sync_state": "synced",
                    "backend_state": "ready",
                    "is_chinese": cn_mode,
                    "is_fullshape": False,
                    "is_traditional": False,
                    "is_ch_punct": True,
                    "voice_active": False,
                },
            )
        if op in ("focus_in", "focus_out", "reset", "open_login", "open_settings"):
            return make_frame(mid, "ack", {"ok": True, "message": f"{op}_ok"})
        if op == "manual_sync":
            return make_frame(mid, "sync_result", {"ok": True, "sync_state": "synced", "message": "同步完成"})
        if op == "set_input_state":
            it = int(msg.get("input_type", 1))
            st = bool(msg.get("state", True))
            return make_frame(
                mid,
                "input_state",
                {"ok": True, "ctx": ctx, "input_type": it, "state": st, "is_chinese": st if it == 1 else cn_mode},
            )
        if op == "key_event":
            assert msg.get("app") == "google-chrome.desktop", msg
            return make_frame(
                mid,
                "key_result",
                {
                    "ok": True,
                    "ctx": ctx,
                    "consumed": True,
                    "commit": "",
                    "preedit": "ni'hao",
                    "cursor": 6,
                    "candidates": ["你好", "拟好"],
                    "selection": 0,
                    "has_prev": False,
                    "has_next": True,
                    "is_chinese": cn_mode,
                },
            )
        if op in ("page_next", "page_prev"):
            next_page = page + 1 if op == "page_next" else max(0, page - 1)
            return make_frame(
                mid,
                "key_result",
                {
                    "ok": True,
                    "ctx": ctx,
                    "consumed": True,
                    "commit": "",
                    "preedit": "ni'hao",
                    "cursor": 6,
                    "candidates": ["泥蒿" if next_page else "你好"],
                    "selection": 0,
                    "has_prev": next_page > 0,
                    "has_next": next_page < 1,
                },
            )
        if op == "select_candidate":
            return make_frame(
                mid,
                "key_result",
                {
                    "ok": True,
                    "ctx": ctx,
                    "consumed": True,
                    "commit": "你好",
                    "preedit": "",
                    "candidates": [],
                },
            )
        if op in ("voice_start", "voice_stop", "voice_cancel"):
            return make_frame(mid, "ack", {"ok": True, "message": op})
        return make_frame(mid, "error", {"ok": False, "code": "unknown_op", "message": str(op)})


def exercise_voice_socket(addon_sock: str) -> None:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if os.path.exists(addon_sock):
            break
        time.sleep(0.05)
    assert os.path.exists(addon_sock), f"addon.sock did not appear: {addon_sock}"

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(3.0)
        cli.connect(addon_sock)

        def rpc(mid: int, op: str, fields: dict) -> dict:
            cli.sendall(make_frame(mid, op, fields))
            line = b""
            while b"\n" not in line:
                chunk = cli.recv(4096)
                assert chunk, "addon.sock closed unexpectedly"
                line += chunk
            return json.loads(line.split(b"\n", 1)[0].decode("utf-8"))

        pong = rpc(1, "ping", {"client": "mock-voice-daemon"})
        assert pong["op"] == "pong" and pong["id"] == 1, pong

        sid = "v-test-1"
        r1 = rpc(2, "voice_start", {"session_id": sid, "source": "right_alt", "sample_rate": 16000, "channels": 1, "format": "s16le"})
        assert r1["op"] == "ack" and r1["ok"] is True, r1

        r2 = rpc(3, "voice_partial", {"session_id": sid, "text": "今天天气", "level": 0.65, "duration_ms": 800})
        assert r2["op"] == "ack" and r2["ok"] is True, r2

        r3 = rpc(4, "voice_cancel", {"session_id": sid, "reason": "escape"})
        assert r3["op"] == "ack" and r3["ok"] is True, r3

        r4 = rpc(5, "voice_stop", {"session_id": sid, "reason": "key_release"})
        assert r4["op"] == "ack" and r4["ok"] is True, r4

        r5 = rpc(6, "voice_commit", {"session_id": sid, "text": "今天天气真不错。"})
        assert r5["op"] == "ack" and r5["ok"] is True, r5

        r6 = rpc(7, "voice_error", {"session_id": sid, "code": "test_err", "message": "测试错误"})
        assert r6["op"] == "ack" and r6["ok"] is True, r6


def run_self_test(harness_bin: str) -> int:
    with tempfile.TemporaryDirectory(prefix="fcitx5-doubao-test-") as tmpdir:
        backend_sock = os.path.join(tmpdir, "backend.sock")
        addon_sock = os.path.join(tmpdir, "addon.sock")

        backend = MockDoubaoBackend(backend_sock, chunked=True)
        backend.start()
        try:
            proc = subprocess.Popen(
                [harness_bin, backend_sock, addon_sock],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            exercise_voice_socket(addon_sock)
            stdout, stderr = proc.communicate(timeout=10.0)
            if proc.returncode != 0:
                print("HARNESS FAILED rc=", proc.returncode, file=sys.stderr)
                print("STDOUT:\n", stdout, file=sys.stderr)
                print("STDERR:\n", stderr, file=sys.stderr)
                return 1

            expected_backend_ops = [
                "ping",
                "get_status",
                "focus_in",
                "key_event",
                "page_next",
                "page_prev",
                "select_candidate",
                "set_input_state",
                "manual_sync",
                "open_login",
                "open_settings",
                "reset",
                "focus_out",
            ]
            assert backend.seen_ops == expected_backend_ops, (
                f"backend sequence mismatch:\n  got:      {backend.seen_ops}\n"
                f"  expected: {expected_backend_ops}"
            )
            assert "STATUS:1:doubao_tester:synced" in stdout, stdout
            assert "KEY_RESULT:ni'hao:2:你好" in stdout, stdout
            assert "COMMIT:你好" in stdout, stdout
            assert "VOICE_EVENT:voice_start:v-test-1" in stdout, stdout
            assert "VOICE_EVENT:voice_partial:v-test-1:今天天气" in stdout, stdout
            assert "VOICE_EVENT:voice_cancel:v-test-1" in stdout, stdout
            assert "VOICE_EVENT:voice_commit:v-test-1:今天天气真不错。" in stdout, stdout
            assert "VOICE_EVENT:voice_error:v-test-1" in stdout, stdout

            print("PASS: All 13 backend.sock RPCs (chunked streaming) + 7 addon.sock voice RPCs verified!")
            return 0
        finally:
            backend.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="fcitx5-doubao mock backend & IPC test")
    parser.add_argument("--serve", action="store_true", help="Run interactive mock backend server")
    parser.add_argument(
        "--backend-sock",
        default=os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", f"/tmp/fcitx5-doubao-{os.getuid()}"),
            "fcitx5-doubao",
            "backend.sock",
        ),
        help="Socket path when using --serve",
    )
    parser.add_argument(
        "--harness",
        default=str(
            pathlib.Path(__file__).resolve().parent.parent / "build" / "doubao_ipc_harness"
        ),
        help="Path to compiled doubao_ipc_harness binary",
    )
    args = parser.parse_args()

    if args.serve:
        srv = MockDoubaoBackend(args.backend_sock, chunked=False)
        srv.start()
        print(f"Mock Doubao backend listening on {args.backend_sock} (Ctrl-C to stop)")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop()
        return 0

    return run_self_test(args.harness)


if __name__ == "__main__":
    raise SystemExit(main())
