"""Interruptible local inference and booking, driven by a private JSON-lines pipe."""

import datetime as dt
import json
import queue
import re
import sys
import threading
from dataclasses import replace

from booking import Rooms
from brain import LocalModel
from dialogue import ZONE, Draft, normalize


def emit(**message):
    print(json.dumps(message, ensure_ascii=False), flush=True)


class Session:
    def __init__(self, live=False, out=emit, brain=None):
        self.rooms = Rooms(live)
        self.brain = brain or LocalModel()
        self.draft = None
        self.out = out
        self.turn = 0
        self.submitting = False
        self.lock = threading.RLock()
        self.jobs = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def reply(self, text, **extra):
        self.out(type="reply", text=text[:20], turn=self.turn, **extra)

    def run(self):
        # All MLX calls (including loading) stay on one thread. Neither a
        # network query nor generation holds the lock or blocks microphone input.
        while True:
            try:
                turn, kind, value = self.jobs.get(timeout=120)
            except queue.Empty:
                self.brain.unload()
                continue
            try:
                if kind == "warm":
                    self.brain.load()
                elif kind == "confirm":
                    self.submit(value)
                elif turn == self.turn:
                    self.converse(turn, value)
            except Exception as exc:
                print("Local assistant:", type(exc).__name__, file=sys.stderr)
                with self.lock:
                    if turn == self.turn and kind != "warm":
                        self.reply("模型暂时不可用，请重试。")
            finally:
                self.jobs.task_done()

    def submit(self, nonce):
        try:
            text = self.rooms.confirm(nonce)
        except Exception:
            text = "结果未知，请查预约，勿重订。"
        with self.lock:
            self.submitting = False
            self.draft = None
            self.brain.clear()
            self.reply(text, done=True, success=text.startswith(("预约成功", "演示预约成功")))

    def converse(self, turn, raw):
        now = dt.datetime.now(ZONE)
        with self.lock:
            if turn != self.turn:
                return
            draft = replace(self.draft) if self.draft else None
            self.out(type="thinking", turn=turn)
        decision = self.brain.decide(raw, draft, now, lambda: self.turn != turn)
        with self.lock:
            if turn != self.turn or not decision:
                return
            if decision.cancel:
                self.reset()
                self.reply("好，草稿已取消。")
                return
            # Only the model can initiate a new search. Explicit corrections to
            # an existing draft also survive an occasional malformed tool response.
            s = normalize(raw)
            correction = draft and re.search(
                r"换(1|衣)?间|改成|改为|[0-9](?:点|时|人|位|个|分钟|:)|半小时|明天|今天|后天|主题|确认|继续",
                s,
            )
            if not decision.room and not correction:
                self.brain.remember(raw, decision.reply)
                self.reply(decision.reply)
                return
            draft = draft or Draft()
            question = draft.update(raw, now, decision)
            self.draft = draft
            if question:
                self.brain.remember(raw, question)
                self.reply(question)
                return
            self.out(type="busy", turn=turn)
        try:
            text, pending = self.rooms.prepare(draft)
        except Exception:
            text, pending = "查询失败，请检查登录或网络。", None
        with self.lock:
            if turn == self.turn:
                self.rooms.pending = pending
                self.brain.remember(raw, text)
                self.reply(text, card=pending[0] if pending else None)

    def reset(self):
        self.draft = None
        self.rooms.pending = None
        self.brain.clear()

    def handle(self, data):
        with self.lock:
            if self.submitting:
                return
            kind = data["type"]
            self.turn = data["turn"]
            if kind == "confirm":
                nonce = data.get("id")
                if not self.rooms.pending or self.rooms.pending[0]["id"] != nonce:
                    self.reply("确认已失效，请再查一次。", done=True)
                    return
                self.submitting = True
                self.jobs.put((self.turn, kind, nonce))
                return
            self.rooms.pending = None
            if kind == "interrupt":
                return
            if kind == "reset":
                self.reset()
                return
            raw = data["text"].strip()
            s = normalize(raw)
            if re.search("取消|算了|别[订定]|不[订定]|不用了|重新开始|重来", s):
                self.reset()
                self.reply("好，已取消这次操作。")
                return
            if re.fullmatch(r"(?:请)?(?:等等|等1下|停下|停|暂停|打住|先停1下)", s):
                self.reply("好，等你。")
                return
            self.jobs.put((self.turn, kind, raw))


def main():
    session = Session(live="--live" in sys.argv)
    emit(type="ready")
    asr = None
    for line in sys.stdin:
        msg = json.loads(line)
        try:
            if msg["type"] == "start":
                from speech import Speech

                if asr is None:
                    session.jobs.put((session.turn, "warm", None))
                    asr = Speech()
                asr.start()
                emit(type="listening", epoch=msg["epoch"])
            elif msg["type"] == "audio":
                import base64

                import numpy as np

                samples = np.frombuffer(base64.b64decode(msg["pcm"]), dtype="<f4")
                for event in asr.feed(msg["rate"], samples):
                    emit(**event, epoch=msg["epoch"])
            elif msg["type"] == "stop":
                asr = None
            else:
                session.handle(msg)
        except Exception as exc:
            print(type(exc).__name__, file=sys.stderr)
            emit(type="error", text="暂时不可用，请重试。")


if __name__ == "__main__":
    main()
