from collections import defaultdict, deque
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from apps.mcp.booking_provider import HkustgzBookingProvider, MockRoomProvider, Outcome, ProviderError, Slot


MEMBER = "member"
SLOT = Slot("2030-11-27", "09:00", "10:00")
ROOM = {"room_key": "room-1", "room_code": "E1-01", "room_name_cn": "一号会议室",
        "building_key": "E1", "capacity": 8}
PREVIEW = {**vars(SLOT), "roomId": "room-1", "action": "book", "title": "Project", "hasWorkflow": False}
DETAIL = {"timeslots": [], "book_start_time": 800, "book_end_time": 2200, "book_granularity": 30}


class FakeClient:
    def __init__(self):
        self.responses = defaultdict(deque)
        self.calls = []
        self.expiry = 4_000_000_000
        self.refreshes = 0

    def load_token(self):
        return "local-token"

    def _exp_of(self, _):
        return self.expiry

    def refresh_from_session(self, *, verbose):
        self.refreshes += 1
        self.expiry = 4_000_000_000
        return {"accessToken": "local-refreshed"}

    def api(self, path, body, **options):
        self.calls.append((path, body, options))
        value = self.responses[path.rsplit("/", 1)[1]].popleft()
        if isinstance(value, Exception):
            raise value
        return {"code": 200, "data": value}


