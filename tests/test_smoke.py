"""Простые тесты, что пакет app импортируется и точка входа на месте."""

def test_package_imports():
    import app.main as m
    assert m.WINDOW_TITLE == "Govorilka"
    assert callable(m.main)  # Теперь проверяем функцию main (PySide6), а не build_window
