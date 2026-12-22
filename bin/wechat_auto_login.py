#!/usr/bin/env python3
"""Optional AT-SPI auto-login helper for headless WeChat Linux clients.

Default OFF: requires ENABLE_WECHAT_AUTO_LOGIN=true (or --dry-run) to inspect/act.
Performs strict process and login-page marker checks before triggering a single
button activation, avoiding blind coordinate clicks or retry loops.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections import deque
from typing import Any

LOGIN_LABELS = {
    "进入微信",
    "進入微信",
    "登录",
    "登錄",
    "登入",
    "enter weixin",
    "enter wechat",
    "log in",
}
LOGIN_PAGE_MARKERS = {
    "网络代理设置",
    "網絡代理設置",
    "網路代理設定",
    "network proxy settings",
}
LOGIN_ACTIONS = ("press", "click", "activate")
WECHAT_EXES = {
    os.path.realpath(p)
    for p in ("/usr/bin/wechat", "/opt/wechat/wechat")
    if os.path.exists(p)
}


def is_wechat_pid(pid: int, allowed_exes: set[str] | None = None) -> bool:
    exes = allowed_exes if allowed_exes is not None else WECHAT_EXES
    if not exes:
        return False
    try:
        return os.readlink(f"/proc/{pid}/exe") in exes
    except OSError:
        return False


def _children(node: Any):
    for index in range(node.get_child_count()):
        child = node.get_child_at_index(index)
        if child is not None:
            yield child


def window_login_actions(atspi: Any, window: Any, deadline: float) -> list[tuple[Any, Any, int | None, int | None]]:
    pending = deque([window])
    matches: list[tuple[Any, Any, int | None, int | None]] = []
    has_login_marker = False
    while pending and time.monotonic() < deadline:
        node = pending.popleft()
        pending.extend(_children(node))
        if node.get_role() != atspi.Role.PUSH_BUTTON:
            continue
        states = node.get_state_set()
        if not (states.contains(atspi.StateType.VISIBLE) and states.contains(atspi.StateType.SHOWING)):
            continue
        name = (node.get_name() or "").strip().casefold()
        if name in LOGIN_PAGE_MARKERS:
            has_login_marker = True
        if name not in LOGIN_LABELS:
            continue
        if not (states.contains(atspi.StateType.ENABLED) and states.contains(atspi.StateType.SENSITIVE)):
            continue
        action = node.get_action_iface()
        if action is None:
            continue
        actions = {action.get_action_name(i).casefold(): i for i in range(action.get_n_actions())}
        direct = next((actions[a] for a in LOGIN_ACTIONS if a in actions), None)
        focus = actions.get("setfocus")
        if direct is not None or focus is not None:
            matches.append((node, action, direct, focus))
    return matches if has_login_marker and not pending else []


def login_actions(atspi: Any, pid: int, deadline: float) -> list[tuple[Any, Any, int | None, int | None]]:
    desktop = atspi.get_desktop(0)
    matches: list[tuple[Any, Any, int | None, int | None]] = []
    for app in _children(desktop):
        if app.get_process_id() == pid:
            for window in _children(app):
                if window.get_role() in (atspi.Role.FRAME, atspi.Role.DIALOG, atspi.Role.WINDOW):
                    matches.extend(window_login_actions(atspi, window, deadline))
    return matches if time.monotonic() < deadline else []


def _xdotool(*args: str) -> str:
    return subprocess.check_output(["xdotool", *args], text=True, timeout=2).strip()


def activate_login(atspi: Any, pid: int, match: tuple[Any, Any, int | None, int | None]) -> bool:
    node, action, direct, focus = match
    if direct is not None:
        return bool(action.do_action(direct))

    # Fallback when WeChat only exposes SetFocus: verify X11 active window PID before Space.
    if focus is None:
        return False
    window_id = _xdotool("getactivewindow")
    if _xdotool("getwindowpid", window_id) != str(pid):
        return False
    if not action.do_action(focus):
        return False
    if not node.get_state_set().contains(atspi.StateType.FOCUSED):
        return False
    if _xdotool("getactivewindow") != window_id:
        return False
    _xdotool("key", "--window", window_id, "space")
    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Opt-in AT-SPI auto-login helper for WeChat Linux.")
    parser.add_argument("pid", nargs="?", type=int, help="WeChat process ID")
    parser.add_argument("--delay", type=int, default=int(os.environ.get("AUTO_LOGIN_DELAY", "3")))
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--dry-run", action="store_true", help="Inspect only; do not click.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    enabled = os.environ.get("ENABLE_WECHAT_AUTO_LOGIN", "false").lower() == "true"
    if not enabled and not args.dry_run:
        return 0

    if args.pid is None or args.pid <= 0 or args.delay < 0 or args.timeout <= 0:
        print("WeChat auto-login requires a positive PID, non-negative --delay, and positive --timeout.", file=sys.stderr)
        return 1

    try:
        import gi  # type: ignore

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi, GLib  # type: ignore
    except (ImportError, ValueError) as exc:
        print(f"WeChat AT-SPI accessibility unavailable: {exc}", file=sys.stderr)
        return 1

    Atspi.set_timeout(1000, 3000)
    time.sleep(args.delay)
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline and os.path.exists(f"/proc/{args.pid}"):
        if not is_wechat_pid(args.pid):
            time.sleep(0.1)
            continue
        try:
            matches = login_actions(Atspi, args.pid, deadline)
        except GLib.Error:
            matches = []
        if len(matches) == 1 and is_wechat_pid(args.pid):
            node, _action, direct, focus = matches[0]
            if args.dry_run:
                print(
                    f"[dry-run] matched unique WeChat login button: "
                    f"name={node.get_name()!r} direct_action={direct is not None} focus_action={focus is not None}"
                )
                return 0
            try:
                if activate_login(Atspi, args.pid, matches[0]):
                    print("WeChat login button activated.")
                    return 0
            except (GLib.Error, OSError, subprocess.SubprocessError):
                pass
            print("WeChat login button could not be activated.", file=sys.stderr)
            return 1
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

    print("No unique WeChat login button found. Open WeChat to complete login if needed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
