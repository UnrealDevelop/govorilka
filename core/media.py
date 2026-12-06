"""Аудио-конвейер: захват микрофона, воспроизведение и микширование."""

import asyncio
import fractions
import queue as _queue
import sys
from array import array

import av
import numpy as np
from aiortc.mediastreams import AudioStreamTrack, MediaStreamError

from core.mixer import mix_pcm

SAMPLE_RATE = 48000
SAMPLES_PER_FRAME = 960
FRAME_BYTES = SAMPLES_PER_FRAME * 2
QUEUE_LIMIT = 25
POLL_SECONDS = 0.005

def silence() -> bytes:
    return b"\x00" * FRAME_BYTES

def frame_level(data: bytes) -> float:
    if len(data) < 2:
        return 0.0
    n = len(data) // 2
    samples = array("h", data[: n * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    peak = max(abs(s) for s in samples)
    return peak / 32768.0

def pad_frame(data: bytes) -> bytes:
    if len(data) >= FRAME_BYTES:
        return data[:FRAME_BYTES]
    return data + b"\x00" * (FRAME_BYTES - len(data))

def downmix_to_mono(data: bytes, channels: int) -> bytes:
    if channels <= 1:
        return data
    frames = len(data) // (2 * channels)
    out = array("h", bytes(2 * frames))
    for i in range(frames):
        total = 0
        for c in range(channels):
            pos = (i * channels + c) * 2
            total += int.from_bytes(data[pos:pos + 2], "little", signed=True)
        out[i] = total // channels
    return out.tobytes()

def make_frame(data: bytes, pts: int = None) -> av.AudioFrame:
    frame = av.AudioFrame(format="s16", layout="mono", samples=SAMPLES_PER_FRAME)
    frame.sample_rate = SAMPLE_RATE
    frame.planes[0].update(data)
    frame.time_base = fractions.Fraction(1, SAMPLE_RATE)
    if pts is not None:
        frame.pts = pts
    return frame

def list_devices():
    import sounddevice as sd
    inputs, outputs = [], []
    for i, d in enumerate(sd.query_devices()):
        name = f"#{i}: {d['name']}"
        if d["max_input_channels"] > 0:
            inputs.append((i, name))
        if d["max_output_channels"] > 0:
            outputs.append((i, name))
    return inputs, outputs


class MicTrack(AudioStreamTrack):
    kind = "audio"

    def __init__(self):
        super().__init__()
        self._frames = _queue.Queue(maxsize=QUEUE_LIMIT)
        self._muted = False
        self._device = None
        self._stream = None
        self.level_last = 0.0
        self.captured = 0
        self.capture_errors = 0
        self.last_error = ""
        self.open_error = ""
        self.restarts = 0
        self.recv_calls = 0
        self.recv_frames = 0

    def set_muted(self, muted: bool):
        self._muted = bool(muted)
        if self._muted:
            self.level_last = 0.0

    def set_device(self, index):
        self._device = index

    def feed(self, data: bytes):
        if self._muted:
            return
        self.level_last = frame_level(data)
        while True:
            try:
                self._frames.put_nowait(data)
                return
            except _queue.Full:
                try:
                    self._frames.get_nowait()
                except _queue.Empty:
                    pass

    def pending_frames(self) -> int:
        return self._frames.qsize()

    def capture_level(self) -> float:
        return self.level_last

    def capture_stats(self):
        return self.captured, self.capture_errors

    def recv_stats(self):
        return self.recv_calls, self.recv_frames

    def stream_active(self):
        if self._stream is None:
            return None
        return bool(self._stream.active)

    def start(self):
        if self._stream is not None:
            return []
        import sounddevice as sd
        info = []
        try:
            self._stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                blocksize=SAMPLES_PER_FRAME, device=self._device,
                callback=self._on_audio)
            st = self._stream
            info.append(f"поток захвата: устройство #{st.device}, {st.samplerate:.0f} Гц")
            if not st.active:
                st.start()
            self.open_error = ""
        except Exception as e:
            self._stream = None
            self.open_error = repr(e)
            info.append(f"захват открыть не удалось: {self.open_error}")
        return info

    def restart(self):
        self.restarts += 1
        self.stop()
        return self.start()

    def _on_audio(self, indata, frames, time_info, status):
        try:
            self.captured += 1
            if status:
                self.capture_errors += 1
                self.last_error = f"состояние PortAudio: {status}"
            self.feed(bytes(indata))
        except Exception as e:
            self.capture_errors += 1
            self.last_error = repr(e)

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None

    async def recv(self):
        self.recv_calls += 1
        while True:
            try:
                data = self._frames.get_nowait()
            except _queue.Empty:
                await asyncio.sleep(POLL_SECONDS)
                continue
            self.recv_frames += 1
            pts = self.recv_frames * SAMPLES_PER_FRAME
            return make_frame(pad_frame(data), pts=pts)


class TapTrack(AudioStreamTrack):
    """Разветвитель: читает оригинальный трек ОДИН раз и раздает копии подписчикам."""
    def __init__(self, original):
        super().__init__()
        self.original = original
        self.queues = []
        self._task = None

    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue(maxsize=10)
        self.queues.append(q)
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())
        return q

    async def _run(self):
        while True:
            try:
                frame = await self.original.recv()
                for q in self.queues:
                    if q.full():
                        q.get_nowait()
                    q.put_nowait(frame)
            except Exception:
                for q in self.queues:
                    q.put_nowait(None)
                break


