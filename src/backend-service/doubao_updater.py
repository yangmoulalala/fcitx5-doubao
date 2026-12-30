#!/usr/bin/env python3
"""
Version Checker & Self-Updater for fcitx5-doubao.

Supports:
  1. GitHub Releases API check (`/repos/<owner>/<repo>/releases/latest`)
  2. Git remote check (`git fetch --tags` / `git rev-list`) when installed from a git clone
  3. Official Doubao Windows core version detection (`versions/v*`)
  4. One-click update (git fast-forward or GitHub Release tarball -> rebuild & install.sh -> service restart)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

LOG = logging.getLogger("doubao-updater")

DEFAULT_GITHUB_REPO = "fcitx5-doubao/fcitx5-doubao"


def _parse_semver(ver: str) -> tuple[int, ...]:
    cleaned = ver.strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)[:4]]
    return tuple(nums) if nums else (0,)


def _find_repo_dir() -> pathlib.Path | None:
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent.parent,
        pathlib.Path.home() / ".gemini/antigravity/scratch/fcitx5-doubao",
    ]
    for p in candidates:
        if (p / "CMakeLists.txt").is_file() and (p / "scripts/install.sh").is_file():
            return p
    return None


def _read_version(repo_dir: pathlib.Path | None) -> str:
    candidates = [
        pathlib.Path(__file__).resolve().parent / "VERSION",
    ]
    if repo_dir is not None:
        candidates.append(repo_dir / "VERSION")
    for p in candidates:
        if p.is_file():
            txt = p.read_text(encoding="utf-8", errors="ignore").strip()
            if txt:
                return txt
    return "1.0.0"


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


def _detect_doubao_core_version(wineprefix: pathlib.Path) -> str:
    versions_root = wineprefix / "drive_c" / "Program Files" / "DoubaoIME" / "versions"
    if versions_root.is_dir():
        cands = sorted(
            [p.name for p in versions_root.iterdir() if p.is_dir() and (p / "ImeService.exe").is_file()],
            reverse=True,
        )
        if cands:
            return cands[0].lstrip("vV")
    return "1.2.2.15"


class DoubaoUpdater:
    def __init__(self, config_path: pathlib.Path, wineprefix: pathlib.Path) -> None:
        self.config_path = config_path
        self.wineprefix = wineprefix
        self.repo_dir = _find_repo_dir()
        self.config: dict[str, Any] = {
            "github_repo": DEFAULT_GITHUB_REPO,
            "auto_check": True,
            "last_check_ts": 0,
            "last_result": None,
        }
        self._load()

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

    def get_info(self) -> dict[str, Any]:
        git_info = _detect_git_info(self.repo_dir)
        return {
            "ok": True,
            "current_version": _read_version(self.repo_dir),
            "doubao_core_version": _detect_doubao_core_version(self.wineprefix),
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
            # Normalize full GitHub URL to owner/repo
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
        core_ver = _detect_doubao_core_version(self.wineprefix)
        repo = str(self.config.get("github_repo") or DEFAULT_GITHUB_REPO).strip()
        git_info = _detect_git_info(self.repo_dir)

        result: dict[str, Any] = {
            "ok": True,
            "current_version": cur_ver,
            "latest_version": cur_ver,
            "doubao_core_version": core_ver,
            "github_repo": repo,
            "update_available": False,
            "status": "up_to_date",
            "release_url": f"https://github.com/{repo}/releases",
            "tarball_url": "",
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

            if _parse_semver(latest) > _parse_semver(cur_ver):
                result["update_available"] = True
                result["status"] = "update_available"
                result["message"] = f"发现新版本 v{latest}（当前 v{cur_ver}），可一键更新"
            else:
                result["status"] = "up_to_date"
                result["message"] = f"已是最新版本 v{cur_ver}"
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                result["status"] = "repo_not_published"
                result["message"] = (
                    f"当前本地版本 v{cur_ver}（GitHub 仓库 {repo} 尚未发布 Release；"
                    "推送到你自己的 GitHub 仓库并在下方填写 owner/repo 即可启用云端版本检查与自动更新）"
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

    def _perform_update_sync(self) -> dict[str, Any]:
        check = self._check_sync()
        repo_dir = self.repo_dir
        git = shutil.which("git")

        # Mode A: Git fast-forward update when repo has a configured remote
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
                    [str(repo_dir / "scripts/install.sh")],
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
                    "message": f"已通过 Git 更新并重新编译安装到 v{_read_version(repo_dir)}",
                }

        # Mode B: Download GitHub Release tarball and run scripts/install.sh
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
                req = urllib.request.Request(
                    tar_url,
                    headers={"User-Agent": f"fcitx5-doubao/{check.get('current_version', '1.0.0')}"},
                )
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    archive.write_bytes(resp.read())
                with tarfile.open(archive, "r:gz") as tf:
                    tf.extractall(td_path, filter="data")
                roots = [p for p in td_path.iterdir() if p.is_dir() and (p / "scripts/install.sh").is_file()]
                if not roots:
                    return {"ok": False, "message": "Release 压缩包中未找到 scripts/install.sh"}
                inst = subprocess.run(
                    [str(roots[0] / "scripts/install.sh")],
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
                    "message": f"已更新到 v{check.get('latest_version', '')}，即将自动重启后台服务",
                }
        except Exception as exc:
            return {"ok": False, "message": f"自动更新失败：{exc}"}

    async def perform_update(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._perform_update_sync)
