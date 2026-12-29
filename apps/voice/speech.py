"""On-device streaming ASR. Keep a short preroll and flush only between utterances."""

from collections import deque
from pathlib import Path

import numpy as np
import sherpa_onnx


class Speech:
    def __init__(self):
        model = Path(__file__).parent / ".build/model"
        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(model / "tokens.txt"),
            encoder=str(model / "encoder.int8.onnx"),
            decoder=str(model / "decoder.onnx"),
            joiner=str(model / "joiner.int8.onnx"),
            num_threads=2,
        )
        self.start()

    def start(self):
        self.stream = None
        self.pre = deque()
        self.buffered = 0
        self.last = ""
        self.duration = 0
        self.silent = 0
        self.voiced = 0
        self.announced = False

    def decode(self, rate, samples):
        self.stream.accept_waveform(rate, samples)
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        return self.rec.get_result(self.stream).strip()

    def feed(self, rate, samples):
        # Skip inference in silence. Don't use the recognizer's token-gap endpoint:
        # its last syllable may still be in the encoder when that timer fires.
        seconds = len(samples) / rate
        active = float(np.mean(samples * samples)) > 0.000016
        if self.stream is None:
            if not active:
                self.pre.append(samples)
                self.buffered += len(samples)
                while self.pre and self.buffered > rate * 0.20:
                    self.buffered -= len(self.pre.popleft())
                return
            self.stream = self.rec.create_stream()
            preroll = np.zeros(max(0, int(rate * 0.20) - self.buffered), dtype=np.float32)
            samples = np.concatenate([preroll, *self.pre, samples])
        self.voiced = self.voiced + seconds if active else 0
        if not self.announced and self.voiced >= 0.09:
            self.announced = True
            yield dict(type="onset")
        self.duration += seconds
        self.silent = 0 if active else self.silent + seconds
        text = self.decode(rate, samples)
        if text and text != self.last:
            self.last = text
            yield dict(type="partial", text=text)
        if self.silent >= 0.55 or self.duration >= 18:
            text = self.decode(rate, np.zeros(int(1.1 * rate), dtype=np.float32)) or self.last
            self.start()
            if text:
                yield dict(type="final", text=text)
