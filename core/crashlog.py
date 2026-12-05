"""Журнал ошибок: пишет traceback в govorilka_error.log рядом с программой.

В exe, собранном без консоли, необработанные исключения исчезают бесследно.
Этот модуль перехватывает их и сохраняет в текстовый файл, который всегда
можно открыть блокнотом и прислать целиком.
"""

import os
import sys
import traceback
from datetime import datetime

LOG_NAME = "govorilka_error.log"


def _log_path():
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), LOG_NAME)
    return os.path.join(os.getcwd(), LOG_NAME)


def log_exception(exc_info=None, context=""):
    if exc_info is None:
        exc_info = sys.exc_info()
    lines = ["", "=" * 60, datetime.now().strftime("%Y-%m-%d %H:%M:%S")]
    if context:
        lines.append(context)
    lines.extend(traceback.format_exception(*exc_info))
    try:
        with open(_log_path(), "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass
    return _log_path()


def _show_message(path):
    # Сначала пробуем PySide6 (современный UI)
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication.instance()
        if app is not None:
            QMessageBox.warning(None, "Govorilka",
                                "Произошла ошибка. Подробности записаны в файл:\n" + path)
            return
    except Exception:
        pass

    # Fallback: tkinter (если PySide6 недоступен)
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showwarning("Govorilka",
                               "Произошла ошибка. Подробности записаны в файл:\n" + path)
        root.destroy()
    except Exception:
        pass


def guard(fn):
    """Обёртка для обработчиков кнопок: ошибка не исчезает, а попадает в журнал."""

    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            path = log_exception(context="Обработчик: " + getattr(fn, "__name__", "?"))
            _show_message(path)

    return wrapper


def install():
    """Подключает журнал к необработанным исключениям (падения при старте)."""

    def hook(exc_type, exc_value, exc_tb):
        log_exception((exc_type, exc_value, exc_tb),
                      context="Необработанное исключение")

    sys.excepthook = hook
