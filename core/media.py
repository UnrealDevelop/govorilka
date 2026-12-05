"""Аудио-конвейер этапа 2: захват микрофона и воспроизведение голоса.

Параметры по спецификации: 48 кГц, моно, кадр 20 мс. Джиттер-буфер, гейт
тишины и PLC НЕ пишутся сами — они внутри aiortc.

Формат PCM внутри программы: int16 (s16), little-endian, 1 канал, 48 кГц.
Кадр = 20 мс = 960 сэмплов = 1920 байта.

Захват: колбэк PortAudio (sounddevice) пишет PCM в очередь. Трек читает
очередь и отдаёт кадры aiortc. Если очередь переполняется (компьютер
тормозит), самые старые кадры выбрасываются — задержка не растёт.

Важно: recv() опрашивает очередь циклом с короткой паузой, а не блокирует
отдельный поток ожидания. Поток с бесконечным ожиданием не дал бы процессу
завершиться после закрытия окна (Python ждёт такие потоки на выходе) —
в Диспетчере задач висели бы процессы govorilka.exe.

Важно: исключение внутри колбэка PortAudio sounddevice печатает в stderr
(в exe без консоли его не видно) и МОЛЧА останавливает поток. Поэтому
колбэки обёрнуты в try/except: исключения считаются и попадают в строку
диагностики.

Важно: буфер вывода outdata — это numpy-массив int16. Присваивать ему
байты напрямую НЕЛЬЗЯ: numpy попытается превратить весь кусок байтов в
одно число через int() и упадёт с ValueError. PCM кладётся через
numpy.frombuffer.

Важно: у Bluetooth-гарнитур переключение профилей (микрофон/высокое
качество звука) прибивает открытые потоки. Поэтому start() ловит свои
исключения сам (поток остаётся «не открытым», а текст ошибки сохраняется),
а сторож в Swarm перезапускает поток при любом состоянии, кроме активного.
Системные входы Realtek (2 канала, 44100 Гц) с нашими 48 кГц/моно
несовместимы — выбирать их не стоит.

Модуль не открывает звуковые устройства при импорте: чистая логика
(форматы, уровни, сведение) тестируется без звука, звук включается
только вызовом start().
"""

import asyncio
import queue as _queue
import sys
from array import array

import av
import numpy as np
from aiortc.mediastreams import AudioStreamTrack, MediaStreamError

SAMPLE_RATE = 48000
SAMPLES_PER_FRAME = 960          # 20 мс при 48 кГц
FRAME_BYTES = SAMPLES_PER_FRAME * 2   # int16 = 2 байта на сэмпл

# Сколько кадров может лежать в очереди: 25 кадров = 0,5 секунды.
QUEUE_LIMIT = 25

# Пауза опроса очереди в recv(): кадр приходит каждые 20 мс, 5 мс — с запасом.
POLL_SECONDS = 0.005


def silence() -> bytes:
    """Кадр тишины в основном формате программы."""
    return b"\x00" * FRAME_BYTES


