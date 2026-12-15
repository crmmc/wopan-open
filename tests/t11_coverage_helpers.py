"""Shared helpers for T11 coverage-focused UI tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import openwopan.ui.main_window as main_window_module


def set_task_busy(window: Any, tag: str) -> None:
    window._tasks._entries[(tag, None)] = SimpleNamespace(tag=tag, key=None)


def clear_task_busy(window: Any, tag: str) -> None:
    window._tasks._entries.pop((tag, None), None)


def info_bar_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    def make(kind: str):
        def call(title: str, content: str, parent: object = None, **_kwargs: object) -> None:
            calls.append((kind, title, content))

        return call

    monkeypatch.setattr(
        main_window_module,
        "InfoBar",
        SimpleNamespace(
            info=make("info"),
            warning=make("warning"),
            error=make("error"),
            success=make("success"),
        ),
    )
    return calls
