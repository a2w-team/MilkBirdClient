"""Responsive meeting-room coordinator. Only the UI can spend a preview nonce."""

import datetime as dt
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from booking import Rooms
from deepseek import REQUIRED, DeepSeek, MissingKey, merge
from dialogue import ZONE, Draft
from fast_topic import FastTopic


def as_draft(fields):
    start = dt.time.fromisoformat(fields["start"])
    return Draft(
        date=dt.date.fromisoformat(fields["date"]),
        start=start.hour * 60 + start.minute,
        minutes=fields["minutes"],
        people=fields["people"],
        subject=fields["subject"],
    )


class Session:
    def __init__(self, out, live=False, brain=None, topic=None, rooms=None):
        self.out = out
        self.rooms = rooms or Rooms(live)
        self.brain = brain or DeepSeek()
        self.topic = topic or FastTopic()
        self.lock = threading.RLock()
        self.io = ThreadPoolExecutor(1, thread_name_prefix="rooms")
        self.jobs = ThreadPoolExecutor(3, thread_name_prefix="deepseek")
        self.local = ThreadPoolExecutor(1, thread_name_prefix="macjev")
        self.turn = self.revision = self.utterance = self.probe = 0
        self.submitting = False
        self.tasks = set()
        self.reset()

    def warm(self, tokenizer_only=False):
        if hasattr(self.topic, "load"):
            self.local.submit(self.topic.load)

    def reset(self):
        self.revision += 1
        self.fields = {}
        self.options = []
        self.history = []
        self.fragments = []
        self.active = False
        self.rooms.pending = None
        self.begin_speech()

    def begin_speech(self):
        with self.lock:
            self.utterance += 1
            self.spec = None

    def emit(self, kind, **extra):
        self.out(type=kind, turn=self.turn, **extra)

    def reply(self, text, **extra):
        self.emit("reply", text=text[:160], **extra)

    def partial(self, text):
        # MLX stays on one background thread. Skip superseded intermediate transcripts.
        with self.lock:
            if self.submitting or self.spec is not None:
                return
            self.probe += 1
            return self.local.submit(self._classify, self.utterance, self.probe, text, self.active)

    def _classify(self, utterance, probe, text, active):
        with self.lock:
            if self.utterance != utterance or probe != self.probe or self.spec is not None:
                return
        try:
            wanted = self.topic(text, active)
        except Exception as exc:
            print("Topic:", type(exc).__name__, file=sys.stderr)
            return
        with self.lock:
            if (
                wanted
                and self.utterance == utterance
                and self.probe == probe
                and not self.submitting
                and self.spec is None
            ):
                self._prefetch()

    def _prefetch(self):
        fields = self.fields.copy()
        today = dt.datetime.now(ZONE).date()
        self.spec = fields, today, self.io.submit(self.rooms.availability, fields, today)
        if not self.rooms.pending:
            self.emit("busy", text="正在看近期空房…")

    def current(self, rev):
        with self.lock:
            return self.revision == rev and not self.submitting

    def _lookup(self, rev, fields, today):
        with self.lock:
            if not self.current(rev):
                return
            if self.spec is not None and self.spec[:2] == (fields, today):
                future = self.spec[2]
            else:
                self.emit("busy", text="正在核对可用时段…")
                future = self.io.submit(self.rooms.availability, fields, today)
                self.spec = fields, today, future
        try:
            return future.result(timeout=12)
        except Exception as exc:
            print("Availability:", type(exc).__name__, file=sys.stderr)
            return {"status": "unavailable", "items": []}, {}

    def _remember(self, text):
        self.history.append(dict(user=self.fragments[:], assistant=text))
        self.history = self.history[-8:]
        self.fragments.clear()
        self.begin_speech()

    def _run(self, rev, context, action, review, probe):
        try:
            if probe:
                probe.result(timeout=12)
            with self.lock:
                spec = self.spec if self.current(rev) else None
            if spec and action == "text":
                result = self._lookup(rev, spec[0], spec[1])
                if result is None:
                    return
                context["availability"] = result[0]
            if self.current(rev):
                self._converse(rev, context, action, review)
        except Exception as exc:
            print("Conversation:", type(exc).__name__, file=sys.stderr)
            with self.lock:
                if not self.current(rev):
                    return
                self.fragments.clear()
                self.begin_speech()
                if isinstance(exc, MissingKey):
                    message = "还没配置 DeepSeek API Key，配置后请重试。"
                elif isinstance(exc, PermissionError):
                    message = "请将 deepseek.env 的权限设为 600。"
                else:
                    message = "这轮没处理完，保留了之前的条件。请再试一次。"
                self.reply(message, cancelled=True, failed=True)

    def _tool(self, rev, name, args):
        if not self.current(rev):
            raise RuntimeError("interrupted")
        today = dt.datetime.now(ZONE).date()
        if name == "free_rooms" and "subject" not in args:
            query = merge({}, args)
            lookup = self._lookup(rev, query, today)
            if lookup is None:
                raise RuntimeError("interrupted")
            return lookup[0]
        if name == "booking_status" and not args:
            job = self.io.submit(self.rooms.status)
        elif name == "room_schedule" and set(args) <= {"room", "date", "minutes"}:
            room = args.get("room")
            if not isinstance(room, str) or not 0 < len(room.strip()) <= 120:
                raise ValueError("room")
            fields = merge({}, {k: v for k, v in args.items() if k != "room"})
            date = fields.get("date", today.isoformat()).replace("-", "")
            job = self.io.submit(self.rooms.schedule, room.strip(), date, fields.get("minutes", 30))
        else:
            raise ValueError("unknown tool")
        try:
            return job.result(timeout=15)
        except Exception:
            return {"status": "unavailable"}

    def _converse(self, rev, context, action, review):
        fields = context["fields"]
        plan = {}
        queried = []
        schedules = []
        if action in ("title", "refresh"):
            changes = {"subject": context["messages"][-1]} if action == "title" else {}
        else:

            def call_tool(name, args):
                result = self._tool(rev, name, args)
                if name == "free_rooms":
                    queried.append(result)
                elif name == "room_schedule":
                    schedules.append(result)
                return result

            plan = self.brain.understand(context, call_tool=call_tool)
            with self.lock:
                if not self.current(rev):
                    return
                if plan["intent"] != "room":
                    if plan["intent"] not in ("chat", "cancel", "hold") or not plan["reply"].strip():
                        raise ValueError("intent")
                    if plan["intent"] == "cancel":
                        self.reset()
                    else:
                        self._remember(plan["reply"])
                        self.rooms.pending = review
                    card = self.rooms.pending[0] if self.rooms.pending else None
                    self.reply(plan["reply"], card=card, cancelled=card is None)
                    return
                changes = plan["changes"]

        fields = merge(fields, changes)
        missing = [k for k in REQUIRED if k not in fields]
        # When the first, grounded model call already answers, skip an extra planning round.
        if (
            plan.get("reply", "").strip()
            and not plan.get("room")
            and (queried or schedules or context.get("availability"))
        ):
            available = queried[-1] if queried else context.get("availability", {"items": []})
            with self.lock:
                if not self.current(rev):
                    return
                self.fields, self.active = fields, True
                self.options = available["items"]
                text = plan["reply"].strip()
                self._remember(text)
                self.reply(text, cancelled=True)
            return
        result = self._lookup(rev, fields, dt.datetime.now(ZONE).date())
        if result is None or not self.current(rev):
            return
        available, keys = result
        next_context = dict(context, fields=fields, missing=missing, availability=available)
        if plan.get("room") or action in ("title", "refresh"):
            room = plan.get("room") or context["review"]["room"]
            ref = next(
                (item["id"] for item in available["items"] if item["room"] == room and item["exact"]),
                None,
            )
            answer = (
                {"action": "preview", "choice": ref, "reply": "请核对更新后的预约。"} if ref else None
            )
        else:
            answer = None
        if not answer:
            if plan.get("room"):
                next_context["error"] = "选中的房间没有匹配时段，只可追问或建议替代项。"
            answer = self.brain.decide(next_context)
            if plan.get("room") and answer.get("action") == "preview":
                raise ValueError("room mismatch")
        if not self.current(rev):
            return
        pending = None
        text = answer.get("reply", "").strip()
        if answer["action"] == "preview":
            selected = keys.get(answer["choice"])
            if missing or not selected:
                # Give the model the failed tool result, never fabricate a slot or auto-fill.
                feedback = dict(
                    next_context, error="不能预览。只可追问或建议，请核对必填条件和本轮可用时段。"
                )
                answer = self.brain.decide(feedback)
                text = answer["reply"].strip()
                if answer["action"] not in ("ask", "suggest"):
                    raise ValueError("invalid preview")
            else:
                key, owner = selected

                def prepare():
                    if not self.current(rev) or self.rooms.account() != owner:
                        return "登录已变更，请重新查房。", None
                    return self.rooms.prepare(as_draft(fields), selected=key)

                text, pending = self.io.submit(prepare).result(timeout=18)
                if not pending and self.current(rev):
                    # The listing may have changed before the assistant checked the details.
                    with self.lock:
                        if not self.current(rev):
                            return
                        self.spec = None
                    fresh = self._lookup(rev, fields, dt.datetime.now(ZONE).date())
                    if not fresh or not self.current(rev):
                        return
                    available, _ = fresh
                    feedback = dict(
                        next_context,
                        availability=available,
                        error=text + " 请追问或建议其他选项，不能预览。",
                    )
                    alternative = self.brain.decide(feedback)
                    if alternative["action"] in ("ask", "suggest"):
                        text = alternative["reply"].strip()
        elif answer["action"] not in ("ask", "suggest"):
            raise ValueError("unsupported action")
        if not text:
            raise ValueError("empty response")
        with self.lock:
            if not self.current(rev):
                return
            self.fields, self.active = fields, True
            self.options = available["items"]
            self.rooms.pending = pending
            self._remember(text)
            self.reply(text, card=pending[0] if pending else None, cancelled=pending is None)

    def _submit(self, nonce):
        try:
            text = self.rooms.confirm(nonce)
        except Exception:
            text = "提交结果未知，请在学校系统核实，暂勿重订。"
        with self.lock:
            self.submitting = False
            self.reset()
            self.reply(text, done=True, success=text.startswith(("预约成功", "演示预约成功")))

    def _finished(self, future):
        with self.lock:
            self.tasks.discard(future)

    def handle(self, msg):
        with self.lock:
            if self.submitting:
                return
            kind = msg["type"]
            self.turn = msg["turn"]
            ui = msg.get("source") == "ui"
            pending = self.rooms.pending
            if kind == "confirm":
                if not pending or msg.get("id") != pending[0]["id"]:
                    self.reply("这张确认卡已经失效。", invalid=True)
                    return
                self.submitting = True
                self.revision += 1
                self.io.submit(self._submit, msg["id"])
                return
            if kind == "reset" or (ui and kind == "cancel"):
                self.reset()
                if kind != "reset":
                    self.reply("好，已取消这次操作。", cancelled=True)
                return
            if kind == "interrupt":
                self.revision += 1
                return
            if kind == "unrecognized":
                if not self.fragments:
                    return
            elif kind in ("text", "title", "refresh"):
                if kind != "text" and not (ui and pending):
                    self.reply("请先重新查询。", invalid=True)
                    return
                raw = msg["text"].strip()
                if not raw:
                    return
                if kind != "text" or msg.get("source") != "voice":
                    self.begin_speech()
                self.fragments.append(raw[:180])
                self.fragments = self.fragments[-12:]
            else:
                return
            self.revision += 1
            self.rooms.pending = None
            self.emit("thinking")
            context = dict(
                now=dt.datetime.now(ZONE).isoformat(timespec="minutes"),
                history=self.history[:],
                fields=self.fields.copy(),
                active=self.active,
                messages=self.fragments[:],
                previous_options=self.options,
                review=({k: v for k, v in pending[0].items() if k != "id"} if pending else None),
            )
            probe = None
            if self.spec is None:
                if self.active:
                    self._prefetch()
                else:
                    probe = self.partial(" ".join(self.fragments))
            job = self.jobs.submit(self._run, self.revision, context, kind, pending, probe)
            self.tasks.add(job)
            job.add_done_callback(self._finished)

    def wait_idle(self):
        with self.lock:
            pending = list(self.tasks)
        for job in pending:
            job.result(timeout=40)
        for pool in (self.local, self.io):
            pool.submit(lambda: None).result(timeout=15)
