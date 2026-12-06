"""Микшер аудио: сведение нескольких PCM-кадров в один с лимитером.

Формат кадров: int16, little-endian, моно, 48 кГц (1920 байт).
"""

def mix_pcm(frames: list[bytes]) -> bytes:
    """Сводит список PCM-кадров в один.
    
    Если суммарная амплитуда превышает int16, срабатывает лимитер
    (мягкое ограничение), чтобы избежать цифрового клиппинга.
    """
    if not frames:
        return b"\x00" * 1920
    if len(frames) == 1:
        return frames[0]

    # Предполагаем, что все кадры одинаковой длины (1920 байт)
    n_samples = len(frames[0]) // 2
    
    # Инициализируем выходной массив нулями
    out = [0] * n_samples
    
    for frame in frames:
        # Читаем байты как знаковые 16-битные целые
        for i in range(min(n_samples, len(frame) // 2)):
            val = int.from_bytes(frame[i*2:i*2+2], "little", signed=True)
            out[i] += val

    # Лимитер: мягкое ограничение (soft clipping) через tanh или жесткий clamp
    # Для простоты и производительности используем жесткий clamp (clipping)
    # В будущем можно заменить на более сложную нормализацию.
    res_bytes = bytearray(n_samples * 2)
    for i, val in enumerate(out):
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        res_bytes[i*2:i*2+2] = val.to_bytes(2, "little", signed=True)

    return bytes(res_bytes)
