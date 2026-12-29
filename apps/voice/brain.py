"""Local, cancellable Qwen inference. No tools or credentials are exposed to the model."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from dialogue import clock
from routing import booking_intent

MODEL_PATH = Path(__file__).parent / ".build/llm"

CHAT = """你是奶鸟，陪伴用户的中文桌宠。像朋友一样自然聊天。用一句简短、具体的中文直接回答，最多18个字。你不能看屏幕或联网，不能假装已执行操作。避免客套和重复。结合对话回答最后一句，给出新信息。不要复述原句，不要每次都叫对方的名字。"""

SYSTEM = """你是「奶鸟」，一只陪伴学生的中文桌宠。只输出一行。
闲聊或问答：结合历史只回答最新一句，最多18个字。直接回答问题，不重复上轮话术，不加招呼、套话或反问。追问「还有呢」时给新信息。你无法看屏幕或联网。不要编造已经完成的操作。
订会议室、找开会的地方、补充或修改预约信息：输出 房间|人数|分钟数|会议主题。只提取本轮明确提及的数据，缺失写-。时间点不是时长。主题必须原文摘录。不要擅自补齐，不要确认成功。
例：帮我订个会议室 → 房间|-|-|-
例：咱们仨明天上午碰个头，帮忙找个屋 → 房间|3|-|-
例：一个半小时，设计评审 → 房间|-|90|设计评审
例：改成下午四点 → 房间|-|-|-
例：六个人，开一小时，项目周会 → 房间|6|60|项目周会
如果用户要取消当前草稿，只输出 取消。"""


@dataclass(frozen=True)
class Decision:
    reply: str = ""
    room: bool = False
    cancel: bool = False
    people: int | None = None
    minutes: int | None = None
    subject: str = ""


def parse_answer(answer, raw):
    line = answer.strip().splitlines()[0].strip(" `。") if answer.strip() else ""
    if line == "取消":
        return Decision(cancel=True)
    fields = [s.strip() for s in line.replace("｜", "|").split("|")]
    if fields[0] == "房间":
        _, people, minutes, title = (fields + [""] * 3)[:4]

        def integer(value, limit):
            return int(value) if value.isdecimal() and 0 < int(value) <= limit else None

        # Never invent a topic not actually spoken by the user.
        title = title.strip('《》“”"')
        return Decision(
            room=True,
            people=integer(people, 500),
            minutes=integer(minutes, 720),
            subject=title if title in raw and title not in ("-", "无", "会议室", "会议") else "",
        )
    if not line or "|" in line or re.search("预约成功|已经?预[订定]|已经?[订定]好|提交成功", line):
        return Decision(reply="我没听明白，能再说一次吗？")
    short = re.split(r"(?<=[。！？])", line)[0]
    if len(short) > 20:
        short = short[:19].rstrip("，、：") + "…"
    return Decision(reply=short)


class LocalModel:
    def __init__(self):
        self.model = None
        self.tokenizer = None
        self.history = []

    def prepare(self):
        if self.tokenizer is None:
            from mlx_lm.utils import load_tokenizer

            config = json.loads((MODEL_PATH / "config.json").read_text())
            self.tokenizer = load_tokenizer(MODEL_PATH, eos_token_ids=config.get("eos_token_id"))

    def load(self):
        self.prepare()
        if self.model is None:
            from mlx_lm.utils import load_model

            self.model, _ = load_model(MODEL_PATH, trust_remote_code=False)

    def unload(self):
        if self.model is not None:
            import mlx.core as mx

            self.model = None
            mx.clear_cache()

    def clear(self):
        self.history.clear()

    def remember(self, user, reply):
        if self.history and (self.history[-2]["content"], self.history[-1]["content"]) == (user, reply):
            return
        self.history.extend([{"role": "user", "content": user}, {"role": "assistant", "content": reply}])
        self.history = self.history[-6:]

    def chat_processors(self, raw, history):
        # Discount words in our own recent replies, except those being asked
        # about in this turn. Don't apply this to slot extraction.
        if not history or re.search("再说一遍|重复|刚[才刚]说", raw):
            return None
        from mlx_lm.sample_utils import make_logits_processors

        keep = set(self.tokenizer.encode(raw + "你我他的了，。？！？、吧呀"))
        used = {t for m in history if m["role"] == "assistant"
                for t in self.tokenizer.encode(m["content"])}
        bias = {token: -2.0 for token in used - keep}
        return make_logits_processors(logit_bias=bias) if bias else None

    def decide(self, raw, draft, now, stale):
        if self.history and not draft and re.fullmatch(
            r"(?:你刚[才刚]说(?:了)?什么|再说一遍|重复一遍)[啊呢？?。]*", raw
        ):
            return Decision(reply=self.history[-1]["content"])
        self.load()
        from mlx_lm import stream_generate

        if stale():
            return None
        context = "现在是" + now.strftime("%Y年%m月%d日 %H:%M") + "，北京时间。"
        if draft:
            slots = [
                str(draft.date or ""),
                clock(draft.start) if draft.start is not None else "",
                draft.people,
                draft.minutes,
                draft.subject,
            ]
            context += "正在订会议室。日期、时间、人数、分钟、标题：" + json.dumps(
                slots, ensure_ascii=False
            )
            context += "。待补充：" + (draft.question() or "无") + "。只提取本次补充，不复述问题。"
        booking = draft is not None or booking_intent(raw)
        history = [] if booking else self.history.copy()
        system = SYSTEM + "\n" + context if booking else CHAT
        if not booking and re.search("今天|明天|几点|几号|日期|现在|星期几", raw):
            system += context
        messages = [
            {"role": "system", "content": system},
            *history,
            {"role": "user", "content": raw},
        ]
        tokens = self.tokenizer.apply_chat_template(
            messages, enable_thinking=False, tokenize=True, add_generation_prompt=True
        )
        answer = ""
        processors = self.chat_processors(raw, history)
        for piece in stream_generate(
            self.model, self.tokenizer, prompt=tokens, max_tokens=48, logits_processors=processors
        ):
            if stale():
                return None
            answer += piece.text
            if "\n" in answer.strip():
                break
        return parse_answer(answer, raw)
