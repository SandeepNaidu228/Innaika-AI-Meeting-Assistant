import shutil
import subprocess
import sys
import wave
from types import SimpleNamespace

import pytest

from app.pipeline import _fallback_processed
from app.services.audio_decode import diarization_input


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg needed to generate AAC fixture")
def test_mislabeled_aac(tmp_path, monkeypatch):
    src = tmp_path / "old.wav"
    dst = tmp_path / "new.wav"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1",
         "-ac", "2", "-c:a", "aac", "-f", "mp4", str(src)],
        check=True,
    )
    original = src.read_bytes()
    dst.write_bytes(original)
    assert _fallback_processed(src, dst) == dst
    with wave.open(str(dst)) as wav:
        assert wav.getparams()[:3] == (1, 2, 16000)
        assert 15500 <= wav.getnframes() <= 17000
    assert src.read_bytes() == original
    # Inspect exactly what would be handed to torch without loading a model.
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(from_numpy=lambda x: x))
    for path in (src, dst):
        data = diarization_input(path)
        assert data["sample_rate"] == 16000
        assert data["waveform"].shape[0] == 1
        assert str(data["waveform"].dtype) == "float32"
        assert 15500 <= data["waveform"].shape[1] <= 17000


def test_failed_conversion_preserves_previous_file(tmp_path):
    src = tmp_path / "broken.m4a"
    src.write_bytes(b"invalid")
    dst = tmp_path / "previous.wav"
    dst.write_bytes(b"previous")
    assert _fallback_processed(src, dst) == src
    assert dst.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {src, dst}
