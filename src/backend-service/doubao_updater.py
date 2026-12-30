#!/usr/bin/env python3
"""
Dual-Track Version Checker, Core Provisioner & Self-Updater for fcitx5-doubao.

Track A — Open-Source Adapter Layer (fcitx5-doubao):
  - Checks GitHub Releases API (`/repos/<owner>/<repo>/releases/latest`)
  - Detects install method (`deb`, `git`, or `user`)
  - One-click update preserving `~/.local/share/fcitx5-doubao/wineprefix` & user data:
      * `git`: git pull --ff-only + scripts/install.sh --no-extract
      * `deb`: downloads matching `.deb` asset + SHA-256 check + pkexec apt-get install
      * `user`: downloads `-src.tar.gz` + prebuilt `doubao-wine-bridge.exe` + scripts/install.sh --no-extract

Track B — Official Doubao Windows Core (ImeService.exe):
  - Checks ByteDance's official public download API (`shurufa.doubao.com/api/v1/app/download_url?platform=windows`)
  - Loads compatibility matrix (`compat.json`, fetched from GitHub with local fallback)
  - Supports First-Run Setup & Core Upgrade from either official online download or local `.exe`
  - Pure-Python PE32/PE32+ Export Directory ABI verifier checks required C symbols BEFORE activating
  - Retains multiple versions under `Program Files/DoubaoIME/versions/v*` for 1-second lossless rollback
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

LOG = logging.getLogger("doubao-updater")

DEFAULT_GITHUB_REPO = "yangmoulalala/fcitx5-doubao"
OFFICIAL_DOWNLOAD_API = "https://shurufa.doubao.com/api/v1/app/download_url?platform=windows"
OFFICIAL_DOWNLOAD_PAGE = "https://shurufa.doubao.com/pc"

FALLBACK_REQUIRED_EXPORTS: dict[str, list[str]] = {
    "doubaoime-rpc-new.dll": [
        "CreateRpcClient",
        "DestroyRpcClient",
        "RpcPipe_EnsureServerRunning",
        "RpcPipe_FocusIn",
        "RpcPipe_FocusInEx",
        "RpcPipe_FocusOut",
        "RpcPipe_DeActivate",
        "RpcPipe_KeyDown",
        "RpcPipe_KeyUp",
        "RpcPipe_SetUIElementShowState",
        "RpcPipe_GetInputState",
        "RpcPipe_GetCommitTextUtf8",
        "RpcPipe_GetCompTextUtf8",
        "RpcPipe_GetCandidateListUtf8",
        "RpcPipe_SimpleMessage",
        "RpcPipe_SimpleMessageEx",
        "RpcPipe_PeekVoiceCommitUtf8",
        "RpcPipe_AckVoiceCommit",
    ],
    "DoubaoIme.Settings.NativeRuntime.dll": [
        "account_store_open",
        "account_store_execute",
        "account_store_close",
        "settings_runtime_init_applog",
        "settings_runtime_try_get_device_id",
        "settings_runtime_get_device_id",
        "settings_runtime_get_account_config",
        "settings_runtime_bdms_status",
    ],
}


def _parse_semver(ver: str) -> tuple[int, ...]:
    cleaned = ver.strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)[:4]]
    return tuple(nums) if nums else (0,)


def _find_repo_dir() -> pathlib.Path | None:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent.parent,
        pathlib.Path.home() / "fcitx5-doubao",
        pathlib.Path.home() / ".gemini/antigravity/scratch/fcitx5-doubao",
    ]
    for p in candidates:
        if (p / "CMakeLists.txt").is_file() and (p / "scripts/install.sh").is_file():
            return p
    return None


def _detect_install_mode(repo_dir: pathlib.Path | None) -> str:
    here = str(pathlib.Path(__file__).resolve())
    if here.startswith("/usr/"):
        return "deb"
    if repo_dir and (repo_dir / ".git").exists():
        return "git"
    return "user"


def _read_version(repo_dir: pathlib.Path | None) -> str:
    candidates = [
        pathlib.Path(__file__).resolve().parent / "VERSION",
        pathlib.Path("/usr/share/fcitx5-doubao/VERSION"),
        pathlib.Path.home() / ".local/share/fcitx5-doubao/app/backend-service/VERSION",
    ]
    if repo_dir is not None:
        candidates.append(repo_dir / "VERSION")
    for p in candidates:
        if p.is_file():
            txt = p.read_text(encoding="utf-8", errors="ignore").strip()
            if txt:
                return txt
    return "1.1.0"


def _find_extractor_script(repo_dir: pathlib.Path | None) -> pathlib.Path | None:
    candidates = [
        pathlib.Path.home() / ".local/share/fcitx5-doubao/scripts/extract_doubao_installer.py",
        pathlib.Path("/usr/share/fcitx5-doubao/scripts/extract_doubao_installer.py"),
    ]
    if repo_dir is not None:
        candidates.append(repo_dir / "scripts/extract_doubao_installer.py")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _find_callfilter_so(repo_dir: pathlib.Path | None) -> pathlib.Path | None:
    candidates = [
        pathlib.Path.home() / ".local/share/fcitx5-doubao/bin/callfilter.so",
        pathlib.Path("/usr/share/fcitx5-doubao/bin/callfilter.so"),
    ]
    if repo_dir is not None:
        candidates.append(repo_dir / "build/callfilter.so")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _detect_git_info(repo_dir: pathlib.Path | None) -> dict[str, str]:
    info = {"commit": "", "branch": "", "remote_url": "", "github_repo": ""}
    if not repo_dir or not (repo_dir / ".git").exists():
        return info
    git = shutil.which("git")
    if not git:
        return info

    def _run(args: list[str]) -> str:
        try:
            r = subprocess.run(
                [git, "-C", str(repo_dir), *args],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except OSError:
            return ""

    info["commit"] = _run(["rev-parse", "--short", "HEAD"])
    info["branch"] = _run(["rev-parse", "--abbrev-ref", "HEAD"])
    remote = _run(["remote", "get-url", "origin"])
    info["remote_url"] = remote
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", remote)
    if m:
        info["github_repo"] = m.group(1)
    return info


def read_pe_exports(dll_path: pathlib.Path) -> set[str]:
    """Pure-Python PE32/PE32+ Export Directory symbol reader (zero external deps)."""
    if not dll_path.is_file():
        return set()
    try:
        data = dll_path.read_bytes()
        if len(data) < 0x40 or data[:2] != b"MZ":
            return set()
        pe_off = struct.unpack_from("<I", data, 0x3C)[0]
        if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
            return set()
        num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
        opt_sz = struct.unpack_from("<H", data, pe_off + 20)[0]
        magic = struct.unpack_from("<H", data, pe_off + 24)[0]
        dd_off = pe_off + 24 + (112 if magic == 0x20B else 96)
        if dd_off + 8 > len(data):
            return set()
        exp_rva, _exp_sz = struct.unpack_from("<II", data, dd_off)
        if not exp_rva:
            return set()

        sec_off = pe_off + 24 + opt_sz
        sections: list[tuple[int, int, int]] = []
        for i in range(num_sec):
            o = sec_off + i * 40
            if o + 40 > len(data):
                break
            vsz, va, rsz, ra = struct.unpack_from("<IIII", data, o + 8)
            sections.append((va, max(vsz, rsz), ra))

        def rva2off(rva: int) -> int | None:
            for va, sz, ra in sections:
                if va <= rva < va + sz:
                    return ra + (rva - va)
            return None

        eo = rva2off(exp_rva)
        if eo is None or eo + 36 > len(data):
            return set()
        num_names = struct.unpack_from("<I", data, eo + 24)[0]
        names_rva = struct.unpack_from("<I", data, eo + 32)[0]
        no = rva2off(names_rva)
        if no is None:
            return set()

        exports: set[str] = set()
        for i in range(min(num_names, 65536)):
            if no + (i + 1) * 4 > len(data):
                break
            nrva = struct.unpack_from("<I", data, no + i * 4)[0]
            off = rva2off(nrva)
            if off is not None and off < len(data):
                end = data.find(b"\x00", off)
                if end != -1:
                    exports.add(data[off:end].decode("ascii", "ignore"))
        return exports
    except Exception as exc:
        LOG.warning("Failed to parse PE exports for %s: %s", dll_path, exc)
        return set()


def verify_core_abi(
    version_dir: pathlib.Path,
    required_exports: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Verify ImeService.exe and required C ABI exports in a Doubao core version directory."""
    req_map = required_exports or FALLBACK_REQUIRED_EXPORTS
    if not (version_dir / "ImeService.exe").is_file():
        return {
            "ok": False,
            "checked": 0,
            "total": sum(len(v) for v in req_map.values()),
            "missing": ["ImeService.exe"],
            "summary": "缺少 ImeService.exe",
        }

    total = 0
    matched = 0
    missing: list[str] = []
    for dll_name, syms in req_map.items():
        total += len(syms)
        dll_path = version_dir / dll_name
        if not dll_path.is_file():
            missing.append(f"{dll_name} (文件缺失)")
            continue
        exports = read_pe_exports(dll_path)
        for sym in syms:
            if sym in exports:
                matched += 1
            else:
                missing.append(f"{dll_name}:{sym}")

    ok = len(missing) == 0
    return {
        "ok": ok,
        "checked": matched,
        "total": total,
        "missing": missing[:12],
        "summary": (
            f"接口自检通过 ({matched}/{total})"
            if ok
            else f"发现 {len(missing)} 个不兼容导出符号"
        ),
    }


