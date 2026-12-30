#!/usr/bin/env python3
"""Unified CLI launcher for fcitx5-doubao native GTK4 / libadwaita / WebKitGTK 6.0 UI."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fcitx5-doubao native UI launcher")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--login", action="store_true", help="Open official Doubao account login window")
    group.add_argument("--account", action="store_true", help="Open Doubao account management window")
    group.add_argument("--settings", action="store_true", help="Open Doubao libadwaita settings studio")
    group.add_argument("--setup", action="store_true", help="Open First-Run Doubao core setup wizard")
    group.add_argument("--clipboard", action="store_true", help="Open Quick-Assist popup on Clipboard tab")
    group.add_argument("--phrases", action="store_true", help="Open Quick-Assist popup on Common Phrases tab")
    group.add_argument("--ai-organize", action="store_true", help="Open Quick-Assist popup on AI Smart Organize tab")
    parser.add_argument("--page", default=None, help="Initial settings page (account/voice/keyboard/shortcuts/phrases/clipboard/ai/appearance)")
    parser.add_argument("--backend-sock", default=None, help="Override backend.sock path")
    parser.add_argument("--no-single-instance", action="store_true", help="Allow multiple instances")
    parser.add_argument("--debug-console", action="store_true", help="Print WebView JS console logs")
    args = parser.parse_args(argv)

    fwd: list[str] = []
    if args.backend_sock:
        fwd.extend(["--backend-sock", args.backend_sock])
    if args.no_single_instance:
        fwd.append("--no-single-instance")

    if args.clipboard or args.phrases or args.ai_organize:
        tab = "clipboard" if args.clipboard else ("phrases" if args.phrases else "ai")
        fwd.extend(["--tab", tab])
        try:
            from . import doubao_assist
        except ImportError:
            import doubao_assist
        return doubao_assist.main(fwd)

    if args.settings or args.page or args.setup:
        if args.page:
            fwd.extend(["--page", args.page])
        if args.setup:
            fwd.append("--setup")
        try:
            from . import doubao_settings
        except ImportError:
            import doubao_settings
        return doubao_settings.main(fwd)

    # Default or --login / --account
    if args.account:
        fwd.append("--account")
    if args.debug_console:
        fwd.append("--debug-console")
    try:
        from . import doubao_login
    except ImportError:
        import doubao_login
    return doubao_login.main(fwd)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
