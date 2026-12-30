"""Decode by content, including older uploads copied under a .wav name."""

import tempfile
import wave
from pathlib import Path

RATE = 16000


def _frames(path: Path, sample_format: str):
    import av

    with av.open(str(path)) as audio:
        resampler = av.AudioResampler(format=sample_format, layout="mono", rate=RATE)
        count = 0
        for frame in audio.decode(audio=0):
            for out in resampler.resample(frame):
                count += out.samples
                yield out.to_ndarray()
        for out in resampler.resample(None):
            count += out.samples
            yield out.to_ndarray()
        if not count:
            raise ValueError("No audio samples decoded")


def write_pcm_wav(src: Path, dst: Path) -> None:
    """Stream to a sibling file so failed conversions never publish partial audio."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        with wave.open(str(tmp), "wb") as wav:
            wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            for samples in _frames(src, "s16"):
                wav.writeframesraw(samples.tobytes())
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def diarization_input(path: Path) -> dict:
    import numpy as np
    import torch

    samples = np.concatenate(list(_frames(path, "fltp")), axis=1)
    return {"waveform": torch.from_numpy(samples), "sample_rate": RATE}