def _dir_size_mb(path: pathlib.Path) -> float:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
    except OSError:
        pass
    return round(total / (1024 * 1024), 1)


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(262144)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class DoubaoUpdater:
    def __init__(self, config_path: pathlib.Path, wineprefix: pathlib.Path) -> None:
        self.config_path = config_path
        self.data_dir = config_path.parent
        self.wineprefix = wineprefix
        self.active_core_path = self.data_dir / "active_core_version.json"
        self.compat_cache_path = self.data_dir / "compat_cache.json"
        self.downloads_dir = self.data_dir / "downloads"
        self.repo_dir = _find_repo_dir()
        self.install_mode = _detect_install_mode(self.repo_dir)

        self.config: dict[str, Any] = {
            "github_repo": DEFAULT_GITHUB_REPO,
            "auto_check": True,
            "last_check_ts": 0,
            "last_result": None,
            "last_core_check": None,
        }
        self._load()

        # Live core install/upgrade progress (polled by UI)
        self._core_lock = threading.Lock()
        self._core_job: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "percent": 0,
            "message": "",
            "ok": True,
            "installed_version": "",
            "abi": None,
        }

    def _load(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        git_info = _detect_git_info(self.repo_dir)
        if self.config_path.is_file():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.config.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        if git_info.get("github_repo") and self.config.get("github_repo") == DEFAULT_GITHUB_REPO:
            self.config["github_repo"] = git_info["github_repo"]
        self._save()

    def _save(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.config_path)

    # ------------------------------------------------------------------
    # Compatibility Matrix (`compat.json`)
    # ------------------------------------------------------------------

    def load_local_compat(self) -> dict[str, Any]:
        candidates = [
            self.compat_cache_path,
            pathlib.Path.home() / ".local/share/fcitx5-doubao/app/compat.json",
            pathlib.Path("/usr/share/fcitx5-doubao/compat.json"),
        ]
        if self.repo_dir is not None:
            candidates.append(self.repo_dir / "compat.json")
        for p in candidates:
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except (OSError, json.JSONDecodeError):
                    continue
        return {
            "schema_version": 1,
            "official_download_api": OFFICIAL_DOWNLOAD_API,
            "official_download_page": OFFICIAL_DOWNLOAD_PAGE,
            "required_exports": FALLBACK_REQUIRED_EXPORTS,
            "verified_core_versions": [],
        }

    def fetch_remote_compat(self) -> dict[str, Any]:
        compat = self.load_local_compat()
        repo = str(self.config.get("github_repo") or DEFAULT_GITHUB_REPO).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            return compat
        raw_url = f"https://raw.githubusercontent.com/{repo}/main/compat.json"
        req = urllib.request.Request(
            raw_url, headers={"User-Agent": f"fcitx5-doubao/{_read_version(self.repo_dir)}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                remote = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(remote, dict) and remote.get("schema_version"):
                self.compat_cache_path.parent.mkdir(parents=True, exist_ok=True)
                self.compat_cache_path.write_text(
                    json.dumps(remote, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                return remote
        except Exception:
            pass
        return compat

    def _compat_entry_for(self, version: str, compat: dict[str, Any]) -> dict[str, Any] | None:
        v_clean = version.strip().lstrip("vV")
        for entry in compat.get("verified_core_versions") or []:
            if isinstance(entry, dict) and str(entry.get("version") or "").lstrip("vV") == v_clean:
                return entry
        return None

    # ------------------------------------------------------------------
    # Track B: Active Doubao Core Selection, Multi-Version Listing & Rollback
    # ------------------------------------------------------------------

    def versions_root(self) -> pathlib.Path:
        return self.wineprefix / "drive_c" / "Program Files" / "DoubaoIME" / "versions"

    def _read_active_core_state(self) -> dict[str, Any]:
        if self.active_core_path.is_file():
            try:
                data = json.loads(self.active_core_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return {}

    def _write_active_core_state(self, active_dir_name: str, previous_dir_name: str = "") -> None:
        self.active_core_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_dir": active_dir_name,
            "active_version": active_dir_name.lstrip("vV"),
            "previous_dir": previous_dir_name,
            "previous_version": previous_dir_name.lstrip("vV") if previous_dir_name else "",
            "updated_at": int(time.time()),
        }
        tmp = self.active_core_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.active_core_path)

    def resolve_active_version_dir(self) -> pathlib.Path | None:
        root = self.versions_root()
        if not root.is_dir():
            return None
        state = self._read_active_core_state()
        pinned = str(state.get("active_dir") or "").strip()
        if pinned:
            cand = root / pinned
            if cand.is_dir() and (cand / "ImeService.exe").is_file():
                return cand
        cands = sorted(
            [p for p in root.iterdir() if p.is_dir() and (p / "ImeService.exe").is_file()],
            key=lambda p: _parse_semver(p.name),
            reverse=True,
        )
        return cands[0] if cands else None

    def get_core_info(self) -> dict[str, Any]:
        compat = self.load_local_compat()
        req_exports = compat.get("required_exports") or FALLBACK_REQUIRED_EXPORTS
        root = self.versions_root()
        active_path = self.resolve_active_version_dir()
        active_name = active_path.name if active_path else ""
        state = self._read_active_core_state()
        prev_ver = str(state.get("previous_version") or "")

        installed: list[dict[str, Any]] = []
        if root.is_dir():
            dirs = sorted(
                [p for p in root.iterdir() if p.is_dir() and (p / "ImeService.exe").is_file()],
                key=lambda p: _parse_semver(p.name),
                reverse=True,
            )
            for p in dirs:
                ver = p.name.lstrip("vV")
                abi = verify_core_abi(p, req_exports)
                centry = self._compat_entry_for(ver, compat)
                installed.append(
                    {
                        "version": ver,
                        "dir_name": p.name,
                        "active": p.name == active_name,
                        "abi_ok": abi["ok"],
                        "abi_summary": abi["summary"],
                        "compat_status": str(centry.get("status", "verified")) if centry else "unverified",
                        "compat_notes": str(centry.get("notes", "")) if centry else "",
                        "size_mb": _dir_size_mb(p),
                    }
                )

        active_abi = verify_core_abi(active_path, req_exports) if active_path else None
        active_ver = active_name.lstrip("vV") if active_name else ""
        active_compat = self._compat_entry_for(active_ver, compat) if active_ver else None

        return {
            "ok": True,
            "installed": bool(active_path),
            "setup_required": active_path is None,
            "active_version": active_ver,
            "active_dir": active_name,
            "previous_version": prev_ver,
            "abi": active_abi,
            "compat_status": str(active_compat.get("status", "verified")) if active_compat else ("unverified" if active_ver else "missing"),
            "versions": installed,
            "last_core_check": self.config.get("last_core_check"),
            "official_download_page": str(compat.get("official_download_page") or OFFICIAL_DOWNLOAD_PAGE),
            "job": self.get_core_job_status(),
        }

    def _check_official_core_sync(self) -> dict[str, Any]:
        compat = self.fetch_remote_compat()
        api_url = str(compat.get("official_download_api") or OFFICIAL_DOWNLOAD_API)
        active_path = self.resolve_active_version_dir()
        cur_ver = active_path.name.lstrip("vV") if active_path else ""

        result: dict[str, Any] = {
            "ok": True,
            "current_version": cur_ver,
            "latest_version": cur_ver,
            "release_date": "",
            "download_url": "",
            "update_available": False,
            "compat_status": "unknown",
            "compat_notes": "",
            "checked_at": int(time.time()),
            "message": "",
        }
        try:
            req = urllib.request.Request(
                api_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            d = data.get("data") if isinstance(data, dict) else None
            if not isinstance(d, dict) or not d.get("url"):
                result["ok"] = False
                result["message"] = "官网接口未返回有效的 Windows 安装包地址"
                return result
            latest_ver = str(d.get("version_name") or "").strip().lstrip("vV")
            if not latest_ver:
                m = re.search(r"DoubaoIME_Installer_([0-9.]+)", str(d.get("url")))
                latest_ver = m.group(1) if m else ""
            result["latest_version"] = latest_ver
            result["release_date"] = str(d.get("release_date") or "")
            result["download_url"] = str(d.get("url") or "")

            centry = self._compat_entry_for(latest_ver, compat)
            if centry:
                result["compat_status"] = str(centry.get("status") or "verified")
                result["compat_notes"] = str(centry.get("notes") or "")
                result["expected_sha256"] = str(centry.get("installer_sha256") or "")
            else:
                result["compat_status"] = "unverified"
                result["compat_notes"] = "该官网新版本尚未收录到已验证兼容清单，升级时将自动执行导出符号自检，且可随时一键回退"

            if not cur_ver:
                result["update_available"] = True
                result["message"] = f"已检测到豆包官方 Windows 安装包 v{latest_ver}（发布于 {result['release_date']}），可一键下载部署"
            elif _parse_semver(latest_ver) > _parse_semver(cur_ver):
                result["update_available"] = True
                result["message"] = f"发现豆包官网新版核心 v{latest_ver}（当前 v{cur_ver}，发布于 {result['release_date']}）"
            else:
                result["update_available"] = False
                result["message"] = f"豆包官方核心已是最新版本 v{cur_ver}（发布于 {result['release_date']}）"
        except Exception as exc:
            result["ok"] = False
            result["message"] = f"查询豆包官网版本失败：{exc}"
            return result

        self.config["last_core_check"] = result
        self._save()
        return result

    async def check_official_core(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._check_official_core_sync)

    def get_core_job_status(self) -> dict[str, Any]:
        with self._core_lock:
            return dict(self._core_job)

    def _set_core_job(self, **kwargs: Any) -> None:
        with self._core_lock:
            self._core_job.update(kwargs)

    def start_core_install(
        self,
        *,
        source: str,
        installer_path: str = "",
        on_ready: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._core_lock:
            if self._core_job.get("running"):
                return {"ok": False, "code": "busy", "message": "已有豆包核心下载/部署任务正在进行中"}
            self._core_job = {
                "running": True,
                "phase": "starting",
                "percent": 2,
                "message": "正在准备部署豆包官方核心...",
                "ok": True,
                "installed_version": "",
                "abi": None,
            }

        def _worker() -> None:
            try:
                self._run_core_install_sync(source=source, installer_path=installer_path)
                if on_ready is not None:
                    on_ready()
            except Exception as exc:
                LOG.exception("Core install failed: %s", exc)
                self._set_core_job(
                    running=False,
                    phase="error",
                    ok=False,
                    message=str(exc),
                )

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "started": True, "job": self.get_core_job_status()}

    def _run_core_install_sync(self, *, source: str, installer_path: str) -> None:
        compat = self.load_local_compat()
        req_exports = compat.get("required_exports") or FALLBACK_REQUIRED_EXPORTS
        expected_sha256 = ""

        if source == "local":
            exe_path = pathlib.Path(installer_path).expanduser().resolve()
            if not exe_path.is_file():
                raise FileNotFoundError(f"找不到指定的安装包：{exe_path}")
            self._set_core_job(phase="extracting", percent=35, message=f"正在校验并解包本地安装包 {exe_path.name}...")
        else:
            self._set_core_job(phase="checking", percent=5, message="正在连接豆包官网获取最新 Windows 安装包地址...")
            check = self._check_official_core_sync()
            if not check.get("ok") or not check.get("download_url"):
                raise RuntimeError(check.get("message") or "无法获取豆包官方下载链接")
            dl_url = str(check["download_url"])
            expected_sha256 = str(check.get("expected_sha256") or "")
            fname = pathlib.Path(dl_url.split("?")[0]).name or "DoubaoIME_Installer.exe"
            self.downloads_dir.mkdir(parents=True, exist_ok=True)
            exe_path = self.downloads_dir / fname
            part_path = self.downloads_dir / f"{fname}.part"

            need_download = True
            if exe_path.is_file() and expected_sha256:
                self._set_core_job(phase="downloading", percent=25, message="发现本地缓存安装包，正在校验 SHA-256...")
                if _sha256_file(exe_path).lower() == expected_sha256.lower():
                    need_download = False

            if need_download:
                req = urllib.request.Request(
                    dl_url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                )
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    last_ui_ts = 0.0
                    with part_path.open("wb") as out_fp:
                        while True:
                            chunk = resp.read(262144)
                            if not chunk:
                                break
                            out_fp.write(chunk)
                            done += len(chunk)
                            now = time.monotonic()
                            if now - last_ui_ts >= 0.2:
                                last_ui_ts = now
                                if total > 0:
                                    pct = 8 + int(52 * min(1.0, done / total))
                                    mb_done = done / (1024 * 1024)
                                    mb_tot = total / (1024 * 1024)
                                    self._set_core_job(
                                        phase="downloading",
                                        percent=pct,
                                        message=f"正在从豆包官网下载安装包：{mb_done:.1f} / {mb_tot:.1f} MB",
                                    )
                                else:
                                    mb_done = done / (1024 * 1024)
                                    self._set_core_job(
                                        phase="downloading",
                                        percent=30,
                                        message=f"正在从豆包官网下载安装包：{mb_done:.1f} MB",
                                    )
                part_path.replace(exe_path)

            if expected_sha256:
                self._set_core_job(phase="verifying", percent=62, message="正在校验安装包 SHA-256 完整性...")
                actual_sha = _sha256_file(exe_path)
                if actual_sha.lower() != expected_sha256.lower():
                    raise RuntimeError(f"安装包 SHA-256 校验失败（期望 {expected_sha256[:12]}…，实际 {actual_sha[:12]}…）")

        extractor = _find_extractor_script(self.repo_dir)
        if not extractor:
            raise FileNotFoundError("未找到解包脚本 extract_doubao_installer.py")

        prev_active = self.resolve_active_version_dir()
        prev_dir_name = prev_active.name if prev_active else ""

        self._set_core_job(phase="extracting", percent=68, message="正在解包豆包原生核心到独立 Wine 环境（保留账号与词库）...")
        cmd = [
            sys.executable,
            str(extractor),
            "--installer",
            str(exe_path),
            "--dest",
            str(self.wineprefix),
            "--skip-webview2",
        ]
        # Avoid re-running wineboot on already initialized prefix while keeping fresh prefix bootstrap intact
        if (self.wineprefix / "system.reg").is_file():
            cmd.append("--skip-wine-init")
        cf = _find_callfilter_so(self.repo_dir)
        if cf:
            cmd.extend(["--callfilter", str(cf)])

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, check=False)
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"解包豆包安装包失败：{err_tail}")

        m = re.search(r"EXTRACTED_VERSION_DIR=(\S+)", proc.stdout)
        new_dir_name = m.group(1) if m else ""
        new_ver_dir = (self.versions_root() / new_dir_name) if new_dir_name else self.resolve_active_version_dir()
        if not new_ver_dir or not new_ver_dir.is_dir():
            raise RuntimeError("解包完成后未找到有效的豆包核心版本目录")

        self._set_core_job(phase="verifying", percent=88, message=f"正在对 v{new_ver_dir.name.lstrip('vV')} 执行核心 DLL 导出符号自检...")
        abi = verify_core_abi(new_ver_dir, req_exports)
        if not abi["ok"]:
            # Never leave a broken new version active; clean up only if it's brand-new and distinct from previous
            if prev_dir_name and new_ver_dir.name != prev_dir_name:
                shutil.rmtree(new_ver_dir, ignore_errors=True)
            raise RuntimeError(
                f"新版本 {new_ver_dir.name} 未通过接口兼容性自检（{abi['summary']}），已自动中止切换并保留原有版本。"
            )

        self._set_core_job(phase="activating", percent=95, message=f"自检通过（{abi['summary']}），正在切换并启动豆包核心...")
        self._write_active_core_state(
            new_ver_dir.name,
            previous_dir_name=prev_dir_name if prev_dir_name != new_ver_dir.name else "",
        )
        ver_str = new_ver_dir.name.lstrip("vV")
        self._set_core_job(
            running=False,
            phase="done",
            percent=100,
            ok=True,
            installed_version=ver_str,
            abi=abi,
            message=f"豆包官方核心 v{ver_str} 部署完成（{abi['summary']}），正在启动引擎...",
        )

    def switch_core_version(self, target_version: str) -> dict[str, Any]:
        ver_clean = target_version.strip().lstrip("vV")
        if not ver_clean:
            return {"ok": False, "message": "未指定目标版本号"}
        root = self.versions_root()
        target_dir = None
        for cand_name in (f"v{ver_clean}", ver_clean):
            p = root / cand_name
            if p.is_dir() and (p / "ImeService.exe").is_file():
                target_dir = p
                break
        if target_dir is None:
            return {"ok": False, "message": f"本地未找到豆包核心版本 v{ver_clean}"}

        compat = self.load_local_compat()
        abi = verify_core_abi(target_dir, compat.get("required_exports") or FALLBACK_REQUIRED_EXPORTS)
        if not abi["ok"]:
            return {"ok": False, "message": f"目标版本 v{ver_clean} 接口自检未通过：{abi['summary']}"}

        cur = self.resolve_active_version_dir()
        prev_name = cur.name if (cur and cur.name != target_dir.name) else ""
        self._write_active_core_state(target_dir.name, previous_dir_name=prev_name)
        return {
            "ok": True,
            "active_version": target_dir.name.lstrip("vV"),
            "previous_version": prev_name.lstrip("vV"),
            "abi": abi,
            "message": f"已切换至豆包核心 v{target_dir.name.lstrip('vV')}，正在重启引擎...",
        }

    # ------------------------------------------------------------------
    # Track A: Open-Source Adapter Layer (fcitx5-doubao) Updates
    # ------------------------------------------------------------------

    def get_info(self) -> dict[str, Any]:
        git_info = _detect_git_info(self.repo_dir)
        active_core = self.resolve_active_version_dir()
        core_ver = active_core.name.lstrip("vV") if active_core else ""
        return {
            "ok": True,
            "current_version": _read_version(self.repo_dir),
            "install_mode": self.install_mode,
            "doubao_core_version": core_ver,
            "core_installed": bool(active_core),
            "github_repo": str(self.config.get("github_repo") or DEFAULT_GITHUB_REPO),
            "auto_check": bool(self.config.get("auto_check", True)),
            "last_check_ts": int(self.config.get("last_check_ts", 0) or 0),
            "last_result": self.config.get("last_result"),
            "repo_dir": str(self.repo_dir) if self.repo_dir else "",
            "git_commit": git_info.get("commit", ""),
            "git_branch": git_info.get("branch", ""),
            "git_remote": git_info.get("remote_url", ""),
        }

    def set_config(self, *, github_repo: str | None = None, auto_check: bool | None = None) -> dict[str, Any]:
        if github_repo is not None:
            cleaned = github_repo.strip()
            m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git|/.*)?$", cleaned)
            if m:
                cleaned = m.group(1)
            if cleaned:
                self.config["github_repo"] = cleaned
        if auto_check is not None:
            self.config["auto_check"] = bool(auto_check)
        self._save()
        return self.get_info()

    def _check_sync(self) -> dict[str, Any]:
        cur_ver = _read_version(self.repo_dir)
        active_core = self.resolve_active_version_dir()
        core_ver = active_core.name.lstrip("vV") if active_core else ""
        repo = str(self.config.get("github_repo") or DEFAULT_GITHUB_REPO).strip()
        git_info = _detect_git_info(self.repo_dir)

        result: dict[str, Any] = {
            "ok": True,
            "current_version": cur_ver,
            "latest_version": cur_ver,
            "install_mode": self.install_mode,
            "doubao_core_version": core_ver,
            "github_repo": repo,
            "update_available": False,
            "status": "up_to_date",
            "release_url": f"https://github.com/{repo}/releases",
            "tarball_url": "",
            "deb_url": "",
            "bridge_exe_url": "",
            "sha256sums_url": "",
            "release_notes": "",
            "published_at": "",
            "git_commit": git_info.get("commit", ""),
            "git_branch": git_info.get("branch", ""),
            "checked_at": int(time.time()),
            "message": f"当前已是最新版本 v{cur_ver}",
        }

        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            result["status"] = "invalid_repo"
            result["message"] = f"GitHub 仓库格式无效：{repo}（应为 owner/repo）"
            return result

        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(
            api_url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"fcitx5-doubao/{cur_ver}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            tag = str(data.get("tag_name") or "").strip()
            latest = tag.lstrip("vV") or cur_ver
            result["latest_version"] = latest
            result["release_url"] = str(data.get("html_url") or result["release_url"])
            result["tarball_url"] = str(data.get("tarball_url") or "")
            result["release_notes"] = str(data.get("body") or "").strip()
            result["published_at"] = str(data.get("published_at") or "")

            for asset in data.get("assets") or []:
                if not isinstance(asset, dict):
                    continue
                aname = str(asset.get("name") or "")
                aurl = str(asset.get("browser_download_url") or "")
                if aname.endswith(".deb"):
                    result["deb_url"] = aurl
                elif aname == "doubao-wine-bridge.exe":
                    result["bridge_exe_url"] = aurl
                elif aname == "SHA256SUMS.txt":
                    result["sha256sums_url"] = aurl
                elif aname.endswith("-src.tar.gz"):
                    result["tarball_url"] = aurl

            if _parse_semver(latest) > _parse_semver(cur_ver):
                result["update_available"] = True
                result["status"] = "update_available"
                result["message"] = f"发现适配层新版本 v{latest}（当前 v{cur_ver}），可一键无损更新"
            else:
                result["status"] = "up_to_date"
                result["message"] = f"适配层已是最新版本 v{cur_ver}"
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                result["status"] = "repo_not_published"
                result["message"] = (
                    f"当前本地版本 v{cur_ver}（GitHub 仓库 {repo} 尚未发布 Release；"
                    "推送标签发布 Release 后即可启用云端版本检查与自动更新）"
                )
            else:
                result["status"] = "network_error"
                result["message"] = f"GitHub API 返回 HTTP {exc.code}"
        except Exception as exc:
            result["status"] = "network_error"
            result["message"] = f"检查更新时网络不可达：{exc}"

        self.config["last_check_ts"] = result["checked_at"]
        self.config["last_result"] = result
        self._save()
        return result

    async def check_update(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._check_sync)

    def _download_bytes(self, url: str, timeout: float = 30.0) -> bytes:
        req = urllib.request.Request(
            url, headers={"User-Agent": f"fcitx5-doubao/{_read_version(self.repo_dir)}"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def _perform_update_sync(self) -> dict[str, Any]:
        check = self._check_sync()
        repo_dir = self.repo_dir
        git = shutil.which("git")

        # Mode A: `.deb` system package install
        if self.install_mode == "deb" and check.get("deb_url"):
            try:
                self.downloads_dir.mkdir(parents=True, exist_ok=True)
                deb_url = str(check["deb_url"])
                deb_name = pathlib.Path(deb_url.split("?")[0]).name or "fcitx5-doubao-latest.deb"
                deb_path = self.downloads_dir / deb_name
                deb_path.write_bytes(self._download_bytes(deb_url, timeout=60.0))

                pkexec = shutil.which("pkexec")
                apt_get = shutil.which("apt-get")
                if pkexec and apt_get:
                    r = subprocess.run(
                        [pkexec, apt_get, "install", "-y", str(deb_path)],
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                    if r.returncode == 0:
                        return {
                            "ok": True,
                            "restarted": True,
                            "version": check.get("latest_version", ""),
                            "message": f"已通过 .deb 包更新到 v{check.get('latest_version', '')}，即将自动重启后台服务",
                        }
                return {
                    "ok": False,
                    "message": f"已下载新版安装包至 {deb_path}，请在终端运行：sudo apt install -y {deb_path}",
                }
            except Exception as exc:
                return {"ok": False, "message": f"下载或安装 .deb 更新包失败：{exc}"}

        # Mode B: Git fast-forward update (preserves wineprefix via --no-extract)
        if repo_dir and git and (repo_dir / ".git").exists():
            r_rem = subprocess.run(
                [git, "-C", str(repo_dir), "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                check=False,
            )
            if r_rem.returncode == 0 and r_rem.stdout.strip():
                pull = subprocess.run(
                    [git, "-C", str(repo_dir), "pull", "--ff-only"],
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
                )
                if pull.returncode != 0:
                    return {
                        "ok": False,
                        "message": f"git pull 失败：{pull.stderr.strip() or pull.stdout.strip()}",
                    }
                inst = subprocess.run(
                    [str(repo_dir / "scripts/install.sh"), "--no-extract"],
                    cwd=str(repo_dir),
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if inst.returncode != 0:
                    return {
                        "ok": False,
                        "message": f"重新编译安装失败：{inst.stderr[-400:]}",
                    }
                return {
                    "ok": True,
                    "restarted": True,
                    "version": _read_version(repo_dir),
                    "message": f"已通过 Git 更新适配层到 v{_read_version(repo_dir)}（账号与豆包核心保持不变）",
                }

        # Mode C: Download GitHub Release source + prebuilt doubao-wine-bridge.exe (no MinGW needed!)
        tar_url = str(check.get("tarball_url") or "")
        if not tar_url:
            return {
                "ok": False,
                "message": check.get("message") or "未找到可下载的 GitHub Release 更新包",
            }
        try:
            with tempfile.TemporaryDirectory(prefix="fcitx5-doubao-upd-") as td:
                td_path = pathlib.Path(td)
                archive = td_path / "release.tar.gz"
                archive.write_bytes(self._download_bytes(tar_url, timeout=45.0))
                with tarfile.open(archive, "r:gz") as tf:
                    tf.extractall(td_path, filter="data")
                roots = [p for p in td_path.iterdir() if p.is_dir() and (p / "scripts/install.sh").is_file()]
                if not roots:
                    return {"ok": False, "message": "Release 压缩包中未找到 scripts/install.sh"}

                cmd = [str(roots[0] / "scripts/install.sh"), "--no-extract"]
                bridge_url = str(check.get("bridge_exe_url") or "")
                if bridge_url:
                    bridge_bin = td_path / "doubao-wine-bridge.exe"
                    bridge_bin.write_bytes(self._download_bytes(bridge_url, timeout=30.0))
                    cmd.extend(["--bridge-exe", str(bridge_bin)])

                inst = subprocess.run(
                    cmd,
                    cwd=str(roots[0]),
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if inst.returncode != 0:
                    return {"ok": False, "message": f"安装新版本失败：{inst.stderr[-400:]}"}
                return {
                    "ok": True,
                    "restarted": True,
                    "version": check.get("latest_version", ""),
                    "message": f"已更新适配层到 v{check.get('latest_version', '')}，即将自动重启后台服务",
                }
        except Exception as exc:
            return {"ok": False, "message": f"自动更新失败：{exc}"}

    async def perform_update(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._perform_update_sync)
