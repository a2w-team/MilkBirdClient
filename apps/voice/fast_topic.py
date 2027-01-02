"""Optional on-device MacJev. Its only authority is starting a speculative read."""

import os
import sys
from pathlib import Path

DEFAULT = (
    Path(__file__).resolve().parents[3]
    / "milkbird-stream-eval-zh-v1/bench/models/MacJev-322M-4K-Laya-MLX"
)

QUESTIONS = (
    {
        "t": "choice",
        "ins": "读这段尚未说完的话，能否确定涉及开会的场地？",
        "crit": {
            "A": "不知道、没提到要订什么、或其他话题。",
            "B": "已提及会议室、查空房、开会地点、预约房间或询问会议场地。",
        },
    },
    {
        "t": "choice",
        "ins": "用户是在找开会的房间、查某个房间是否空闲、还是要预订会议室吗？只判断是否需要查询空房，暂不提交也需要查。",
        "crit": {
            "A": "无关、闲聊、取消、不需要查房、仅转述",
            "B": "需要查会议室空闲、查询时段、找开会地点、预订或修改预约",
        },
    },
    {
        "t": "choice",
        "ins": "用户现在是否想查会议室、找开会的房间或者预订会议室？只有明确需要查询或预约房间本身才选 B。",
        "crit": {
            "A": "日常闲聊、提到房间里发生的事、转述、取消、拒绝、预订其他东西，或没有要求找房",
            "B": "明确找开会地点、询问哪些会议室空闲、查会议室时段、预约会议室或修改预约",
        },
    },
)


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
            # Materialize MLX weights before the first short utterance arrives.
            for question in QUESTIONS:
                self.model.decide({"heard": "查一下会议室"}, question)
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
        return all(self.model.decide(state, question)["answer"] == "B" for question in QUESTIONS)
