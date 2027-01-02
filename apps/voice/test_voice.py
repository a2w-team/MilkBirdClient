import datetime as dt
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from brain import Decision, LocalModel, parse_answer
from dialogue import ZONE, Draft
from tests.legacy_session import Session


class RoomIntent(LocalModel):
    """Unit tests isolate order state from inference; integration runs real weights."""

    def decide(self, raw, draft, now, stale):
        return Decision(room=True, subject="项目周会" if "项目周会" in raw else "")


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.session = Session(out=lambda **data: self.events.append(data), brain=RoomIntent())
        self.orders = self.session.rooms.school.orders
        self.network = patch(
            "requests.Session.request", side_effect=AssertionError("Network access")
        ).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        self.network.assert_not_called()
        for e in self.events:
            if e["type"] == "reply":
                self.assertLessEqual(len(e["text"]), 20)

    def event(self, kind, **args):
        self.session.handle(dict(type=kind, turn=self.session.turn + 1, **args))
        self.session.wait_idle()
        return self.events[-1]

    def say(self, text):
        return self.event("text", text=text)

    def prepare(self):
        return self.say("订明天下午三点六个人的会议室，一个小时，项目周会")["card"]

    def voice(self, text):
        return self.event("text", text=text, source="voice")

    def test_review_ignores_ambient_speech_and_spoken_confirmation(self):
        card = self.prepare()
        pending = self.session.rooms.pending
        for phrase in ("你好奶鸟", "我们四点走吧", "三点", "改成四点吗", "不要改成四点",
                       "别取消", "取消", "算了", "确认", "确认预约", "换一间衣服"):
            with self.subTest(phrase=phrase):
                self.event("interrupt")
                result = self.voice(phrase)
                self.assertTrue(result["keep"])
                self.assertIs(self.session.rooms.pending, pending)
                self.assertEqual(result["card"], card)
                self.assertFalse(self.orders)
        self.assertTrue(self.event("confirm", id=card["id"])["success"])
        self.assertEqual(len(self.orders), 1)

    def test_switch_to_keyboard_preserves_review_until_button_click(self):
        card = self.voice("订明天下午三点六个人的会议室，一个小时，项目周会")["card"]
        for text in ("确认", "取消", "算了", "路上有点堵"):
            reply = self.event("text", source="keyboard", text=text)
            self.assertTrue(reply["keep"])
            self.assertEqual(reply["card"], card)
        revised = self.event("text", source="keyboard", text="改成四点")["card"]
        self.assertEqual(revised["time"], "16:00 – 17:00")
        for field in ("subject", "date", "seats"):
            self.assertEqual(revised[field], card[field])
        self.assertFalse(self.orders)
        self.assertTrue(self.event("text", source="ui", text="取消")["cancelled"])

    def test_review_edits_do_not_rerun_model(self):
        card = self.prepare()
        with patch.object(self.session.brain, "decide", side_effect=AssertionError) as model:
            revised = self.voice("等一下，改成四点")["card"]
            self.assertEqual(revised["time"], "16:00 – 17:00")
            self.assertEqual(revised["subject"], card["subject"])
            updated = self.voice("把人数改成十个人")["card"]
            self.assertIn("10 人", updated["seats"])
            self.assertEqual(updated["time"], revised["time"])
            titled = self.voice("把主题改成设计评审")["card"]
            self.assertEqual(titled["subject"], "设计评审")
            self.assertNotEqual(card["id"], titled["id"])
            model.assert_not_called()
        self.event("confirm", id=card["id"])
        self.assertFalse(self.orders)
        self.assertTrue(self.event("confirm", id=titled["id"])["success"])

    def test_literal_title_is_not_a_voice_command(self):
        before = self.prepare()
        spoken = self.voice("主题改成明天下午两点的计划")["card"]
        self.assertEqual(spoken["time"], before["time"])
        self.assertEqual(spoken["subject"], "明天下午两点的计划")
        new = self.event("title", text="三点方案评审", source="ui")["card"]
        self.assertEqual(new["subject"], "三点方案评审")
        self.assertEqual(new["time"], before["time"])
        self.assertNotEqual(new["id"], before["id"])
        self.assertTrue(self.event("confirm", id=new["id"])["success"])
        self.assertEqual(self.orders[0]["subject"], "三点方案评审")

    def test_failed_edit_keeps_review_and_invalidates_old_card(self):
        card = self.prepare()
        invalid = self.voice("改成五十个人")
        self.assertTrue(invalid["invalid"])
        self.assertTrue(self.session.reviewing)
        self.assertIsNone(self.session.rooms.pending)
        self.event("confirm", id=card["id"])
        self.assertFalse(self.orders)
        self.assertTrue(self.voice("取消")["keep"])
        corrected = self.voice("改成八个人")["card"]
        self.assertEqual(corrected["time"], card["time"])
        self.assertTrue(self.say("取消")["cancelled"])
        self.assertFalse(self.session.reviewing)
        self.assertFalse(self.orders)

    def test_partial_read_only_one_day_and_account_cache(self):
        self.say("帮我订会议室")
        with patch.object(self.session.rooms, "scan", wraps=self.session.rooms.scan) as scan, \
             patch("booking.booking.bc.api", wraps=self.session.rooms.school.api) as api:
            self.session.begin_speech()
            self.session.partial("明天")
            scan.assert_not_called()
            self.session.partial("明天下午")
            self.session.partial("明天下午三点")
            self.session.partial("后天下午四点")
            self.session.wait_idle()
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(api.call_count, 1)
            self.assertIn("get_room_list", api.call_args.args[0])
            self.assertIsNone(self.session.draft.date)
            self.assertIsNone(self.session.rooms.pending)
            self.voice("明天下午三点，六个人")
            self.voice("一个小时，项目周会")
            paths = [call.args[0] for call in api.call_args_list]
            self.assertEqual(sum(p.endswith("get_room_list") for p in paths), 1)
            self.assertEqual(sum(p.endswith("get_book_detail") for p in paths), 1)
            self.assertFalse(self.orders)

    def test_partial_speculation_requires_intent_and_consistent_date(self):
        with patch.object(self.session.rooms, "scan") as scan:
            self.session.partial("明天")
            self.session.partial("明天三点要走")
            self.session.begin_speech()
            self.session.partial("帮我订明天的会议室")
            self.session.partial("帮我订后天的会议室")
            scan.assert_not_called()
            self.session.partial("帮我订后天的会议室六个人")
            self.session.wait_idle()
            scan.assert_called_once_with(dt.datetime.now(ZONE).date() + dt.timedelta(days=2))
            self.assertIsNone(self.session.draft)
            self.assertIsNone(self.session.rooms.pending)

    def test_interrupted_inference_keeps_previous_final(self):
        started, release = threading.Event(), threading.Event()
        real = self.session.brain.decide

        def delayed(*args):
            if not started.is_set():
                started.set()
                release.wait(3)
            return real(*args)

        with patch.object(self.session.brain, "decide", side_effect=delayed):
            self.session.handle(dict(turn=1, type="text", source="voice",
                                     text="订明天下午三点的会议室，六人，两小时，主题项目周会"))
            self.assertTrue(started.wait(2))
            self.session.handle(dict(turn=2, type="interrupt"))
            self.session.handle(dict(turn=3, type="text", source="voice", text="等一下改到四点"))
            release.set()
            self.session.wait_idle()
        cards = [e["card"] for e in self.events if e.get("card")]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["time"], "16:00 – 18:00")
        self.assertEqual(cards[0]["subject"], "项目周会")
        self.assertIn("6 人", cards[0]["seats"])
        self.assertEqual(self.session.draft.date, dt.datetime.now(ZONE).date() + dt.timedelta(days=1))

    def test_interrupt_during_booking_io(self):
        started, release = threading.Event(), threading.Event()
        original = self.session.rooms.prepare

        def slow(d):
            started.set()
            release.wait(3)
            return original(d)

        with patch.object(self.session.rooms, "prepare", side_effect=slow):
            self.session.handle(dict(turn=1, type="text",
                                     text="订明天下午三点会议室一个小时六人项目周会"))
            self.assertTrue(started.wait(2))
            self.session.handle(dict(turn=2, type="interrupt"))
            self.session.handle(dict(turn=3, type="text", source="voice", text="改成四点"))
            self.assertEqual(self.session.draft.start, 960)
            release.set()
            self.session.wait_idle()
        cards = [e["card"] for e in self.events if e.get("card")]
        self.assertEqual([c["time"] for c in cards], ["16:00 – 17:00"])
        self.assertEqual(cards[0]["subject"], "项目周会")
        self.assertFalse(self.orders)

    def test_conversation(self):
        self.assertIn("几点", self.say("奶鸟，帮我定个会议室")["text"])
        self.assertIn("多久", self.say("明天下午3点，六个人")["text"])
        card = self.say("一个小时，项目周会")["card"]
        self.assertEqual(card["subject"], "项目周会")
        self.assertEqual(card["time"], "15:00 – 16:00")
        self.event("interrupt")
        revised = self.say("等一下改成四点")["card"]
        self.assertEqual(revised["time"], "16:00 – 17:00")
        self.assertNotEqual(card["id"], revised["id"])
        self.event("confirm", id=card["id"])
        self.assertFalse(self.orders)
        current = self.say("确认预约")["card"]
        self.assertFalse(self.orders)
        self.assertTrue(self.event("confirm", id=current["id"])["success"])
        self.event("confirm", id=current["id"])
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(self.orders[0]["subject"], "项目周会")
        self.assertNotEqual(self.prepare()["id"], current["id"])

    def test_replace_cancel(self):
        card = self.prepare()
        other = self.say("换衣间")["card"]
        self.assertNotEqual(card["room"], other["room"])
        self.say("算了不订了")
        self.event("confirm", id=other["id"])
        self.assertFalse(self.orders)

    def test_taken_slot(self):
        card = self.prepare()
        self.event("confirm", id=card["id"])
        self.assertNotEqual(card["room"], self.prepare()["room"])

    def test_timeout(self):
        card = self.prepare()
        with patch("booking.time.monotonic", return_value=float("inf")):
            self.assertIn("过期", self.event("confirm", id=card["id"])["text"])
        self.assertFalse(self.orders)

    def test_invalid(self):
        draft = Draft()
        now = dt.datetime(2026, 1, 10, 12, 0, tzinfo=ZONE)
        self.assertIn("已过", draft.update("今天上午十点", now))
        self.assertIn("不对", draft.update("2月30号", now))
        self.assertIn("空房", self.say("订明天上午十点的会议室，一小时，50个人，项目周会")["text"])
        self.assertIsNone(self.session.rooms.pending)

    def test_late_result(self):
        started, release = threading.Event(), threading.Event()
        original = self.session.rooms.prepare

        def slow(d):
            started.set()
            release.wait(3)
            return original(d)

        with patch.object(self.session.rooms, "prepare", side_effect=slow):
            self.session.handle(
                dict(turn=1, type="text", text="订明天下午三点会议室一个小时六人项目周会")
            )
            self.assertTrue(started.wait(2))
            self.session.handle(dict(turn=2, type="interrupt"))
            release.set()
            self.session.wait_idle()
            self.assertIsNone(self.session.rooms.pending)
            self.assertFalse(any(e.get("card") for e in self.events))

    def test_late_model_cannot_reopen_card(self):
        started, release = threading.Event(), threading.Event()

        def delayed(*args):
            started.set()
            release.wait(3)
            return Decision(room=True, subject="项目周会")

        with patch.object(self.session.brain, "decide", side_effect=delayed):
            self.session.handle(
                dict(turn=1, type="text", text="订明天下午三点会议室一个小时六人项目周会")
            )
            self.assertTrue(started.wait(2))
            self.session.handle(dict(turn=2, type="text", text="取消"))
            release.set()
            self.session.wait_idle()
            self.assertFalse(any(e.get("card") for e in self.events))
            self.assertIsNone(self.session.draft)
            self.assertEqual(self.events[-1]["turn"], 2)

    def test_model_output_limits(self):
        self.assertFalse(parse_answer("预约成功", "确认").room)
        self.assertFalse(parse_answer("房间|6|60|编造的标题", "我们六个人").subject)
        self.assertFalse(parse_answer("房间|-|-|会议", "订会议室").subject)
        self.assertLessEqual(len(parse_answer("好" * 100, "你好").reply), 20)

    def test_context_keeps_three_chat_turns_and_separate_booking_fields(self):
        brain = self.session.brain
        for index in range(4):
            brain.remember(f"问题{index}", f"回答{index}")
        brain.remember("问题3", "回答3")
        history = list(brain.history)
        self.assertEqual(len(history), 6)
        self.assertEqual(history[0]["content"], "问题1")
        self.voice("帮我订个会议室，六个人")
        self.assertNotIn("几个人", self.events[-1]["text"])
        self.event("text", text="明天下午三点", source="keyboard")
        self.assertEqual(self.session.draft.start, 900)
        self.assertEqual(self.session.draft.people, 6)
        self.assertEqual(history, brain.history)
        self.say("取消")
        self.assertFalse(brain.history)

    def test_acknowledgements_never_repeat_questions_or_become_titles(self):
        first = self.voice("帮我订个会议室")["text"]
        with patch.object(self.session.brain, "decide", side_effect=AssertionError):
            self.assertNotEqual(self.voice("好的")["text"], first)
            self.assertTrue(self.voice("嗯")["keep"])
            self.voice("明天下午三点六个人")
            self.voice("一个小时")
            self.assertIn("主题", self.voice("好的")["text"])
            self.assertTrue(self.voice("行")["keep"])
            self.assertFalse(self.session.draft.subject)
            card = self.voice("主题是讨论会")["card"]
            self.assertEqual(card["subject"], "讨论会")

    def test_unrecognized_sound_does_not_repeat_completed_room_query(self):
        self.say("订明天上午十点的会议室，一小时，50个人，项目周会")
        self.assertFalse(self.session.rooms.pending)
        with patch.object(self.session.rooms, "prepare") as prepare:
            self.event("interrupt")
            self.event("unrecognized")
            prepare.assert_not_called()

    def test_silence_does_not_start_decoder(self):
        import numpy as np

        from speech import Speech

        speech = Speech()
        speech.rec = Mock()
        speech.rec.create_stream.side_effect = AssertionError("false speech onset")
        noise = np.random.default_rng(11).normal(0, 0.002, 48000).astype(np.float32)
        for samples in (np.zeros_like(noise), noise):
            self.assertEqual(list(speech.feed(48000, samples)), [])
        self.assertEqual(list(speech.finish()), [])
        speech.rec.create_stream.assert_not_called()

    def test_live_captions_and_end_of_input(self):
        import numpy as np

        from speech import Speech

        speech = Speech()
        with wave.open(".build/samples/0.wav") as wav:
            voice = np.frombuffer(wav.readframes(wav.getnframes()), "<i2").astype("float32") / 32768

        def stream(audio):
            speech.start()
            frames = np.repeat(audio, 3)
            return [
                event
                for i in range(0, len(frames), 1024)
                for event in speech.feed(48000, frames[i : i + 1024])
            ]

        source = np.pad(voice, (8000, 16000))
        noise = np.random.default_rng(1).normal(size=len(source)).astype("float32")
        self.assertEqual(stream(noise * 0.006), [])
        for sample in (source * 0.015 + noise * 0.0002, source * 0.5 + noise * 0.006):
            events = stream(sample)
            self.assertEqual(events[0]["type"], "onset")
            self.assertGreaterEqual(sum(e["type"] == "partial" for e in events), 2)
            self.assertEqual(events[-1]["type"], "final")
            self.assertIn("会议室", events[-1]["text"])
            self.assertEqual(list(speech.finish()), [])
        # Closing the mic immediately after speaking still flushes the last word.
        events = stream(voice)
        self.assertFalse(any(e["type"] == "final" for e in events))
        final, = speech.finish()
        self.assertEqual(final["type"], "final")
        self.assertIn("会议室", final["text"])
        self.assertEqual(list(speech.finish()), [])

    @unittest.skipUnless(Path(".build/llm/model.safetensors").exists(), "Optional legacy Qwen weights")
    def test_mandarin_stream(self):
        import numpy as np

        from speech import Speech

        # Real, offline model and streaming ASR. No mock model on this path.
        self.session.brain = LocalModel()
        speech = Speech()
        cards = []
        for i in range(4):
            with wave.open(str(Path(".build/samples") / f"{i}.wav")) as w:
                self.assertEqual(w.getframerate(), 16000)
                x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype("float32") / 32768
            # Also exercise resampling from a 48 kHz microphone.
            x = np.repeat(np.pad(x, (0, 16000)), 3)
            events = [e for j in range(0, len(x), 1024) for e in speech.feed(48000, x[j : j + 1024])]
            self.assertTrue(any(e["type"] == "partial" for e in events))
            finals = [e["text"] for e in events if e["type"] == "final"]
            self.assertEqual(len(finals), 1, finals)
            reply = self.say(finals[0])
            if reply.get("card"):
                cards.append(reply["card"])
        self.assertEqual([c["time"] for c in cards], ["15:00 – 16:00", "16:00 – 17:00"])
        self.assertEqual(cards[-1]["subject"], "项目周会")
        self.assertIsNotNone(self.session.brain.model)
        self.assertFalse(self.orders)
        self.event("confirm", id=cards[0]["id"])
        self.assertFalse(self.orders)
        self.assertTrue(self.event("confirm", id=cards[-1]["id"])["success"])
        self.event("confirm", id=cards[-1]["id"])
        self.assertEqual(len(self.orders), 1)
        self.assertIn("1600-", self.orders[0]["timeslots"][0])
        self.assertIsNone(self.session.draft)
        answer = self.say("请告诉我一加一等于几")
        self.assertNotIn("不可用", answer["text"])
        self.assertRegex(answer["text"], "[2二两]")
        self.assertFalse(answer.get("card"))
        self.assertEqual(len(self.orders), 1)


if __name__ == "__main__":
    unittest.main()
