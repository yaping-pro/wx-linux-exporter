#!/usr/bin/env python3
"""Unit tests for bin/wechat_auto_login.py (no real AT-SPI required)."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wechat_auto_login  # noqa: E402


class _FakeStateSet:
    def __init__(self, states: set[str]) -> None:
        self._states = states

    def contains(self, state: str) -> bool:
        return state in self._states


class _FakeAction:
    def __init__(self, names: list[str]) -> None:
        self._names = names
        self.called: list[int] = []

    def get_n_actions(self) -> int:
        return len(self._names)

    def get_action_name(self, idx: int) -> str:
        return self._names[idx]

    def do_action(self, idx: int) -> bool:
        self.called.append(idx)
        return True


class _FakeNode:
    def __init__(self, role: str, name: str, states: set[str], actions: list[str] | None = None, children=None):
        self._role = role
        self._name = name
        self._states = _FakeStateSet(states)
        self._action = _FakeAction(actions) if actions is not None else None
        self._children = list(children or [])

    def get_child_count(self) -> int:
        return len(self._children)

    def get_child_at_index(self, idx: int):
        return self._children[idx]

    def get_role(self) -> str:
        return self._role

    def get_name(self) -> str:
        return self._name

    def get_state_set(self):
        return self._states

    def get_action_iface(self):
        return self._action


class _FakeAtspi:
    class Role:
        PUSH_BUTTON = "PUSH_BUTTON"
        FRAME = "FRAME"
        DIALOG = "DIALOG"
        WINDOW = "WINDOW"

    class StateType:
        VISIBLE = "VISIBLE"
        SHOWING = "SHOWING"
        ENABLED = "ENABLED"
        SENSITIVE = "SENSITIVE"
        FOCUSED = "FOCUSED"


class WeChatAutoLoginTest(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(wechat_auto_login.main(["1234"]), 0)

    def test_requires_login_page_marker(self) -> None:
        btn_states = {"VISIBLE", "SHOWING", "ENABLED", "SENSITIVE"}
        login_btn = _FakeNode("PUSH_BUTTON", "进入微信", btn_states, ["press"])
        win = _FakeNode("FRAME", "WeChat", set(), children=[login_btn])
        # Without proxy-settings marker, must return empty
        self.assertEqual(wechat_auto_login.window_login_actions(_FakeAtspi, win, 1e18), [])

        marker_btn = _FakeNode("PUSH_BUTTON", "网络代理设置", btn_states, ["press"])
        win_with_marker = _FakeNode("FRAME", "WeChat", set(), children=[marker_btn, login_btn])
        matches = wechat_auto_login.window_login_actions(_FakeAtspi, win_with_marker, 1e18)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][2], 0)

    def test_direct_action_activation(self) -> None:
        btn_states = {"VISIBLE", "SHOWING", "ENABLED", "SENSITIVE"}
        login_btn = _FakeNode("PUSH_BUTTON", "Log In", btn_states, ["press"])
        match = (login_btn, login_btn.get_action_iface(), 0, None)
        self.assertTrue(wechat_auto_login.activate_login(_FakeAtspi, 42, match))
        self.assertEqual(login_btn.get_action_iface().called, [0])


if __name__ == "__main__":
    unittest.main()