class QueueTrack(AudioStreamTrack):
    """Трек, который читает кадры из очереди (используется подписчиками TapTrack)."""
    def __init__(self, queue):
        super().__init__()
        self.queue = queue

    async def recv(self):
        frame = await self.queue.get()
        if frame is None:
            raise MediaStreamError("End of stream")
        return frame


class MixerTrack(AudioStreamTrack):
    """Исходящий трек, который динамически микширует входящие потоки из Swarm."""
    kind = "audio"

    def __init__(self, swarm, guest_peer_id=None):
        super().__init__()
        self.swarm = swarm
        self.guest_peer_id = guest_peer_id
        self._sent_frames = 0
        self._subscribed_queues = {}

    async def recv(self):
        frames_data = []
        sources = [self.swarm._mic_track()]
        
        # Берем актуальные треки гостей на момент вызова
        for pid, tap in self.swarm.incoming_taps.items():
            if pid != self.guest_peer_id and pid not in self.swarm.muted_peers:
                if pid not in self._subscribed_queues:
                    self._subscribed_queues[pid] = tap.subscribe()
                sources.append(QueueTrack(self._subscribed_queues[pid]))
        
        for track in sources:
            try:
                frame = await track.recv()
                frames_data.append(bytes(frame.planes[0]))
            except Exception:
                pass
        
        if not frames_data:
            data = silence()
        else:
            data = mix_pcm(frames_data)
            
        self._sent_frames += 1
        pts = self._sent_frames * SAMPLES_PER_FRAME
        return make_frame(data, pts=pts)


class Speaker:
    """Воспроизведение микса голосов."""
    def __init__(self):
        self._pcm = _queue.Queue(maxsize=QUEUE_LIMIT)
        self._device = None
        self._stream = None
        self._tracks = []
        self._task = None
        self.received = 0
        self.level_last = 0.0
        self.play_errors = 0
        self.last_error = ""
        self.open_error = ""
        self.restarts = 0
        self.attached = False

    def attach_many(self, tracks: list):
        self._tracks = tracks
        self.attached = len(tracks) > 0
        if self._task is not None:
            self._task.cancel()
        self._task = asyncio.get_running_loop().create_task(self._pump())

    async def _pump(self):
        while True:
            if not self._tracks:
                await asyncio.sleep(0.1)
                continue
            
            frames_data = []
            dead_tracks = []
            for track in self._tracks:
                try:
                    frame = await track.recv()
                    data = bytes(frame.planes[0])
                    channels = len(frame.layout.channels) if frame.layout else 1
                    mono = downmix_to_mono(data, channels)
                    frames_data.append(mono)
                except MediaStreamError:
                    dead_tracks.append(track)
                except Exception:
                    dead_tracks.append(track)

            for dt in dead_tracks:
                if dt in self._tracks:
                    self._tracks.remove(dt)

            if frames_data:
                mono_mix = mix_pcm(frames_data)
                self.received += 1
                self.level_last = frame_level(mono_mix)
                self._push(mono_mix)
            else:
                await asyncio.sleep(0.02)

    def _push(self, data: bytes):
        while True:
            try:
                self._pcm.put_nowait(data)
                return
            except _queue.Full:
                try:
                    self._pcm.get_nowait()
                except _queue.Empty:
                    pass

    def stats(self):
        return self.received, self.level_last

    def set_device(self, index):
        self._device = index

    def stream_active(self):
        if self._stream is None:
            return None
        return bool(self._stream.active)

    def start(self):
        if self._stream is not None:
            return []
        import sounddevice as sd
        info = []
        try:
            self._stream = sd.OutputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                blocksize=SAMPLES_PER_FRAME, device=self._device,
                callback=self._fill)
            st = self._stream
            info.append(f"поток вывода: устройство #{st.device}, {st.samplerate:.0f} Гц")
            if not st.active:
                st.start()
            self.open_error = ""
        except Exception as e:
            self._stream = None
            self.open_error = repr(e)
            info.append(f"вывод открыть не удалось: {self.open_error}")
        return info

    def restart(self):
        self.restarts += 1
        self.stop_stream()
        return self.start()

    def stop_stream(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None

    def _fill(self, outdata, frames, time_info, status):
        try:
            try:
                data = self._pcm.get_nowait()
            except _queue.Empty:
                data = silence()
            samples = np.frombuffer(data, dtype="<i2")
            out = np.zeros(frames, dtype="<i2")
            take = min(frames, len(samples))
            out[:take] = samples[:take]
            outdata[:] = out.reshape(frames, outdata.shape[1])
            if status:
                self.play_errors += 1
                self.last_error = f"состояние PortAudio: {status}"
        except Exception as e:
            self.play_errors += 1
            self.last_error = repr(e)

    def close(self):
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None
