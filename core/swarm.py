"""Swarm — обязательный фасад над WebRTC.

UI и прикладной код НЕ работают с RTCPeerConnection напрямую.
Все сетевые события публикуются в одну общую очередь для UI.

Этап 2: к каждому соединению добавлен голос. Один MicTrack на программу
(микрофон) добавляется в каждое соединение, один Speaker на программу
воспроизводит входящий трек собеседника. Для 1-на-1 этого достаточно;
микшер для 3-4 участников появится на этапе 4.

Сторож аудио: Bluetooth-гарнитуры переключают профили и прибивают
открытые потоки, поэтому диагностика каждые 2 секунды проверяет оба
потока и переоткрывает любой, чьё состояние не «активен». Если микрофон
не поднимается два цикла подряд — переупорядочивание: закрыть вывод,
поднять захват, заново открыть вывод (гонка профилей часто снимается
именно порядком открытия).

Ручной выбор устройств: индексы PortAudio хранятся в Swarm; смена
устройства переоткрывает соответствующий поток немедленно.
"""

import asyncio
import itertools
import uuid

from aiortc import (RTCConfiguration, RTCIceServer, RTCPeerConnection,
                    RTCSessionDescription)

from .crashlog import log_exception
from .events import post
from .media import MicTrack, Speaker
from .protocol import TEXT, decode, encode
from .rooms import RoomBook, RoomError
from .tickets import decode_ticket, encode_ticket

CHANNEL_NAME = "govorilka"
DIAG_INTERVAL = 2.0  # период диагностических сообщений, секунды


class PeerHandle:
    def __init__(self, peer_id, room_id, pc):
        self.peer_id = peer_id
        self.room_id = room_id
        self.pc = pc
        self.channel = None

    def send_raw(self, raw):
        if self.channel is not None and self.channel.readyState == "open":
            self.channel.send(raw)


