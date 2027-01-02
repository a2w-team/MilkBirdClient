"""Optional on-device MacJev. Its only authority is starting a speculative read."""

import os
import sys
from pathlib import Path

DEFAULT = (
    Path(__file__).resolve().parents[3]
    / "milkbird-stream-eval-zh-v1/bench/models/MacJev-322M-4K-Laya-MLX"
)

QUESTION = {
    "t": "choice",
    "ins": "Does the speaker want help finding, checking or booking a meeting room? Consider the current task. Exclude cancellations, quotations and casual mentions.",
    "crit": {
        "A": "No active room request, unrelated, negative, uncertain or cancelled",
        "B": "Find, book, check availability or adjust a meeting room booking",
    },
}


class FastTopic:
    def __init__(self):
        self.path = Path(os.environ.get("MILKBIRD_MACJEV_DIR") or DEFAULT).expanduser()
        self.model = None
        self.disabled = not (self.path / "model.safetensors").is_file()

    def load(self):
        if self.disabled or self.model is not None:
            return
        try:
            import mlx.core as mx

            sys.path.append(str(self.path))
            from macjev_mlx import MacJevMLX

            mx.set_cache_limit(64 * 1024**2)
            self.model = MacJevMLX(self.path)
        except Exception as exc:
            self.disabled = True
            print("MacJev unavailable:", type(exc).__name__, file=sys.stderr)

    def __call__(self, text, active):
        self.load()
        if self.disabled:
            return False
        state = {"heard": text}
        if active:
            state["prior"] = "User is arranging a meeting room."
        return self.model.decide(state, QUESTION)["answer"] == "B"
