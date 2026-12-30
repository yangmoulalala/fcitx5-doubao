#!/usr/bin/env python3
"""
Self-contained Inno Setup 6.7.0 unpacker & Wine prefix provisioner for Doubao IME.

Extracts {app}/ directly from DoubaoIME_Installer_*.exe into:
  <wineprefix>/drive_c/Program Files/DoubaoIME/
with full SHA-256 verification of every archive location, bypassing Inno Setup's
Windows schtasks.exe/.NET 4.6 rollback under Wine.

Also provisions:
  - HKLM\\SOFTWARE\\DoubaoIme\\VersionDir
  - HKCU\\Software\\DoubaoIme\\Privacy\\AgreementVersion = dword:1
  - %LOCALAPPDATA%\\DoubaoIme\\config.json ("appearance_show_status": false)
  - Host CJK font symlinks into drive_c/windows/Fonts/
"""

from __future__ import annotations

import argparse
import ctypes
import getpass
import hashlib
import json
import lzma
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from typing import Any


INNO_OFFSET_SIG = b"rDlPtS\xcd\xe6\xd7{\x0b*\x02"
INNO_SETUP_SIG_PREFIX = b"Inno Setup Setup Data (6.7."
LOCATION_ENTRY_SIZE = 89
FO_CALL_OPTIMIZED = 0x04

CANDIDATE_CJK_FONTS = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]


def decode_file_64k_py(buf: bytearray) -> None:
    """Pure-Python fallback for Inno Setup's 64 KiB E8/E9 call filter."""
    n = len(buf)
    pos = 0
    while pos < n:
        chunk_len = min(65536, n - pos)
        if chunk_len >= 5:
            end = chunk_len - 4
            i = 0
            while i < end:
                op = buf[pos + i]
                if op == 0xE8 or op == 0xE9:
                    i += 1
                    b3 = buf[pos + i + 3]
                    if b3 == 0x00 or b3 == 0xFF:
                        addr = (pos + i + 4) & 0xFFFFFF
                        val = (
                            buf[pos + i]
                            | (buf[pos + i + 1] << 8)
                            | (buf[pos + i + 2] << 16)
                        )
                        rel = (val - addr) & 0xFFFFFF
                        if rel & 0x800000:
                            buf[pos + i + 3] = b3 ^ 0xFF
                        buf[pos + i] = rel & 0xFF
                        buf[pos + i + 1] = (rel >> 8) & 0xFF
                        buf[pos + i + 2] = (rel >> 16) & 0xFF
                    i += 4
                else:
                    i += 1
        pos += chunk_len


