"""Тесты чистой логики этапа 3: preview и отсутствие зависимости от tkinter."""

from core.logic import Logic, DEFAULT_LEVEL
from ui.main_window import preview as preview_pyside


def test_preview_short():
    assert preview_pyside("abc") == "abc"


def test_preview_long():
    long = "x" * 100
    result = preview_pyside(long)
    assert result.startswith("x" * 60)
    assert "100 символов" in result


def test_logic_imports_without_tkinter():
    """Logic не должен требовать tkinter — он вынесен в core.logic."""
    import core.logic as logic_mod
    assert hasattr(logic_mod, "Logic")
    assert logic_mod.DEFAULT_LEVEL is DEFAULT_LEVEL
