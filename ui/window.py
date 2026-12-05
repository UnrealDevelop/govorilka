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

    room_ids = {"host": None, "guest": None}
    chats = {}
    ticket_text = {"value": ""}
    answer_text = {"value": ""}
    mute_state = {"muted": False}
    mute_buttons = []

    host_frame = ttk.Frame(nb)
    guest_frame = ttk.Frame(nb)
    nb.add(host_frame, text="Хост")
    nb.add(guest_frame, text="Гость")

    def copy_text(text, note=None):
        if text:
            window.clipboard_clear()
            window.clipboard_append(text)
            if note:
                note()

    def paste_into(entry):
        try:
            text = window.clipboard_get()
        except tk.TclError:
            return
        entry.delete(0, "end")
        entry.insert(0, text)

    def set_preview(widget, text):
        widget.config(state="normal")
        widget.delete(0, "end")
        widget.insert(0, preview(text))
        widget.config(state="readonly")

    def toggle_mute():
        mute_state["muted"] = not mute_state["muted"]
        commands.put({"kind": "mute", "muted": mute_state["muted"]})
        label = "Включить микрофон" if mute_state["muted"] else "Выключить микрофон"
        for btn in mute_buttons:
            btn.config(text=label)

    # --- выбор устройств ---
    device_frame = ttk.Frame(window)
    device_frame.pack(fill="x", padx=6, pady=2)
    ttk.Label(device_frame, text="Микрофон:").pack(side="left")
    mic_box = ttk.Combobox(device_frame, state="readonly", width=42)
    mic_box.pack(side="left", padx=4)
    ttk.Label(device_frame, text="Динамики:").pack(side="left", padx=(10, 0))
    spk_box = ttk.Combobox(device_frame, state="readonly", width=42)
    spk_box.pack(side="left", padx=4)

    device_index = {"in": {"По умолчанию": None}, "out": {"По умолчанию": None}}

    def apply_devices(_event=None):
        commands.put({
            "kind": "set_devices",
            "in_device": device_index["in"].get(mic_box.get()),
            "out_device": device_index["out"].get(spk_box.get()),
        })

    mic_box.bind("<<ComboboxSelected>>", apply_devices)
    spk_box.bind("<<ComboboxSelected>>", apply_devices)
    commands.put({"kind": "list_devices"})

    # --- вкладка хоста ---
    host_status = ttk.Label(host_frame, text="комната не создана")
    host_status.pack(anchor="w", padx=6, pady=2)

    host_row1 = ttk.Frame(host_frame)
    host_row1.pack(fill="x", padx=6)
    ttk.Button(host_row1, text="Создать комнату",
               command=guard(lambda: commands.put({"kind": "create_room"}))
               ).pack(side="left")

    def new_invitation():
        if room_ids["host"]:
            commands.put({"kind": "new_invitation", "room_id": room_ids["host"]})

    ttk.Button(host_row1, text="Новое приглашение (ещё гостю)",
               command=guard(new_invitation)).pack(side="left", padx=4)

    mute_btn_host = ttk.Button(host_frame, text="Выключить микрофон",
                               command=guard(toggle_mute))
    mute_btn_host.pack(anchor="w", padx=6, pady=2)
    mute_buttons.append(mute_btn_host)

    ttk.Label(host_frame, text="Приглашение для гостя:").pack(anchor="w", padx=6, pady=(6, 0))
    inv_row = ttk.Frame(host_frame)
    inv_row.pack(fill="x", padx=6)
    inv_preview = ttk.Entry(inv_row, state="readonly")
    inv_preview.pack(side="left", fill="x", expand=True)
    ttk.Button(inv_row, text="Скопировать приглашение",
               command=guard(lambda: copy_text(
                   ticket_text["value"],
                   note=lambda: host_status.config(
                       text="приглашение скопировано — отправьте его гостю")))
               ).pack(side="left", padx=4)

    ttk.Label(host_frame, text="Ответ гостя:").pack(anchor="w", padx=6, pady=(6, 0))
    ans_row = ttk.Frame(host_frame)
    ans_row.pack(fill="x", padx=6)
    ans_entry = ttk.Entry(ans_row)
    ans_entry.pack(side="left", fill="x", expand=True)
    ttk.Button(ans_row, text="Вставить ответ",
               command=guard(lambda: paste_into(ans_entry))).pack(side="left", padx=2)

    def add_answer():
        commands.put({"kind": "add_answer", "answer": ans_entry.get().strip()})
        ans_entry.delete(0, "end")

    ttk.Button(ans_row, text="Принять ответ",
               command=guard(add_answer)).pack(side="left")

    host_chat = scrolledtext.ScrolledText(host_frame, height=10, state="disabled")
    host_chat.pack(fill="both", expand=True, padx=6, pady=4)

    host_row2 = ttk.Frame(host_frame)
    host_row2.pack(fill="x", padx=6, pady=4)
    host_entry = ttk.Entry(host_row2)
    host_entry.pack(side="left", fill="x", expand=True)

    def send_host(event=None):
        text = host_entry.get().strip()
        if text and room_ids["host"]:
            commands.put({"kind": "broadcast", "room_id": room_ids["host"], "text": text})
            host_entry.delete(0, "end")

    ttk.Button(host_row2, text="Отправить",
               command=guard(send_host)).pack(side="left", padx=4)
    host_entry.bind("<Return>", send_host)

    # --- вкладка гостя ---
    guest_status = ttk.Label(guest_frame, text="приглашение не получено")
    guest_status.pack(anchor="w", padx=6, pady=2)

    mute_btn_guest = ttk.Button(guest_frame, text="Выключить микрофон",
                                command=guard(toggle_mute))
    mute_btn_guest.pack(anchor="w", padx=6, pady=2)
    mute_buttons.append(mute_btn_guest)

    ttk.Label(guest_frame, text="Приглашение хоста:").pack(anchor="w", padx=6)
    inv_row2 = ttk.Frame(guest_frame)
    inv_row2.pack(fill="x", padx=6)
    inv_entry = ttk.Entry(inv_row2)
    inv_entry.pack(side="left", fill="x", expand=True)
    ttk.Button(inv_row2, text="Вставить приглашение",
               command=guard(lambda: paste_into(inv_entry))).pack(side="left", padx=2)

    def connect():
        commands.put({"kind": "accept_invitation", "ticket": inv_entry.get().strip()})

    ttk.Button(inv_row2, text="Подключиться",
               command=guard(connect)).pack(side="left")

    ttk.Label(guest_frame, text="Ответ для хоста — верните эту строку хосту:").pack(
        anchor="w", padx=6, pady=(6, 0))
    ans_row2 = ttk.Frame(guest_frame)
    ans_row2.pack(fill="x", padx=6)
    ans_preview = ttk.Entry(ans_row2, state="readonly")
    ans_preview.pack(side="left", fill="x", expand=True)
    ttk.Button(ans_row2, text="Скопировать ответ",
               command=guard(lambda: copy_text(
                   answer_text["value"],
                   note=lambda: guest_status.config(
                       text="ответ скопирован — верните эту строку хосту")))
               ).pack(side="left", padx=4)

    guest_chat = scrolledtext.ScrolledText(guest_frame, height=10, state="disabled")
    guest_chat.pack(fill="both", expand=True, padx=6, pady=4)

    guest_row = ttk.Frame(guest_frame)
    guest_row.pack(fill="x", padx=6, pady=4)
    guest_entry = ttk.Entry(guest_row)
    guest_entry.pack(side="left", fill="x", expand=True)

    def send_guest(event=None):
        text = guest_entry.get().strip()
        if text and room_ids["guest"]:
            commands.put({"kind": "broadcast", "room_id": room_ids["guest"], "text": text})
            guest_entry.delete(0, "end")

    ttk.Button(guest_row, text="Отправить",
               command=guard(send_guest)).pack(side="left", padx=4)
    guest_entry.bind("<Return>", send_guest)

    def log_chat(chat, line):
        chat.configure(state="normal")
        chat.insert("end", line + "\n")
        chat.see("end")
        chat.configure(state="disabled")

    def poll():
        try:
            while True:
                ev = events.get_nowait()
                k = ev["kind"]
                if k == "invitation":
                    room_ids["host"] = ev["room_id"]
                    chats[ev["room_id"]] = host_chat
                    ticket_text["value"] = ev["ticket"]
                    set_preview(inv_preview, ev["ticket"])
                    host_status.config(
                        text=f"комната {ev['room_id']} — отправьте приглашение гостю")
                elif k == "answer_ticket":
                    if ev["room_id"]:
                        room_ids["guest"] = ev["room_id"]
                        chats[ev["room_id"]] = guest_chat
                        answer_text["value"] = ev["answer"]
                        set_preview(ans_preview, ev["answer"])
                        guest_status.config(text="ответ готов — верните эту строку хосту")
                elif k == "status":
                    if ev.get("tab") == "host":
                        host_status.config(text=ev["text"])
                elif k == "peer_joined":
                    chat = chats.get(ev["room_id"])
                    if chat:
                        log_chat(chat, f"*** участник подключился ({ev['peer_id']})")
                elif k == "conn_state":
                    chat = chats.get(ev["room_id"])
                    if chat:
                        log_chat(chat, f"*** соединение: {ev['state']}")
                elif k == "text":
                    chat = chats.get(ev["room_id"])
                    if chat:
                        log_chat(chat, f"[{ev['peer_id']}] {ev['text']}")
                elif k == "devices":
                    for side, box, items in (
                        ("in", mic_box, ev["inputs"]),
                        ("out", spk_box, ev["outputs"]),
                    ):
                        device_index[side] = {"По умолчанию": None}
                        device_index[side].update({n: i for i, n in items})
                        box["values"] = ["По умолчанию"] + [n for _, n in items]
                        if box.get() == "":
                            box.set("По умолчанию")
                elif k == "error":
                    log_chat(host_chat, f"ОШИБКА: {ev['message']}")
                    log_chat(guest_chat, f"ОШИБКА: {ev['message']}")
        except queue.Empty:
            pass
        window.after(100, poll)

    # Ctrl+C/V/X по кодам клавиш (Windows)
    if window.tk.call("tk", "windowingsystem") == "win32":
        def bind_layout_safe(widget):
            def handler(event):
                if not (event.state & 0x0004):
                    return
                action = {67: "<<Copy>>", 86: "<<Paste>>", 88: "<<Cut>>"}.get(event.keycode)
                if action is None:
                    return
                widget.event_generate(action)
                return "break"
            widget.bind("<KeyPress>", handler)

        for w in (inv_preview, ans_entry, host_chat, host_entry,
                  inv_entry, ans_preview, guest_chat, guest_entry):
            bind_layout_safe(w)

    def on_close():
        swarm = logic.swarm
        if swarm is not None:
            try:
                if swarm.mic is not None:
                    swarm.mic.stop()
                if swarm.speaker is not None:
                    swarm.speaker.close()
            except Exception:
                log_exception(context="Ошибка при остановке звука перед выходом")
        window.destroy()

    window.protocol("WM_DELETE_WINDOW", on_close)
    poll()
    window.mainloop()
