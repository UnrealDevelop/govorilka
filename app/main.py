"""Govorilka — точка входа (этап 3, PySide6)."""

from core.crashlog import install

install()

WINDOW_TITLE = "Govorilka"


def main():
    from PySide6.QtWidgets import QApplication
    from ui.main_window import MainWindow

    app = QApplication([])
    window = MainWindow()
    window.show()
    app.exec()


if __name__ == "__main__":
    main()
