"""Журнал ошибок: пишет traceback в govorilka_error.log рядом с программой."""

import os
import sys
import traceback
from datetime import datetime

LOG_NAME = "govorilka_error.log"
_WRITE_TO_DISK = True

def set_disk_writes(enabled: bool):
    """Включает или выключает запись логов на диск (для режима полной приватности)."""
    global _WRITE_TO_DISK
    _WRITE_TO_DISK = enabled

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
    
    text = "\n".join(lines) + "\n"
    
    if not _WRITE_TO_DISK:
        # В полной приватности пишем только в stderr (в консоль)
        sys.stderr.write(text)
        return "stderr"
        
    path = _log_path()
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass
    return path

def _show_message(path):
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        app = QApplication.instance()
        if app is not None:
            QMessageBox.warning(None, "Govorilka",
                                "Произошла ошибка. Подробности записаны в файл:\n" + path)
            return
    except Exception:
        pass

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
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            path = log_exception(context="Обработчик: " + getattr(fn, "__name__", "?"))
            if path != "stderr":
                _show_message(path)
    return wrapper

def install():
    def hook(exc_type, exc_value, exc_tb):
        path = log_exception((exc_type, exc_value, exc_tb),
                             context="Необработанное исключение")
        if path != "stderr":
            _show_message(path)
    sys.excepthook = hook
