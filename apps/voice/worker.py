"""Private JSON-lines pipe to the native pet. No HTTP listener or audio logs."""

import datetime as dt
import json
import queue
import re
import sys
import threading
from dataclasses import replace

from booking import Rooms
from dialogue import ZONE, Draft, normalize


def emit(**message):
    print(json.dumps(message, ensure_ascii=False), flush=True)


class Session:
    def __init__(self, live=False, out=emit):
        self.rooms = Rooms(live)
        self.draft = None
        self.offered = False
        self.out = out
        self.turn = 0
        self.submitting = False
        self.lock = threading.RLock()
        self.jobs = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def reply(self, text, **extra):
        self.out(type="reply", text=text[:20], turn=self.turn, **extra)

    def run(self):
        while True:
            turn, draft, nonce = self.jobs.get()
            try:
                if nonce:
                    try:
                        text = self.rooms.confirm(nonce)
                    except Exception:
                        text = "结果未知，请查预约，勿重订。"
                    with self.lock:
                        self.submitting = False
                        self.draft = None
                        self.reply(
                            text, done=True, success=text.startswith(("预约成功", "演示预约成功"))
                        )
                else:
                    if turn != self.turn:
                        continue
                    try:
                        text, pending = self.rooms.prepare(draft)
                    except Exception:
                        text, pending = "查询失败，请检查登录或网络。", None
                    with self.lock:
                        if turn == self.turn:
                            self.rooms.pending = pending
                            self.reply(text, card=pending[0] if pending else None)
            finally:
                self.jobs.task_done()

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
                self.jobs.put((self.turn, None, nonce))
                return
            self.rooms.pending = None
            if kind == "interrupt":
                return
            raw = data["text"].strip()
            s = normalize(raw)
            if re.search("取消|算了|别[订定]|不[订定]|不用了|重新开始|重来", s):
                self.draft = None
                self.offered = False
                self.reply("好，已取消这次操作。")
                return
            if re.fullmatch(r"(?:请)?(?:等等|等[1一]下|停下|停|暂停|闭嘴|打住|别说了|先停[1一]下)", s):
                self.reply("好，等你。", quiet=True)
                return
            if (
                re.fullmatch(r"(?:确认|好的?|提交|就这间|确认预约|可以)", s)
                and self.draft
                and not self.draft.question()
            ):
                # Speech never grants authority. Rebuild the card for a physical click.
                raw = "重新查询"
            if self.draft is None:
                if not (
                    self.offered
                    and s in ("好", "好啊", "可以", "好的", "是的", "是", "要", "对", "行", "嗯")
                ) and not re.search(
                    "会议室|会意室|会议事|会忆室|会议时|开会|房间|预约|开个会|[订定].*会|[订定]间", s
                ):
                    if "几点" in s or "时间" in s:
                        self.reply(dt.datetime.now(ZONE).strftime("现在是%H点%M分。"))
                    elif "谢谢" in s:
                        self.reply("不客气，随时叫我！")
                    elif "是谁" in s or "名字" in s:
                        self.reply("我是奶鸟，你的校园小助手。")
                    else:
                        self.offered = True
                        self.reply("我在！要帮你订会议室吗？")
                    return
                self.offered = False
                self.draft = Draft()
            question = self.draft.update(raw, dt.datetime.now(ZONE))
            if question:
                self.reply(question)
            else:
                self.out(type="busy", turn=self.turn)
                self.jobs.put((self.turn, replace(self.draft), None))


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
