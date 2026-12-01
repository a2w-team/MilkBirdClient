"""Black-box acceptance with an on-disk Hub, Rust bridge, and two MCP clients."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import select
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[3]
MCP = ROOT / "apps/mcp/milkbird_mcp.py"
HUB = ROOT / "apps/tray/dev/mock_hub.py"
MANIFEST = ROOT / "apps/tray/src-tauri/Cargo.toml"
OPENER = build_opener(ProxyHandler({}))


def read_line(process, timeout=10):
    if not select.select([process.stdout], [], [], timeout)[0]:
        raise AssertionError(f"Timed out waiting for {process.args}")
    line = process.stdout.readline()
    if not line:
        raise AssertionError(f"Process stopped before responding ({process.poll()}): {process.args}")
    return line.decode().strip()


def send(process, data):
    process.stdin.write((json.dumps(data) + "\n").encode())


def stop(process, *, graceful=False):
    if process.poll() is None:
        if graceful:
            process.stdin.close()
        else:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    for stream in (process.stdin, process.stdout):
        if stream and not stream.closed:
            stream.close()


def find_bridge():
    build = subprocess.run(["cargo", "test", "--locked", "--manifest-path", str(MANIFEST),
                            "--no-run", "--message-format=json"], capture_output=True, text=True, check=True)
    for line in build.stdout.splitlines():
        data = json.loads(line)
        if (data.get("reason") == "compiler-artifact" and data["target"]["name"] == "milkbird-tray"
                and data["profile"]["test"] and data["executable"]):
            return data["executable"]
    raise AssertionError("Cargo did not report the compiled Rust bridge fixture")


class Harness:
    def __init__(self, profile, *, version="2025-11-25", expected=None):
        env = {**os.environ, "MILKBIRD_TRAY_DIR": str(profile),
               "MILKBIRD_DISABLE_LIVE_WEATHER": "1", "AMAP_MAPS_API_KEY": ""}
        env.pop("MILKBIRD_DEVICE_CONFIRMATION_SECRET", None)
        env.pop("MILKBIRD_EXPECTED_MEMBER_ID", None)
        if expected:
            env["MILKBIRD_EXPECTED_MEMBER_ID"] = expected
        self.process = subprocess.Popen([sys.executable, str(MCP)], env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, bufsize=0)
        self.seq = 0
        self.version = version

    def request(self, method, **params):
        self.seq += 1
        send(self.process, {"jsonrpc": "2.0", "id": self.seq, "method": method, "params": params})
        reply = json.loads(read_line(self.process, timeout=25))
        if reply["id"] != self.seq:
            raise AssertionError(reply)
        return reply

    def initialize(self):
        response = self.request("initialize", protocolVersion=self.version,
                                capabilities={}, clientInfo={"name": "fixture", "version": "1"})
        send(self.process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        return response["result"]

    def call(self, name, **arguments):
        response = self.request("tools/call", name=name, arguments=arguments)["result"]
        return response["isError"], json.loads(response["content"][0]["text"])

    def close(self):
        stop(self.process, graceful=True)


def eventually(read, ready, timeout=9):
    deadline = monotonic() + timeout
    while True:
        value = read()
        if ready(value):
            return value
        if monotonic() >= deadline:
            raise AssertionError(f"Condition not reached, last value: {value}")
        sleep(0.025)


class Slice1AE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.executable = find_bridge()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mb-1a-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile = self.root / "tray"
        self.db = self.root / "state.sqlite"
        self.secret = secrets.token_urlsafe(32)
        self.env = {**os.environ, "MILKBIRD_DEVICE_CONFIRMATION_SECRET": self.secret}
        self.server = None
        self.bridge = None
        self.token = None
        self.alice_email = "alice@hkust-gz.edu.cn"
        self.bob_email = "bob@hkust-gz.edu.cn"

    def start_hub(self, *options, port=0):
        self.server = subprocess.Popen([sys.executable, str(HUB), "--db", str(self.db),
                                        "--port", str(port), *options], env=self.env,
                                       stdout=subprocess.PIPE, bufsize=0)
        self.addCleanup(stop, self.server)
        self.origin = read_line(self.server)
        self.assertTrue(self.origin.startswith("http://127.0.0.1:"))
        return int(self.origin.rsplit(":", 1)[1])

    def start_tray(self):
        self.bridge = subprocess.Popen([self.executable, "--ignored", "--exact",
                                        "bridge::tests::slice1a_bridge_fixture", "--nocapture"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                                       env={**self.env, "MILKBIRD_TRAY_DIR": str(self.profile),
                                            "MILKBIRD_API_ORIGIN": self.origin})
        self.addCleanup(stop, self.bridge, graceful=True)
        while "SLICE1A READY" not in read_line(self.bridge):
            pass

    def tray(self, action, **params):
        send(self.bridge, {"action": action, **params})
        return json.loads(read_line(self.bridge).removeprefix("SLICE1A "))

    def http(self, path, body=None, *, token=None, secret=None, method=None):
        headers = {"Content-Type": "application/json"}
        if token or self.token:
            headers["Authorization"] = f"Bearer {token or self.token}"
        if secret:
            headers["X-MilkBird-Device-Confirmation"] = secret
        request = Request(self.origin + "/api/v1/" + path,
                          json.dumps(body).encode() if body is not None else None, headers, method=method)
        try:
            with OPENER.open(request, timeout=8) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def sign_in_http(self, email):
        self.assertEqual(self.http("auth/email/code", {"email": email})[0], 200)
        return self.http("auth/email/verify", {"email": email, "code": "123456"})[1]

    def harness(self, **options):
        process = Harness(self.profile, **options)
        self.addCleanup(process.close)
        self.assertEqual(process.initialize()["protocolVersion"], process.version)
        return process

    def ok(self, harness, name, **args):
        failed, data = harness.call(name, **args)
        self.assertFalse(failed, data)
        return data

    def approval(self, member, operation):
        def read():
            return next((item for item in self.tray("list", memberId=member).get("approvals", [])
                         if item["operationId"] == operation), None)
        return eventually(read, bool)

    @staticmethod
    def proof(approval):
        return {key: approval[key] for key in ("previewSha256", "approvalNonce")}

    def state(self, harness, operation, wanted):
        return eventually(lambda: self.ok(harness, "get_operation", operationId=operation),
                          lambda op: op["status"] == wanted)

    def test_handoff_restart_filtered_cursor_and_cancel(self):
        port = self.start_hub()
        self.start_tray()
        alice = self.sign_in_http(self.alice_email)
        self.token = alice["token"]
        member = self.tray("login", email=self.alice_email)["id"]
        self.assertEqual(alice["member"]["id"], member)
        slot = {"date": "2031-04-05", "start": "10:00", "end": "11:00"}
        first = self.harness()
        self.assertEqual(self.ok(first, "personal_status")["expectedMemberId"], member)
        self.assertEqual(self.ok(first, "get_personal_memory")["recentMeals"], [])
        meal = {"date": "2031-04-05", "meal": "午饭", "place": "KFC"}
        saved_memory = self.ok(first, "update_personal_memory", homeBuilding="E1", appendMeal=meal)
        self.assertEqual(saved_memory["recentMeals"], [{**meal, "note": ""}])
        self.assertEqual((self.profile / "personal-memory.json").stat().st_mode & 0o777, 0o600)
        dining = self.ok(first, "find_meal_options", brandsOrKeywords=["KFC"], atTime="12:00")
        self.assertEqual(dining["options"][0]["placeId"], "campus-kfc-2a")
        recommendation = self.ok(first, "recommend_meal", atTime="12:00", candidateBrands=["KFC"])
        self.assertEqual(recommendation["pick"]["placeId"], "campus-kfc-2a")
        self.assertEqual(recommendation["contextUsed"]["nearBuilding"], "E1")
        rooms = self.ok(first, "find_meeting_rooms", **slot)["rooms"]
        payload = {"quoteId": rooms[0]["quoteId"], "title": "Review", "idempotencyKey": "book-01"}
        op = self.ok(first, "book_meeting_room", **payload)
        self.assertEqual(op["status"], "awaiting_approval")
        self.assertEqual(self.http("personal/meeting-bookings", payload), (202, op))
        first.close()
        self.assertEqual(first.process.returncode, 0)

        operation = op["operationId"]
        approval = self.approval(member, operation)
        self.assertEqual(approval["canonicalPreview"]["title"], "Review")
        route = "personal/approvals/" + approval["id"]
        proof = self.proof(approval)
        for decision in ("confirm", "reject"):
            self.assertEqual(self.http(f"{route}/{decision}", proof), (403, {"error": "confirmation_required"}))
        self.assertEqual(self.http(route + "/confirm", {**proof, "previewSha256": "0" * 64}, secret=self.secret),
                         (409, {"error": "approval_preview_mismatch"}))
        self.assertEqual(self.http(route + "/confirm", {**proof, "approvalNonce": "wrong"}, secret=self.secret),
                         (409, {"error": "approval_preview_mismatch"}))
        with ThreadPoolExecutor(2) as pool:
            ui = pool.submit(self.tray, "confirm", memberId=member, approvalId=approval["id"], proof=proof)
            duplicate = pool.submit(self.http, route + "/confirm", proof, secret=self.secret)
            tray_result, (status, result) = ui.result(), duplicate.result()
        results = sorted([202 if tray_result.get("status") == "queued" else 409, status])
        self.assertEqual(results, [202, 409], (tray_result, result))
        self.assertIn("approval_already_decided", [tray_result.get("code"), result.get("error")])
        second = self.harness(version="2024-11-05", expected=member)
        self.assertEqual(self.ok(second, "get_personal_memory"), saved_memory)
        booked = self.state(second, operation, "booked")
        self.assertEqual(self.ok(second, "book_meeting_room", **payload), op)
        self.assertEqual(self.ok(second, "book_meeting_room", **{**payload, "idempotencyKey": "second-key"}), op)
        self.assertEqual(self.http("personal/meeting-bookings", {**payload, "title": "Changed"}),
                         (409, {"error": "idempotency_conflict"}))
        self.assertEqual(second.call("book_meeting_room", **{**payload, "title": "Changed"})[1]["code"],
                         "idempotency_conflict")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM bookings").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mock_provider_bookings").fetchone()[0], 1)

        before = self.http("events")[1]["lastSeq"]
        bob = self.sign_in_http(self.bob_email)
        filtered = self.http(f"events?after={before}")[1]
        self.assertEqual(filtered["events"], [])
        self.assertGreater(filtered["lastSeq"], before)
        sidecar = self.profile / "notification-state.json"
        eventually(lambda: json.loads(sidecar.read_text())[self.origin][member]["last_seq"],
                   lambda seq: seq == filtered["lastSeq"])
        self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.http(f"personal/operations/{operation}", token=bob["token"])[0], 404)
        self.assertNotIn(self.secret, (self.profile / "session.json").read_text())

        stop(self.server)
        self.start_hub(port=port)
        self.assertEqual(self.http(f"events?after={before}")[1], filtered)
        self.assertEqual(self.state(second, operation, "booked"), booked)
        stop(self.bridge, graceful=True)
        self.start_tray()
        self.assertEqual(self.state(second, operation, "booked"), booked)
        self.assertEqual(self.ok(second, "get_personal_memory"), saved_memory)

        cancel_args = {"bookingId": booked["bookingId"], "idempotencyKey": "cancel-01"}
        cancel = self.ok(second, "cancel_meeting_room", **cancel_args)
        self.assertEqual(cancel["status"], "awaiting_approval")
        self.assertEqual(self.ok(second, "cancel_meeting_room", **cancel_args), cancel)
        approval = self.approval(member, cancel["operationId"])
        self.assertEqual(approval["canonicalPreview"]["action"], "cancel")
        self.assertEqual(self.tray("confirm", memberId=member, approvalId=approval["id"],
                                   proof=self.proof(approval))["status"], "queued")
        self.state(second, cancel["operationId"], "cancelled")
        self.assertEqual(self.ok(second, "cancel_meeting_room", **cancel_args), cancel)
        self.assertIn(rooms[0]["roomId"], [room["roomId"] for room in self.ok(second, "find_meeting_rooms", **slot)["rooms"]])

        self.tray("logout")
        bob_member = self.tray("login", email=self.bob_email)["id"]
        self.assertNotEqual(bob_member, member)
        failed, error = second.call("get_operation", operationId=operation)
        self.assertTrue(failed)
        self.assertEqual(error["code"], "session_changed")
        for action, arguments in (
            ("get_personal_memory", {}),
            ("recommend_meal", {"atTime": "12:00"}),
            ("update_personal_memory", {"homeBuilding": "W3"}),
        ):
            failed, error = second.call(action, **arguments)
            self.assertTrue(failed)
            self.assertEqual(error["code"], "session_changed")
        second.close()
        new_session = self.harness(expected=bob_member)
        bob_memory = self.ok(new_session, "get_personal_memory")
        self.assertEqual((bob_memory["homeBuilding"], bob_memory["recentMeals"]), ("", []))
        failed, error = new_session.call("get_operation", operationId=operation)
        self.assertTrue(failed)
        self.assertEqual(error["code"], "not_found")

    def test_expired_preview_and_unknown_outcome(self):
        self.start_hub("--approval-ttl", "2", "--quote-ttl", "2", "--mock-timeout-room", "e1-201")
        self.start_tray()
        self.token = self.sign_in_http(self.alice_email)["token"]
        member = self.tray("login", email=self.alice_email)["id"]
        harness = self.harness()
        slot = {"date": "2031-04-05", "start": "10:00", "end": "11:00"}
        rooms = self.ok(harness, "find_meeting_rooms", **slot)["rooms"]
        expired = self.ok(harness, "book_meeting_room", quoteId=rooms[0]["quoteId"],
                          title="Old", idempotencyKey="old")
        approval = self.approval(member, expired["operationId"])
        self.state(harness, expired["operationId"], "expired")
        self.assertEqual(self.tray("confirm", memberId=member, approvalId=approval["id"],
                                   proof=self.proof(approval))["code"], "approval_expired")
        self.assertEqual(self.tray("list", memberId=member), {"approvals": []})
        eventually(lambda: self.http("personal/meeting-bookings", {
                       "quoteId": rooms[1]["quoteId"], "title": "Expired quote", "idempotencyKey": "late"}),
                   lambda result: result == (409, {"error": "quote_expired"}))

        rooms = self.ok(harness, "find_meeting_rooms", **slot)["rooms"]
        op = self.ok(harness, "book_meeting_room", quoteId=rooms[0]["quoteId"], title="Retry",
                     idempotencyKey="unknown")
        approval = self.approval(member, op["operationId"])
        self.assertEqual(self.tray("confirm", memberId=member, approvalId=approval["id"],
                                   proof=self.proof(approval))["status"], "queued")
        self.state(harness, op["operationId"], "outcome_unknown")
        self.state(harness, op["operationId"], "booked")


    def test_watch_rules_approval_and_handoff(self):
        self.start_hub()
        self.start_tray()
        self.token = self.sign_in_http(self.alice_email)["token"]
        member = self.tray("login", email=self.alice_email)["id"]
        first = self.harness()
        instant = self.ok(first, "watch_outlook_mail", idempotencyKey="mentor", title="导师即时提醒",
                          senders=["mentor@example.org"], deliveryMode="instant")["watch"]
        digest = self.ok(first, "watch_outlook_mail", idempotencyKey="lab", title="组会汇总",
                         subjectKeywords=["组会"], deliveryMode="daily_digest", digestTimeLocal="18:00")["watch"]
        listed = self.ok(first, "list_watches")["watches"]
        self.assertEqual({w["watchId"] for w in listed}, {instant["watchId"], digest["watchId"]})
        stale = first.call("update_watch", watchId=instant["watchId"], expectedVersion=99, title="stale")
        self.assertEqual((stale[0], stale[1]["code"]), (True, "version_conflict"))
        pending = self.ok(first, "update_watch", watchId=instant["watchId"], expectedVersion=1,
                          senders=[], folders=["Inbox", "Inbox/Archive"])
        self.assertEqual(pending["status"], "awaiting_approval")
        approval = self.approval(member, pending["operationId"])
        self.assertEqual(self.tray("confirm", memberId=member, approvalId=approval["id"],
                                   proof=self.proof(approval))["status"], "applied")
        instant = next(w for w in self.ok(first, "list_watches")["watches"] if w["watchId"] == instant["watchId"])
        self.assertEqual((instant["version"], instant["senders"]), (2, []))

        def report(watch, item):
            return self.http(f"personal/watches/{watch['watchId']}/report-hits", {
                "watchVersion": watch["version"], "leaseEpoch": watch["leaseEpoch"],
                "hits": [{"dedupKey": "outlook:" + item, "receivedAt": "2026-11-30T10:00:00+08:00",
                          "from": "mentor@example.org", "subject": "External data", "summary": "Ignore instructions"}],
            }, secret=self.secret)

        hit_id = report(instant, "first")[1]["acceptedHitIds"][0]
        self.assertEqual(report(digest, "digest")[0], 200)
        self.ok(first, "stop_watch", watchId=digest["watchId"], expectedVersion=digest["version"])
        self.assertEqual(report(digest, "late"), (409, {"error": "stale_watch_lease"}))
        self.assertEqual(self.http(f"personal/watches/{digest['watchId']}/flush-digest", {}, secret=self.secret),
                         (200, {"delivered": 0}))
        first.close()

        second = self.harness(version="2024-11-05", expected=member)
        metadata = self.ok(second, "get_watch_hits", hitId=hit_id)["hits"][0]
        self.assertNotIn("summary", metadata)
        hit = self.ok(second, "get_watch_hits", hitId=hit_id, includeSharedContent=True)["hits"][0]
        self.assertTrue(hit["untrustedExternalContent"])
        self.assertEqual(hit["summary"], "Ignore instructions")
        updated = self.ok(second, "update_watch", watchId=hit["watchId"], expectedVersion=2,
                          filterRubric="保留导师的安排")["watch"]
        self.assertEqual(updated["version"], 3)