def frame_level(data: bytes) -> float:
    """Пиковый уровень PCM-кадра: 0.0 = тишина, 1.0 = максимальная громкость."""
    if len(data) < 2:
        return 0.0
    n = len(data) // 2
    samples = array("h", data[: n * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    peak = max(abs(s) for s in samples)
    return peak / 32768.0


def pad_frame(data: bytes) -> bytes:
    """Дотягивает кусок PCM до полного кадра тишиной (короткий хвост в конце)."""
    if len(data) >= FRAME_BYTES:
        return data[:FRAME_BYTES]
    return data + b"\x00" * (FRAME_BYTES - len(data))


def downmix_to_mono(data: bytes, channels: int) -> bytes:
    """Сводит многоканальный PCM (int16, чередование каналов) в моно.

    Удалённая сторона после декодирования Opus присылает стерео —
    плеер работает в моно, поэтому каналы усредняются.
    """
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
    """Собирает av.AudioFrame (s16, mono, 48 кГц, 960 сэмплов) из PCM-байтов.

    pts обязателен для aiortc: без него отправка кадров обрывается после первого.
    """
    frame = av.AudioFrame(format="s16", layout="mono", samples=SAMPLES_PER_FRAME)
    frame.sample_rate = SAMPLE_RATE
    frame.planes[0].update(data)
    frame.time_base = fractions.Fraction(1, SAMPLE_RATE)
    if pts is not None:
        frame.pts = pts
    return frame


def list_devices():
    """Списки звуковых устройств: (входы, выходы).

    Каждый элемент — (индекс PortAudio, имя для показа). Вызывается из
    потока логики; звуковые устройства при этом не открываются.
    """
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
    """Медиа-трек микрофона: отдаёт aiortc кадры из очереди захвата."""

    kind = "audio"

    def __init__(self):
        super().__init__()
        self._frames = _queue.Queue(maxsize=QUEUE_LIMIT)
        self._muted = False
        self._device = None   # индекс PortAudio или None (по умолчанию)
        self._stream = None   # sounddevice.InputStream, открывается в start()
        self.level_last = 0.0  # уровень последнего захваченного кадра
        self.captured = 0      # сколько колбэков принесли кадры
        self.capture_errors = 0  # сколько проблем заметил PortAudio или колбэк
        self.last_error = ""   # текст последней ошибки колбэка, если была
        self.open_error = ""   # текст последней ошибки открытия потока
        self.restarts = 0      # сколько раз поток перезапускался сторожем
        self.recv_calls = 0    # сколько раз aiortc запросил кадр у трека
        self.recv_frames = 0   # сколько раз в ответ ушёл живой кадр из очереди

    # --- чистая часть (без звуковых устройств) ---

    def set_muted(self, muted: bool):
        self._muted = bool(muted)
        if self._muted:
            self.level_last = 0.0

    def set_device(self, index):
        """Выбрать устройство захвата (индекс PortAudio) или None = по умолчанию."""
        self._device = index

    def feed(self, data: bytes):
        """Колбэк PortAudio кладёт сюда PCM. Переполнение = выбрасываем старое."""
        if self._muted:
            return
        self.level_last = frame_level(data)
        while True:
            try:
                self._frames.put_nowait(data)
                return
            except _queue.Full:
                try:
                    self._frames.get_nowait()   # старейший кадр — за борт
                except _queue.Empty:
                    pass

    def pending_frames(self) -> int:
        return self._frames.qsize()

    def capture_level(self) -> float:
        """Пиковый уровень последнего захваченного кадра (0..1)."""
        return self.level_last

    def capture_stats(self):
        """(сколько колбэков с кадрами, сколько проблем)."""
        return self.captured, self.capture_errors

    def recv_stats(self):
        """(запросов кадра от aiortc, отдано живых кадров) — для диагностики."""
        return self.recv_calls, self.recv_frames

    def stream_active(self):
        """True/False — состояние потока; None — поток не открыт."""
        if self._stream is None:
            return None
        return bool(self._stream.active)

    # --- звуковая часть ---

    def start(self):
        """Открывает захват микрофона. Возвращает строки диагностики.

        Если открыть не удалось, поток остаётся несозданным (None), а текст
        ошибки сохраняется — сторож попробует снова. Ничего не делает,
        если поток уже открыт.
        """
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
            info.append(f"поток захвата: устройство #{st.device}, "
                        f"{st.samplerate:.0f} Гц, active={st.active}")
            if not st.active:
                st.start()
                info.append(f"поток захвата запущен вручную: active={st.active}")
            self.open_error = ""
        except Exception as e:
            self._stream = None
            self.open_error = repr(e)
            info.append(f"захват открыть не удалось: {self.open_error}")
        return info

    def restart(self):
        """Переоткрывает поток захвата (сторож или смена устройства)."""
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
        # Опрос очереди с короткой паузой: кадр приходит каждые 20 мс,
        # задержка незаметна. Блокирующее ожидание в отдельном потоке
        # запрещено — см. докстринг модуля.
     self.recv_calls += 1
        while True:
            try:
                data = self._frames.get_nowait()
            except _queue.Empty:
                await asyncio.sleep(POLL_SECONDS)
                continue
            self.recv_frames += 1
            pts = self.recv_frames * SAMPLES_PER_FRAME  # или накопленный счётчик
            return make_frame(pad_frame(data), pts=pts)


class Speaker:
    """Воспроизведение голоса собеседника: таск берёт кадры из удалённого
    трека и кладёт PCM в очередь PortAudio."""

    def __init__(self):
        self._pcm = _queue.Queue(maxsize=QUEUE_LIMIT)
        self._device = None   # индекс PortAudio или None (по умолчанию)
        self._stream = None
        self._track = None
        self._task = None
        self.received = 0       # сколько кадров пришло от собеседника
        self.level_last = 0.0   # уровень последнего принятого кадра
        self.play_errors = 0    # сколько проблем заметил PortAudio или колбэк
        self.last_error = ""    # текст последней ошибки колбэка, если была
        self.open_error = ""    # текст последней ошибки открытия потока
        self.restarts = 0       # сколько раз поток перезапускался сторожем
        self.attached = False   # подключался ли приёмный трек вообще

    def attach(self, track):
        """Подключает удалённый media-трек и запускает таск перекачки."""
        self._track = track
        self.attached = True
        self._task = asyncio.get_running_loop().create_task(self._pump())

    async def _pump(self):
        while True:
            try:
                frame = await self._track.recv()
            except MediaStreamError:
                return  # трек закрыт — воспроизведение закончилось
            data = bytes(frame.planes[0])
            channels = len(frame.layout.channels) if frame.layout else 1
            mono = downmix_to_mono(data, channels)
            self.received += 1
            self.level_last = frame_level(mono)
            self._push(mono)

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
        """(сколько кадров принято, уровень последнего) — для диагностики."""
        return self.received, self.level_last

    def set_device(self, index):
        """Выбрать устройство вывода (индекс PortAudio) или None = по умолчанию."""
        self._device = index

    def stream_active(self):
        """True/False — состояние потока; None — поток не открыт."""
        if self._stream is None:
            return None
        return bool(self._stream.active)

    def start(self):
        """Открывает воспроизведение. Возвращает строки диагностики.

        Если открыть не удалось, поток остаётся несозданным, а текст ошибки
        сохраняется — сторож попробует снова. Ничего не делает, если уже открыт.
        """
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
            info.append(f"поток вывода: устройство #{st.device}, "
                        f"{st.samplerate:.0f} Гц, active={st.active}")
            if not st.active:
                st.start()
                info.append(f"поток вывода запущен вручную: active={st.active}")
            self.open_error = ""
        except Exception as e:
            self._stream = None
            self.open_error = repr(e)
            info.append(f"вывод открыть не удалось: {self.open_error}")
        return info

    def restart(self):
        """Переоткрывает поток вывода (сторож или смена устройства)."""
        self.restarts += 1
        self.stop_stream()
        return self.start()

    def stop_stream(self):
        """Закрывает только поток вывода; таск перекачки продолжает жить."""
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
            # outdata — numpy-массив (frames, каналы) int16. Байты в него
            # присваивать напрямую нельзя: numpy попытается int(bytes).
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