def load_callfilter(explicit_path: str | None) -> Any:
    script_dir = pathlib.Path(__file__).resolve().parent
    repo_root = script_dir.parent
    candidates: list[pathlib.Path] = []
    if explicit_path:
        candidates.append(pathlib.Path(explicit_path))
    candidates.extend(
        [
            repo_root / "build" / "callfilter.so",
            repo_root / "build" / "libcallfilter.so",
            script_dir / "callfilter.so",
            pathlib.Path.home() / ".local/share/fcitx5-doubao/bin/callfilter.so",
            pathlib.Path("/usr/share/fcitx5-doubao/bin/callfilter.so"),
        ]
    )

    for cand in candidates:
        if cand.is_file():
            lib = ctypes.CDLL(str(cand))
            lib.decode_file_64k.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            lib.decode_file_64k.restype = None
            return lib

    # Compile scripts/callfilter.c into a temp shared library if a C compiler exists.
    src_c = script_dir / "callfilter.c"
    cc = shutil.which("cc") or shutil.which("gcc")
    if src_c.is_file() and cc:
        tmp_so = pathlib.Path(tempfile.gettempdir()) / f"doubao-callfilter-{os.getpid()}.so"
        try:
            subprocess.run(
                [cc, "-O2", "-shared", "-fPIC", str(src_c), "-o", str(tmp_so)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            lib = ctypes.CDLL(str(tmp_so))
            lib.decode_file_64k.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            lib.decode_file_64k.restype = None
            return lib
        except Exception:
            pass
        finally:
            if tmp_so.exists():
                try:
                    tmp_so.unlink()
                except OSError:
                    pass

    return None


def read_inno67_block(fp: Any) -> bytes:
    hdr_bytes = fp.read(13)
    if len(hdr_bytes) != 13:
        raise ValueError("Truncated Inno Setup 6.7 block header")
    hdr_crc = struct.unpack_from("<I", hdr_bytes, 0)[0]
    if (zlib.crc32(hdr_bytes[4:]) & 0xFFFFFFFF) != hdr_crc:
        raise ValueError("Inno Setup block header CRC32 mismatch")
    stored_size, compressed = struct.unpack_from("<QB", hdr_bytes, 4)
    raw = fp.read(stored_size)
    if len(raw) != stored_size:
        raise ValueError("Truncated Inno Setup block body")
    if not compressed:
        return raw

    pos = 0
    stream = bytearray()
    while pos < len(raw):
        if pos + 4 > len(raw):
            raise ValueError("Truncated chunk CRC32 in Inno block")
        chunk_crc = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        take = min(4096, len(raw) - pos)
        chunk = raw[pos : pos + take]
        if (zlib.crc32(chunk) & 0xFFFFFFFF) != chunk_crc:
            raise ValueError(f"Chunk CRC32 mismatch at block offset {pos}")
        stream.extend(chunk)
        pos += take

    props = stream[:5]
    lc = props[0] % 9
    lp = (props[0] // 9) % 5
    pb = (props[0] // 9) // 5
    dict_size = struct.unpack_from("<I", props, 1)[0]
    decomp = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW,
        filters=[
            {"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb, "dict_size": dict_size}
        ],
    )
    return decomp.decompress(bytes(stream[5:]))


def parse_offset_table(fp: Any) -> tuple[int, int, int]:
    fp.seek(0)
    head = fp.read(0x200000)
    pos = head.find(INNO_OFFSET_SIG)
    if pos < 0:
        raise ValueError("Could not locate Inno Setup v2 offset table (rDlPtS)")
    _, ver, total_sz, off_exe, _uncomp_exe, _crc_exe, off0, off1 = struct.unpack_from(
        "<12sIQQIIQQ", head, pos
    )
    if ver != 2:
        raise ValueError(f"Unsupported Inno Setup offset table version: {ver}")
    return off0, off1, total_sz


def read_utf16_str(buf: bytes, p: int) -> tuple[str, int] | None:
    if p + 4 > len(buf):
        return None
    n = struct.unpack_from("<I", buf, p)[0]
    if n > 20000 or (n & 1) != 0 or p + 4 + n > len(buf):
        return None
    try:
        return buf[p + 4 : p + 4 + n].decode("utf-16le"), p + 4 + n
    except UnicodeDecodeError:
        return None


def parse_file_entries(b0: bytes, num_locs: int) -> list[dict[str, Any]]:
    # Dynamically locate the first FileEntry:
    # 10 UTF-16LE length-prefixed strings (strs[0] == "", strs[1] starts with
    # "{tmp}\\", "{app}\\", "{sys}\\", or "{syswow64}\\") + 104-byte tail where
    # int32 at tail[77:81] is loc_idx == 0.
    anchor = b0.find(struct.pack("<I", num_locs))
    search_start = anchor if anchor >= 0 else 0
    prefixes = (
        "{tmp}\\".encode("utf-16le"),
        "{app}\\".encode("utf-16le"),
        "{sys}\\".encode("utf-16le"),
    )

    start_candidates: list[int] = []
    for pref in prefixes:
        idx = search_start
        while True:
            hit = b0.find(pref, idx)
            if hit < 0:
                break
            # Entry starts 8 bytes before strs[1] payload: 4B len(strs[0]==0) + 4B len(strs[1])
            cand = hit - 8
            if cand >= 0 and b0[cand : cand + 4] == b"\x00\x00\x00\x00":
                start_candidates.append(cand)
            idx = hit + 2

    start_candidates = sorted(set(start_candidates))

    def try_parse_from(start_pos: int) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        p = start_pos
        while p < len(b0):
            strs: list[str] = []
            cur = p
            ok = True
            for _ in range(10):
                res = read_utf16_str(b0, cur)
                if res is None:
                    ok = False
                    break
                s, cur = res
                strs.append(s)
            if not ok or cur + 104 > len(b0):
                break
            tail = b0[cur : cur + 104]
            loc_idx = struct.unpack_from("<i", tail, 77)[0]
            dest = strs[1]
            if not (0 <= loc_idx < num_locs) or not dest.startswith("{"):
                break
            entries.append(
                {
                    "idx": len(entries),
                    "dest": dest,
                    "loc": loc_idx,
                    "check": strs[7],
                    "after": strs[8],
                    "before": strs[9],
                }
            )
            p = cur + 104
        return entries

    best: list[dict[str, Any]] = []
    for cand in start_candidates:
        parsed = try_parse_from(cand)
        if parsed and parsed[0]["loc"] == 0 and len(parsed) > len(best):
            best = parsed
            # Once we cover all (or almost all) locations, we found the table.
            if len({e["loc"] for e in best}) == num_locs:
                break

    if not best:
        raise ValueError("Failed to locate Inno Setup FileEntries in block0")
    return best


def parse_locations(b1: bytes) -> list[dict[str, Any]]:
    if len(b1) % LOCATION_ENTRY_SIZE != 0:
        raise ValueError(
            f"Unexpected block1 size {len(b1)} (not a multiple of {LOCATION_ENTRY_SIZE})"
        )
    num_locs = len(b1) // LOCATION_ENTRY_SIZE
    locs: list[dict[str, Any]] = []
    for i in range(num_locs):
        e = b1[i * LOCATION_ENTRY_SIZE : (i + 1) * LOCATION_ENTRY_SIZE]
        _fs, _ls, _start_off, sub_off, orig_sz, _comp_sz = struct.unpack_from(
            "<iiQQQQ", e, 0
        )
        sha256 = e[40:72].hex()
        _ts, ver_ms, ver_ls, flags = struct.unpack_from("<QIIB", e, 72)
        locs.append(
            {
                "loc": i,
                "sub_off": sub_off,
                "orig_sz": orig_sz,
                "sha256": sha256,
                "flags": flags,
                "ver": f"{ver_ms >> 16}.{ver_ms & 0xFFFF}.{ver_ls >> 16}.{ver_ls & 0xFFFF}",
            }
        )
    return locs


def map_dest_to_prefix(dest: str, dest_prefix: pathlib.Path, skip_webview2: bool) -> pathlib.Path | None:
    d = dest.replace("\\", "/")
    if d.startswith("{app}/"):
        rel = d[len("{app}/") :]
        if skip_webview2 and "WebView2Runtime/" in rel:
            return None
        return dest_prefix / "drive_c" / "Program Files" / "DoubaoIME" / rel
    if d.startswith("{sys}/"):
        rel = d[len("{sys}/") :]
        return dest_prefix / "drive_c" / "windows" / "system32" / rel
    if d.startswith("{syswow64}/"):
        rel = d[len("{syswow64}/") :]
        return dest_prefix / "drive_c" / "windows" / "syswow64" / rel
    return None


def detect_version_dir(dest_prefix: pathlib.Path) -> str:
    versions_root = dest_prefix / "drive_c" / "Program Files" / "DoubaoIME" / "versions"
    if versions_root.is_dir():
        candidates = sorted(
            p.name for p in versions_root.iterdir() if p.is_dir() and p.name.startswith("v")
        )
        if candidates:
            return candidates[-1]
    return "v1.2.2.15"


def configure_wine_prefix(dest_prefix: pathlib.Path, version_dir: str, skip_wine_init: bool) -> None:
    wine_bin = shutil.which("wine")
    wineboot_bin = shutil.which("wineboot")
    wineserver_bin = shutil.which("wineserver")

    env = os.environ.copy()
    env["WINEPREFIX"] = str(dest_prefix)
    env["WINEARCH"] = "win64"
    env["WINEDEBUG"] = "-all"
    env["OIME_APPLOG_ENABLE"] = "0"
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)

    if not skip_wine_init and wineboot_bin and not (dest_prefix / "system.reg").is_file():
        print(f"[extract] Initializing 64-bit Wine prefix at {dest_prefix} ...")
        subprocess.run([wineboot_bin, "--init"], env=env, check=True)
        if wineserver_bin:
            subprocess.run([wineserver_bin, "-w"], env=env, check=False)

    # Apply required registry keys in one regedit import.
    win_version_dir = f"C:\\\\Program Files\\\\DoubaoIME\\\\versions\\\\{version_dir}"
    reg_content = (
        "Windows Registry Editor Version 5.00\r\n\r\n"
        "[HKEY_LOCAL_MACHINE\\SOFTWARE\\DoubaoIme]\r\n"
        f"\"VersionDir\"=\"{win_version_dir}\"\r\n\r\n"
        "[HKEY_CURRENT_USER\\Software\\DoubaoIme\\Privacy]\r\n"
        "\"AgreementVersion\"=dword:00000001\r\n"
    )
    if not skip_wine_init and wine_bin:
        with tempfile.NamedTemporaryFile("w", suffix=".reg", delete=False, encoding="utf-8") as tf:
            tf.write(reg_content)
            reg_path = tf.name
        try:
            print("[extract] Writing Wine registry keys (VersionDir & Privacy AgreementVersion=1) ...")
            subprocess.run([wine_bin, "regedit", "/S", reg_path], env=env, check=True)
            if wineserver_bin:
                subprocess.run([wineserver_bin, "-w"], env=env, check=False)
        finally:
            try:
                os.unlink(reg_path)
            except OSError:
                pass
    else:
        print("[extract] Skipped Wine registry import (--skip-wine-init or wine unavailable).")

    # Write/merge %LOCALAPPDATA%\DoubaoIme\config.json with appearance_show_status=false.
    user_name = getpass.getuser()
    cfg_dir = dest_prefix / "drive_c" / "users" / user_name / "AppData" / "Local" / "DoubaoIme"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"
    cfg_data: dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if not isinstance(cfg_data, dict):
                cfg_data = {}
        except Exception:
            cfg_data = {}
    cfg_data["appearance_show_status"] = False
    cfg_file.write_text(json.dumps(cfg_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[extract] Configured {cfg_file} (appearance_show_status=false)")

    # Symlink host CJK fonts into drive_c/windows/Fonts/.
    fonts_dir = dest_prefix / "drive_c" / "windows" / "Fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    linked = 0
    for font_src in CANDIDATE_CJK_FONTS:
        src_path = pathlib.Path(font_src)
        if src_path.is_file():
            dst_path = fonts_dir / src_path.name
            if dst_path.is_symlink() or dst_path.exists():
                dst_path.unlink()
            dst_path.symlink_to(src_path)
            linked += 1
            print(f"[extract] Linked CJK font: {dst_path.name} -> {src_path}")
    if linked == 0:
        print("[extract] Warning: no host CJK font found in standard paths.", file=sys.stderr)


def extract_installer(
    installer_path: pathlib.Path,
    dest_prefix: pathlib.Path,
    callfilter_path: str | None,
    skip_webview2: bool,
    skip_wine_init: bool,
    dry_run: bool,
) -> int:
    if not installer_path.is_file():
        print(f"[extract] Installer not found: {installer_path}", file=sys.stderr)
        return 1

    cf_lib = load_callfilter(callfilter_path)
    print(
        f"[extract] Using {'native callfilter.so' if cf_lib else 'pure-Python fallback'} for x86 E8/E9 decode"
    )

    with installer_path.open("rb") as fp:
        off0, off1, _total_sz = parse_offset_table(fp)
        fp.seek(off0)
        sig = fp.read(64)
        if not sig.startswith(INNO_SETUP_SIG_PREFIX):
            raise ValueError(f"Unsupported Inno Setup signature: {sig[:40]!r}")
        fp.read(53)  # Inno Setup 6.7 encryption header (unencrypted zeros)
        b0 = read_inno67_block(fp)
        b1 = read_inno67_block(fp)

        locs = parse_locations(b1)
        files = parse_file_entries(b0, len(locs))
        print(
            f"[extract] Parsed {len(files)} file entries across {len(locs)} archive locations "
            f"(payload 0x{off1:x}..0x{off0:x})"
        )

        sorted_locs = sorted(locs, key=lambda x: x["sub_off"])
        expected_off = 0
        for le in sorted_locs:
            if le["sub_off"] != expected_off:
                raise ValueError(
                    f"Non-contiguous location {le['loc']}: {le['sub_off']} != {expected_off}"
                )
            expected_off += le["orig_sz"]

        loc_to_files: dict[int, list[dict[str, Any]]] = {}
        for fe in files:
            loc_to_files.setdefault(fe["loc"], []).append(fe)

        if dry_run:
            target_count = sum(
                1
                for fe in files
                if map_dest_to_prefix(fe["dest"], dest_prefix, skip_webview2) is not None
            )
            print(f"[extract] Dry-run OK: would extract {target_count} files ({expected_off} bytes stream).")
            return 0

        dest_prefix.mkdir(parents=True, exist_ok=True)

        fp.seek(off1)
        if fp.read(4) != b"zlb\x1a":
            raise ValueError("Missing zlb\\x1a header at Offset1")
        props = fp.read(5)
        lc = props[0] % 9
        lp = (props[0] // 9) % 5
        pb = (props[0] // 9) // 5
        dict_size = struct.unpack_from("<I", props, 1)[0]
        decomp = lzma.LZMADecompressor(
            format=lzma.FORMAT_RAW,
            filters=[
                {
                    "id": lzma.FILTER_LZMA1,
                    "lc": lc,
                    "lp": lp,
                    "pb": pb,
                    "dict_size": dict_size,
                }
            ],
        )

        buf = bytearray()

        def read_exact(nbytes: int) -> bytearray:
            out = bytearray()
            while len(out) < nbytes:
                if buf:
                    take = min(len(buf), nbytes - len(out))
                    out.extend(buf[:take])
                    del buf[:take]
                else:
                    if decomp.needs_input:
                        rem_comp = off0 - fp.tell()
                        if rem_comp <= 0:
                            raise EOFError("Unexpected EOF on compressed LZMA1 stream")
                        chunk = fp.read(min(262144, rem_comp))
                        piece = decomp.decompress(
                            chunk, max_length=max(262144, nbytes - len(out))
                        )
                    else:
                        piece = decomp.decompress(
                            b"", max_length=max(262144, nbytes - len(out))
                        )
                    if not piece:
                        raise EOFError("LZMA1 decompressor returned empty output")
                    buf.extend(piece)
            return out

        verified_locs = 0
        extracted_files = 0
        for le in sorted_locs:
            raw = read_exact(le["orig_sz"])
            targets = [
                p
                for fe in loc_to_files.get(le["loc"], [])
                if (p := map_dest_to_prefix(fe["dest"], dest_prefix, skip_webview2))
                is not None
            ]
            if not targets:
                continue

            if le["flags"] & FO_CALL_OPTIMIZED:
                if cf_lib is not None:
                    arr = (ctypes.c_uint8 * len(raw)).from_buffer(raw)
                    cf_lib.decode_file_64k(arr, len(raw))
                else:
                    decode_file_64k_py(raw)

            digest = hashlib.sha256(raw).hexdigest()
            if digest != le["sha256"]:
                raise RuntimeError(
                    f"SHA-256 mismatch at loc={le['loc']} (expected {le['sha256']}, got {digest})"
                )
            verified_locs += 1

            for out_path in targets:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(raw)
                extracted_files += 1

        print(
            f"[extract] Extracted {extracted_files} files ({verified_locs} unique locations SHA-256 verified)."
        )

        # Determine exact version directory provided by THIS installer
        installer_versions: set[str] = set()
        for fe in files:
            d = fe["dest"].replace("\\", "/")
            if d.startswith("{app}/versions/"):
                parts = d[len("{app}/versions/") :].split("/")
                if parts and parts[0].startswith("v"):
                    installer_versions.add(parts[0])

    version_dir = sorted(installer_versions)[-1] if installer_versions else detect_version_dir(dest_prefix)
    configure_wine_prefix(dest_prefix, version_dir, skip_wine_init)

    marker = dest_prefix / ".fcitx5-doubao-installed.json"
    marker.write_text(
        json.dumps(
            {
                "installer": str(installer_path.resolve()),
                "version_dir": version_dir,
                "extracted_files": extracted_files,
                "verified_locations": verified_locs,
                "timestamp": int(time.time()),
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"EXTRACTED_VERSION_DIR={version_dir}")
    print(f"[extract] Provisioning complete! VersionDir={version_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract Doubao IME Inno Setup 6.7.0 installer directly into a Wine prefix"
    )
    parser.add_argument(
        "--installer",
        required=True,
        help="Path to DoubaoIME_Installer_*.exe",
    )
    parser.add_argument(
        "--dest",
        required=True,
        help="Target WINEPREFIX directory (e.g. ~/.local/share/fcitx5-doubao/wineprefix)",
    )
    parser.add_argument(
        "--callfilter",
        default=None,
        help="Optional explicit path to compiled callfilter.so",
    )
    parser.add_argument(
        "--skip-webview2",
        action="store_true",
        help="Skip extracting unused WebView2Runtime (~332 MiB) when using native GTK4/WebKitGTK UI",
    )
    parser.add_argument(
        "--skip-wine-init",
        action="store_true",
        help="Skip wineboot/regedit steps (extract files, config.json, and fonts only)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse installer metadata and verify tables without writing files",
    )
    args = parser.parse_args()

    return extract_installer(
        installer_path=pathlib.Path(args.installer),
        dest_prefix=pathlib.Path(args.dest).expanduser(),
        callfilter_path=args.callfilter,
        skip_webview2=args.skip_webview2,
        skip_wine_init=args.skip_wine_init,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