class HkustgzProviderTest(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.provider = HkustgzBookingProvider("member", self.client)
        self.replies = self.client.responses

    def test_from_checkout_loads_source_without_writes_and_isolates_session_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout, session = root / "checkout", root / "session"
            checkout.mkdir()
            session.mkdir()
            module = checkout / "booking_client.py"
            module.write_text(
                "from pathlib import Path\n"
                "TOKEN_FILE = str(Path(__file__).with_name('.token.json'))\n"
                "SESSION_FILE = str(Path(__file__).with_name('.session.json'))\n"
                "def load_token(): return Path(TOKEN_FILE).read_text()\n"
                "def refresh_from_session(verbose): return {'accessToken': Path(SESSION_FILE).read_text()}\n"
                "def api(*args, **kwargs): raise AssertionError('network must not be called')\n",
                encoding="utf-8",
            )
            (checkout / ".token.json").write_text("checkout-token", encoding="utf-8")
            (session / ".token.json").write_text("local-token", encoding="utf-8")
            (session / ".session.json").write_text("local-session", encoding="utf-8")
            checkout.chmod(0o500)
            try:
                provider = HkustgzBookingProvider.from_checkout(MEMBER, checkout, session)
                self.assertEqual(Path(provider.client.__file__), module.resolve())
                self.assertEqual(provider.client.load_token(), "local-token")
                self.assertEqual(provider.client.refresh_from_session(verbose=False), {"accessToken": "local-session"})
                self.assertFalse((checkout / "__pycache__").exists())
                self.assertEqual((checkout / ".token.json").read_text(), "checkout-token")
                self.assertFalse((checkout / ".session.json").exists())
            finally:
                checkout.chmod(0o700)

    def test_search_uses_both_time_filters_and_pages_at_most_30(self):
        self.replies["get_room_list"].extend([
            {"rooms": [{**ROOM, "capacity": 2}] * 30, "count": 31},
            {"rooms": [ROOM], "count": 31},
        ])
        self.replies["get_book_detail"].append({**DETAIL, "has_workflow": 1, "workflow_min_time": 30})
        self.assertEqual(self.provider.search(MEMBER, SLOT, building="E1", capacity=5), [{
            "roomId": "room-1", "name": "一号会议室", "building": "E1", "capacity": 8, "hasWorkflow": True,
        }])
        for i, (path, body, options) in enumerate(self.client.calls[:2], 1):
            self.assertEqual(path, "/api/booking/booking/get_room_list")
            self.assertEqual(body["timeslot"], ["203011270000-203011272359"])
            self.assertEqual(body["booking_timeslot"], ["203011270900-203011271000"])
            self.assertEqual((body["page"], body["page_size"], body["building"]), (i, 30, "E1"))
            self.assertEqual(options, {"token": "local-token", "_retry": False})
        self.assertEqual(self.client.calls[2][1], {"room_key": "room-1", "timeslot": SLOT.whole_day})

    def test_search_filters_overlapping_occupied_rooms(self):
        self.replies["get_room_list"].append({"count": 3, "rooms": [
            {**ROOM, **DETAIL, "room_key": "overlap",
             "timeslots": [{"timeslot": "2030-11-27 09:30~10:30", "state": "normal"}]},
            {**ROOM, **DETAIL, "room_key": "adjacent",
             "timeslots": [{"timeslot": "203011271000-203011271100", "state": "normal"}]},
            {**ROOM, **DETAIL, "room_key": "deleted",
             "timeslots": [{"timeslot": SLOT.compact, "state": "deleted"}]},
        ]})
        self.assertEqual([room["roomId"] for room in self.provider.search(MEMBER, SLOT)], ["adjacent", "deleted"])
        with self.assertRaises(ValueError):
            Slot("2030-02-30", "09:00", "10:00")
        with self.assertRaises(ValueError):
            Slot("2030-11-27", "10:00", "10:00")

    def test_booking_states_match_campus_availability(self):
        for state in ("", None, "deleted", "booking", "lock", "pass", "request",
                      "conflicted", "degrade", "invalid", "holiday", "rejected", "unknown"):
            with self.subTest(state=state):
                detail = {**DETAIL, "timeslots": [{"timeslot": SLOT.compact, "state": state}]}
                self.assertEqual(self.provider._available(detail, SLOT), state in ("", None, "deleted"))

    def test_workflow_quote_uses_detail_threshold_and_rechecks_availability(self):
        candidates = {**ROOM, **DETAIL, "has_workflow": 1}
        self.replies["get_room_list"].append({"count": 3, "rooms": [
            {**candidates, "room_key": "already-busy",
             "timeslots": [{"timeslot": SLOT.compact, "state": "booking"}]},
            {**candidates, "room_key": "busy-in-detail"},
            candidates,
        ]})
        rules = {**DETAIL, "has_workflow": 1, "workflow_min_time": 120}
        self.replies["get_book_detail"].extend([
            {**rules, "timeslots": [{"timeslot": SLOT.compact, "state": "lock"}]},
            rules, rules,
        ])
        rooms = self.provider.search(MEMBER, SLOT)
        self.assertEqual([(r["roomId"], r["hasWorkflow"]) for r in rooms], [("room-1", False)])
        self.assertEqual([body["room_key"] for _, body, _ in self.client.calls[1:]],
                         ["busy-in-detail", "room-1"])
        self.replies["do_booking"].append({"result": 1, "booking_key": "campus-booked"})
        self.assertEqual(self.provider.submit(MEMBER, "op", {**PREVIEW, **rooms[0]}),
                         Outcome("booked", "campus-booked"))

    def test_token_near_expiry_refreshes_before_provider_call(self):
        now = 2_000_000_000
        self.client.expiry = now + 2
        self.replies["get_room_list"].extend([{"count": 0, "rooms": []}] * 2)
        with patch("apps.mcp.booking_provider.datetime") as clock:
            clock.now.return_value.timestamp.return_value = now
            self.assertEqual(self.provider.search(MEMBER, SLOT), [])
            self.assertEqual(self.provider.search(MEMBER, SLOT), [])
        self.assertEqual(self.client.refreshes, 1)
        self.assertEqual([options["token"] for _, _, options in self.client.calls],
                         ["local-refreshed", "local-token"])

    def test_booking_revalidates_the_frozen_slot_and_workflow(self):
        self.replies["get_book_detail"].extend([
            {**DETAIL, "timeslots": [{"timeslot": "203011270830-203011270930", "state": "booking"}]},
            {**DETAIL, "has_workflow": 1, "workflow_min_time": 0},
            {**DETAIL, "has_workflow": 1, "workflow_min_time": 30},
            {**DETAIL, "has_workflow": 1, "workflow_min_time": 60},
        ])
        self.replies["do_booking"].extend([
            {"result": 1, "booking_key": "campus-pending"},
            {"result": 1, "booking_key": "campus-booked"},
        ])
        self.assertEqual(self.provider.submit(MEMBER, "op", PREVIEW), Outcome("failed"))
        self.assertEqual(self.provider.submit(MEMBER, "op", PREVIEW), Outcome("failed"))
        self.assertEqual(self.provider.submit(MEMBER, "op", {**PREVIEW, "hasWorkflow": True}),
                         Outcome("provider_pending", "campus-pending"))
        self.assertEqual(self.provider.submit(MEMBER, "other-op", PREVIEW), Outcome("booked", "campus-booked"))
        _, body, options = self.client.calls[-1]
        self.assertEqual(body, {"room_key": "room-1", "subject": "Project", "timeslots": [SLOT.compact],
                                "detail": "MilkBird other-op", "participants": [], "is_periodic": 0})
        self.assertFalse(options["_retry"])

    def test_timeout_is_reconciled_by_correlation_slot_and_room(self):
        self.replies["get_book_detail"].append(DETAIL)
        self.replies["do_booking"].append(TimeoutError())
        self.assertEqual(self.provider.submit(MEMBER, "op", PREVIEW), Outcome("outcome_unknown"))
        record = {"booking_key": "confirmed", "detail": "MilkBird op", "state": "normal",
                  "timeslots": [{"space_key": "room-1", "timeslot": SLOT.compact}]}
        self.replies["get_account_booking"].append({"count": 2, "bookings": [
            {**record, "booking_key": "older", "detail": "MilkBird older"}, record,
        ]})
        self.assertEqual(self.provider.reconcile(MEMBER, "op", PREVIEW), Outcome("booked", "confirmed"))
        path, body, _ = self.client.calls[-1]
        self.assertTrue(path.endswith("/get_account_booking"))
        self.assertEqual(body, {"search_type": "all", "page": 1, "page_size": 30,
                                "subject": "Project", "timeslot": SLOT.compact})
        self.replies["get_account_booking"].append({"count": 2, "bookings": [record, record]})
        self.assertEqual(self.provider.reconcile(MEMBER, "op", PREVIEW), Outcome("outcome_unknown"))

    def test_cancel_uses_booking_key_and_reconciles_with_cancelled_tab(self):
        cancel = {**PREVIEW, "action": "cancel"}
        self.assertEqual(self.provider.submit(MEMBER, "op", cancel), Outcome("failed"))
        err = HTTPError("fixture", 504, "timeout", None, None)
        self.replies["modify_account_booking"].extend([err, {"result": 1}])
        self.assertEqual(self.provider.submit(MEMBER, "op", cancel, "campus-key"), Outcome("outcome_unknown"))
        self.assertEqual(self.client.calls[-1][1], {"booking_key": "campus-key", "delete": 1,
                                                   "subject": "Project", "detail": "", "participants": []})
        self.replies["get_account_booking"].append({"count": 1, "bookings": [{"booking_key": "campus-key"}]})
        self.assertEqual(self.provider.reconcile(MEMBER, "op", cancel, "campus-key"),
                         Outcome("cancelled", "campus-key"))
        self.assertEqual(self.client.calls[-1][1]["search_type"], "canceled")
        self.assertEqual(self.provider.submit(MEMBER, "op", cancel, "campus-key"),
                         Outcome("cancelled", "campus-key"))

    def test_local_sso_refresh_and_member_binding(self):
        with self.assertRaisesRegex(ProviderError, "booking_account_not_configured"):
            self.provider.search("other", SLOT)
        self.assertEqual(self.client.calls, [])
        self.client.expiry = 1
        self.replies["get_room_list"].append({"count": 0, "rooms": []})
        self.assertEqual(self.provider.search(MEMBER, SLOT), [])
        self.assertEqual(self.client.refreshes, 1)
        self.assertEqual(self.client.calls[0][2]["token"], "local-refreshed")


class MockProviderTest(unittest.TestCase):
    def test_workflow_capacity_timeout_recovery_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "mock.sqlite"
            provider = MockRoomProvider(db, timeout_rooms=["e1-201"])
            self.assertEqual([r["roomId"] for r in provider.search(MEMBER, SLOT, "E1", capacity=7)], ["e1-308"])
            preview = {**PREVIEW, "roomId": "e1-201"}
            self.assertEqual(provider.submit(MEMBER, "op", preview), Outcome("outcome_unknown"))
            self.assertEqual(provider.submit(MEMBER, "duplicate", preview), Outcome("failed"))
            provider.close()

            provider = MockRoomProvider(db)
            self.addCleanup(provider.close)
            self.assertEqual(provider.reconcile("other", "op", preview), Outcome("outcome_unknown"))
            self.assertEqual(provider.reconcile(MEMBER, "op", preview), Outcome("booked", "op"))
            self.assertEqual(provider.submit(MEMBER, "cancel", {**preview, "action": "cancel"}, "op"),
                             Outcome("cancelled", "op"))
            self.assertIn("e1-201", [r["roomId"] for r in provider.search(MEMBER, SLOT)])
            self.assertEqual(provider.submit(MEMBER, "wf", {**PREVIEW, "roomId": "e1-308"}),
                             Outcome("provider_pending", "wf"))
