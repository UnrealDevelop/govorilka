"""Логика приложения: asyncio-цикл, команды из UI, события в UI.

Не зависит от конкретного GUI-фреймворка. Запускается в отдельном потоке,
поэтому UI не замерзает.
"""

import asyncio
import queue

from core.crashlog import log_exception
from core.events import post
from core.privacy import PrivacyLevel, ice_servers_for
from core.rooms import RoomError
from core.swarm import Swarm
from core.tickets import decode_ticket

DEFAULT_LEVEL = PrivacyLevel.RESTRICTED


class Logic:
    """Крутит asyncio-цикл и выполняет команды из очереди UI."""

    def __init__(self, commands, events):
        self.commands = commands
        self.events = events
        self.level = DEFAULT_LEVEL
        self.swarm = None
        self.in_device = None  # выбор микрофона до создания Swarm
        self.out_device = None  # выбор динамиков до создания Swarm

    def run_blocking(self):
        try:
            asyncio.run(self._run())
        except Exception:
            log_exception(context="Поток логики остановлен")
            post(self.events, "error", message="внутренний сбой: поток логики остановлен")

    async def _run(self):
        while True:
            try:
                cmd = self.commands.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.05)
                continue
            await self._handle(cmd)

    def _ensure(self):
        if self.swarm is None:
            self.swarm = Swarm(
                ice_servers_for(self.level),
                self.events,
                in_device=self.in_device,
                out_device=self.out_device,
            )
        return self.swarm

    async def _handle(self, cmd):
        kind = cmd.get("kind")
        try:
            if kind == "create_room":
                swarm = self._ensure()
                room_id = await swarm.create_room()
                ticket = await swarm.get_invitation(room_id)
                post(self.events, "invitation", room_id=room_id, ticket=ticket)
            elif kind == "new_invitation":
                if self.swarm is None:
                    raise RoomError("сначала создайте комнату")
                ticket = await self.swarm.get_invitation(cmd["room_id"])
                post(self.events, "invitation", room_id=cmd["room_id"], ticket=ticket)
            elif kind == "add_answer":
                if self.swarm is None:
                    raise RoomError("сначала создайте комнату")
                await self.swarm.add_answer(cmd["answer"])
                post(self.events, "status", tab="host",
                     text="ответ гостя принят — устанавливается соединение")
            elif kind == "accept_invitation":
                swarm = self._ensure()
                room_id = None
                t = decode_ticket(cmd["ticket"])
                if t is not None:
                    room_id = t["room_id"]
                answer = await swarm.accept_invitation(cmd["ticket"])
                post(self.events, "answer_ticket", room_id=room_id, answer=answer)
            elif kind == "mute":
                if self.swarm is not None:
                    self.swarm.set_muted(cmd["muted"])
            elif kind == "broadcast":
                if self.swarm is None:
                    raise RoomError("нет активной комнаты")
                self.swarm.broadcast(cmd["room_id"], cmd["text"])
            elif kind == "list_devices":
                from core.media import list_devices
                inputs, outputs = list_devices()
                post(self.events, "devices", inputs=inputs, outputs=outputs)
            elif kind == "set_devices":
                self.in_device = cmd.get("in_device")
                self.out_device = cmd.get("out_device")
                if self.swarm is not None:
                    self.swarm.set_devices(self.in_device, self.out_device)
            else:
                post(self.events, "error", message=f"неизвестная команда: {kind}")
        except (RoomError, ValueError) as e:
            post(self.events, "error", message=str(e))
        except Exception as e:
            post(self.events, "error",
                 message=f"внутренняя ошибка: {type(e).__name__}: {e}")
