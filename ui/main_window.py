"""Полный UI на PySide6 (этап 3).

Не знает о WebRTC: шлёт команды в очередь и разбирает события.
Логика вынесена в core.logic.Logic и работает в отдельном потоке,
поэтому окно не замерзает.
"""

import queue
import threading

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QTabWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QTextEdit, QComboBox, QCheckBox,
    QSlider, QGroupBox, QMessageBox, QListWidget, QListWidgetItem,
)

from core.crashlog import guard, log_exception
from core.events import post
from core.logic import Logic, DEFAULT_LEVEL
from core.privacy import PrivacyLevel
from core.rooms import RoomError


def preview(text, limit=60):
    """Короткое читаемое превью длинного тикета."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]} … (всего {len(text)} символов)"


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Govorilka")
        self.resize(900, 700)

        self.commands = queue.Queue()
        self.events = queue.Queue()
        self.logic = Logic(self.commands, self.events)
        self.logic_thread = threading.Thread(target=self.logic.run_blocking, daemon=True)
        self.logic_thread.start()

        self.room_ids = {"host": None, "guest": None}
        self.chats = {}  # room_id -> QTextEdit
        self.ticket_text = ""
        self.answer_text = ""
        self.mute_state = False
        self.mute_buttons = []

        self._build_ui()
        self._start_polling()
        self.commands.put({"kind": "list_devices"})

    # ---------- построение интерфейса ----------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        # --- выбор устройств (общий) ---
        dev_group = QGroupBox("Устройства")
        dev_layout = QHBoxLayout(dev_group)
        dev_layout.addWidget(QLabel("Микрофон:"))
        self.mic_box = QComboBox()
        self.mic_box.addItem("По умолчанию", None)
        dev_layout.addWidget(self.mic_box, 1)

        dev_layout.addWidget(QLabel("Динамики:"))
        self.spk_box = QComboBox()
        self.spk_box.addItem("По умолчанию", None)
        dev_layout.addWidget(self.spk_box, 1)

        self.mic_box.currentIndexChanged.connect(self._apply_devices)
        self.spk_box.currentIndexChanged.connect(self._apply_devices)

        main_layout.addWidget(dev_group)

        # --- вкладки ---
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs, 1)

        self.host_tab = QWidget()
        self.guest_tab = QWidget()
        self.tabs.addTab(self.host_tab, "Хост")
        self.tabs.addTab(self.guest_tab, "Гость")

        self._build_host_tab()
        self._build_guest_tab()
        self._build_settings_tab()

    def _build_host_tab(self):
        layout = QVBoxLayout(self.host_tab)

        self.host_status = QLabel("комната не создана")
        layout.addWidget(self.host_status)

        row1 = QHBoxLayout()
        btn_create = QPushButton("Создать комнату")
        btn_create.clicked.connect(guard(lambda: self.commands.put({"kind": "create_room"})))
        row1.addWidget(btn_create)

        btn_new_inv = QPushButton("Новое приглашение (ещё гостю)")
        btn_new_inv.clicked.connect(guard(self._new_invitation))
        row1.addWidget(btn_new_inv)
        layout.addLayout(row1)

        btn_mute = QPushButton("Выключить микрофон")
        btn_mute.clicked.connect(guard(self._toggle_mute))
        self.mute_buttons.append(btn_mute)
        layout.addWidget(btn_mute)

        # приглашение
        layout.addWidget(QLabel("Приглашение для гостя:"))
        inv_row = QHBoxLayout()
        self.inv_preview = QLineEdit()
        self.inv_preview.setReadOnly(True)
        inv_row.addWidget(self.inv_preview, 1)
        btn_copy_inv = QPushButton("Скопировать приглашение")
        btn_copy_inv.clicked.connect(guard(lambda: self._copy_text(
            self.ticket_text, "приглашение скопировано — отправьте его гостю", self.host_status)))
        inv_row.addWidget(btn_copy_inv)
        layout.addLayout(inv_row)

        # ответ гостя
        layout.addWidget(QLabel("Ответ гостя:"))
        ans_row = QHBoxLayout()
        self.ans_entry = QLineEdit()
        ans_row.addWidget(self.ans_entry, 1)
        btn_paste_ans = QPushButton("Вставить ответ")
        btn_paste_ans.clicked.connect(guard(lambda: self._paste_into(self.ans_entry)))
        ans_row.addWidget(btn_paste_ans)
        btn_add_ans = QPushButton("Принять ответ")
        btn_add_ans.clicked.connect(guard(self._add_answer))
        ans_row.addWidget(btn_add_ans)
        layout.addLayout(ans_row)

        # чат
        self.host_chat = QTextEdit()
        self.host_chat.setReadOnly(True)
        layout.addWidget(self.host_chat, 1)

        send_row = QHBoxLayout()
        self.host_entry = QLineEdit()
        self.host_entry.returnPressed.connect(guard(self._send_host))
        send_row.addWidget(self.host_entry, 1)
        btn_send = QPushButton("Отправить")
        btn_send.clicked.connect(guard(self._send_host))
        send_row.addWidget(btn_send)
        layout.addLayout(send_row)

    def _build_guest_tab(self):
        layout = QVBoxLayout(self.guest_tab)

        self.guest_status = QLabel("приглашение не получено")
        layout.addWidget(self.guest_status)

        btn_mute = QPushButton("Выключить микрофон")
        btn_mute.clicked.connect(guard(self._toggle_mute))
        self.mute_buttons.append(btn_mute)
        layout.addWidget(btn_mute)

        layout.addWidget(QLabel("Приглашение хоста:"))
        inv_row = QHBoxLayout()
        self.inv_entry = QLineEdit()
        inv_row.addWidget(self.inv_entry, 1)
        btn_paste_inv = QPushButton("Вставить приглашение")
        btn_paste_inv.clicked.connect(guard(lambda: self._paste_into(self.inv_entry)))
        inv_row.addWidget(btn_paste_inv)
        btn_connect = QPushButton("Подключиться")
        btn_connect.clicked.connect(guard(self._connect))
        inv_row.addWidget(btn_connect)
        layout.addLayout(inv_row)

        layout.addWidget(QLabel("Ответ для хоста — верните эту строку хосту:"))
        ans_row = QHBoxLayout()
        self.ans_preview = QLineEdit()
        self.ans_preview.setReadOnly(True)
        ans_row.addWidget(self.ans_preview, 1)
        btn_copy_ans = QPushButton("Скопировать ответ")
        btn_copy_ans.clicked.connect(guard(lambda: self._copy_text(
            self.answer_text, "ответ скопирован — верните эту строку хосту", self.guest_status)))
        ans_row.addWidget(btn_copy_ans)
        layout.addLayout(ans_row)

        self.guest_chat = QTextEdit()
        self.guest_chat.setReadOnly(True)
        layout.addWidget(self.guest_chat, 1)

        send_row = QHBoxLayout()
        self.guest_entry = QLineEdit()
        self.guest_entry.returnPressed.connect(guard(self._send_guest))
        send_row.addWidget(self.guest_entry, 1)
        btn_send = QPushButton("Отправить")
        btn_send.clicked.connect(guard(self._send_guest))
        send_row.addWidget(btn_send)
        layout.addLayout(send_row)

    def _build_settings_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)

        # --- ползунок приватности ---
        group_priv = QGroupBox("Приватность соединения")
        priv_layout = QVBoxLayout(group_priv)

        self.privacy_slider = QSlider(Qt.Horizontal)
        self.privacy_slider.setMinimum(0)
        self.privacy_slider.setMaximum(2)
        self.privacy_slider.setValue(1)  # по умолчанию «ограниченная»
        self.privacy_slider.setTickPosition(QSlider.TicksBelow)
        self.privacy_slider.setTickInterval(1)
        self.privacy_slider.valueChanged.connect(self._privacy_changed)
        priv_layout.addWidget(self.privacy_slider)

        self.privacy_desc = QLabel()
        priv_layout.addWidget(self.privacy_desc)
        self._update_privacy_desc(1)

        layout.addWidget(group_priv)

        # --- галка хранения ---
        self.storage_check = QCheckBox("Хранить данные на диске")
        self.storage_check.setChecked(False)
        self.storage_check.stateChanged.connect(self._storage_toggled)
        layout.addWidget(self.storage_check)

        self.storage_note = QLabel(
            "В режиме «полная» хранение данных недоступно — "
            "раздел будет зачёркнут."
        )
        self.storage_note.setStyleSheet("color: gray;")
        layout.addWidget(self.storage_note)

        layout.addStretch(1)
        self.tabs.addTab(tab, "Настройки")

    # ---------- обработчики ----------

    def _new_invitation(self):
        if self.room_ids["host"]:
            self.commands.put({"kind": "new_invitation", "room_id": self.room_ids["host"]})

    def _toggle_mute(self):
        self.mute_state = not self.mute_state
        self.commands.put({"kind": "mute", "muted": self.mute_state})
        label = "Включить микрофон" if self.mute_state else "Выключить микрофон"
        for btn in self.mute_buttons:
            btn.setText(label)

    def _copy_text(self, text, note=None, status_label=None):
        if text:
            QApplication.clipboard().setText(text)
            if note and status_label:
                status_label.setText(note)

    def _paste_into(self, entry):
        text = QApplication.clipboard().text()
        if text:
            entry.setText(text)

    def _add_answer(self):
        text = self.ans_entry.text().strip()
        if text:
            self.commands.put({"kind": "add_answer", "answer": text})
            self.ans_entry.clear()

    def _connect(self):
        ticket = self.inv_entry.text().strip()
        if ticket:
            self.commands.put({"kind": "accept_invitation", "ticket": ticket})

    def _send_host(self):
        text = self.host_entry.text().strip()
        if text and self.room_ids["host"]:
            self.commands.put({"kind": "broadcast", "room_id": self.room_ids["host"], "text": text})
            # ДОБАВЛЕНО: эхо для хоста
            self._log_chat(self.host_chat, f"[Я] {text}")
            self.host_entry.clear()

    def _send_guest(self):
        text = self.guest_entry.text().strip()
        if text and self.room_ids["guest"]:
            self.commands.put({"kind": "broadcast", "room_id": self.room_ids["guest"], "text": text})
            # ДОБАВЛЕНО: эхо для гостя
            self._log_chat(self.guest_chat, f"[Я] {text}")
            self.guest_entry.clear()

    def _apply_devices(self):
        self.commands.put({
            "kind": "set_devices",
            "in_device": self.mic_box.currentData(),
            "out_device": self.spk_box.currentData(),
        })

    def _privacy_changed(self, value):
        levels = [PrivacyLevel.FULL, PrivacyLevel.RESTRICTED, PrivacyLevel.LOW]
        self.logic.level = levels[value]
        self._update_privacy_desc(value)
        self._update_storage_state()

    def _update_privacy_desc(self, value):
        desc = [
            "Полная: без сторонних серверов. Соединение только в локальной сети или при белом IP.",
            "Ограниченная: публичные STUN-серверы узнают внешний IP, трафик идёт напрямую.",
            "Низкая: публичные TURN-серверы как запасной вариант. Надёжность не гарантируется.",
        ]
        self.privacy_desc.setText(desc[value])

    def _storage_toggled(self, state):
        # Заглушка: реальное хранение появится на этапе 6.
        # Сейчас просто запоминаем выбор.
        pass

    def _update_storage_state(self):
        # В режиме «полная» (индекс 0) раздел хранения зачёркивается.
        if self.privacy_slider.value() == 0:
            self.storage_check.setEnabled(False)
            self.storage_check.setStyleSheet("text-decoration: line-through; color: gray;")
            self.storage_note.setText("недоступно в полной приватности")
            self.storage_note.setStyleSheet("color: red;")
        else:
            self.storage_check.setEnabled(True)
            self.storage_check.setStyleSheet("")
            self.storage_note.setText("")
            self.storage_note.setStyleSheet("color: gray;")

    # ---------- опрос событий ----------

    def _start_polling(self):
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll_events)
        self.timer.start(100)

    def _poll_events(self):
        try:
            while True:
                ev = self.events.get_nowait()
                self._handle_event(ev)
        except queue.Empty:
            pass

    def _handle_event(self, ev):
        k = ev["kind"]
        if k == "invitation":
            self.room_ids["host"] = ev["room_id"]
            self.chats[ev["room_id"]] = self.host_chat
            self.ticket_text = ev["ticket"]
            self.inv_preview.setText(preview(ev["ticket"]))
            self.host_status.setText(f"комната {ev['room_id']} — отправьте приглашение гостю")
        elif k == "answer_ticket":
            if ev["room_id"]:
                self.room_ids["guest"] = ev["room_id"]
                self.chats[ev["room_id"]] = self.guest_chat
                self.answer_text = ev["answer"]
                self.ans_preview.setText(preview(ev["answer"]))
                self.guest_status.setText("ответ готов — верните эту строку хосту")
        elif k == "status":
            if ev.get("tab") == "host":
                self.host_status.setText(ev["text"])
        elif k == "peer_joined":
            chat = self.chats.get(ev["room_id"])
            if chat:
                self._log_chat(chat, f"*** участник подключился ({ev['peer_id']})")
        elif k == "conn_state":
            chat = self.chats.get(ev["room_id"])
            if chat:
                self._log_chat(chat, f"*** соединение: {ev['state']}")
        elif k == "text":
            chat = self.chats.get(ev["room_id"])
            if chat:
                self._log_chat(chat, f"[{ev['peer_id']}] {ev['text']}")
        elif k == "devices":
            self._fill_devices(ev["inputs"], ev["outputs"])
        elif k == "error":
            self._log_chat(self.host_chat, f"ОШИБКА: {ev['message']}")
            self._log_chat(self.guest_chat, f"ОШИБКА: {ev['message']}")

    def _fill_devices(self, inputs, outputs):
        self.mic_box.clear()
        self.mic_box.addItem("По умолчанию", None)
        for idx, name in inputs:
            self.mic_box.addItem(name, idx)

        self.spk_box.clear()
        self.spk_box.addItem("По умолчанию", None)
        for idx, name in outputs:
            self.spk_box.addItem(name, idx)

    def _log_chat(self, chat, line):
        chat.append(line)

    def closeEvent(self, event):
        """Закрытие окна: останавливаем звук, затем выходим."""
        swarm = self.logic.swarm
        if swarm is not None:
            try:
                if swarm.mic is not None:
                    swarm.mic.stop()
                if swarm.speaker is not None:
                    swarm.speaker.close()
            except Exception:
                log_exception(context="Ошибка при остановке звука перед выходом")
        event.accept()
