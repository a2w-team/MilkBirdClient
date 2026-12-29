"""Stream microphone audio through local voice detection and Mandarin ASR."""

from collections import deque
from pathlib import Path

import numpy as np
import sherpa_onnx
import soxr

RATE = 16000
BUILD = Path(__file__).parent / ".build"


class Speech:
    def __init__(self):
        model = BUILD / "model"
        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(model / "tokens.txt"),
            encoder=str(model / "encoder.int8.onnx"),
            decoder=str(model / "decoder.onnx"),
            joiner=str(model / "joiner.int8.onnx"),
            # A second ONNX worker spins between these short streaming calls.
            num_threads=1,
        )
        config = sherpa_onnx.VadModelConfig()
        vad = config.silero_vad
        vad.model = str(BUILD / "silero_vad.onnx")
        vad.min_speech_duration = 0.064
        vad.min_silence_duration = 0.36
        vad.threshold = 0.38
        self.vad = sherpa_onnx.VadModel.create(config)
        self.window = self.vad.window_size()
        self.start()

    def start(self):
        self.vad.reset()
        self.rate = None
        self.resampler = None
        self.buffer = np.empty(0, dtype=np.float32)
        self.pre = deque(maxlen=round(RATE * 0.448 / self.window))
        self.stream = None
        self.last = ""
        self.duration = 0
        self.trailing = 0

    def decode(self, samples):
        self.stream.accept_waveform(RATE, samples)
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        return self.rec.get_result(self.stream).strip()

    def _finish(self):
        # Flush the encoder's look-ahead immediately, without waiting for more audio.
        text = self.decode(np.zeros(RATE, dtype=np.float32)) or self.last
        # Don't carry a loud speaker's VAD state into a quiet correction.
        self.vad.reset()
        self.stream = None
        self.last = ""
        self.duration = 0
        return dict(type="final", text=text) if text else dict(type="unrecognized")

    def _frames(self, samples):
        data = np.concatenate((self.buffer, samples))
        end = len(data) - len(data) % self.window
        self.buffer = data[end:].copy()
        for i in range(0, end, self.window):
            frame = data[i : i + self.window]
            # Boost quiet microphones only for detection. ASR uses the original signal.
            gain = 14 if np.max(np.abs(frame)) < 0.03 else 4
            speaking = self.vad.is_speech(np.clip(frame * gain, -1, 1))
            if self.stream is None:
                self.pre.append(frame)
                if not speaking:
                    continue
                # A sudden fan/noise floor can fool the VAD after dead silence.
                # Require some voiced energy before waking ASR. Keep unvoiced
                # consonants in the pre-roll, and never gate an active stream.
                if np.count_nonzero(frame[1:] * frame[:-1] < 0) > self.window * 0.38:
                    continue
                yield dict(type="onset")
                self.trailing = 0
                self.stream = self.rec.create_stream()
                frame = np.concatenate(tuple(self.pre))
                self.pre.clear()
            self.duration += len(frame)
            text = self.decode(frame)
            if text and text != self.last:
                self.last = text
                yield dict(type="partial", text=text)
            # Allow a human pause in an unfinished correction, not a second
            # request. Complete short commands still use the normal VAD endpoint.
            self.trailing = 0 if speaking else self.trailing + self.window
            unfinished = self.last.endswith(("改", "改到", "改成", "改为", "换成", "还有", "然后", "不对"))
            if (not speaking and (not unfinished or self.trailing >= RATE * 0.55)) or self.duration >= RATE * 18:
                yield self._finish()

    def feed(self, rate, samples):
        if self.rate != rate:
            self.rate = rate
            self.resampler = (
                soxr.ResampleStream(rate, RATE, 1, quality="HQ") if rate != RATE else None
            )
        if self.resampler:
            samples = self.resampler.resample_chunk(samples)
        yield from self._frames(samples)

    def finish(self):
        """Explicit end-of-input must not discard words just before the click."""
        if self.resampler:
            yield from self._frames(self.resampler.resample_chunk(np.empty(0, np.float32), last=True))
        if self.stream is not None:
            if self.buffer.size:
                self.decode(self.buffer)
            yield self._finish()
        self.start()
