"""Interruptible local inference and booking, driven by a private JSON-lines pipe."""

import datetime as dt
import json
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from booking import Rooms
from brain import LocalModel
from dialogue import ZONE, Draft, normalize
from routing import booking_intent, cancel, edit, pause, preview_day, title_change

output_lock = threading.Lock()


def emit(**message):
    # ASR partials and replies can race. Keep each JSON line intact.
    with output_lock:
        print(json.dumps(message, ensure_ascii=False), flush=True)


class Session:
    """Only this coordinator commits draft changes. Recognition never waits for MLX or HTTP."""

    def __init__(self, live=False, out=emit, brain=None):
        self.rooms = Rooms(live)
        self.brain = brain or LocalModel()
        self.draft = None
        self.hinted = False
        self.search_pending = False
        self.out = out
        self.turn = 0
        self.revision = 0
        self.fragments = []
        self.reviewing = False
        self.submitting = False
        self.lock = threading.RLock()
        self.jobs = queue.Queue()
        # booking-assistant owns a process-wide room cache. Serialize its I/O
        # separately from model work, including speculative reads and submit.
        self.io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rooms")
        self.scanning = set()
        self.begin_speech()
        threading.Thread(target=self.run, daemon=True).start()

    def wait_idle(self):
        self.jobs.join()
        self.io.submit(lambda: None).result(timeout=10)

    def reply(self, text, **extra):
        self.out(type="reply", text=text[:20], turn=self.turn, **extra)

    def warm(self, tokenizer_only=False):
        self.jobs.put((None, self.brain.prepare if tokenizer_only else self.brain.load))

    def run(self):
        # All MLX operations stay on this thread, including loading and release.
        while True:
            try:
                revision, job = self.jobs.get(timeout=45)
            except queue.Empty:
                self.brain.unload()
                continue
            try:
                if revision is None:
                    job()
                elif revision == self.revision:
                    self.converse(revision, job)
            except Exception as exc:
                print("Local assistant:", type(exc).__name__, file=sys.stderr)
                with self.lock:
                    if revision == self.revision:
                        self.reply("模型暂时不可用，请重试。")
            finally:
                self.jobs.task_done()

    def begin_speech(self):
        self.candidate_day = None
        self.previewed = False

    def partial(self, text):
        """Two agreeing date hypotheses can warm one day. Never create a card here."""
        with self.lock:
            if self.previewed or self.submitting or self.reviewing:
                return
            day = preview_day(text, dt.datetime.now(ZONE))
            stable = day and self.candidate_day == day
            self.candidate_day = day
            if stable and (self.draft or booking_intent("".join(self.fragments) + text)):
                self.previewed = True
                self.prefetch(day)
                return True
            return False

    def prefetch(self, day):
        if not day or day in self.scanning:
            return
        self.scanning.add(day)
        self.io.submit(self._scan, day)

    def _scan(self, day):
        try:
            self.rooms.scan(day)
        except Exception:
            # No interaction on a guess. The definitive query retries normally.
            pass
        finally:
            with self.lock:
                self.scanning.discard(day)

    def submit(self, nonce):
        try:
            text = self.rooms.confirm(nonce)
        except Exception:
            text = "结果未知，请查预约，勿重订。"
        with self.lock:
            self.submitting = False
            self.reset()
            self.reply(text, done=True, success=text.startswith(("预约成功", "演示预约成功")))

    def converse(self, revision, raw):
        now = dt.datetime.now(ZONE)
        with self.lock:
            if revision != self.revision:
                return
            draft = replace(self.draft) if self.draft else None
        decision = self.brain.decide(raw, draft, now, lambda: self.revision != revision)
        with self.lock:
            if revision != self.revision or not decision:
                return
            parts, self.fragments = self.fragments, []
            if decision.cancel:
                self.reset()
                self.reply("好，草稿已取消。")
            elif decision.room or ((draft or len(parts) > 1) and booking_intent(raw)):
                self.update(raw, now, decision, parts)
            else:
                self.brain.remember(raw, decision.reply)
                self.reply(decision.reply)

    def update(self, raw, now, decision=None, parts=None):
        draft = replace(self.draft) if self.draft else Draft()
        # Apply finalized fragments in order. Concatenating "三点" and
        # "改到四点" for a time-range parser would silently change the duration.
        for part in parts or [raw]:
            fields = decision
            if decision and decision.subject not in part:
                fields = replace(decision, subject="")
            question = draft.update(part, now, fields)
        if question and self.reviewing:
            # An invalid correction must never enable the old confirmation.
            self.reply(question, invalid=True)
            return
        if self.draft == draft and question and question == draft.question():
            self.hint()
            return
        self.draft = draft
        self.hinted = False
        if question:
            self.prefetch(draft.date)
            self.reply(question)
            return
        self.search()

    def hint(self):
        # An acknowledgement is not a new reservation or a meeting title.
        # Give one concrete example, then wait for an actual change.
        if self.hinted:
            self.reply("", keep=True)
            return
        self.hinted = True
        if not self.draft.date:
            self.reply("先告诉我哪天，比如明天。")
        elif self.draft.start is None:
            self.reply("比如下午三点开始。")
        elif not self.draft.people:
            self.reply("比如说「六个人」。")
        elif not self.draft.minutes:
            self.reply("比如开半小时。")
        else:
            self.reply("可以说「主题是周会」。")

    def search(self):
        self.search_pending = True
        self.out(type="busy", turn=self.turn)
        self.io.submit(self.prepare, self.revision, replace(self.draft))

    def prepare(self, revision, draft):
        if revision != self.revision:
            return
        try:
            text, pending = self.rooms.prepare(draft)
        except Exception:
            text, pending = "查询失败，请检查登录或网络。", None
        with self.lock:
            if revision != self.revision:
                return
            self.search_pending = False
            self.rooms.pending = pending
            self.reviewing = self.reviewing or pending is not None
            self.reply(text, card=pending[0] if pending else None, invalid=not pending)

    def reset(self):
        self.draft = None
        self.hinted = False
        self.search_pending = False
        self.fragments.clear()
        self.reviewing = False
        self.rooms.pending = None
        self.begin_speech()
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
                    self.reply("确认已失效，请再查一次。", invalid=True)
                    return
                self.submitting = True
                self.io.submit(self.submit, nonce)
                return
            if kind == "reset":
                self.revision += 1
                self.reset()
                return
            if kind == "interrupt":
                # A new voice burst invalidates output, never the last accepted
                # transcript. While choosing, only deliberate edits change the card.
                if not self.reviewing:
                    self.revision += 1
                return
            if kind == "unrecognized":
                # A noise burst can preempt a reply, never eat a finalized request.
                if self.reviewing:
                    return
                if self.fragments:
                    self.jobs.put((self.revision, "，".join(self.fragments)))
                elif self.search_pending:
                    self.search()
                return

            raw = data["text"].strip()
            s = normalize(raw)
            if (self.draft and self.draft.question() and not self.fragments and not self.reviewing
                    and kind == "text" and s in ("嗯", "好", "好的", "好吧", "可以", "行", "知道了")):
                self.hint()
                return
            now = dt.datetime.now(ZONE)
            conversation = data.get("source") in ("voice", "keyboard")
            change = edit(raw, reviewing=self.reviewing) if self.draft else None
            title = raw if kind == "title" and not conversation else title_change(change or "")
            if self.reviewing and title is not None:
                if not 1 <= len(title) <= 40:
                    self.reply("标题需为一到四十个字。", keep=True)
                    return
                self.revision += 1
                self.rooms.pending = None
                self.draft.subject = title
                self.search()
                return
            if self.reviewing and not change and kind != "refresh" and (conversation or not cancel(s)):
                # Preserve the exact nonce and deadline. Re-send the current card
                # in case a user utterance crossed an in-flight worker response.
                pending = self.rooms.pending
                self.reply("", keep=True, card=pending[0] if pending else None)
                return

            self.revision += 1
            self.rooms.pending = None
            self.search_pending = False
            if cancel(s):
                self.reset()
                self.reply("好，已取消这次操作。", cancelled=True)
                return
            if pause(s):
                self.reply("好，等你。")
                return
            if kind == "refresh" and self.draft and not self.draft.question():
                self.search()
                return
            if change and not self.fragments:
                self.update(change, now)
                return
            # Commit the transcript *before* dispatch. If the next sentence
            # arrives during inference, its replacement carries the pending prefix.
            if not self.fragments or self.fragments[-1] != raw:
                self.fragments.append(raw)
            merged = "，".join(self.fragments)
            if self.draft or booking_intent(merged):
                self.prefetch(preview_day(merged, now))
            self.out(type="thinking", turn=self.turn)
            self.jobs.put((self.revision, merged))


