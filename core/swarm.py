"""Swarm — обязательный фасад над WebRTC (этап 4: групповой звонок)."""

import asyncio
import itertools
import uuid

from aiortc import (RTCConfiguration, RTCIceServer, RTCPeerConnection,
                    RTCSessionDescription)

from .crashlog import log_exception
from .events import post
from .media import MicTrack, Speaker, MixerTrack, TapTrack, QueueTrack
from .protocol import TEXT, decode, encode
from .rooms import RoomBook, RoomError
from .tickets import decode_ticket, encode_ticket

CHANNEL_NAME = "govorilka"
DIAG_INTERVAL = 2.0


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
        self.pending = {}
        self._seq = itertools.count(1)
        self.swarm_id = uuid.uuid4().hex[:12]
        
        self.mic = None
        self.speaker = None
        self._muted = False
        self._diag_task = None
        self._diag_room = None
        self._mic_fail_streak = 0
        self._audio_started = False
        self.in_device = in_device
        self.out_device = out_device

        self.incoming_taps = {}  # peer_id -> TapTrack
        self.muted_peers = set() # peer_id, которым заглушили звук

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

    def _update_speaker(self):
        if self.speaker is None:
            return
        active_tracks = []
        for pid, tap in self.incoming_taps.items():
            if pid not in self.muted_peers:
                active_tracks.append(QueueTrack(tap.subscribe()))
        self.speaker.attach_many(active_tracks)

    def _get_mix_for_guest(self, guest_peer_id):
        """Создает исходящий микс для конкретного гостя (его голос исключен)."""
        sources = [self._mic_track()]
        for pid, tap in self.incoming_taps.items():
            if pid != guest_peer_id and pid not in self.muted_peers:
                sources.append(QueueTrack(tap.subscribe()))
        return MixerTrack(sources)

    def _refresh_guest_mixers(self):
        """Обновляет миксы у всех гостей (когда подключается новый)."""
        room = self.book.get(self._diag_room)
        if not room or not room.is_host:
            return
        for pid, handle in room.peers.items():
            for transceiver in handle.pc.getTransceivers():
                if transceiver.kind == "audio" and transceiver.sender:
                    new_track = self._get_mix_for_guest(pid)
                    transceiver.sender.replaceTrack(new_track)
                    break

    def _post_diag(self, text):
        if self._diag_room is not None:
            post(self.events, "text", room_id=self._diag_room,
                 peer_id="diag", text=text)

    def _start_audio(self):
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
        self.in_device = in_device
        self.out_device = out_device
        if not self._audio_started:
            return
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

    def set_muted(self, muted):
        self._muted = bool(muted)
        if self.mic is not None:
            self.mic.set_muted(self._muted)

    def mute_peer(self, peer_id, muted):
        if muted:
            self.muted_peers.add(peer_id)
        else:
            self.muted_peers.discard(peer_id)
        self._update_speaker()
        self._refresh_guest_mixers()
        post(self.events, "mute_peer_state", peer_id=peer_id, muted=muted)

    async def create_room(self):
        return self.book.create(is_host=True).room_id

    async def get_invitation(self, room_id):
        room = self.book.get(room_id)
        if room is None:
            raise RoomError(f"комната {room_id} не найдена")
        if not room.is_host:
            raise RoomError("приглашения создаёт только хост")
        if len(room.peers) >= 3:
            raise RoomError("комната уже заполнена (максимум 3 гостя)")
            
        pc = self._new_pc()
        # Используем динамический MixerTrack
        pc.addTrack(MixerTrack([self._mic_track()]))
        
        inv_id = uuid.uuid4().hex[:12]
        handle = PeerHandle(peer_id=None, room_id=room_id, pc=pc)
        self._wire_pc(handle)
        channel = pc.createDataChannel(CHANNEL_NAME)
        handle.channel = channel
        self._wire_channel(handle, channel)
        
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        self.pending[inv_id] = handle
        return encode_ticket(
            {
                "v": 1, "kind": "invitation", "room_id": room_id,
                "inv": inv_id, "peer_id": self.swarm_id,
                "offer": {"type": "offer", "sdp": pc.localDescription.sdp},
            }
        )

    async def accept_invitation(self, ticket_raw):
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
                "v": 1, "kind": "answer", "room_id": t["room_id"],
                "inv": t["inv"], "peer_id": guest_peer_id,
                "answer": {"type": "answer", "sdp": pc.localDescription.sdp},
            }
        )

    async def add_answer(self, answer_raw):
        t = decode_ticket(answer_raw)
        if t is None or t.get("kind") != "answer":
            raise ValueError("ответ гостя повреждён или скопирован не целиком")
        handle = self.pending.pop(t.get("inv"), None)
        if handle is None:
            raise ValueError("ответ не соответствует активному приглашению")
        
        room = self.book.get(handle.room_id)
        handle.peer_id = t["peer_id"]
        room.add_peer(handle.peer_id, handle)
        await handle.pc.setRemoteDescription(
            RTCSessionDescription(sdp=t["answer"]["sdp"], type="answer")
        )

    def broadcast(self, room_id, text):
        room = self.book.get(room_id)
        if room is None:
            raise RoomError(f"комната {room_id} не найдена")
        raw = encode(room_id, TEXT, next(self._seq), {"text": text})
        for handle in room.peers.values():
            handle.send_raw(raw)

    async def delete_room(self, room_id):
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
        self.incoming_taps.clear()
        self.muted_peers.clear()
        self._update_speaker()

        for h in handles:
            try:
                await h.pc.close()
            except Exception:
                pass
        post(self.events, "room_deleted", room_id=room_id)

    def route_incoming(self, handle, raw):
        msg = decode(raw)
        if msg is None or msg["room_id"] != handle.room_id:
            return
        if msg["type"] != TEXT:
            return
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
                tap = TapTrack(track)
                self.incoming_taps[handle.peer_id] = tap
                self._update_speaker()
                self._refresh_guest_mixers()
                post(self.events, "peer_joined", room_id=handle.room_id, peer_id=handle.peer_id)

        @pc.on("connectionstatechange")
        def _on_state():
            post(self.events, "conn_state", room_id=handle.room_id,
                 peer_id=handle.peer_id, state=pc.connectionState)
            if pc.connectionState == "connected":
                self._diag_room = handle.room_id
                self._start_audio()
            elif pc.connectionState in ("failed", "closed", "disconnected"):
                self.incoming_taps.pop(handle.peer_id, None)
                self.muted_peers.discard(handle.peer_id)
                self._update_speaker()
                self._refresh_guest_mixers()
                post(self.events, "peer_left", room_id=handle.room_id, peer_id=handle.peer_id)

    def _wire_channel(self, handle, channel):
        @channel.on("open")
        def _on_open():
            if self.book.get(handle.room_id) and self.book.get(handle.room_id).is_host:
                try:
                    for transceiver in handle.pc.getTransceivers():
                        if transceiver.kind == "audio" and transceiver.sender:
                            new_track = self._get_mix_for_guest(handle.peer_id)
                            transceiver.sender.replaceTrack(new_track)
                            break
                except Exception as e:
                    log_exception(context="Ошибка при replaceTrack в _on_open")
            
            post(self.events, "peer_joined", room_id=handle.room_id, peer_id=handle.peer_id)

        @channel.on("message")
        def _on_message(raw):
            self.route_incoming(handle, raw)
