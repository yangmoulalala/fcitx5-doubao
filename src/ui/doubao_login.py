#!/usr/bin/env python3
"""
Native Linux GTK4 + WebKitGTK 6.0 Official Doubao Account Login & Management UI.

Hosts the official Doubao web account pages:
  - Login mode (default): https://www.doubao.com/flow-account/pc-sdk-login
  - Account management mode (--account): https://www.doubao.com/flow-account/setting-flow-pc-sdk

Injects a minimal window.chrome.webview shim + verbatim AccountPageBridge.js,
implements all 6 window.flow_sdk_jsb methods off the GTK main loop, syncs
cookies bidirectionally with WebKitGTK NetworkSession CookieManager, and commits
official Passport credentials to ImeService.exe via backend.sock account_store.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import http.cookiejar
import http.cookies
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("WebKit", "6.0")
gi.require_version("Soup", "3.0")
gi.require_version("JavaScriptCore", "6.0")

from gi.repository import Gdk, Gio, GLib, Gtk, Soup, WebKit  # noqa: E402

try:
    from .backend_client import BackendClient, default_backend_sock_path
except ImportError:
    from backend_client import BackendClient, default_backend_sock_path


logger = logging.getLogger("fcitx5-doubao.login")

LOGIN_URL = "https://www.doubao.com/flow-account/pc-sdk-login"
ACCOUNT_URL = "https://www.doubao.com/flow-account/setting-flow-pc-sdk"
ACCOUNT_INFO_URL = "https://www.doubao.com/passport/account/info/v2/"

DEFAULT_AID = "685343"
DEFAULT_CLIENT_VERSION = "1.2.2.15"
WEBVIEW2_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36 Edg/109.0.1518.78"
)

DOUBAO_COOKIE_DOMAINS = (
    ".doubao.com",
    "www.doubao.com",
    "api-normal.doubao.com",
    "accounts.doubao.com",
    "ime.doubao.com",
)

AUTH_COOKIE_NAMES = frozenset(
    {
        "sessionid",
        "sessionid_ss",
        "sid_tt",
        "uid_tt",
        "uid_tt_ss",
        "sid_guard",
        "d_ticket",
        "passport_csrf_token",
        "passport_csrf_token_default",
        "passport_auth_status",
        "passport_auth_status_ss",
        "odin_tt",
        "ttwid",
        "store-region",
        "store-region-src",
    }
)

DOUBAO_API_HOST_SUFFIXES = (
    "doubao.com",
    "bytedance.com",
    "snssdk.com",
    "toutiao.com",
    "amemv.com",
)

CHROME_WEBVIEW_SHIM_JS = r"""
(function () {
    "use strict";
    if (!window.chrome) {
        window.chrome = {};
    }
    if (!window.chrome.webview) {
        var listeners = [];
        window.chrome.webview = {
            postMessage: function (msg) {
                try {
                    var handler = window.webkit &&
                        window.webkit.messageHandlers &&
                        window.webkit.messageHandlers.flowAccount;
                    if (!handler) {
                        console.error("[fcitx5-doubao] flowAccount messageHandler unavailable");
                        return;
                    }
                    handler.postMessage(typeof msg === "string" ? msg : JSON.stringify(msg));
                } catch (err) {
                    console.error("[fcitx5-doubao] postMessage failed:", err);
                }
            },
            addEventListener: function (type, fn) {
                if (type === "message" && typeof fn === "function" && listeners.indexOf(fn) === -1) {
                    listeners.push(fn);
                }
            },
            removeEventListener: function (type, fn) {
                if (type === "message") {
                    var idx = listeners.indexOf(fn);
                    if (idx !== -1) {
                        listeners.splice(idx, 1);
                    }
                }
            }
        };
        window.__fcitx5DoubaoDispatch = function (resultObj) {
            var data = typeof resultObj === "string" ? JSON.parse(resultObj) : resultObj;
            var evt = { data: data };
            var snapshot = listeners.slice();
            for (var i = 0; i < snapshot.length; i++) {
                try {
                    snapshot[i](evt);
                } catch (err) {
                    console.error("[fcitx5-doubao] message listener error:", err);
                }
            }
        };
    }
}());
"""


def default_webkit_profile_dir() -> pathlib.Path:
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = (
        pathlib.Path(xdg_data)
        if xdg_data
        else pathlib.Path.home() / ".local" / "share"
    )
    return base / "fcitx5-doubao" / "webkit-profile"


def ensure_secure_dir(path: pathlib.Path, mode: int = 0o700) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def clear_webkit_doubao_cookies(profile_dir: str | pathlib.Path | None = None) -> None:
    """Remove persisted Doubao cookies from the shared WebKit/Python profile."""
    prof = pathlib.Path(profile_dir) if profile_dir else default_webkit_profile_dir()
    py_cookies = prof / "python_cookies.txt"
    if py_cookies.exists():
        try:
            jar = http.cookiejar.MozillaCookieJar(str(py_cookies))
            jar.load(ignore_discard=True, ignore_expires=True)
            to_delete = [
                (c.domain, c.path, c.name)
                for c in jar
                if "doubao.com" in (c.domain or "").lower()
            ]
            for dom, path, name in to_delete:
                try:
                    jar.clear(dom, path, name)
                except KeyError:
                    pass
            jar.save(ignore_discard=True, ignore_expires=True)
            os.chmod(py_cookies, 0o600)
        except Exception:
            try:
                py_cookies.unlink()
            except OSError:
                pass

    # Also remove WebKit SQLite cookie files safely if present (WebKit recreates cleanly).
    for name in ("cookies.sqlite", "cookies.sqlite-wal", "cookies.sqlite-shm"):
        p = prof / name
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def build_injected_bridge_script(aid: str = DEFAULT_AID) -> str:
    """Build combined window.chrome.webview shim + verbatim AccountPageBridge.js."""
    bridge_path = pathlib.Path(__file__).resolve().with_name("AccountPageBridge.js")
    bridge_js = bridge_path.read_text(encoding="utf-8")

    # Replace official AID placeholder.
    bridge_js = bridge_js.replace("__ACCOUNT_AID__", str(aid))

    # Add clean Linux CJK font fallback before Windows YaHei.
    bridge_js = bridge_js.replace(
        "'Microsoft YaHei UI', 'Microsoft YaHei', sans-serif",
        "'Noto Sans CJK SC', 'Source Han Sans SC', 'Microsoft YaHei UI', 'Microsoft YaHei', sans-serif",
    )

    return CHROME_WEBVIEW_SHIM_JS + "\n;\n" + bridge_js


def _js_safe_json(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return raw.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _is_doubao_api_host(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == suf or h.endswith("." + suf) for suf in DOUBAO_API_HOST_SUFFIXES)


def _is_doubao_cookie_domain(domain: str) -> bool:
    d = (domain or "").lower().lstrip(".")
    return d == "doubao.com" or d.endswith(".doubao.com")


def _clamp_int(val: Any, low: int, high: int, default: int) -> int:
    try:
        iv = int(round(float(val)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, iv))


class _CookieCapturingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Capture Set-Cookie and x-tt-token headers even across 30x redirects."""

    def __init__(self, captured_set_cookies: list[tuple[str, str]], captured_tokens: list[str]) -> None:
        super().__init__()
        self._captured_set_cookies = captured_set_cookies
        self._captured_tokens = captured_tokens

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if headers is not None:
            for sc in headers.get_all("Set-Cookie") or []:
                self._captured_set_cookies.append((req.full_url, sc))
            tok = headers.get("x-tt-token")
            if tok:
                self._captured_tokens.append(tok)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class FlowAccountBridge:
    """Implements all 6 window.flow_sdk_jsb methods + cookie sync + official commit flow."""

    def __init__(
        self,
        backend: BackendClient,
        profile_dir: pathlib.Path,
        webview: WebKit.WebView | None = None,
        cookie_manager: WebKit.CookieManager | None = None,
        on_resize: Callable[[int, int], None] | None = None,
        on_close: Callable[[], None] | None = None,
        on_banner: Callable[[str, str], None] | None = None,
        on_jsb_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.backend = backend
        self.profile_dir = ensure_secure_dir(profile_dir, 0o700)
        self.webview = webview
        self.cookie_manager = cookie_manager
        self._on_resize = on_resize
        self._on_close = on_close
        self._on_banner = on_banner
        self._on_jsb_event = on_jsb_event

        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="doubao-jsb")
        self._closed = False
        self._close_timer_id: int | None = None

        self._meta_lock = threading.Lock()
        self._aid = DEFAULT_AID
        self._client_version = DEFAULT_CLIENT_VERSION
        self._device_id = ""
        self._meta_fetched = False

        self._cookie_lock = threading.Lock()
        self._cookie_file = self.profile_dir / "python_cookies.txt"
        self._cookie_jar = http.cookiejar.MozillaCookieJar(str(self._cookie_file))
        self._load_python_cookies()
        self._initial_webkit_sync_done = threading.Event()
        if self.cookie_manager is None:
            self._initial_webkit_sync_done.set()

        self._token_lock = threading.Lock()
        self._x_tt_token = ""
        self._last_committed_key: tuple[str, str] | None = None
        self._signed_urls: set[str] = set()

    def shutdown(self) -> None:
        self._closed = True
        if self._close_timer_id is not None:
            try:
                GLib.source_remove(self._close_timer_id)
            except Exception:
                pass
            self._close_timer_id = None
        self._save_python_cookies()
        self._executor.shutdown(wait=False, cancel_futures=True)

    # --- CookieJar <-> WebKitGTK CookieManager synchronization ---

    def _load_python_cookies(self) -> None:
        with self._cookie_lock:
            if self._cookie_file.exists():
                try:
                    self._cookie_jar.load(ignore_discard=True, ignore_expires=True)
                except Exception as exc:
                    logger.debug("Could not load python cookie jar: %s", exc)

    def _save_python_cookies(self) -> None:
        with self._cookie_lock:
            try:
                ensure_secure_dir(self.profile_dir, 0o700)
                self._cookie_jar.save(ignore_discard=True, ignore_expires=True)
                os.chmod(self._cookie_file, 0o600)
            except Exception as exc:
                logger.debug("Could not save python cookie jar: %s", exc)

    def sync_from_webkit_cookies(self) -> None:
        """Pull all cookies from WebKitGTK CookieManager into Python CookieJar (GTK thread)."""
        cm = self.cookie_manager
        if cm is None:
            self._initial_webkit_sync_done.set()
            return

        def _on_got_cookies(manager: WebKit.CookieManager, result: Gio.AsyncResult, _data: Any) -> None:
            try:
                soup_cookies = manager.get_all_cookies_finish(result) or []
            except Exception as exc:
                logger.debug("get_all_cookies_finish failed: %s", exc)
                self._initial_webkit_sync_done.set()
                return

            with self._cookie_lock:
                for sc in soup_cookies:
                    try:
                        name = sc.get_name() or ""
                        value = sc.get_value() or ""
                        domain = sc.get_domain() or ""
                        path = sc.get_path() or "/"
                        if not name or not domain:
                            continue
                        expires_dt = sc.get_expires()
                        expires = int(expires_dt.to_unix()) if expires_dt else None
                        cookie = http.cookiejar.Cookie(
                            version=0,
                            name=name,
                            value=value,
                            port=None,
                            port_specified=False,
                            domain=domain,
                            domain_specified=True,
                            domain_initial_dot=domain.startswith("."),
                            path=path,
                            path_specified=True,
                            secure=bool(sc.get_secure()),
                            expires=expires,
                            discard=expires is None,
                            comment=None,
                            comment_url=None,
                            rest={"HttpOnly": None} if sc.get_http_only() else {},
                            rfc2109=False,
                        )
                        self._cookie_jar.set_cookie(cookie)
                    except Exception:
                        continue
            self._save_python_cookies()
            self._initial_webkit_sync_done.set()
            # Direct browser XHR login sets session cookies directly in WebKitGTK.
            # Trigger background account verification & DPAPI commit when auth cookies appear.
            doubao_cookies = self._collect_doubao_cookies_map()
            if (
                doubao_cookies.get("sessionid")
                or doubao_cookies.get("sessionid_ss")
                or doubao_cookies.get("sid_tt")
            ):
                self._executor.submit(self._try_commit_from_cookies)

        try:
            cm.get_all_cookies(None, _on_got_cookies, None)
        except Exception:
            self._initial_webkit_sync_done.set()

    def _inject_set_cookies_into_jar_and_webkit(
        self, set_cookie_pairs: list[tuple[str, str]]
    ) -> dict[str, str]:
        """Parse Set-Cookie headers, store in CookieJar, and sync into WebKit CookieManager."""
        captured: dict[str, str] = {}
        webkit_items: list[tuple[str, str, str, str, int, bool, bool]] = []

        for origin_url, raw_header in set_cookie_pairs:
            parsed_url = urllib.parse.urlsplit(origin_url)
            origin_host = parsed_url.hostname or "www.doubao.com"

            simple = http.cookies.SimpleCookie()
            try:
                simple.load(raw_header)
            except Exception:
                continue

            for name, morsel in simple.items():
                value = morsel.value
                domain = (morsel["domain"] or "").strip() or origin_host
                path = (morsel["path"] or "").strip() or "/"
                secure = bool(morsel["secure"])
                httponly = bool(morsel["httponly"])
                max_age_raw = (morsel["max-age"] or "").strip()
                max_age = -1
                expires: int | None = None
                if max_age_raw:
                    try:
                        max_age = int(max_age_raw)
                        expires = int(time.time()) + max_age
                    except ValueError:
                        max_age = -1
                elif morsel["expires"]:
                    try:
                        from email.utils import parsedate_to_datetime

                        dt = parsedate_to_datetime(morsel["expires"])
                        expires = int(dt.timestamp())
                        max_age = max(0, expires - int(time.time()))
                    except Exception:
                        pass

                captured[name] = value

                # Determine target domains for Doubao cross-subdomain sync.
                is_doubao = _is_doubao_cookie_domain(domain) or _is_doubao_cookie_domain(origin_host)
                target_domains: list[str]
                if is_doubao and (name in AUTH_COOKIE_NAMES or domain.startswith(".")):
                    target_domains = list(DOUBAO_COOKIE_DOMAINS)
                elif is_doubao:
                    target_domains = [domain]
                    if ".doubao.com" not in target_domains:
                        target_domains.append(".doubao.com")
                else:
                    target_domains = [domain]

                with self._cookie_lock:
                    for dom in target_domains:
                        c = http.cookiejar.Cookie(
                            version=0,
                            name=name,
                            value=value,
                            port=None,
                            port_specified=False,
                            domain=dom,
                            domain_specified=True,
                            domain_initial_dot=dom.startswith("."),
                            path=path,
                            path_specified=True,
                            secure=secure,
                            expires=expires,
                            discard=expires is None,
                            comment=None,
                            comment_url=None,
                            rest={"HttpOnly": None} if httponly else {},
                            rfc2109=False,
                        )
                        if max_age == 0:
                            try:
                                self._cookie_jar.clear(dom, path, name)
                            except KeyError:
                                pass
                        else:
                            self._cookie_jar.set_cookie(c)
                        webkit_items.append((name, value, dom, path, max_age, secure, httponly))

        self._save_python_cookies()

        if webkit_items and self.cookie_manager is not None and not self._closed:
            def _apply_webkit_cookies() -> bool:
                cm = self.cookie_manager
                if cm is None or self._closed:
                    return False
                for name, value, dom, path, max_age, secure, httponly in webkit_items:
                    try:
                        sc = Soup.Cookie.new(name, value, dom, path, max_age)
                        sc.set_secure(secure)
                        sc.set_http_only(httponly)
                        if max_age == 0:
                            cm.delete_cookie(sc, None, None, None)
                        else:
                            cm.add_cookie(sc, None, None, None)
                    except Exception as exc:
                        logger.debug("WebKit add_cookie failed for %s@%s: %s", name, dom, exc)
                return False

            GLib.idle_add(_apply_webkit_cookies)

        return captured

    def _collect_doubao_cookies_map(self) -> dict[str, str]:
        """Return deduplicated Doubao cookies dict (name -> value)."""
        now = time.time()
        ordered: dict[str, str] = {}
        with self._cookie_lock:
            for c in self._cookie_jar:
                if not _is_doubao_cookie_domain(c.domain):
                    continue
                if c.expires is not None and c.expires <= now:
                    continue
                # Prefer .doubao.com or latest non-empty value.
                if c.name not in ordered or c.domain == ".doubao.com" or c.value:
                    ordered[c.name] = c.value
        return ordered

    def _build_cookie_header_for_url(self, url: str) -> str:
        """Build deduplicated Cookie header matching url from CookieJar."""
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        is_https = parsed.scheme.lower() == "https"
        now = time.time()

        matched: dict[str, str] = {}
        with self._cookie_lock:
            for c in self._cookie_jar:
                if c.expires is not None and c.expires <= now:
                    continue
                if c.secure and not is_https:
                    continue
                cdom = (c.domain or "").lower()
                if cdom.startswith("."):
                    base = cdom[1:]
                    if not (host == base or host.endswith("." + base)):
                        continue
                else:
                    if host != cdom:
                        # Also allow Doubao cross-subdomain auth cookies.
                        if not (
                            _is_doubao_cookie_domain(host)
                            and _is_doubao_cookie_domain(cdom)
                            and c.name in AUTH_COOKIE_NAMES
                        ):
                            continue
                cpath = c.path or "/"
                if not path.startswith(cpath):
                    continue
                matched[c.name] = c.value

        return "; ".join(f"{k}={v}" for k, v in matched.items() if k)

    def _clear_doubao_auth_cookies(self) -> None:
        with self._token_lock:
            self._x_tt_token = ""
            self._last_committed_key = None

        with self._cookie_lock:
            to_clear = [
                (c.domain, c.path, c.name)
                for c in self._cookie_jar
                if _is_doubao_cookie_domain(c.domain)
            ]
            for dom, path, name in to_clear:
                try:
                    self._cookie_jar.clear(dom, path, name)
                except KeyError:
                    pass
        self._save_python_cookies()

        if self.cookie_manager is not None and not self._closed:
            def _clear_wk() -> bool:
                cm = self.cookie_manager
                if cm is None:
                    return False

                def _cb(manager: WebKit.CookieManager, res: Gio.AsyncResult, _d: Any) -> None:
                    try:
                        cookies = manager.get_all_cookies_finish(res) or []
                    except Exception:
                        return
                    for sc in cookies:
                        if _is_doubao_cookie_domain(sc.get_domain() or ""):
                            manager.delete_cookie(sc, None, None, None)

                cm.get_all_cookies(None, _cb, None)
                return False

            GLib.idle_add(_clear_wk)

    # --- JSB Message Dispatch ---

    def _emit_event(self, event: dict[str, Any]) -> None:
        if self._on_jsb_event is not None:
            try:
                self._on_jsb_event(event)
            except Exception:
                pass

    def _dispatch_to_js(
        self,
        doc_id: str,
        req_id: str,
        success: bool,
        payload: dict[str, Any],
        close: bool = False,
    ) -> None:
        if self._closed or self.webview is None:
            return
        resp: dict[str, Any] = {
            "bridge": "flow-account",
            "document": doc_id,
            "id": req_id,
            "success": bool(success),
            "payload": payload,
        }
        if close:
            resp["close"] = True

        js = (
            "window.__fcitx5DoubaoDispatch && "
            f"window.__fcitx5DoubaoDispatch({_js_safe_json(resp)});"
        )

        def _eval() -> bool:
            if self._closed or self.webview is None:
                return False
            try:
                self.webview.evaluate_javascript(js, -1, None, None, None, None, None)
            except Exception as exc:
                logger.debug("evaluate_javascript failed: %s", exc)
            return False

        GLib.idle_add(_eval)

    def _notify_banner(self, text: str, style: str = "info") -> None:
        if self._on_banner is None or self._closed:
            return
        GLib.idle_add(lambda: (self._on_banner(text, style), False)[1])

    def handle_script_message(self, raw_msg: dict[str, Any]) -> None:
        """Entry point called from GTK main thread when JS posts to flowAccount."""
        if not isinstance(raw_msg, dict) or raw_msg.get("bridge") != "flow-account":
            return

        doc_id = str(raw_msg.get("document") or "")
        req_id = str(raw_msg.get("id") or "")
        name = str(raw_msg.get("name") or "")
        params = raw_msg.get("params")
        if not isinstance(params, dict):
            params = {}

        if name == "__closeAck":
            self._emit_event({"name": "__closeAck", "id": req_id})
            self._finish_close()
            return

        if name == "setModalStyle":
            self._handle_set_modal_style(doc_id, req_id, params)
            return

        if name == "closeModal":
            self._handle_close_modal(doc_id, req_id, params)
            return

        if name == "openUrlInBrowser":
            self._handle_open_url_in_browser(doc_id, req_id, params)
            return

        # Offload IPC & network methods to worker thread so GTK main loop stays responsive.
        self._executor.submit(self._handle_async_method, doc_id, req_id, name, params)

    def _handle_async_method(
        self, doc_id: str, req_id: str, name: str, params: dict[str, Any]
    ) -> None:
        try:
            if name == "getMetadata":
                payload = self.jsb_get_metadata()
                self._emit_event(
                    {"name": name, "id": req_id, "ok": True, "aid": payload.get("aid")}
                )
                self._dispatch_to_js(doc_id, req_id, True, payload)
                return

            if name == "signRequest":
                payload = self.jsb_sign_request(params)
                self._emit_event(
                    {
                        "name": name,
                        "id": req_id,
                        "ok": True,
                        "header_keys": sorted(payload.get("headers", {}).keys()),
                    }
                )
                self._dispatch_to_js(doc_id, req_id, True, payload)
                return

            if name == "request":
                payload = self.jsb_request(params)
                self._emit_event(
                    {
                        "name": name,
                        "id": req_id,
                        "ok": True,
                        "url": self._redact_url(payload.get("url", "")),
                        "status": payload.get("status"),
                    }
                )
                self._dispatch_to_js(doc_id, req_id, True, payload)
                return

            self._emit_event({"name": name, "id": req_id, "ok": False, "code": "UNSUPPORTED_METHOD"})
            self._dispatch_to_js(
                doc_id,
                req_id,
                False,
                {"code": "UNSUPPORTED_METHOD", "message": f"Unsupported method: {name}"},
            )
        except _JsbError as exc:
            self._emit_event({"name": name, "id": req_id, "ok": False, "code": exc.code})
            self._dispatch_to_js(
                doc_id, req_id, False, {"code": exc.code, "message": exc.message}
            )
        except Exception as exc:
            logger.exception("Unhandled error in JSB method %s", name)
            self._emit_event({"name": name, "id": req_id, "ok": False, "code": "REQUEST_FAILED"})
            self._dispatch_to_js(
                doc_id, req_id, False, {"code": "REQUEST_FAILED", "message": str(exc)}
            )

    @staticmethod
    def _redact_url(url: str) -> str:
        parsed = urllib.parse.urlsplit(url)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    # --- 1. getMetadata ---

    def _ensure_metadata(self) -> dict[str, str]:
        meta = self.backend.account_meta(timeout=3.0)
        with self._meta_lock:
            if meta.get("ok"):
                self._aid = str(meta.get("app_id") or meta.get("aid") or DEFAULT_AID)
                self._client_version = str(
                    meta.get("app_version") or meta.get("clientVersion") or DEFAULT_CLIENT_VERSION
                )
                if meta.get("device_id"):
                    self._device_id = str(meta["device_id"])
            self._meta_fetched = True
            return {
                "aid": self._aid,
                "clientVersion": self._client_version,
                "deviceId": self._device_id,
            }

    def jsb_get_metadata(self) -> dict[str, Any]:
        info = self._ensure_metadata()
        return {
            "aid": info["aid"],
            "productName": "豆包输入法",
            "productNameEn": "Doubao IME",
            "language": "zh-CN",
            "initWindowStyle": {"width": 700, "height": 420},
            "clientVersion": info["clientVersion"],
            "platform": "windows",
            "deviceId": info["deviceId"],
            "allowUserType": 1,
        }

    # --- 2. setModalStyle ---

    def _handle_set_modal_style(
        self, doc_id: str, req_id: str, params: dict[str, Any]
    ) -> None:
        style = params.get("style") if isinstance(params.get("style"), dict) else params
        width = _clamp_int(style.get("width"), 360, 1280, 680)
        height = _clamp_int(style.get("height"), 300, 960, 480)
        self._emit_event({"name": "setModalStyle", "id": req_id, "ok": True, "width": width, "height": height})
        if self._on_resize is not None:
            self._on_resize(width, height)
        self._dispatch_to_js(doc_id, req_id, True, {})

    # --- 3. signRequest ---

    def jsb_sign_request(self, params: dict[str, Any]) -> dict[str, Any]:
        url = str(params.get("url") or "")
        if url:
            self._signed_urls.add(self._redact_url(url))
        res = self.backend.account_sign(params, timeout=6.0)
        headers = res.get("headers") if res.get("ok") else None
        if not isinstance(headers, dict):
            headers = {}
        return {"headers": {str(k): str(v) for k, v in headers.items()}}

    # --- 4. request ---

    def _prepare_url(self, raw_url: str, extra_query: Any = None) -> str:
        url = (raw_url or "").strip()
        if not url:
            raise _JsbError("INVALID_ENDPOINT", "Missing request URL")
        if url.startswith("/"):
            url = "https://www.doubao.com" + url

        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise _JsbError("INVALID_ENDPOINT", f"Unsupported URL scheme: {parsed.scheme}")

        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        existing_keys = {k for k, _ in pairs}

        if isinstance(extra_query, dict):
            for k, v in extra_query.items():
                if v is not None and str(k) not in existing_keys:
                    pairs.append((str(k), str(v)))
                    existing_keys.add(str(k))

        if _is_doubao_api_host(parsed.hostname or ""):
            if not self._meta_fetched:
                self._ensure_metadata()
            with self._meta_lock:
                aid = self._aid
                did = self._device_id

            if "aid" not in existing_keys:
                pairs.append(("aid", aid))
                existing_keys.add("aid")
            if "device_platform" not in existing_keys:
                pairs.append(("device_platform", "windows"))
                existing_keys.add("device_platform")
            if did and "device_id" not in existing_keys:
                pairs.append(("device_id", did))
                existing_keys.add("device_id")

        new_query = urllib.parse.urlencode(pairs, doseq=True)
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment)
        )

    def jsb_request(self, params: dict[str, Any], _internal: bool = False) -> dict[str, Any]:
        # Ensure initial WebKit cookies have been imported at least once.
        self._initial_webkit_sync_done.wait(timeout=0.35)

        url = self._prepare_url(
            str(params.get("url") or ""),
            extra_query=params.get("query") or params.get("params"),
        )
        method = str(params.get("method") or "GET").upper()
        timeout_ms = params.get("timeout") or params.get("timeoutMs")
        timeout_sec = 20.0
        if timeout_ms is not None:
            try:
                tval = float(timeout_ms)
                timeout_sec = max(2.0, min(30.0, tval / 1000.0 if tval > 100 else tval))
            except (TypeError, ValueError):
                pass

        # Normalize headers (preserve original casing while deduplicating case-insensitively).
        raw_headers = params.get("headers") if isinstance(params.get("headers"), dict) else {}
        headers_lower_map: dict[str, tuple[str, str]] = {}
        for k, v in raw_headers.items():
            if v is not None:
                headers_lower_map[str(k).lower()] = (str(k), str(v))

        headers_lower_map.setdefault("user-agent", ("User-Agent", WEBVIEW2_USER_AGENT))
        headers_lower_map.setdefault("accept-encoding", ("Accept-Encoding", "gzip, deflate"))
        headers_lower_map.setdefault("accept-language", ("Accept-Language", "zh-CN,zh;q=0.9"))

        parsed = urllib.parse.urlsplit(url)
        is_doubao_host = _is_doubao_api_host(parsed.hostname or "")
        if is_doubao_host:
            headers_lower_map.setdefault("x-flow-env", ("x-flow-env", "doubao_ime"))
            headers_lower_map.setdefault("referer", ("Referer", "https://www.doubao.com/"))
            with self._token_lock:
                tok = self._x_tt_token
            if tok and "x-tt-token" not in headers_lower_map:
                headers_lower_map["x-tt-token"] = ("x-tt-token", tok)

            # Attach passport CSRF header if cookie exists and caller omitted it.
            if "x-tt-passport-csrf-token" not in headers_lower_map:
                csrf = self._collect_doubao_cookies_map().get("passport_csrf_token")
                if csrf:
                    headers_lower_map["x-tt-passport-csrf-token"] = (
                        "x-tt-passport-csrf-token",
                        csrf,
                    )

            # If caller didn't pre-sign via signRequest, try backend BDMS sign gracefully.
            has_bdms = any(
                k.startswith("x-tt-e-") or k.startswith("x-metasec")
                for k in headers_lower_map
            )
            if not _internal and not has_bdms and self._redact_url(url) not in self._signed_urls:
                sign_res = self.backend.account_sign(
                    {"url": url, "method": method}, timeout=2.5
                )
                if sign_res.get("ok") and isinstance(sign_res.get("headers"), dict):
                    for sk, sv in sign_res["headers"].items():
                        headers_lower_map.setdefault(str(sk).lower(), (str(sk), str(sv)))

        # Build Cookie header merging caller cookies + persistent CookieJar.
        jar_cookie_header = self._build_cookie_header_for_url(url)
        if jar_cookie_header:
            if "cookie" in headers_lower_map:
                # Merge with caller cookies taking precedence on conflicts.
                merged: dict[str, str] = {}
                for part in jar_cookie_header.split(";"):
                    if "=" in part:
                        ck, cv = part.strip().split("=", 1)
                        merged[ck.strip()] = cv.strip()
                for part in headers_lower_map["cookie"][1].split(";"):
                    if "=" in part:
                        ck, cv = part.strip().split("=", 1)
                        merged[ck.strip()] = cv.strip()
                headers_lower_map["cookie"] = (
                    "Cookie",
                    "; ".join(f"{k}={v}" for k, v in merged.items() if k),
                )
            else:
                headers_lower_map["cookie"] = ("Cookie", jar_cookie_header)

        # Prepare request body.
        body_bytes: bytes | None = None
        raw_body = params.get("body")
        if raw_body is None and "data" in params:
            raw_body = params.get("data")
        body_enc = str(params.get("bodyEncoding") or "utf8").lower()

        if raw_body is not None and method not in ("GET", "HEAD"):
            if isinstance(raw_body, (bytes, bytearray)):
                body_bytes = bytes(raw_body)
            elif isinstance(raw_body, str):
                if body_enc == "base64":
                    body_bytes = base64.b64decode(raw_body)
                else:
                    body_bytes = raw_body.encode("utf-8")
            elif isinstance(raw_body, (dict, list)):
                ctype = headers_lower_map.get("content-type", ("", ""))[1].lower()
                if "application/x-www-form-urlencoded" in ctype and isinstance(raw_body, dict):
                    body_bytes = urllib.parse.urlencode(raw_body, doseq=True).encode("utf-8")
                else:
                    body_bytes = json.dumps(raw_body, ensure_ascii=False).encode("utf-8")
                    headers_lower_map.setdefault(
                        "content-type", ("Content-Type", "application/json; charset=utf-8")
                    )

        req_headers = {orig_k: v for orig_k, v in headers_lower_map.values()}
        req = urllib.request.Request(url=url, data=body_bytes, headers=req_headers, method=method)

        captured_set_cookies: list[tuple[str, str]] = []
        captured_tokens: list[str] = []
        opener = urllib.request.build_opener(
            _CookieCapturingRedirectHandler(captured_set_cookies, captured_tokens)
        )

        status_code = 0
        final_url = url
        resp_headers_msg = None
        raw_resp_bytes = b""

        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                status_code = int(getattr(resp, "status", resp.getcode()))
                final_url = resp.geturl() or url
                resp_headers_msg = resp.headers
                raw_resp_bytes = resp.read()
        except urllib.error.HTTPError as err:
            status_code = int(err.code)
            final_url = err.geturl() or url
            resp_headers_msg = err.headers
            try:
                raw_resp_bytes = err.read()
            except Exception:
                raw_resp_bytes = b""
        except urllib.error.URLError as err:
            raise _JsbError("NETWORK_ERROR", f"Network request failed: {err.reason}") from err
        except TimeoutError as err:
            raise _JsbError("TIMEOUT", "HTTP request timed out") from err
        except OSError as err:
            raise _JsbError("NETWORK_ERROR", str(err)) from err

        # Extract response headers, Set-Cookie, and x-tt-token.
        resp_headers: dict[str, str] = {}
        content_encoding = ""
        content_type = ""
        if resp_headers_msg is not None:
            for sc in resp_headers_msg.get_all("Set-Cookie") or []:
                captured_set_cookies.append((final_url, sc))

            for k, v in resp_headers_msg.items():
                lk = k.lower()
                if lk == "x-tt-token" and v:
                    captured_tokens.append(v)
                if lk == "content-encoding":
                    content_encoding = v.lower().strip()
                if lk == "content-type":
                    content_type = v.lower().strip()
                if lk in resp_headers:
                    sep = "\n" if lk == "set-cookie" else ", "
                    resp_headers[lk] = resp_headers[lk] + sep + v
                else:
                    resp_headers[lk] = v

        # Decompress gzip/deflate body transparently.
        if raw_resp_bytes and content_encoding:
            try:
                if "gzip" in content_encoding:
                    raw_resp_bytes = gzip.decompress(raw_resp_bytes)
                    resp_headers.pop("content-encoding", None)
                elif "deflate" in content_encoding:
                    try:
                        raw_resp_bytes = zlib.decompress(raw_resp_bytes)
                    except zlib.error:
                        raw_resp_bytes = zlib.decompress(raw_resp_bytes, -zlib.MAX_WBITS)
                    resp_headers.pop("content-encoding", None)
            except Exception as exc:
                logger.debug("Decompression failed (%s): %s", content_encoding, exc)

        # Persist captured x-tt-token & cookies.
        if captured_tokens:
            with self._token_lock:
                self._x_tt_token = captured_tokens[-1]

        new_cookies = (
            self._inject_set_cookies_into_jar_and_webkit(captured_set_cookies)
            if captured_set_cookies
            else {}
        )

        # Encode response body as utf8 (text/JSON) or base64 (binary).
        is_binary_ct = any(
            content_type.startswith(p)
            for p in ("image/", "audio/", "video/", "application/octet-stream", "font/")
        )
        body_encoding = "utf8"
        if is_binary_ct:
            body_str = base64.b64encode(raw_resp_bytes).decode("ascii")
            body_encoding = "base64"
        else:
            try:
                body_str = raw_resp_bytes.decode("utf-8")
            except UnicodeDecodeError:
                body_str = base64.b64encode(raw_resp_bytes).decode("ascii")
                body_encoding = "base64"

        # Official Passport login / logout lifecycle hook.
        if not _internal and body_encoding == "utf8":
            try:
                self.handle_passport_post_response(
                    url=final_url,
                    status=status_code,
                    resp_headers=resp_headers,
                    body_text=body_str,
                    new_cookies=new_cookies,
                )
            except Exception as exc:
                logger.debug("Passport post-response hook error: %s", exc)

        return {
            "url": final_url,
            "status": status_code,
            "ok": 200 <= status_code < 300,
            "headers": resp_headers,
            "body": body_str,
            "bodyEncoding": body_encoding,
        }

    # --- Official Passport Account Commit & Logout Flow ---

    @staticmethod
    def _extract_passport_user(data_obj: dict[str, Any]) -> tuple[str, str]:
        """Extract (user_id, screen_name) from ByteDance Passport JSON payload."""
        candidates = [data_obj]
        inner = data_obj.get("data")
        if isinstance(inner, dict):
            candidates.insert(0, inner)
            user_sub = inner.get("user_info") or inner.get("user")
            if isinstance(user_sub, dict):
                candidates.insert(0, user_sub)

        uid = ""
        name = ""
        for obj in candidates:
            for key in ("user_id_str", "user_id", "uid_str", "uid"):
                val = obj.get(key)
                if val is not None and str(val).strip() not in ("", "0", "None"):
                    uid = str(val).strip()
                    break
            if uid:
                break

        for obj in candidates:
            for key in ("screen_name", "name", "username", "nickname"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    name = val.strip()
                    break
            if name:
                break

        return uid, name

    def handle_passport_post_response(
        self,
        url: str,
        status: int,
        resp_headers: dict[str, str],
        body_text: str,
        new_cookies: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Inspect Passport responses for official login commit or logout revoke."""
        if not (200 <= status < 300):
            return None

        parsed = urllib.parse.urlsplit(url)
        path = (parsed.path or "").lower()
        if "/passport/" not in path and "/flow-account/" not in path:
            return None

        try:
            doc = json.loads(body_text) if body_text else {}
        except json.JSONDecodeError:
            return None
        if not isinstance(doc, dict):
            return None

        # 1. Logout detection (/passport/web/logout/ etc.).
        if "/logout" in path:
            msg = str(doc.get("message") or "").lower()
            err_code = doc.get("error_code", doc.get("code", 0))
            if msg == "success" or err_code == 0:
                cur_st = self.backend.account_store({"abi": 1, "op": "read"})
                gen = ""
                if isinstance(cur_st.get("response"), dict):
                    gen = str(cur_st["response"].get("generation") or "")
                revoke_res = self.backend.account_store(
                    {"abi": 1, "op": "revoke", "generation": gen}
                )
                self._clear_doubao_auth_cookies()
                self._notify_banner("已退出豆包账号登录", "info")
                self._emit_event({"name": "__account_revoke", "ok": bool(revoke_res.get("ok"))})
                return {"action": "revoke", "result": revoke_res}
            return None

        # 2. Check Passport response success indicator.
        msg = str(doc.get("message") or "").lower()
        err_code = doc.get("error_code", doc.get("code"))
        is_success = (msg == "success") or (err_code == 0)
        if not is_success:
            return None

        new_cookies = new_cookies or {}
        all_cookies = self._collect_doubao_cookies_map()
        all_cookies.update(new_cookies)

        with self._token_lock:
            if resp_headers.get("x-tt-token"):
                self._x_tt_token = resp_headers["x-tt-token"]
            token = self._x_tt_token

        session_val = (
            all_cookies.get("sessionid")
            or all_cookies.get("sessionid_ss")
            or all_cookies.get("sid_tt")
            or ""
        )
        got_fresh_auth = bool(
            new_cookies.get("sessionid")
            or new_cookies.get("sessionid_ss")
            or new_cookies.get("sid_tt")
            or resp_headers.get("x-tt-token")
        )
        has_auth = bool(session_val or token)
        if not has_auth:
            return None

        user_id, screen_name = self._extract_passport_user(doc)

        # If we received fresh session cookies / token without user_id, query official account/info/v2.
        if not user_id and got_fresh_auth and "/passport/account/info/" not in path:
            try:
                info_resp = self.jsb_request(
                    {"url": ACCOUNT_INFO_URL, "method": "GET"}, _internal=True
                )
                if info_resp.get("ok") and info_resp.get("bodyEncoding") == "utf8":
                    info_doc = json.loads(info_resp.get("body") or "{}")
                    if isinstance(info_doc, dict):
                        user_id, fetched_name = self._extract_passport_user(info_doc)
                        if fetched_name and not screen_name:
                            screen_name = fetched_name
                    # Refresh cookies/token after info call.
                    all_cookies = self._collect_doubao_cookies_map()
                    with self._token_lock:
                        token = self._x_tt_token
                    session_val = (
                        all_cookies.get("sessionid")
                        or all_cookies.get("sessionid_ss")
                        or all_cookies.get("sid_tt")
                        or ""
                    )
            except Exception as exc:
                logger.debug("Fallback /passport/account/info/v2/ lookup failed: %s", exc)

        if not user_id:
            return None

        dedup_key = (user_id, session_val or token)
        with self._token_lock:
            if self._last_committed_key == dedup_key:
                return None

        # 3. Official account_store read -> commit(exact CAS revision string) -> manual_sync -> get_status.
        read_res = self.backend.account_store({"abi": 1, "op": "read"})
        cur_rev = "missing:missing"
        if isinstance(read_res.get("response"), dict) and read_res["response"].get("revision") is not None:
            cur_rev = str(read_res["response"]["revision"])
        elif read_res.get("revision") is not None:
            cur_rev = str(read_res["revision"])

        # Official NativeRuntime AccountSession::Validate requires EXACTLY these 4 cookies!
        required_cookie_names = (
            "sessionid",
            "sessionid_ss",
            "passport_csrf_token",
            "passport_csrf_token_default",
        )
        sid_fallback = all_cookies.get("sessionid") or all_cookies.get("sessionid_ss") or all_cookies.get("sid_tt") or ""
        csrf_fallback = all_cookies.get("passport_csrf_token") or all_cookies.get("passport_csrf_token_default") or ""
        cookies_map = {
            "sessionid": str(all_cookies.get("sessionid") or sid_fallback),
            "sessionid_ss": str(all_cookies.get("sessionid_ss") or sid_fallback),
            "passport_csrf_token": str(all_cookies.get("passport_csrf_token") or csrf_fallback),
            "passport_csrf_token_default": str(all_cookies.get("passport_csrf_token_default") or csrf_fallback),
        }
        if not all(cookies_map.get(k) for k in required_cookie_names):
            logger.warning("Incomplete required auth cookies for account_store commit")
            return None
        commit_req: dict[str, Any] = {
            "abi": 1,
            "op": "commit",
            "revision": cur_rev,
            "user_id": str(user_id),
            "cookies": cookies_map,
            "initial_token": token or "",
        }
        commit_res = self.backend.account_store(commit_req)
        with self._token_lock:
            if commit_res.get("ok"):
                self._last_committed_key = dedup_key

        self._emit_event(
            {
                "name": "__account_commit",
                "user_id": str(user_id),
                "revision": cur_rev,
                "cookie_count": len(cookies_map),
                "ok": bool(commit_res.get("ok")),
            }
        )

        label = f"（{screen_name}）" if screen_name else ""
        self._notify_banner(f"登录成功{label}，正在同步豆包词库...", "success")

        sync_res = self.backend.manual_sync()
        status_res = self.backend.get_status()

        if sync_res.get("ok"):
            self._notify_banner(f"登录成功{label}，豆包词库同步完成", "success")
        elif commit_res.get("offline"):
            self._notify_banner(f"登录成功{label}（后端未运行，启动后自动同步）", "warning")
        else:
            self._notify_banner(f"登录成功{label}，账号已保存至豆包服务", "success")

        return {
            "action": "commit",
            "user_id": str(user_id),
            "revision": cur_rev,
            "commit_res": commit_res,
            "sync_res": sync_res,
            "status_res": status_res,
        }

    def _try_commit_from_cookies(self) -> dict[str, Any] | None:
        """Query /passport/account/info/v2/ using current WebKit cookies and commit to DPAPI store."""
        if self._closed:
            return None
        all_cookies = self._collect_doubao_cookies_map()
        session_val = (
            all_cookies.get("sessionid")
            or all_cookies.get("sessionid_ss")
            or all_cookies.get("sid_tt")
            or ""
        )
        if not session_val:
            return None
        with self._token_lock:
            if self._last_committed_key and self._last_committed_key[1] == session_val:
                return None
        try:
            info_resp = self.jsb_request(
                {"url": ACCOUNT_INFO_URL, "method": "GET"}, _internal=True
            )
            if info_resp.get("ok") and info_resp.get("bodyEncoding") == "utf8":
                return self.handle_passport_post_response(
                    url=info_resp.get("url") or ACCOUNT_INFO_URL,
                    status=int(info_resp.get("status", 200)),
                    resp_headers=info_resp.get("headers") or {},
                    body_text=str(info_resp.get("body") or ""),
                    new_cookies=all_cookies,
                )
        except Exception as exc:
            logger.debug("_try_commit_from_cookies failed: %s", exc)
        return None

    # --- 5. openUrlInBrowser ---

    def _handle_open_url_in_browser(
        self, doc_id: str, req_id: str, params: dict[str, Any]
    ) -> None:
        url = str(params.get("url") or "").strip()
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            self._emit_event({"name": "openUrlInBrowser", "id": req_id, "ok": False})
            self._dispatch_to_js(
                doc_id,
                req_id,
                False,
                {"code": "INVALID_ENDPOINT", "message": "Only http/https URLs are permitted"},
            )
            return

        try:
            subprocess.Popen(
                ["xdg-open", url],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            self._emit_event({"name": "openUrlInBrowser", "id": req_id, "ok": False})
            self._dispatch_to_js(
                doc_id,
                req_id,
                False,
                {"code": "OPEN_FAILED", "message": str(exc)},
            )
            return

        self._emit_event({"name": "openUrlInBrowser", "id": req_id, "ok": True})
        self._dispatch_to_js(doc_id, req_id, True, {})

    # --- 6. closeModal ---

    def _handle_close_modal(
        self, doc_id: str, req_id: str, params: dict[str, Any] | None = None
    ) -> None:
        refresh = bool((params or {}).get("refresh", False))
        self._emit_event({"name": "closeModal", "id": req_id, "ok": True, "refresh": refresh})

        def _proceed_close() -> None:
            self._dispatch_to_js(doc_id, req_id, True, {}, close=True)
            if self._close_timer_id is not None:
                try:
                    GLib.source_remove(self._close_timer_id)
                except Exception:
                    pass

            def _timeout_close() -> bool:
                self._close_timer_id = None
                self._finish_close()
                return False

            self._close_timer_id = GLib.timeout_add(500, _timeout_close)

        if refresh and self.cookie_manager is not None:
            # Official page signals login completion with closeModal({refresh: true});
            # ensure WebKit cookies are pulled and committed to DPAPI store before closing.
            self._notify_banner("登录成功，正在保存账号并同步豆包词库...", "success")
            self.sync_from_webkit_cookies()

            def _commit_then_close() -> None:
                time.sleep(0.25)
                self._try_commit_from_cookies()
                GLib.idle_add(lambda: (_proceed_close(), False)[1])

            self._executor.submit(_commit_then_close)
            return

        _proceed_close()

    def _finish_close(self) -> None:
        if self._close_timer_id is not None:
            try:
                GLib.source_remove(self._close_timer_id)
            except Exception:
                pass
            self._close_timer_id = None
        if self._on_close is not None:
            GLib.idle_add(lambda: (self._on_close(), False)[1])


class _JsbError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


BANNER_CSS = """
.doubao-status-banner {
    padding: 8px 14px;
    border-radius: 10px;
    margin: 10px 14px;
    font-weight: 600;
    font-size: 13px;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.18);
}
.doubao-status-banner.info {
    background-color: rgba(33, 98, 224, 0.94);
    color: #ffffff;
}
.doubao-status-banner.success {
    background-color: rgba(20, 148, 86, 0.95);
    color: #ffffff;
}
.doubao-status-banner.warning {
    background-color: rgba(196, 122, 16, 0.95);
    color: #ffffff;
}
"""


class DoubaoLoginWindow(Gtk.ApplicationWindow):
    """GTK4 + WebKitGTK 6.0 window hosting official Doubao login/account pages."""

    def __init__(
        self,
        app: Gtk.Application,
        backend: BackendClient,
        account_mode: bool = False,
        profile_dir: pathlib.Path | None = None,
        debug_console: bool = False,
        on_jsb_event: Callable[[dict[str, Any]], None] | None = None,
        on_load_changed: Callable[[WebKit.WebView, WebKit.LoadEvent], None] | None = None,
        on_load_failed: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(application=app)
        self.backend = backend
        self.account_mode = account_mode
        self.profile_dir = ensure_secure_dir(
            profile_dir or default_webkit_profile_dir(), 0o700
        )
        self._external_load_changed = on_load_changed
        self._external_load_failed = on_load_failed
        self._banner_timer_id: int | None = None

        self.set_title("豆包账号管理" if account_mode else "登录豆包账号")
        self.set_default_size(680, 480)
        self.set_resizable(True)

        self._install_css()
        self._setup_keyboard_shortcuts()

        # Persistent WebKitGTK 6.0 NetworkSession with 0700 profile dir.
        data_dir = ensure_secure_dir(self.profile_dir / "data", 0o700)
        cache_dir = ensure_secure_dir(self.profile_dir / "cache", 0o700)
        self.network_session = WebKit.NetworkSession.new(str(data_dir), str(cache_dir))

        self.cookie_manager = self.network_session.get_cookie_manager()
        cookie_db = self.profile_dir / "cookies.sqlite"
        self.cookie_manager.set_persistent_storage(
            str(cookie_db), WebKit.CookiePersistentStorage.SQLITE
        )
        self.cookie_manager.set_accept_policy(WebKit.CookieAcceptPolicy.ALWAYS)

        # UserContentManager + injected shim + verbatim AccountPageBridge.js.
        self.ucm = WebKit.UserContentManager()
        injected_source = build_injected_bridge_script(DEFAULT_AID)
        user_script = WebKit.UserScript.new(
            injected_source,
            WebKit.UserContentInjectedFrames.TOP_FRAME,
            WebKit.UserScriptInjectionTime.START,
            None,
            None,
        )
        self.ucm.add_script(user_script)
        ok_reg = self.ucm.register_script_message_handler("flowAccount", None)
        if not ok_reg:
            logger.warning("Failed to register flowAccount script message handler")
        self.ucm.connect("script-message-received::flowAccount", self._on_script_message)

        # WebKit.Settings matching WebView2 109.0.1518.78 + clean Linux CJK defaults.
        settings = WebKit.Settings()
        settings.set_enable_javascript(True)
        settings.set_enable_html5_local_storage(True)
        settings.set_enable_html5_database(True)
        settings.set_enable_smooth_scrolling(True)
        settings.set_auto_load_images(True)
        settings.set_enable_webgl(True)
        settings.set_enable_2d_canvas_acceleration(True)
        settings.set_javascript_can_open_windows_automatically(False)
        settings.set_user_agent(WEBVIEW2_USER_AGENT)
        settings.set_default_font_family("Noto Sans CJK SC")
        settings.set_sans_serif_font_family("Noto Sans CJK SC")
        settings.set_enable_write_console_messages_to_stdout(bool(debug_console))

        self.webview = WebKit.WebView(
            network_session=self.network_session,
            user_content_manager=self.ucm,
            settings=settings,
        )
        self.webview.set_hexpand(True)
        self.webview.set_vexpand(True)

        self.bridge = FlowAccountBridge(
            backend=self.backend,
            profile_dir=self.profile_dir,
            webview=self.webview,
            cookie_manager=self.cookie_manager,
            on_resize=self._resize_modal,
            on_close=self.close,
            on_banner=self.show_banner,
            on_jsb_event=on_jsb_event,
        )

        # Keep Python CookieJar synced whenever WebKit updates cookies.
        self.cookie_manager.connect("changed", lambda _cm: self.bridge.sync_from_webkit_cookies())
        self.bridge.sync_from_webkit_cookies()

        # Connect WebView lifecycle signals.
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("load-failed", self._on_load_failed)
        self.webview.connect("create", self._on_create_new_window)

        # Overlay layout: WebView + floating non-intrusive status banner at bottom.
        overlay = Gtk.Overlay()
        overlay.set_child(self.webview)

        self._banner_revealer = Gtk.Revealer()
        self._banner_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self._banner_revealer.set_halign(Gtk.Align.CENTER)
        self._banner_revealer.set_valign(Gtk.Align.END)
        self._banner_revealer.set_can_target(False)

        self._banner_label = Gtk.Label(label="")
        self._banner_label.add_css_class("doubao-status-banner")
        self._banner_label.add_css_class("info")
        self._banner_revealer.set_child(self._banner_label)
        overlay.add_overlay(self._banner_revealer)

        self.set_child(overlay)
        self.connect("close-request", self._on_close_request)

        # Load target official Doubao URL.
        self.load_mode(account_mode)

    def _install_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(BANNER_CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _setup_keyboard_shortcuts(self) -> None:
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    def _on_key_pressed(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Gdk.ModifierType
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def load_mode(self, account_mode: bool) -> None:
        self.account_mode = account_mode
        self.set_title("豆包账号管理" if account_mode else "登录豆包账号")
        target = ACCOUNT_URL if account_mode else LOGIN_URL
        self.webview.load_uri(target)

    def _resize_modal(self, width: int, height: int) -> None:
        def _do() -> bool:
            if not self.is_maximized():
                self.set_default_size(width, height)
            return False

        GLib.idle_add(_do)

    def show_banner(self, text: str, style: str = "info", duration_ms: int = 4500) -> None:
        for cls in ("info", "success", "warning"):
            self._banner_label.remove_css_class(cls)
        self._banner_label.add_css_class(style if style in ("info", "success", "warning") else "info")
        self._banner_label.set_text(text)
        self._banner_revealer.set_reveal_child(True)

        if self._banner_timer_id is not None:
            try:
                GLib.source_remove(self._banner_timer_id)
            except Exception:
                pass
            self._banner_timer_id = None

        if duration_ms > 0:
            def _hide() -> bool:
                self._banner_timer_id = None
                self._banner_revealer.set_reveal_child(False)
                return False

            self._banner_timer_id = GLib.timeout_add(duration_ms, _hide)

    def _on_script_message(self, _ucm: WebKit.UserContentManager, jsc_val: Any) -> None:
        try:
            if jsc_val.is_string():
                raw = jsc_val.to_string()
            else:
                raw = jsc_val.to_json(0)
            msg = json.loads(raw) if raw else {}
        except Exception as exc:
            logger.debug("Failed to decode script message: %s", exc)
            return
        self.bridge.handle_script_message(msg)

    def _on_load_changed(self, webview: WebKit.WebView, load_event: WebKit.LoadEvent) -> None:
        if load_event == WebKit.LoadEvent.FINISHED:
            self.bridge.sync_from_webkit_cookies()
        if self._external_load_changed is not None:
            try:
                self._external_load_changed(webview, load_event)
            except Exception:
                pass

    def _on_load_failed(
        self, _webview: WebKit.WebView, _load_event: WebKit.LoadEvent, uri: str, error: GLib.Error
    ) -> bool:
        msg = error.message if error else "Unknown load error"
        logger.warning("WebView load failed for %s: %s", uri, msg)
        self.show_banner(f"页面加载失败：{msg}", "warning", duration_ms=6000)
        if self._external_load_failed is not None:
            try:
                self._external_load_failed(uri, msg)
            except Exception:
                pass
        return False

    def _on_create_new_window(
        self, _webview: WebKit.WebView, navigation_action: WebKit.NavigationAction
    ) -> None:
        req = navigation_action.get_request()
        uri = req.get_uri() if req else ""
        parsed = urllib.parse.urlsplit(uri)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            try:
                subprocess.Popen(
                    ["xdg-open", uri],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass
        return None

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        if self._banner_timer_id is not None:
            try:
                GLib.source_remove(self._banner_timer_id)
            except Exception:
                pass
            self._banner_timer_id = None
        self.bridge.shutdown()
        return False


class DoubaoLoginApp(Gtk.Application):
    """Single-instance GTK4 application for Doubao account login & management."""

    def __init__(
        self,
        backend_sock: str | None = None,
        account_mode: bool = False,
        profile_dir: pathlib.Path | None = None,
        debug_console: bool = False,
        single_instance: bool = True,
        on_jsb_event: Callable[[dict[str, Any]], None] | None = None,
        on_load_changed: Callable[[WebKit.WebView, WebKit.LoadEvent], None] | None = None,
        on_load_failed: Callable[[str, str], None] | None = None,
    ) -> None:
        use_unique = single_instance and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        flags = (
            Gio.ApplicationFlags.HANDLES_COMMAND_LINE
            if use_unique
            else Gio.ApplicationFlags.NON_UNIQUE
        )
        super().__init__(
            application_id="org.fcitx.Fcitx5.DoubaoLogin",
            flags=flags,
        )
        self.backend_sock = backend_sock or default_backend_sock_path()
        self.account_mode = account_mode
        self.profile_dir = profile_dir
        self.debug_console = debug_console
        self._on_jsb_event = on_jsb_event
        self._on_load_changed = on_load_changed
        self._on_load_failed = on_load_failed

        self.backend = BackendClient(socket_path=self.backend_sock, client_name="doubao-login")
        self.window: DoubaoLoginWindow | None = None

    def _ensure_window(self, account_mode: bool | None = None) -> DoubaoLoginWindow:
        target_mode = self.account_mode if account_mode is None else account_mode
        if self.window is None:
            self.window = DoubaoLoginWindow(
                app=self,
                backend=self.backend,
                account_mode=target_mode,
                profile_dir=self.profile_dir,
                debug_console=self.debug_console,
                on_jsb_event=self._on_jsb_event,
                on_load_changed=self._on_load_changed,
                on_load_failed=self._on_load_failed,
            )
            self.window.connect("destroy", self._on_window_destroy)
        elif account_mode is not None and self.window.account_mode != account_mode:
            self.window.load_mode(account_mode)
        self.window.present()
        return self.window

    def _on_window_destroy(self, _win: Gtk.Widget) -> None:
        self.window = None

    def do_activate(self) -> None:
        self._ensure_window()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        argv = command_line.get_arguments()[1:]
        want_account = "--account" in argv
        want_login = "--login" in argv
        if want_account:
            self._ensure_window(account_mode=True)
        elif want_login:
            self._ensure_window(account_mode=False)
        else:
            self._ensure_window()
        return 0

    def do_shutdown(self) -> None:
        try:
            self.backend.close()
        finally:
            Gtk.Application.do_shutdown(self)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Official Doubao Account Login & Management UI (GTK4 + WebKitGTK 6.0)"
    )
    parser.add_argument(
        "--account",
        action="store_true",
        help="Open account management page instead of login page",
    )
    parser.add_argument(
        "--backend-sock",
        default=None,
        help="Path to backend.sock (default: $XDG_RUNTIME_DIR/fcitx5-doubao/backend.sock)",
    )
    parser.add_argument(
        "--profile-dir",
        default=None,
        help="Override persistent WebKit profile directory",
    )
    parser.add_argument(
        "--debug-console",
        action="store_true",
        help="Forward WebView JS console messages to stdout",
    )
    parser.add_argument(
        "--no-single-instance",
        action="store_true",
        help="Allow launching multiple independent instances (useful for tests)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = build_arg_parser().parse_args(argv)
    profile = pathlib.Path(args.profile_dir) if args.profile_dir else None
    app = DoubaoLoginApp(
        backend_sock=args.backend_sock,
        account_mode=bool(args.account),
        profile_dir=profile,
        debug_console=bool(args.debug_console),
        single_instance=not bool(args.no_single_instance),
    )
    # Pass only recognized command-line mode flags to Gio.Application.run when unique.
    gio_argv = [sys.argv[0]]
    if args.account:
        gio_argv.append("--account")
    else:
        gio_argv.append("--login")
    return app.run(gio_argv if not args.no_single_instance else None)


if __name__ == "__main__":
    raise SystemExit(main())
