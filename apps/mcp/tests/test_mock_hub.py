"""Exercise the real HTTP handlers and SQLite over connected local socket pairs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from apps.mcp.tests.test_slice1a_e2e import eventually

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tray/dev"))
from mock_hub import Handler, MockHub


class MockHubTest(unittest.TestCase):
    SLOT = {"date": "2031-01-22", "start": "09:00", "end": "10:00"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name) / "hub.sqlite"
        patcher = patch.object(Handler, "log_message")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.secret = "fixture-confirmation"
        self.token = None

    def hub(self, **options):
        hub = MockHub(db=self.database, confirmation_secret=self.secret,
                      bind_and_activate=False, **options)
        self.addCleanup(hub.server_close)
        self.server = hub
        return hub

    def request(self, path, body=None, *, token=None, secret=None, method=None):
        client, server = socket.socketpair()
        client.settimeout(8)
        handler = Thread(target=self.server.finish_request, args=(server, ("127.0.0.1", 0)))
        handler.start()
        connection = HTTPConnection("mock-hub")
        connection.sock = client
        headers = {"Authorization": f"Bearer {token or self.token}"}
        if secret is not None:
            headers["X-MilkBird-Device-Confirmation"] = secret
        try:
            connection.request(method or ("GET" if body is None else "POST"), "/api/v1/" + path,
                               None if body is None else json.dumps(body), headers)
            with connection.getresponse() as response:
                return response.status, json.load(response)
        finally:
            connection.close()
            handler.join(timeout=9)
            server.close()

    def sign_in(self, local):
        email = local + "@hkust-gz.edu.cn"
        self.assertEqual(self.request("auth/email/code", {"email": email})[0], 200)
        status, result = self.request("auth/email/verify", {"email": email, "code": "123456"})
        self.assertEqual(status, 200)
        return result["token"]

    def quote(self, room_index=0, **overrides):
        status, payload = self.request("personal/meeting-rooms/search", {**self.SLOT, **overrides})
        self.assertEqual(status, 200, payload)
        return payload["rooms"][room_index]["quoteId"]

    def proof(self, operation):
        status, result = self.request("personal/approvals")
        self.assertEqual(status, 200)
        item = next(item for item in result["approvals"] if item["operationId"] == operation["operationId"])
        proof = {field: item[field] for field in ("approvalNonce", "previewSha256")}
        return "personal/approvals/" + item["id"], proof

    def wait_state(self, op, target):
        path = "personal/operations/" + op["operationId"]
        return eventually(lambda: self.request(path)[1], lambda row: row.get("status") == target)

    def test_events_reject_noninteger_query_values(self):
        self.hub()
        self.token = self.sign_in("alice")
        self.assertEqual(self.request("events?after=0&wait=0")[0], 200)
        for key in ("after", "wait"):
            for value in ("abc", "1.5", ""):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.request(f"events?{key}={value}"),
                                     (400, {"error": "invalid_request"}))

    def test_new_keys_cannot_reuse_rejected_or_expired_quotes(self):
        self.hub()
        self.token = self.sign_in("alice")
        route = "personal/meeting-bookings"
        for terminal in ("rejected", "expired"):
            with self.subTest(terminal=terminal):
                request = {"quoteId": self.quote(), "title": "Review", "idempotencyKey": terminal}
                status, op = self.request(route, request)
                self.assertEqual(status, 202)
                clock = nullcontext()
                if terminal == "rejected":
                    approval, proof = self.proof(op)
                    self.assertEqual(self.request(approval + "/reject", proof, secret=self.secret)[0], 200)
                else:
                    future = datetime.fromisoformat(op["expiresAt"]) + timedelta(seconds=1)
                    clock = patch("personal_hub.timestamp", return_value=future.isoformat())
                with clock:
                    self.wait_state(op, terminal)
                    self.assertEqual(self.request(route, request), (202, op))
                    self.assertEqual(self.request(route, {**request, "idempotencyKey": terminal + "-new"}),
                                     (409, {"error": "quote_consumed"}))

    def test_http_approval_restart_isolation_and_cancellation(self):
        original = self.hub()
        self.token = self.sign_in("alice")
        initial = self.request("events")[1]
        self.assertTrue(initial["events"])
        quote = self.quote()
        booking = {"quoteId": quote, "title": "Review", "idempotencyKey": "key"}
        status, op = self.request("personal/meeting-bookings", booking)
        self.assertEqual((status, op["status"]), (202, "awaiting_approval"))
        self.assertEqual(self.request("personal/meeting-bookings", booking), (202, op))
        self.assertEqual(self.request("personal/meeting-bookings", {**booking, "idempotencyKey": "another"}), (202, op))
        self.assertEqual(self.request("personal/meeting-bookings", {**booking, "title": "Change"}),
                         (409, {"error": "idempotency_conflict"}))
        self.assertEqual(self.request("personal/meeting-bookings", {**booking, "title": "Change", "idempotencyKey": "x"}),
                         (409, {"error": "quote_consumed"}))
        self.assertGreater(self.request("events")[1]["lastSeq"], initial["lastSeq"])

        original.server_close()
        self.hub()
        route, proof = self.proof(op)
        self.assertEqual(self.request("personal/meeting-bookings", booking), (202, op))
        for decision in ("confirm", "reject"):
            self.assertEqual(self.request(f"{route}/{decision}", proof), (403, {"error": "confirmation_required"}))
        self.assertEqual(self.request(route + "/confirm", {**proof, "approvalNonce": "different"}, secret=self.secret),
                         (409, {"error": "approval_preview_mismatch"}))
        self.assertEqual(self.request(route + "/confirm", {**proof, "previewSha256": "0" * 64}, secret=self.secret),
                         (409, {"error": "approval_preview_mismatch"}))
        with ThreadPoolExecutor(2) as pool:
            decisions = list(pool.map(lambda _: self.request(route + "/confirm", proof, secret=self.secret)[0], range(2)))
        self.assertEqual(sorted(decisions), [202, 409])
        booked = self.wait_state(op, "booked")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM bookings").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mock_provider_bookings").fetchone()[0], 1)

        last_seq = self.request("events")[1]["lastSeq"]
        bob = self.sign_in("bob")
        filtered = self.request(f"events?after={last_seq}")[1]
        self.assertEqual(filtered["events"], [])
        self.assertGreater(filtered["lastSeq"], last_seq)
        self.assertEqual(self.request("personal/operations/" + op["operationId"], token=bob)[0], 404)
        self.assertEqual(self.request("personal/approvals", token=bob), (200, {"approvals": []}))
        self.assertEqual(self.request(route + "/confirm", proof, token=bob, secret=self.secret)[0], 404)
        self.assertEqual(self.request("personal/meeting-bookings", booking, token=bob)[0], 404)

        cancel = "personal/meeting-bookings/" + booked["bookingId"] + "/cancel"
        status, cancellation = self.request(cancel, {"idempotencyKey": "cancel"})
        self.assertEqual((status, cancellation["status"]), (202, "awaiting_approval"))
        route, proof = self.proof(cancellation)
        self.assertEqual(self.request(route + "/reject", proof, secret=self.secret)[0], 200)
        self.wait_state(cancellation, "rejected")
        self.assertEqual(self.request(cancel, {"idempotencyKey": "cancel"}), (202, cancellation))
        status, new_cancellation = self.request(cancel, {"idempotencyKey": "cancel-again"})
        self.assertNotEqual(cancellation, new_cancellation)
        route, proof = self.proof(new_cancellation)
        self.assertEqual(self.request(route + "/confirm", proof, secret=self.secret)[0], 202)
        self.wait_state(new_cancellation, "cancelled")
        self.assertEqual(self.request(cancel, {"idempotencyKey": "cancel-again"}), (202, new_cancellation))
        self.assertEqual(self.request(cancel, {"idempotencyKey": "new-cancel-key"}), (202, new_cancellation))

    def test_expired_approval_quote_and_recovery_after_submit_crash(self):
        original = self.hub(timeout_rooms=["e1-201"])
        self.token = self.sign_in("alice")
        expired_quote = self.quote()
        quote = self.quote()
        _, op = self.request("personal/meeting-bookings",
                             {"quoteId": quote, "title": "Expires", "idempotencyKey": "expiry"})
        route, proof = self.proof(op)
        past = (datetime.now(timezone.utc) - timedelta(seconds=3)).isoformat()
        with original.changed, original.personal.db:
            original.personal.db.execute("UPDATE operations SET expires = ? WHERE id = ?", (past, op["operationId"]))
            original.personal.db.execute("UPDATE quotes SET expires = ? WHERE id = ?", (past, expired_quote))
        self.assertEqual(self.request(route + "/confirm", proof, secret=self.secret),
                         (409, {"error": "approval_expired"}))
        self.wait_state(op, "expired")
        self.assertEqual(self.request("personal/approvals"), (200, {"approvals": []}))
        self.assertEqual(self.request("personal/meeting-bookings",
                         {"quoteId": expired_quote, "title": "Expired", "idempotencyKey": "late"}),
                         (409, {"error": "quote_expired"}))

        _, op = self.request("personal/meeting-bookings",
                             {"quoteId": self.quote(), "title": "Uncertain", "idempotencyKey": "unknown"})
        route, proof = self.proof(op)
        self.assertEqual(self.request(route + "/confirm", proof, secret=self.secret)[0], 202)
        unknown = self.wait_state(op, "outcome_unknown")
        self.assertIsNone(unknown["bookingId"])
        # Simulate stopping after the provider saved the booking but before Hub saved the result.
        original.server_close()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("UPDATE operations SET status = 'submitting' WHERE id = ?", (op["operationId"],))
            db.commit()
        self.hub()
        self.wait_state(op, "booked")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mock_provider_bookings").fetchone()[0], 1)

    def create_watch(self, key, **body):
        status, result = self.request("personal/watches/outlook", {"idempotencyKey": key, "title": key, **body})
        self.assertEqual(status, 201, result)
        return result["watch"]

    @staticmethod
    def report_body(watch, key):
        return {"watchVersion": watch["version"], "leaseEpoch": watch["leaseEpoch"], "hits": [
            {"dedupKey": "outlook:" + key, "receivedAt": "2026-11-30T10:00:00+08:00",
             "from": "mentor@example.org", "subject": "组会", "summary": "<b>untrusted</b>",
             "whyMatched": "subject matched"},
        ]}

    def test_watch_scope_rechecks_version_and_uses_device_approval(self):
        self.hub()
        self.token = self.sign_in("alice")
        watch = self.create_watch("mentor", senders=["mentor@example.org"])
        digest = self.create_watch("lab", deliveryMode="daily_digest", digestTimeLocal="18:00")
        self.assertEqual(self.create_watch("mentor", senders=["mentor@example.org"]), watch)
        self.assertEqual(self.request("personal/watches/outlook", {"title": "other", "idempotencyKey": "mentor"}),
                         (409, {"error": "idempotency_conflict"}))
        self.assertEqual({row["watchId"] for row in self.request("personal/watches")[1]["watches"]},
                         {watch["watchId"], digest["watchId"]})
        status, x = self.request("personal/watches/x", {"title": "News", "idempotencyKey": "x"})
        self.assertEqual((status, x["watch"]["runnerState"]), (201, "degraded"))
        route = f"personal/watches/{watch['watchId']}"
        self.assertEqual(self.request(route, {"expectedVersion": 0, "title": "bad"}, method="PATCH")[0], 400)
        self.assertEqual(self.request(route, {"expectedVersion": 2, "title": "bad"}, method="PATCH"),
                         (409, {"error": "version_conflict"}))
        expansion = {"expectedVersion": 1, "senders": [], "folders": ["Inbox", "Inbox/Lab"], "includeBody": True}
        status, pending = self.request(route, expansion, method="PATCH")
        self.assertEqual((status, pending["status"]), (202, "awaiting_approval"))
        status, another = self.request(route, expansion, method="PATCH")
        self.assertEqual(status, 202)
        approval, proof = self.proof(pending)
        self.assertEqual(self.request(approval + "/confirm", proof),
                         (403, {"error": "confirmation_required"}))
        _, before = self.request("personal/watches")
        old = next(row for row in before["watches"] if row["watchId"] == watch["watchId"])
        self.assertEqual((old["version"], old["includeBody"], old["senders"]), (1, False, ["mentor@example.org"]))
        self.assertEqual(self.request(approval + "/confirm", proof, secret=self.secret)[1]["status"], "applied")
        approval, proof = self.proof(another)
        self.assertEqual(self.request(approval + "/confirm", proof, secret=self.secret),
                         (409, {"error": "version_conflict"}))
        _, listings = self.request("personal/watches")
        new = next(row for row in listings["watches"] if row["watchId"] == watch["watchId"])
        self.assertEqual((new["version"], new["leaseEpoch"], new["includeBody"], new["senders"]), (2, 2, True, []))
        self.assertEqual(self.request(route, {"expectedVersion": 2, "senders": ["mentor"], "filterRubric": "Lab"},
                                      method="PATCH")[1]["watch"]["version"], 3)
        pause = {"expectedVersion": 3, "status": "paused", "deliveryMode": "daily_digest",
                 "digestTimeLocal": "18:00", "quietHours": {"start": "22:00", "end": "07:00"}}
        status, paused = self.request(route, pause, method="PATCH")
        self.assertEqual((status, paused["watch"]["version"], paused["watch"]["status"]), (200, 4, "paused"))
        self.assertEqual(self.request(route + "/report-hits", self.report_body(paused["watch"], "paused"),
                                      secret=self.secret), (409, {"error": "stale_watch_lease"}))
        self.assertEqual(self.request(route, {"expectedVersion": 4, "status": "active"},
                                      method="PATCH")[1]["watch"]["version"], 5)

    def test_local_runner_uses_only_bound_members_rules_and_independent_delivery_modes(self):
        from apps.mcp.outlook_watch import MockOutlookSource
        from start_mock import outlook_runner

        self.hub()
        self.token = self.sign_in("alice")
        mentor = self.create_watch("mentor", senders=["mentor@example.org"])
        lab = self.create_watch("lab", subjectKeywords=["组会"], deliveryMode="daily_digest")
        bob = self.sign_in("bob")
        self.assertEqual(self.request("personal/watches/outlook", {"title": "Bob", "idempotencyKey": "b"},
                                      token=bob)[0], 201)
        source = MockOutlookSource([
            {"id": "instant", "sender": "Mentor@example.org", "subject": "Office hours", "folder": "Inbox",
             "receivedAt": "2026-11-30T04:00:00Z", "isRead": False, "preview": "private"},
            {"id": "digest", "sender": "peer@example.org", "subject": "组会议程", "folder": "Inbox",
             "receivedAt": "2026-11-30T04:01:00Z", "isRead": False, "preview": "private"},
        ])
        with (patch("start_mock.MacOutlookAppleScriptSource", return_value=source) as outlook,
              patch("start_mock.TextClassifier.from_env", return_value=None)):
            runner = outlook_runner(self.server, "mock-alice@hkust-gz.edu.cn", self.secret)
        outlook.assert_called_once_with("alice@hkust-gz.edu.cn")
        runner.poll_once()
        runner.poll_once()
        hits = self.request("personal/watch-hits?includeSharedContent=true")[1]["hits"]
        self.assertEqual({hit["watchId"] for hit in hits}, {mentor["watchId"], lab["watchId"]})
        self.assertEqual(len(hits), 2)
        self.assertNotIn("private", repr(hits))
        self.assertEqual(self.request("personal/watch-hits", token=bob)[1]["hits"], [])
        events = [event for event in self.request("events")[1]["events"] if event["type"] == "watch.triggered"]
        self.assertEqual([event["payload"]["watchId"] for event in events], [mentor["watchId"]])

    def test_watch_stop_discards_digest_and_fences_late_runner(self):
        hub = self.hub()
        self.token = self.sign_in("alice")
        watch = self.create_watch("lab", deliveryMode="daily_digest")
        route = f"personal/watches/{watch['watchId']}"
        report = self.report_body(watch, "one")
        self.assertEqual(self.request(route + "/report-hits", report)[0], 403)
        self.assertEqual(self.request(route + "/runner-state", {
            "leaseEpoch": 1, "runnerState": "running", "lastSyncAt": "2026-11-30T04:00:00Z",
        }, secret=self.secret)[1]["watch"]["runnerState"], "running")
        self.assertEqual(len(self.request(route + "/report-hits", report, secret=self.secret)[1]["acceptedHitIds"]), 1)
        self.assertEqual(self.request(route + "/report-hits", report, secret=self.secret)[1]["acceptedHitIds"], [])
        with hub.changed:
            self.assertEqual(hub.personal.db.execute("SELECT count(*) FROM watch_digest_queue").fetchone()[0], 1)
        stopped = self.request(route + "/stop", {"expectedVersion": 1})[1]["watch"]
        self.assertEqual((stopped["status"], stopped["version"], stopped["leaseEpoch"]), ("stopped", 2, 2))
        last = self.request("events")[1]["lastSeq"]
        self.assertEqual(self.request(route + "/report-hits", self.report_body(watch, "late"), secret=self.secret),
                         (409, {"error": "stale_watch_lease"}))
        self.assertEqual(self.request(route + "/flush-digest", {}, secret=self.secret), (200, {"delivered": 0}))
        self.assertEqual(self.request(f"events?after={last}")[1]["events"], [])
        with hub.changed:
            self.assertEqual(hub.personal.db.execute("SELECT count(*) FROM watch_digest_queue").fetchone()[0], 0)
            self.assertEqual(hub.personal.db.execute("SELECT count(*) FROM watch_hits").fetchone()[0], 1)

    def test_watch_digest_due_flush_checks_queue_version_and_hit_privacy_after_restart(self):
        hub = self.hub()
        self.token = self.sign_in("alice")
        watch = self.create_watch("lab", deliveryMode="daily_digest")
        route = f"personal/watches/{watch['watchId']}"
        hit_id = self.request(route + "/report-hits", self.report_body(watch, "one"),
                              secret=self.secret)[1]["acceptedHitIds"][0]
        self.request(route + "/report-hits", self.report_body(watch, "stale"), secret=self.secret)
        self.assertEqual(self.request(route + "/flush-digest", {}, secret=self.secret)[1]["delivered"], 0)
        with hub.changed, hub.personal.db:
            hub.personal.db.execute("UPDATE watch_digest_queue SET lease_epoch = 0 WHERE hit_id != ?", (hit_id,))
            due = hub.personal.db.execute("SELECT deliver_at FROM watch_digest_queue WHERE hit_id = ?", (hit_id,)).fetchone()[0]
        with patch("watch_store.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(due) + timedelta(seconds=1)
            self.assertEqual(self.request(route + "/flush-digest", {}, secret=self.secret)[1]["delivered"], 1)
            self.assertEqual(self.request(route + "/flush-digest", {}, secret=self.secret)[1]["delivered"], 0)
        triggered = [e for e in self.request("events")[1]["events"] if e["type"] == "watch.triggered"]
        self.assertEqual(len(triggered), 1)
        self.assertEqual(triggered[0]["payload"]["hitId"], hit_id)
        self.assertNotIn("summary", triggered[0]["payload"])

        hub.server_close()
        self.hub()
        path = f"personal/watch-hits?hitId={hit_id}"
        metadata = self.request(path)[1]["hits"][0]
        self.assertEqual(set(metadata), {"hitId", "watchId", "title", "source", "receivedAt", "url"})
        shared = self.request(path + "&includeSharedContent=true")[1]["hits"][0]
        self.assertTrue(shared["untrustedExternalContent"])
        self.assertEqual(shared["summary"], "<b>untrusted</b>")
        self.assertEqual(self.request(path, token=self.sign_in("bob"))[1]["hits"], [])

    def test_legacy_demand_match_and_room_demo_still_serve(self):
        self.hub()
        self.token = self.sign_in("alice")
        self.assertEqual(len(self.request("demands")[1]["demands"]), 4)
        self.assertEqual(len(self.request("demands/food/responses")[1]["responses"]), 3)
        _, matched = self.request("matches/sports-match/respond", {"decision": "accept"})
        room_id = matched["room"]["id"]
        payload = {"body": "Test chat", "clientMsgId": "hello"}
        sent = self.request(f"rooms/{room_id}/messages", payload)
        self.assertEqual(sent[1]["message"]["body"], "Test chat")
        self.assertEqual(sent, self.request(f"rooms/{room_id}/messages", payload))
        self.assertTrue(any(item["type"] == "room.message" for item in self.request("events")[1]["events"]))
