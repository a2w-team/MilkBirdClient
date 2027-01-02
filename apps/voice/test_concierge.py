"""Exercise the real app coordinator and booking assistant with no remote calls."""

import datetime as dt
import json
import os
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from concierge import Session
from deepseek import DeepSeek, MissingKey, merge
from dialogue import ZONE
from fast_topic import FastTopic
from worker import load_speech


def plan(**changes):
    return dict(intent="room", changes=changes, reply="")


def ask(text):
    return dict(action="ask", reply=text, choice=None)


def preview(context):
    exact = [item for item in context["availability"]["items"] if item["exact"]]
    return dict(action="preview", choice=exact[0]["id"], reply="请核对。")


def full():
    tomorrow = dt.datetime.now(ZONE).date() + dt.timedelta(days=1)
    return dict(
        date=tomorrow.isoformat(),
        start="15:00",
        people=6,
        minutes=60,
        subject="项目周会",
        building="E1",
        floor=5,
    )


class ConciergeTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.brain = Mock()
        self.s = Session(
            out=lambda **msg: self.events.append(msg), brain=self.brain, topic=lambda text, active: True
        )
        self.orders = self.s.rooms.school.orders
        self.network = patch(
            "requests.sessions.Session.request", side_effect=AssertionError("network")
        ).start()
        self.addCleanup(patch.stopall)
        for pool in (self.s.io, self.s.local, self.s.jobs):
            self.addCleanup(pool.shutdown)

    def send(self, kind="text", **kw):
        self.s.handle(dict(type=kind, turn=self.s.turn + 1, **kw))

    def say(self, text, **kw):
        self.send(text=text, **kw)
        self.s.wait_idle()
        return self.events[-1]

    def test_multiturn_prefetch_and_confirmation(self):
        started = threading.Event()
        lookup = self.s.rooms.availability

        def scan(*args):
            started.set()
            return lookup(*args)

        def first(ctx, call_tool):
            self.assertTrue(ctx["availability"]["items"])
            if not started.wait(2):
                raise TimeoutError
            return plan()

        self.s.rooms.availability = scan
        self.brain.understand.side_effect = first
        self.brain.decide.return_value = ask("最近有空房。想几点开？")
        r = self.say("帮我订个会议室")
        self.assertEqual(r["text"], "最近有空房。想几点开？")
        ctx = self.brain.decide.call_args.args[0]
        self.assertTrue(ctx["availability"]["items"])
        self.assertFalse(ctx["fields"])
        self.assertFalse(self.s.rooms.pending)
        self.assertNotIn("room_key", json.dumps(ctx))
        self.assertNotIn("R0000", json.dumps(ctx))
        self.assertTrue(any(e["type"] == "busy" for e in self.events))
        self.brain.understand.side_effect = [
            plan(date=full()["date"], start="15:00", people=6),
            plan(minutes=60, subject="项目周会", building="E1", floor=5),
            plan(start="16:00"),
        ]
        self.brain.decide.return_value = ask("这次开多久，主题是什么？")
        self.say("明天下午三点，六个人")
        ctx = self.brain.decide.call_args.args[0]
        self.assertEqual(ctx["history"][-1]["assistant"], r["text"])
        self.assertEqual(ctx["missing"], ["minutes", "subject"])
        self.assertTrue(ctx["previous_options"])
        self.brain.decide.side_effect = preview
        old = self.say("一小时，项目周会，E1五楼")["card"]
        self.assertIn("5楼", old["room"])
        new = self.say("不对，改成四点")["card"]
        self.assertEqual(new["time"], "16:00 – 17:00")
        self.assertEqual(new["subject"], "项目周会")
        self.assertFalse(self.orders)
        self.send("confirm", id=old["id"])
        self.assertFalse(self.orders)
        self.send("confirm", id=new["id"])
        self.s.wait_idle()
        self.send("confirm", id=new["id"])
        self.assertEqual(len(self.orders), 1)
        self.assertFalse(self.s.history)

    def test_model_can_choose_a_different_room_and_ui_title(self):
        self.brain.understand.return_value = plan(**full())

        def second(c):
            chosen = [r for r in c["availability"]["items"] if r["exact"]][-1]
            return dict(action="preview", choice=chosen["id"])

        self.brain.decide.side_effect = second
        card = self.say("请选第二间")["card"]
        self.assertIn("502", card["room"])
        self.send("title", text="新的标题", source="ui")
        self.s.wait_idle()
        updated = self.events[-1]["card"]
        self.assertEqual(updated["subject"], "新的标题")
        self.assertEqual(updated["room"], card["room"])
        self.send("cancel", source="ui")
        self.send("confirm", id=updated["id"])
        self.assertFalse(self.orders)

    def test_no_keyword_fallback_or_spoken_submission(self):
        self.s.topic = lambda *args: False
        self.brain.understand.return_value = dict(intent="chat", reply="只是转述。")
        self.assertEqual(self.say("帮我订个会议室")["text"], "只是转述。")
        self.brain.decide.assert_not_called()
        self.brain.understand.return_value = plan(**full())
        self.brain.decide.side_effect = preview
        self.assertTrue(self.say("按刚才的来")["card"])
        self.brain.decide.side_effect = None
        self.brain.decide.return_value = dict(action="submit", choice="1")
        self.assertTrue(self.say("确认预约", source="voice")["failed"])
        self.assertFalse(self.orders)
        self.assertFalse(self.s.rooms.pending)

    def test_bad_choice_rejected(self):
        self.brain.understand.return_value = plan(**full())
        self.brain.decide.side_effect = [dict(action="preview", choice="999"), ask("再选一间？")]
        self.assertEqual(self.say("预约")["text"], "再选一间？")
        self.assertFalse(self.s.rooms.pending)
        self.assertFalse(self.orders)

    def test_conflict_or_incomplete_never_creates_preview(self):
        self.brain.understand.side_effect = [plan(building="Z99"), plan(building=None)]
        self.brain.decide.return_value = ask("换一下地点吗？")
        self.say("查一下Z99")
        self.assertEqual(self.brain.decide.call_args.args[0]["availability"]["items"], [])
        self.brain.decide.side_effect = [dict(action="preview", choice="1"), ask("几点？")]
        self.assertEqual(self.say("不指定楼栋")["text"], "几点？")
        self.assertFalse(self.s.rooms.pending)

    def test_interruption_preserves_final_text_ignores_stale_response(self):
        entered, release = threading.Event(), threading.Event()

        def understand(ctx, call_tool):
            if len(ctx["messages"]) == 1:
                entered.set()
                release.wait(3)
            return plan(start="16:00")

        self.brain.understand.side_effect = understand
        self.brain.decide.return_value = ask("几个人？")
        self.send(text="帮我订个会议室，明天三点")
        self.assertTrue(entered.wait(1))
        self.send("interrupt")
        self.send(text="改到四点")
        release.set()
        self.s.wait_idle()
        self.assertEqual(self.brain.decide.call_count, 1)
        self.assertEqual(
            self.brain.decide.call_args.args[0]["messages"], ["帮我订个会议室，明天三点", "改到四点"]
        )
        self.assertEqual(self.events[-1]["text"], "几个人？")

    def test_reset_drops_late_model_result(self):
        entered, release = threading.Event(), threading.Event()
        self.brain.understand.return_value = plan(**full())

        def decide(ctx):
            entered.set()
            release.wait(3)
            return preview(ctx)

        self.brain.decide.side_effect = decide
        self.send(text="约房")
        self.assertTrue(entered.wait(2))
        self.send("cancel", source="ui")
        release.set()
        self.s.wait_idle()
        self.assertTrue(self.events[-1]["cancelled"])
        self.assertFalse(self.s.rooms.pending)
        self.assertFalse(self.s.fields)

    def test_real_audio_and_macjev_to_booking(self):
        import numpy as np

        self.s.topic = FastTopic()
        if self.s.topic.disabled:
            self.skipTest("MacJev not installed")
        self.s.warm()
        asr = load_speech()
        with wave.open(str(Path(".build/samples/0.wav"))) as f:
            x = np.frombuffer(f.readframes(f.getnframes()), "<i2").astype("float32") / 32768
        x = np.pad(x, (3200, 16000))
        self.s.begin_speech()
        for j in range(0, len(x), 320):
            for e in asr.feed(16000, x[j : j + 320]):
                if e["type"] == "partial":
                    self.s.partial(e["text"])
        self.s.wait_idle()
        self.assertIsNotNone(self.s.spec)
        self.assertTrue(self.s.spec[2].result()[0]["items"])
        self.assertFalse(self.orders)
        self.assertFalse(self.s.rooms.pending)
        self.brain.understand.assert_not_called()

    def test_missing_key_and_failed_lookup(self):
        self.brain.understand.side_effect = MissingKey
        self.assertTrue(self.say("帮我查房")["failed"])
        self.assertFalse(self.s.rooms.pending)
        self.brain.understand.side_effect = None
        self.brain.understand.return_value = plan()
        self.brain.decide.return_value = ask("现在查不到房源，想订哪天？")
        self.s.rooms.availability = Mock(side_effect=TimeoutError)
        self.say("明天")
        self.assertEqual(self.brain.understand.call_args.args[0]["messages"], ["明天"])
        self.assertEqual(self.brain.decide.call_args.args[0]["availability"]["status"], "unavailable")
        self.assertFalse(self.orders)

    def test_deepseek_request(self):
        self.s.brain = DeepSeek()

        def respond(content):
            return Mock(
                status_code=200,
                json=lambda: dict(
                    choices=[dict(finish_reason="stop", message=dict(content=json.dumps(content)))]
                ),
            )

        with (
            patch.dict(os.environ, DEEPSEEK_API_KEY="placeholder"),
            patch(
                "requests.post", side_effect=[respond(plan()), respond(ask("今天有空房，要几点？"))]
            ) as http,
        ):
            self.assertEqual(self.say("帮我订个会议室")["text"], "今天有空房，要几点？")
            payload = http.call_args.kwargs["json"]
            self.assertNotIn("placeholder", json.dumps(payload))
            self.assertIn("availability", json.loads(payload["messages"][1]["content"]))
            self.assertFalse(http.call_args.kwargs["allow_redirects"])
        for invalid in [
            dict(people=True),
            dict(minutes=-1),
            dict(date="2026-02-30"),
            dict(start="25:00"),
            dict(submit=True),
        ]:
            with self.assertRaises(ValueError):
                merge({}, invalid)

    def test_hold_keeps_review_without_submitting(self):
        self.brain.understand.side_effect = [plan(**full()), dict(intent="hold", reply="好的，我等你。")]
        self.brain.decide.side_effect = preview
        card = self.say("帮我预约")["card"]
        self.assertEqual(self.say("我想一下", source="voice")["card"], card)
        self.assertFalse(self.orders)

    def test_taken_between_listing_and_preview(self):
        self.brain.understand.return_value = plan(**full())

        def decide(ctx):
            if "error" in ctx:
                self.assertFalse(
                    any("501" in r["room"] and r["exact"] for r in ctx["availability"]["items"])
                )
                return dict(action="suggest", reply="501 刚被占用，换到 502 吗？")
            choice = preview(ctx)
            day = ctx["fields"]["date"].replace("-", "")
            self.orders.append(
                dict(
                    room_key=self.s.rooms.school.rooms[4]["room_key"], timeslots=[f"{day}1500-{day}1600"]
                )
            )
            return choice

        self.brain.decide.side_effect = decide
        self.assertIn("换到 502", self.say("预订会议室")["text"])
        self.assertFalse(self.s.rooms.pending)
        self.assertEqual(len(self.orders), 1)

    def test_tool_roundtrip_and_first_call_has_grounding(self):
        self.s.brain = DeepSeek()

        def respond(msg):
            return Mock(
                status_code=200,
                json=lambda: dict(
                    choices=[
                        dict(finish_reason="tool_calls" if "tool_calls" in msg else "stop", message=msg)
                    ]
                ),
            )

        def calls(name, args):
            return respond(
                dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            type="function",
                            id="call1",
                            function=dict(name=name, arguments=json.dumps(args)),
                        )
                    ],
                )
            )

        def last(body):
            return respond(dict(content=json.dumps(body)))

        with (
            patch.dict(os.environ, DEEPSEEK_API_KEY="placeholder"),
            patch(
                "requests.post",
                side_effect=[
                    calls(
                        "free_rooms",
                        {"date": full()["date"], "start": "15:00", "people": 6, "minutes": 60},
                    ),
                    calls("room_schedule", {"room": "501", "date": full()["date"]}),
                    calls("confirm", {"id": "forged"}),
                    last(dict(intent="room", changes={"people": 6}, reply="需要哪个时段？")),
                ],
            ) as http,
        ):
            self.assertEqual(self.say("帮我查一下周会的房间")["text"], "需要哪个时段？")
            initial = http.call_args_list[0].kwargs["json"]
            ctx = json.loads(initial["messages"][1]["content"])
            self.assertEqual(ctx["messages"], ["帮我查一下周会的房间"])
            self.assertTrue(ctx["availability"]["items"])
            self.assertEqual(
                {t["function"]["name"] for t in initial["tools"]},
                {"free_rooms", "booking_status", "room_schedule", "reserve_room"},
            )
            results = [r for r in http.call_args.kwargs["json"]["messages"] if r["role"] == "tool"]
            self.assertEqual(len(results), 3)
            self.assertTrue(json.loads(results[0]["content"])["items"][0]["exact"])
            self.assertIn("free", json.loads(results[1]["content"]))
            self.assertIn("invalid_arguments", results[2]["content"])
            self.assertNotIn("room_key", json.dumps(results))
            self.assertFalse(self.orders)

    def test_reservation_tool_returns_only_local_preview(self):
        self.s.brain = DeepSeek()
        args = dict(full(), room="科研楼 E1 · 5楼 · 501")
        message = dict(
            role="assistant",
            tool_calls=[
                dict(
                    id="reserve",
                    type="function",
                    function=dict(name="reserve_room", arguments=json.dumps(args)),
                )
            ],
        )
        response = Mock(
            status_code=200,
            json=lambda: dict(choices=[dict(finish_reason="tool_calls", message=message)]),
        )
        with (
            patch.dict(os.environ, DEEPSEEK_API_KEY="placeholder"),
            patch("requests.post", return_value=response),
        ):
            card = self.say("在指定房间开周会")["card"]
            self.assertEqual(card["room"], args["room"])
            self.assertFalse(self.orders)
            self.send("cancel", source="ui")
            self.send("confirm", id=card["id"])
            self.assertFalse(self.orders)

    def test_campus_projection_and_never_fallback_to_demo(self):
        from booking import Rooms, campus

        with patch.dict(os.environ):
            live = Rooms(True)
        with patch.object(live, "account", return_value=None):
            self.assertEqual(live.availability({}, dt.date.today())[0]["status"], "login_required")
        data = dict(
            items=[
                dict(
                    type="会议室",
                    room="E1 501",
                    capacity=8,
                    free_from="12:00",
                    free_until="12:30",
                    free_from_ts="203001011200",
                    room_key="private",
                    subject="private",
                    participants=["private"],
                )
            ]
        )
        with (
            patch.object(live, "account", return_value=1),
            patch.object(campus, "ensure_daemon"),
            patch.object(campus, "call_tool", return_value=data) as tool,
        ):
            public, keys = live.availability({}, dt.date.today())
            self.assertEqual(tool.call_args.args[0], "free_rooms")
            self.assertFalse(public["demo"])
            self.assertNotIn("private", json.dumps(public))
            self.assertFalse(keys)
            tool.return_value = {
                "room": "E1",
                "date": "20300101",
                "busy": [{"subject": "private"}],
                "free": ["12:00-12:30"],
            }
            schedule = live.schedule("E1", "20300101", 30)
            self.assertNotIn("private", json.dumps(schedule))
