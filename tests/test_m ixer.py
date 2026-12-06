"""Тесты микшера: сложение, лимитер, пустые кадры."""

from core.mixer import mix_pcm


def test_mix_empty():
    assert len(mix_pcm([])) == 1920


def test_mix_single():
    frame = b"\x01\x00" * 960
    assert mix_pcm([frame]) == frame


def test_mix_two():
    frame1 = b"\x01\x00" * 960  # 1
    frame2 = b"\x02\x00" * 960  # 2
    mixed = mix_pcm([frame1, frame2])
    # Проверяем первый сэмпл
    assert mixed[0:2] == b"\x03\x00"  # 3


def test_mix_clipping():
    # 30000 + 30000 = 60000, должно обрезаться до 32767
    frame1 = (30000).to_bytes(2, "little", signed=True) * 960
    frame2 = (30000).to_bytes(2, "little", signed=True) * 960
    mixed = mix_pcm([frame1, frame2])
    assert mixed[0:2] == (32767).to_bytes(2, "little", signed=True)


def test_mix_negative_clipping():
    # -30000 + -30000 = -60000, должно обрезаться до -32768
    frame1 = (-30000).to_bytes(2, "little", signed=True) * 960
    frame2 = (-30000).to_bytes(2, "little", signed=True) * 960
    mixed = mix_pcm([frame1, frame2])
    assert mixed[0:2] == (-32768).to_bytes(2, "little", signed=True)
