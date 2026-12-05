"""Минимальный UI этапа 1-2 (tkinter). Оставлен для обратной совместимости;
на этапе 3 основной интерфейс — ui/main_window.py (PySide6).

UI не знает о WebRTC: шлёт команды в очередь и разбирает события.
"""

import asyncio
import queue
import threading

import tkinter as tk
from tkinter import scrolledtext, ttk

from core.crashlog import guard, log_exception
from core.events import post
from core.logic import Logic, DEFAULT_LEVEL
from core.privacy import PrivacyLevel, ice_servers_for
from core.rooms import RoomError
from core.swarm import Swarm
from core.tickets import decode_ticket

PREVIEW_LEN = 60


def preview(text, limit=PREVIEW_LEN):
    """Короткое читаемое превью длинного тикета."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]} … (всего {len(text)} символов)"


def run_app(build_window):
    commands = queue.Queue()
    events = queue.Queue()
    logic = Logic(commands, events)
    threading.Thread(target=logic.run_blocking, daemon=True).start()

    window = build_window()
    nb = ttk.Notebook(window)
    nb.pack(fill="both", expand=True)

    # ... (остальной код tkinter-интерфейса без изменений) ...