def load_speech():
    from speech import Speech

    return Speech()


def main():
    session = Session(live="--live" in sys.argv)
    emit(type="ready")
    # Prepare the decoder without opening the microphone or blocking typed turns.
    loader = ThreadPoolExecutor(max_workers=1)
    decoder = loader.submit(load_speech)
    # Parsing the vocabulary during speech can delay the first caption.
    # Load only the tokenizer at startup, not the Qwen weights.
    decoder.add_done_callback(lambda _: session.warm(tokenizer_only=True))
    epoch = None

    def recognize(events):
        for event in events:
            if event["type"] == "onset":
                session.begin_speech()
            elif event["type"] == "partial":
                if session.partial(event["text"]):
                    event["prefetch"] = True
            emit(**event, epoch=epoch)
            if event["type"] == "onset":
                # Let the UI interrupt immediately. Load Qwen on its own thread
                # while the user is still speaking, never just for an open mic.
                session.warm()

    for line in sys.stdin:
        msg = json.loads(line)
        try:
            if msg["type"] == "start":
                decoder.result().start()
                epoch = msg["epoch"]
                emit(type="listening", epoch=epoch)
            elif msg["type"] == "audio":
                if epoch != msg["epoch"]:
                    continue
                import base64

                import numpy as np

                samples = np.frombuffer(base64.b64decode(msg["pcm"]), dtype="<f4")
                recognize(decoder.result().feed(msg["rate"], samples))
            elif msg["type"] == "finish":
                if epoch == msg["epoch"]:
                    recognize(decoder.result().finish())
                    epoch = None
                emit(type="finished", epoch=msg["epoch"])
            elif msg["type"] == "stop":
                if epoch is not None:
                    decoder.result().start()
                    epoch = None
            else:
                session.handle(msg)
        except Exception as exc:
            print(type(exc).__name__, file=sys.stderr)
            epoch = None
            emit(type="error", text="暂时不可用，请重试。", epoch=msg.get("epoch"))


if __name__ == "__main__":
    main()
