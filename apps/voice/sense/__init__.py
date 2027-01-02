"""SenseVoice alone. Same VAD, pre-roll and segmentation as Speech, no transducer."""

import ctypes as ct
import time

import numpy as np
import sherpa_onnx

from speech import BUILD, Speech


class Prefix(Speech):
    cadence = 8192  # 16 Silero frames, 512 ms

    def __init__(self, library):
        self.library = library
        config = sherpa_onnx.VadModelConfig()
        vad = config.silero_vad
        vad.model = str(BUILD / "silero_vad.onnx")
        vad.min_speech_duration = 0.064
        vad.min_silence_duration = 0.36
        vad.threshold = 0.38
        self.vad = sherpa_onnx.VadModel.create(config)
        self.window = self.vad.window_size()
        self.rec = self
        self.start()

    def start(self):
        self.pcm = []
        self.prev = ""
        super().start()

    def create_stream(self):
        self.pcm = []
        self.count = 0
        self.next_at = self.cadence
        self.inferred = -1
        self.last_text = ""
        self.calls = self.errors = 0
        return True

    def infer(self):
        if self.inferred == self.count and self.last_text:
            return self.last_text
        x = np.ascontiguousarray(np.concatenate(self.pcm), dtype="<f4")
        out = ct.create_string_buffer(8192)
        self.calls += 1
        code = self.library().sv_decode(ct.c_void_p(x.ctypes.data), len(x), out, len(out))
        if code:
            self.errors += 1
            return ""
        self.inferred = self.count
        self.last_text = out.value.decode().strip()
        return self.last_text

    def decode(self, x):
        self.pcm.append(x)
        self.count += self.window if len(self.pcm) == 1 else len(x)
        if self.count < self.next_at:
            return self.last
        self.next_at += self.cadence
        return self.infer() or self.last

    def _finish(self):
        self.prev = self.last
        self.before = time.perf_counter()
        self.sv_text = self.infer()
        text = self.sv_text or self.prev
        self.vad.reset()
        self.stream = None
        self.last = ""
        self.duration = 0
        self.pcm = []
        return dict(
            type="final" if text else "unrecognized", text=text, calls=self.calls, errors=self.errors
        )


def load_sense(build):
    import os

    lib = ct.CDLL(str(build / "sense.dylib"))
    if lib.load_sv(os.fsencode((build / "sense-path").read_text())) != 0:
        raise RuntimeError("SenseVoice not available")
    return Prefix(lambda: lib)
