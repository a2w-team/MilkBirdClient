import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apps.mcp.milkbird_mcp import ToolError, Tray, find_meal_options, serve
from apps.mcp.tests.test_slice1a_e2e import Harness, eventually, read_line, send


class ProtocolTest(unittest.TestCase):
    def test_negotiates_both_versions_and_exposes_only_fifteen_tools(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as profile:
            for version in ("2025-11-25", "2024-11-05"):
                with self.subTest(version=version):
                    harness = Harness(Path(profile), version=version, expected="fixture")
                    try:
                        self.assertEqual(harness.request("tools/list")["error"]["code"], -32002)
                        self.assertEqual(harness.initialize()["protocolVersion"], version)
                        self.assertEqual(harness.request("ping")["result"], {})
                        tools = harness.request("tools/list")["result"]["tools"]
                        self.assertEqual({tool["name"] for tool in tools}, {
                            "personal_status", "find_meeting_rooms", "book_meeting_room",
                            "cancel_meeting_room", "get_operation", "find_meal_options", "recommend_meal",
                            "get_personal_memory", "update_personal_memory",
                            "watch_outlook_mail", "watch_x_posts", "list_watches", "update_watch",
                            "stop_watch", "get_watch_hits",
                        })
                        self.assertEqual(harness.request("tools/call", name="confirm_approval")["error"]["code"], -32602)
                        self.assertEqual(harness.request("tools/call", name="book_meeting_room")["error"]["code"], -32602)
                        response = harness.request("tools/call", name="personal_status")["result"]
                        self.assertTrue(response["isError"])
                        self.assertEqual(json.loads(response["content"][0]["text"])["code"], "tray_unavailable")
                        self.assertEqual("structuredContent" in response, version == "2025-11-25")
                    finally:
                        harness.close()
                    self.assertEqual(harness.process.returncode, 0)

    def test_memory_and_dining_json_rpc_flow(self):
        memory = {"homeBuilding": "", "recentMeals": []}
        meal = {"date": "2026-11-30", "meal": "午饭", "place": "KFC"}
        recorded = {"homeBuilding": "E1", "recentMeals": [{**meal, "note": ""}]}

        def exchange(action, args, member):
            if action == "status":
                self.assertIsNone(member)
                return {"member": {"id": "alice"}}
            self.assertEqual(member, "alice")
            if action == "update_personal_memory":
                self.assertEqual(args, {"homeBuilding": "E1", "appendMeal": meal})
                memory.update(recorded)
            return memory.copy()

        frames = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "get_personal_memory"}},
            {"id": 3, "method": "tools/call", "params": {"name": "update_personal_memory",
                "arguments": {"homeBuilding": "E1", "appendMeal": meal}}},
            {"id": 4, "method": "tools/call", "params": {"name": "get_personal_memory"}},
            {"id": 5, "method": "tools/call", "params": {"name": "find_meal_options",
                "arguments": {"brandsOrKeywords": ["KFC"], "atTime": "12:00"}}},
        ]
        # A stdio client waits for each response before sending its next dependent call.
        out = io.StringIO()

        def requests():
            for frame in frames:
                yield json.dumps({"jsonrpc": "2.0", **frame}).encode()
                if "id" in frame and frame["method"] == "tools/call":
                    eventually(lambda: out.getvalue().count("\n"), lambda n: n >= frame["id"])

        class Input:
            buffer = requests()

        with (patch.dict("os.environ", {"MILKBIRD_EXPECTED_MEMBER_ID": "", "AMAP_MAPS_API_KEY": ""}),
              patch("sys.stdin", Input()), patch("sys.stdout", out),
              patch.object(Tray, "exchange", side_effect=exchange) as tray_calls):
            serve()
        results = {reply["id"]: reply["result"] for reply in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(results[2]["structuredContent"], {"homeBuilding": "", "recentMeals": []})
        self.assertEqual(results[3]["structuredContent"], recorded)
        self.assertEqual(results[4]["structuredContent"], recorded)
        self.assertEqual(results[5]["structuredContent"]["options"][0]["placeId"], "campus-kfc-2a")
        self.assertEqual([call.args[0] for call in tray_calls.call_args_list],
                         ["status", "get_personal_memory", "update_personal_memory", "get_personal_memory"])

    def test_watch_arguments_are_strict_before_socket_dispatch(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as profile:
            harness = Harness(Path(profile), expected="fixture")
            self.addCleanup(harness.close)
            harness.initialize()
            for name, args in (
                ("get_watch_hits", {"includeSharedContent": "true"}),
                ("update_watch", {"watchId": "w", "expectedVersion": True}),
                ("watch_outlook_mail", {"title": "Watch", "idempotencyKey": "a", "quietHours": {"start": "25:00"}}),
                ("watch_outlook_mail", {"title": "Watch", "idempotencyKey": "a", "senders": [1]}),
                ("stop_watch", {"watchId": "w", "expectedVersion": 1, "leaseEpoch": 1}),
            ):
                self.assertEqual(harness.request("tools/call", name=name, arguments=args)["error"]["code"], -32602)
            error, result = harness.call("get_watch_hits", hitId="hit", includeSharedContent=True)
            self.assertTrue(error)
            self.assertEqual(result["code"], "tray_unavailable")

    def test_null_arguments_mean_no_arguments(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as profile:
            harness = Harness(Path(profile), expected="fixture")
            self.addCleanup(harness.close)
            harness.initialize()
            response = harness.request("tools/call", name="personal_status", arguments=None)["result"]
            self.assertEqual(response["structuredContent"]["code"], "tray_unavailable")
            for arguments in ([], "", False, 0):
                response = harness.request("tools/call", name="personal_status", arguments=arguments)
                self.assertEqual(response["error"]["code"], -32602)
            response = harness.request("tools/call", name="get_operation", arguments=None)
            self.assertEqual(response["error"]["code"], -32602)

    def test_first_unbound_status_reuses_binding_response(self):
        with patch.dict("os.environ", {"MILKBIRD_EXPECTED_MEMBER_ID": ""}):
            tray = Tray()
        with patch.object(tray, "exchange", return_value={"member": {"id": "alice"}}) as exchange:
            self.assertEqual(tray.call("personal_status", {})["expectedMemberId"], "alice")
            exchange.assert_called_once_with("status", {}, None)

    def test_invalid_json_and_unsupported_requested_version(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as profile:
            harness = Harness(Path(profile), version="1990-01-01", expected="fixture")
            self.addCleanup(harness.close)
            harness.process.stdin.write(b"not-json\n")
            self.assertEqual(json.loads(read_line(harness.process))["error"]["code"], -32700)
            send(harness.process, {"jsonrpc": "1.0", "id": 1, "method": "ping"})
            self.assertEqual(json.loads(read_line(harness.process))["error"]["code"], -32600)
            self.assertEqual(harness.initialize()["protocolVersion"], "2025-11-25")
            self.assertEqual(harness.request("missing")["error"]["code"], -32601)

    def test_bind_once_and_use_the_same_member_after_a_switch(self):
        with patch.dict("os.environ", {"MILKBIRD_EXPECTED_MEMBER_ID": ""}):
            tray = Tray()
        with patch.object(tray, "exchange", side_effect=[
            {"member": {"id": "alice"}},
            {"operationId": "o1"},
            ToolError("session_changed", "Account changed."),
        ]) as exchange:
            tray.bind()
            self.assertEqual(tray.member, "alice")
            self.assertEqual(tray.call("get_operation", {"operationId": "o1"})["operationId"], "o1")
            with self.assertRaises(ToolError) as switched:
                tray.call("personal_status", {})
            self.assertEqual(switched.exception.data["code"], "session_changed")
            self.assertEqual([item.args[2] for item in exchange.call_args_list], [None, "alice", "alice"])


class DiningTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"AMAP_MAPS_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_filters_match_brand_budget_and_walk_estimates(self):
        result = find_meal_options({"nearBuilding": " e1 ", "brandsOrKeywords": ["快餐", "沙拉"],
                                    "budgetMax": 34, "maxWalkMins": 7})
        self.assertEqual(result["confidence"], "catalog_static")
        self.assertEqual(result["source"], "curated_campus_catalog")
        self.assertEqual([(row["placeId"], row["walkMins"]) for row in result["options"]],
                         [("campus-sumlook-e2", 4), ("campus-kungfu-c5", 7)])
        result = find_meal_options({"nearBuilding": "E1", "brandsOrKeywords": ["mcdonald's", "汉堡王"]})
        self.assertEqual({row["brand"] for row in result["options"]}, {"麦当劳", "汉堡王"})
        self.assertTrue(all(row["estimated"] and row["walkMins"] > 0 for row in result["options"]))

    def test_hours_in_campus_time_and_unknown_hours(self):
        args = {"brandsOrKeywords": ["KFC", "港岛记"]}
        at_open = find_meal_options({**args, "openNow": True, "atTime": "07:30"})
        self.assertEqual([row["brand"] for row in at_open["options"]], ["KFC"])
        self.assertEqual(find_meal_options({**args, "atTime": "23:00"})["options"], [])
        with patch("apps.mcp.dining.datetime") as clock:
            clock.now.return_value.strftime.return_value = "12:00"
            clock.now.return_value.weekday.return_value = 0
            self.assertEqual(find_meal_options({**args, "openNow": True})["atTime"], "12:00")
            self.assertEqual(clock.now.call_args.args[0].utcoffset(None).total_seconds(), 8 * 3600)

    def test_rejects_invalid_filters(self):
        for args in ({"atTime": "24:01"}, {"budgetMax": True}, {"maxWalkMins": 10},
                     {"brandsOrKeywords": "KFC"}, {"limit": 0}, {"openNow": "true"}):
            with self.subTest(args=args), self.assertRaises(ToolError) as error:
                find_meal_options(args)
            self.assertEqual(error.exception.data["code"], "invalid_request")
