"""Комнаты: локальное состояние комнат и участников."""

MAX_ROOMS = 10
MAX_GUESTS = 3


class RoomError(Exception):
    pass


class RoomLimitError(RoomError):
    pass


class RoomFullError(RoomError):
    pass


class Room:
    def __init__(self, room_id, is_host):
        self.room_id = room_id
        self.is_host = is_host
        self.peers = {}  # peer_id -> PeerHandle

    def add_peer(self, peer_id, handle):
        if peer_id in self.peers:
            raise RoomError(f"участник {peer_id} уже в комнате")
        
        # Гостевая комната может иметь только одно соединение (с хостом)
        if not self.is_host and len(self.peers) >= 1:
            raise RoomError("гостевая комната может содержать только соединение с хостом")
            
        if len(self.peers) >= MAX_GUESTS:
            raise RoomFullError("комната заполнена (максимум 4 человека, включая хоста)")
            
        self.peers[peer_id] = handle

    def remove_peer(self, peer_id):
        self.peers.pop(peer_id, None)

    def others(self, peer_id):
        return [h for pid, h in self.peers.items() if pid != peer_id]


class RoomBook:
    def __init__(self):
        self._rooms = {}

    def create(self, is_host=True):
        if len(self._rooms) >= MAX_ROOMS:
            raise RoomLimitError(f"достигнут лимит комнат (максимум {MAX_ROOMS})")
        import uuid
        room_id = uuid.uuid4().hex[:8]
        room = Room(room_id, is_host)
        self._rooms[room_id] = room
        return room

    def accept(self, room_id, is_host=False):
        if room_id in self._rooms:
            raise RoomError(f"комната {room_id} уже существует локально")
        room = Room(room_id, is_host)
        self._rooms[room_id] = room
        return room

    def get(self, room_id):
        return self._rooms.get(room_id)

    def remove(self, room_id):
        self._rooms.pop(room_id, None)
