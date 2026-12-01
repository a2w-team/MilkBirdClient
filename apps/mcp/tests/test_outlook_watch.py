from datetime import datetime, timedelta, timezone
import io
import json
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch

from apps.mcp.outlook_watch import MacOutlookAppleScriptSource, MockOutlookSource, SourceError, TextClassifier, WatchRunner

MAIL = {"id": "42", "sender": "Mentor@EXAMPLE.org", "subject": "组会议程", "folder": "Inbox",
        "receivedAt": "2026-11-30T04:00:00Z", "isRead": False, "preview": "external body"}
RULE = {"watchId": "w", "version": 1, "leaseEpoch": 2, "folders": ["Inbox"],
        "senders": ["mentor@example.org"], "subjectKeywords": ["组会"], "onlyUnread": True,
        "filterRubric": "Group meeting agenda", "includeBody": False, "quietHours": None, "cooldownMinutes": 0}


class OutlookSourceTest(unittest.TestCase):
    @patch("apps.mcp.outlook_watch.subprocess.run")
    def test_parses_bounded_plain_text_from_osascript(self, run):
        run.return_value = CompletedProcess([], 0, json.dumps({"messages": [{**MAIL, "preview": "a" * 1700}]}), "")
        source = MacOutlookAppleScriptSource("student@example.org")
        self.assertEqual(source.read({**RULE, "includeBody": True})[0]["preview"], "a" * 1500)
        self.assertEqual(source.read(RULE)[0]["preview"], "")
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["/usr/bin/osascript", "-l", "JavaScript", "-e"])
        self.assertEqual(json.loads(command[-1])["account"], "student@example.org")
        self.assertIn("timeReceived", command[4])
        self.assertNotIn("password", command[4])

    @patch("apps.mcp.outlook_watch.subprocess.run")
    def test_maps_offline_tcc_account_mismatch_and_new_outlook(self, run):
        source = MacOutlookAppleScriptSource()
        for code, stdout, stderr, state, clue in (
            (0, '{"state":"device_offline"}', "", "device_offline", "打开"),
            (1, "", "Not authorized to send Apple events (-1743)", "needs_consent", "自动化"),
            (1, "", 'New Outlook does not support AppleScript (-1708)', "degraded", "AppleScript"),
            (0, '{"state":"degraded","reason":"account_mismatch"}', "", "degraded", "默认账户"),
        ):
            run.return_value = CompletedProcess([], code, stdout, stderr)
            with self.subTest(state=state), self.assertRaises(SourceError) as caught:
                source.read(RULE)
            self.assertEqual(caught.exception.state, state)
            self.assertIn(clue, str(caught.exception))

    def test_tier_zero_dedup_folders_unread_keywords_quiet_and_cooldown(self):
        now = datetime(2026, 11, 30, 4, tzinfo=timezone.utc)
        rule = RULE.copy()
        calls = []
        source = MockOutlookSource([MAIL, {**MAIL, "id": "other", "folder": "Archive"},
                                    {**MAIL, "id": "read", "isRead": True},
                                    {**MAIL, "id": "sender", "sender": "stranger@example.org"},
                                    {**MAIL, "id": "subject", "subject": "课程"}])
        def report(watch_id, action, body):
            calls.append((watch_id, action, body))
            return {"processedDedupKeys": [hit["dedupKey"] for hit in body.get("hits", [])]}
        runner = WatchRunner(source, lambda: [rule], report, clock=lambda: now)
        runner.poll_once()
        hits = calls[0][2]["hits"]
        self.assertEqual([hit["dedupKey"] for hit in hits], ["outlook:42"])
        self.assertEqual(hits[0]["summary"], "组会议程")
        self.assertNotIn("external body", repr(calls))
        self.assertEqual(calls[0][2]["leaseEpoch"], 2)
        self.assertEqual(calls[-1][2]["runnerState"], "running")

        calls.clear()
        runner.poll_once()
        self.assertEqual([action for _, action, _ in calls], ["runner-state"])
        calls.clear()
        rule["quietHours"] = {"start": "11:00", "end": "13:00"}
        runner.poll_once()
        self.assertEqual(calls, [])

        rule.update(quietHours=None, leaseEpoch=3, cooldownMinutes=10,
                    lastHitAt=(now - timedelta(minutes=1)).isoformat())
        runner.poll_once()
        self.assertEqual([action for _, action, _ in calls], ["runner-state"])

    @patch("apps.mcp.outlook_watch.build_opener")
    def test_optional_classifier_has_no_tools_and_excludes_unapproved_preview(self, build):
        opener = build.return_value
        opener.open.return_value.__enter__.return_value = io.BytesIO(
            json.dumps({"choices": [{"message": {"content": '{"match":false}'}}]}).encode())
        classifier = TextClassifier("https://example.org/v1/chat/completions", "tiny", "fixture")
        reports = []
        runner = WatchRunner(MockOutlookSource([MAIL]), lambda: [RULE],
                             lambda *args: reports.append(args), classifier=classifier)
        runner.poll_once()
        request = opener.open.call_args.args[0]
        body = json.loads(request.data)
        self.assertNotIn("tools", body)
        self.assertNotIn("external body", repr(body))
        self.assertEqual(body["model"], "tiny")
        self.assertEqual([action for _, action, _ in reports], ["runner-state"])