class Swarm:
    def __init__(self, ice_servers, events, book=None,
                 in_device=None, out_device=None):
        self.ice_servers = ice_servers
        self.events = events
        self.book = book if book is not None else RoomBook()
        # inv_id -> handle: хост ждёт ответ по каждому выписанному приглашению
        self.pending = {}
        self._seq = itertools.count(1)
        self.swarm_id = uuid.uuid4().hex[:12]
        # аудио (этап 2): устройства открываются только при установке связи
        self.mic = None
        self.speaker = None
        self._muted = False
        self._diag_task = None
        self._diag_room = None
        self._mic_fail_streak = 0
        self._audio_started = False
        self.in_device = in_device
        self.out_device = out_device

    def _new_pc(self):
        servers = [
            RTCIceServer(
                urls=cfg["urls"],
                username=cfg.get("username"),
                credential=cfg.get("credential"),
            )
            for cfg in self.ice_servers
            if cfg.get("urls")
        ]
        return RTCPeerConnection(RTCConfiguration(servers))

    def _mic_track(self):
        if self.mic is None:
            self.mic = MicTrack()
            self.mic.set_muted(self._muted)
            self.mic.set_device(self.in_device)
        return self.mic

    def _speaker(self):
        if self.speaker is None:
            self.speaker = Speaker()
            self.speaker.set_device(self.out_device)
        return self.speaker

    def _post_diag(self, text):
        if self._diag_room is not None:
            post(self.events, "text", room_id=self._diag_room,
                 peer_id="diag", text=text)

    def _start_audio(self):
        """Открывает звук и запускает диагностику. Вызывается при 'connected'."""
        try:
            for line in self._mic_track().start() + self._speaker().start():
                self._post_diag(line)
        except Exception as e:
            post(self.events, "error",
                 message=f"звуковое устройство не открылось: {e}")
            return
        self._audio_started = True
        if self._diag_task is None:
            self._diag_task = asyncio.get_running_loop().create_task(self._diag_loop())

    def set_devices(self, in_device, out_device):
        """Смена устройств: мгновенно переоткрывает потоки, если звук уже открыт."""
        self.in_device = in_device
        self.out_device = out_device
        if not self._audio_started:
            return  # устройства применятся при первом 'connected'
        try:
            if self.mic is not None:
                self.mic.set_device(in_device)
                for line in self.mic.restart():
                    self._post_diag(f"[захват] {line}")
            if self.speaker is not None:
                self.speaker.set_device(out_device)
                for line in self.speaker.restart():
                    self._post_diag(f"[вывод] {line}")
        except Exception as e:
            post(self.events, "error",
                 message=f"смена звукового устройства не удалась: {e}")

    async def _diag_loop(self):
        """Раз в 2 секунды: сторож потоков и отчёт о состоянии аудио."""
        try:
            while True:
                await asyncio.sleep(DIAG_INTERVAL)
                if self._diag_room is None:
                    continue
                if self.book.get(self._diag_room) is None:
                    continue  # комната закрыта — диагностика не нужна
                notes = []
                # сторож: любой поток, чьё состояние не «активен», переоткрываем
                for obj, label in ((self.mic, "захват"), (self.speaker, "вывод")):
                    if obj is not None and obj.stream_active() is not True:
                        for line in obj.restart():
                            notes.append(f"[{label}] {line}")
                # микрофон не поднялся два цикла подряд — переупорядочивание
                if self.mic is not None and self.mic.stream_active() is not True:
                    self._mic_fail_streak += 1
                else:
                    self._mic_fail_streak = 0
                if (self._mic_fail_streak >= 2 and self.speaker is not None
                        and self.speaker.stream_active() is True):
                    self._mic_fail_streak = 0
                    notes.append("вывод, похоже, мешает захвату — переупорядочиваю")
                    self.speaker.stop_stream()
                    for line in self.mic.restart():
                        notes.append(f"[захват] {line}")
                    for line in self.speaker.restart():
                        notes.append(f"[вывод] {line}")
                if self.mic is not None:
                    cap, cap_err = self.mic.capture_stats()
                    lvl = self.mic.capture_level()
                    cap_active = self.mic.stream_active()
                    mic_note = self.mic.last_error or self.mic.open_error
                    mic_restarts = self.mic.restarts
                    calls, got = self.mic.recv_stats()
                else:
                    cap, cap_err, lvl, cap_active = -1, -1, 0.0, None
                    mic_note, mic_restarts, calls, got = "", 0, -1, -1
                if self.speaker is not None:
                    rec, rlvl = self.speaker.stats()
                    out_active = self.speaker.stream_active()
                    out_note = self.speaker.last_error or self.speaker.open_error
                    play_err = self.speaker.play_errors
                    attached = self.speaker.attached
                else:
                    rec, rlvl, out_active, out_note, play_err = -1, 0.0, None, "", -1
                    attached = False
                text = (f"диагностика: захват активен {cap_active} · кадров {cap} "
                        f"(ошибок {cap_err}, перезапусков {mic_restarts}) · уровень "
                        f"{lvl:.2f} · запросов трека {calls} (с кадром {got}) · "
                        f"трек подключен {attached} · вывод активен {out_active} "
                        f"(ошибок вывода {play_err}) · от собеседника {rec} · "
                        f"громкость {rlvl:.2f}")
                for note in (mic_note, out_note, *notes):
                    if note:
                        text += f" · {note}"
                self._post_diag(text)
        except asyncio.CancelledError:
            pass
        except Exception:
            log_exception(context="Диагностика аудио остановлена")

    def set_muted(self, muted):
        """Приглушить микрофон. Работает и до первого соединения."""
        self._muted = bool(muted)
        if self.mic is not None:
            self.mic.set_muted(self._muted)

    async def create_room(self):
        return self.book.create(is_host=True).room_id

    async def get_invitation(self, room_id):
        """Новое приглашение — на каждого гостя отдельно (SDP привязан к соединению)."""
        room = self.book.get(room_id)
        if room is None:
            raise RoomError(f"комната {room_id} не найдена")
        if not room.is_host:
            raise RoomError("приглашения создаёт только хост")
        pc = self._new_pc()
        pc.addTrack(self._mic_track())
        inv_id = uuid.uuid4().hex[:12]
        handle = PeerHandle(peer_id=None, room_id=room_id, pc=pc)
        self._wire_pc(handle)
        channel = pc.createDataChannel(CHANNEL_NAME)
        
        # ДОБАВЛЕНО: сохраняем канал в handle для хоста, чтобы broadcast работал
        handle.channel = channel
        
        self._wire_channel(handle, channel)
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        self.pending[inv_id] = handle
        return encode_ticket(
            {
                "v": 1,
                "kind": "invitation",
                "room_id": room_id,
                "inv": inv_id,
                "peer_id": self.swarm_id,
                "offer": {"type": "offer", "sdp": pc.localDescription.sdp},
            }
        )

    async def accept_invitation(self, ticket_raw):
        """Гость принимает приглашение: создаёт комнату и ответ для хоста."""
        t = decode_ticket(ticket_raw)
        if t is None or t.get("kind") != "invitation":
            raise ValueError("приглашение повреждено или скопировано не целиком")
        room = self.book.accept(t["room_id"], is_host=False)
        pc = self._new_pc()
        guest_peer_id = uuid.uuid4().hex[:12]
        handle = PeerHandle(peer_id=t["peer_id"], room_id=t["room_id"], pc=pc)
        room.add_peer(t["peer_id"], handle)
        self._wire_pc(handle)
        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=t["offer"]["sdp"], type="offer")
        )
        pc.addTrack(self._mic_track())
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        return encode_ticket(
            {
                "v": 1,
                "kind": "answer",
                "room_id": t["room_id"],
                "inv": t["inv"],
                "peer_id": guest_peer_id,
                "answer": {"type": "answer", "sdp": pc.localDescription.sdp},
            }
        )

    async def add_answer(self, answer_raw):
        """Хост применяет ответ гостя — соединение собирается."""
        t = decode_ticket(answer_raw)
        if t is None or t.get("kind") != "answer":
            raise ValueError("ответ гостя повреждён или скопирован не целиком")
        handle = self.pending.pop(t.get("inv"), None)
        if handle is None:
            raise ValueError(
                "ответ не соответствует ни одному активному приглашению "
                "(уже использован или приглашение создано заново)"
            )
        room = self.book.get(handle.room_id)
        handle.peer_id = t["peer_id"]
        room.add_peer(handle.peer_id, handle)
        await handle.pc.setRemoteDescription(
            RTCSessionDescription(sdp=t["answer"]["sdp"], type="answer")
        )

    def broadcast(self, room_id, text):
        """Отправить текст всем участникам комнаты."""
        room = self.book.get(room_id)
        if room is None:
            raise RoomError(f"комната {room_id} не найдена")
        raw = encode(room_id, TEXT, next(self._seq), {"text": text})
        for handle in room.peers.values():
            handle.send_raw(raw)

    async def close_room(self, room_id):
        """Закрыть комнату: разорвать соединения и забыть её."""
        room = self.book.get(room_id)
        if room is None:
            raise RoomError(f"комната {room_id} не найдена")
        if self._diag_task is not None:
            self._diag_task.cancel()
            self._diag_task = None
            self._diag_room = None
        handles = list(room.peers.values()) + [
            h for h in self.pending.values() if h.room_id == room_id
        ]
        for inv_id, h in list(self.pending.items()):
            if h.room_id == room_id:
                self.pending.pop(inv_id, None)
        self.book.remove(room_id)
        for h in handles:
            try:
                await h.pc.close()
            except Exception:
                pass

    def route_incoming(self, handle, raw):
        """Входящее сообщение: проверка, доставка остальным, событие в UI."""
        msg = decode(raw)
        if msg is None or msg["room_id"] != handle.room_id:
            return
        if msg["type"] != TEXT:
            return  # файлы и служебные типы появятся на этапах 8-9
        text = msg["payload"].get("text")
        if not isinstance(text, str):
            return
        room = self.book.get(handle.room_id)
        if room is not None:
            for other in room.others(handle.peer_id):
                other.send_raw(raw)
        post(self.events, "text", room_id=handle.room_id,
             peer_id=handle.peer_id, text=text)

    def _wire_pc(self, handle):
        pc = handle.pc

        @pc.on("datachannel")
        def _on_datachannel(channel):
            handle.channel = channel
            self._wire_channel(handle, channel)

        @pc.on("track")
        def _on_track(track):
            if track.kind == "audio":
                # На этапе 2 входящий аудиопоток один — подключаем к плееру.
                # Микшер для нескольких гостей появится на этапе 4.
                self._speaker().attach(track)

        @pc.on("connectionstatechange")
        def _on_state():
            post(self.events, "conn_state", room_id=handle.room_id,
                 peer_id=handle.peer_id, state=pc.connectionState)
            if pc.connectionState == "connected":
                self._diag_room = handle.room_id
                self._start_audio()

    def _wire_channel(self, handle, channel):
        @channel.on("open")
        def _on_open():
            post(self.events, "peer_joined", room_id=handle.room_id,
                 peer_id=handle.peer_id)

        @channel.on("message")
        def _on_message(raw):
            self.route_incoming(handle, raw)
