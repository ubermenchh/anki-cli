from __future__ import annotations

import builtins
import importlib
import runpy
import sys

import pytest

import anki_cli.tui as tui_pkg
import anki_cli.tui.colors as colors


def test_main_module_invokes_cli_main(monkeypatch) -> None:
    called = {"count": 0}

    def fake_main() -> None:
        called["count"] += 1

    monkeypatch.setattr("anki_cli.cli.app.main", fake_main)
    runpy.run_module("anki_cli.__main__", run_name="__main__")

    assert called["count"] == 1


def test_text_and_fg_are_aliases() -> None:
    assert colors.TEXT == colors.FG


def test_colors_module_imports_without_textual(monkeypatch) -> None:
    """Regression for #120: colors.py must stay pure Python so REPL works without textual."""
    real_import = builtins.__import__

    def block_textual(name: str, globals=None, locals=None, fromlist=(), level=0):
        if name == "textual" or name.startswith("textual."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", block_textual)
    monkeypatch.setattr(tui_pkg, "colors", colors)
    monkeypatch.delitem(sys.modules, "anki_cli.tui.colors", raising=False)

    reloaded = importlib.import_module("anki_cli.tui.colors")
    assert reloaded.BLUE == "#7aa2f7"
    assert reloaded.TEXT == reloaded.FG


def test_repl_module_imports_without_textual(monkeypatch) -> None:
    """Regression for #120: anki_cli.tui.repl must import cleanly when textual is absent."""
    pytest.importorskip("prompt_toolkit")
    pytest.importorskip("markdownify")

    real_import = builtins.__import__

    def block_textual(name: str, globals=None, locals=None, fromlist=(), level=0):
        if name == "textual" or name.startswith("textual."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", block_textual)
    monkeypatch.delitem(sys.modules, "anki_cli.tui.colors", raising=False)
    monkeypatch.delitem(sys.modules, "anki_cli.tui.repl", raising=False)

    reloaded = importlib.import_module("anki_cli.tui.repl")
    assert callable(reloaded.run_repl)
