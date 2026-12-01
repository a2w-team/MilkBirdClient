import io
import json
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import patch

from apps.mcp import dining
from apps.mcp.milkbird_mcp import find_meal_options, serve
from apps.mcp.tests.test_slice1a_e2e import eventually


FAST_FOOD = ["McDonald's", "肯德基", "Burger King"]
NOW = datetime(2026, 11, 30, 12, tzinfo=dining.CAMPUS_TZ)


def response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def picks(result):
    return [row for row in [result["pick"], result["backup"], *result["alternatives"]] if row]


class RecommendationTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"AMAP_MAPS_API_KEY": "", "MILKBIRD_DISABLE_LIVE_WEATHER": "1"})
        env.start()
        self.addCleanup(env.stop)
        clock = patch.object(dining, "datetime", wraps=datetime)
        clock.start().now.return_value = NOW
        self.addCleanup(clock.stop)

    def test_memory_diet_and_craving_change_the_default_pick(self):
        memory = {"homeBuilding": " E1 ", "diet": {"budgetDefault": 30,
                  "allergies": ["shellfish"], "dislikes": ["炸鸡"], "likes": ["蒸菜"]}}
        result = dining.recommend({"craving": "喝汤", "limit": 20}, memory)
        self.assertEqual(result["pick"]["brand"], "真功夫")
        self.assertIn("符合偏好：蒸菜", result["pick"]["reasons"])
        self.assertIn("符合今天想吃的：喝汤", result["pick"]["reasons"])
        self.assertIn("人均约 ¥30，在 ¥30 预算内", result["pick"]["reasons"])
        self.assertEqual(result["pick"]["walkMins"], 7)
        excluded = {row["placeId"]: row["reason"] for row in result["excluded"]}
        self.assertIn("shellfish", excluded["campus-catesun-c6"])
        kfc = next(row for row in picks(result) if row["brand"] == "KFC")
        self.assertIn("命中忌口：炸鸡", kfc["warnings"])
        scored_without_dislikes = dining.recommend({"candidateBrands": ["KFC"]},
                                                   {"homeBuilding": "E1", "diet": {"budgetDefault": 30}})
        self.assertEqual(kfc["score"], scored_without_dislikes["pick"]["score"] - 40)
        self.assertEqual(result["contextUsed"], {
            "mealType": "lunch", "atTime": "12:00", "nearBuilding": "E1", "budgetMax": 30,
            "weather": None, "sources": ["curated_campus_catalog"],
            "memoryFields": ["diet.allergies", "diet.likes", "diet.dislikes", "homeBuilding", "diet.budgetDefault"],
        })

    def test_recency_changes_fast_food_choice_and_matches_brand_aliases(self):
        options = {"candidateBrands": FAST_FOOD}
        defaults = {"homeBuilding": "E1", "diet": {"budgetDefault": 40}}
        baseline = dining.recommend(options, defaults)
        self.assertEqual(baseline["pick"]["brand"], "KFC")
        self.assertEqual({row["brand"] for row in picks(baseline)}, {"KFC", "麦当劳", "汉堡王"})
        for date, penalty, when in (("2026-11-30", 45, "今天"), ("2026-11-29", 28, "昨天"),
                                    ("2026-11-28", 12, "前天"), ("2026-11-27", 12, "3 天前")):
            with self.subTest(date=date):
                result = dining.recommend(options, {**defaults, "recentMeals": [
                    {"date": date, "meal": "lunch", "place": "肯德基（港科大广州 2A）"},
                    {"date": "2026-11-26", "meal": "dinner", "place": "KFC"},
                    {"date": "2026-12-01", "meal": "lunch", "place": "KFC"},
                ]})
                kfc = next(row for row in picks(result) if row["brand"] == "KFC")
                self.assertEqual(kfc["score"], baseline["pick"]["score"] - penalty)
                self.assertTrue(any(f"{when}刚吃过 肯德基" in warning for warning in kfc["warnings"]))
                self.assertIn("recentMeals", result["contextUsed"]["memoryFields"])
                if penalty == 28:
                    self.assertEqual(result["pick"]["brand"], "麦当劳")
                    self.assertEqual(set(result["externalMcpHints"]), {"mcd-mcp", "amap-maps"})

    def test_weather_and_delivery_reorder_candidates(self):
        args = {"candidateBrands": ["KFC", "麦当劳"]}
        memory = {"diet": {"likes": ["麦当劳"]}}
        dry = dining.recommend(args, memory)
        self.assertEqual(dry["pick"]["brand"], "麦当劳")
        for raining, hot, label in ((True, False, "下雨"), (False, True, "高温")):
            weather = {"raining": raining, "hot": hot, "summary": label}
            with self.subTest(weather=label), patch.object(dining.WEATHER, "current", return_value=weather):
                wet = dining.recommend(args, memory)
                self.assertEqual(wet["pick"]["brand"], "KFC")
                self.assertIn(f"当前{label}，优先校内室内可达", wet["pick"]["reasons"])
                self.assertIn(f"当前{label}，可考虑外卖", wet["pick"]["reasons"])
                self.assertIn(f"当前{label}，校外路程较远", wet["backup"]["warnings"])
                self.assertIn("open_meteo", wet["contextUsed"]["sources"])
        args = {"candidateBrands": ["森绿", "真功夫"]}
        self.assertEqual(dining.recommend(args, {"homeBuilding": "E2"})["pick"]["brand"], "森绿")
        self.assertEqual(dining.recommend({**args, "preferDelivery": True},
                                          {"homeBuilding": "E2"})["pick"]["brand"], "真功夫")

    def test_hours_walk_limits_and_explicit_defaults(self):
        unknown, closed, over_limit = "港岛记", "老友记", "麦当劳"
        result = dining.recommend({"atTime": "09:30", "candidateBrands": [unknown, closed, over_limit],
                                   "nearBuilding": "C1", "budgetMax": 50, "maxWalkMins": 20},
                                  {"homeBuilding": "E2", "diet": {"budgetDefault": 10}})
        self.assertEqual(result["pick"]["brand"], unknown)
        self.assertTrue(result["pick"]["hoursUnknown"])
        self.assertIsNone(result["backup"])
        self.assertEqual(result["contextUsed"]["memoryFields"], [])
        self.assertEqual(result["contextUsed"]["mealType"], "breakfast")
        reasons = [row["reason"] for row in result["excluded"]]
        self.assertTrue(any("营业时段" in reason for reason in reasons))
        self.assertTrue(any("分钟限制" in reason for reason in reasons))
        night = dining.recommend({"atTime": "01:00", "candidateBrands": ["老友记"]}, {})
        self.assertEqual(night["pick"]["brand"], "老友记")
        self.assertEqual(night["contextUsed"]["mealType"], "late_night")
        self.assertIsNone(dining.recommend({"atTime": "02:00", "candidateBrands": ["老友记"]}, {})["pick"])

    def test_published_weekday_hours_apply_to_both_tools(self):
        args = {"atTime": "07:30", "brandsOrKeywords": ["星巴克"]}
        self.assertEqual(dining.recommend(args, {})["pick"]["brand"], "星巴克")
        self.assertEqual(find_meal_options(args)["options"][0]["brand"], "星巴克")
        with patch.object(dining, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW.replace(day=29)  # Sunday in Beijing
            self.assertIsNone(dining.recommend(args, {})["pick"])
            self.assertEqual(find_meal_options(args)["options"], [])

    def test_live_poi_without_allergen_details_is_excluded_when_needed(self):
        live = dining.AmapDiningSource()
        candidate = live.normalize({"name": "南沙花生汤", "id": "one", "type": "餐饮服务;甜品店"})
        unknown = live.normalize({"name": "庆盛火锅", "id": "two", "type": "餐饮服务;中餐厅"})
        with patch.object(live, "search", return_value=[candidate, unknown]), patch.object(dining, "LIVE_SOURCES", (live,)):
            result = dining.recommend({"brandsOrKeywords": ["花生汤", "火锅"]}, {"diet": {"allergies": ["peanut"]}})
        self.assertIsNone(result["pick"])
        self.assertEqual([row["reason"] for row in result["excluded"]], ["过敏原提示：peanut", "缺少过敏原资料"])


class SourcesTest(unittest.TestCase):
    def test_open_meteo_request_normalization_cache_expiry_and_degradation(self):
        source = dining.OpenMeteoWeatherSource()
        payload = {"current": {"temperature_2m": 33, "precipitation": 0, "weather_code": 61,
                               "wind_speed_10m": 12, "time": "2026-11-30T12:00"}}
        with (patch.dict("os.environ", {"MILKBIRD_DISABLE_LIVE_WEATHER": "0"}),
              patch.object(dining, "urlopen", side_effect=[response(payload), TimeoutError(), response({})]) as request,
              patch.object(dining, "monotonic", return_value=0) as clock):
            result = source.current()
            self.assertEqual(result, {"tempC": 33, "raining": True, "hot": True,
                                      "summary": "下雨 33°C", "observedAt": "2026-11-30T12:00:00+08:00"})
            clock.return_value = 899
            self.assertEqual(source.current(), result)
            request.assert_called_once()
            url = urlsplit(request.call_args.args[0])
            self.assertEqual(url.netloc, "api.open-meteo.com")
            self.assertEqual(parse_qs(url.query), {
                "latitude": ["22.890"], "longitude": ["113.479"], "timezone": ["Asia/Shanghai"],
                "current": ["temperature_2m,precipitation,weather_code,wind_speed_10m"],
            })
            self.assertEqual(request.call_args.kwargs, {"timeout": 3})
            with patch.dict("os.environ", {"MILKBIRD_DISABLE_LIVE_WEATHER": "1"}):
                self.assertIsNone(source.current())
            clock.return_value = 900
            self.assertIsNone(source.current())
            self.assertIsNone(source.current())
            self.assertEqual(request.call_count, 3)

    def test_amap_request_normalization_cache_expiry_and_degradation(self):
        source = dining.AmapDiningSource()
        payload = {"status": "1", "pois": [
            {"id": "hotpot", "name": "潮汕牛肉火锅", "type": "餐饮服务;中餐厅;火锅店", "tag": "牛肉丸,清汤",
             "address": "东涌镇", "biz_ext": {"cost": "69.50"}, "distance": "1200"},
            {"id": "tea", "name": "霸王茶姬（南沙店）", "type": "餐饮服务;冷饮店", "biz_ext": []},
            {"id": [], "name": "空 POI"},
        ]}
        with (patch.dict("os.environ", {"AMAP_MAPS_API_KEY": "fixture"}),
              patch.object(dining, "urlopen", side_effect=[response(payload), TimeoutError(),
                                                           response({"status": "0"})]) as request,
              patch.object(dining, "monotonic", return_value=100) as clock):
            rows = source.search(["火锅"])
            self.assertEqual(len(rows), 2)
            hotpot, tea = rows
            self.assertEqual((hotpot["source"], hotpot["avgPrice"], hotpot["distanceM"]),
                             ("amap_live_poi", 69.5, 1200))
            self.assertEqual(hotpot["mealTypes"], ["lunch", "dinner"])
            self.assertIn("清汤", hotpot["tags"])
            self.assertEqual(tea["mealTypes"], ["coffee"])
            self.assertIsNone(tea["avgPrice"])
            self.assertEqual(tea["openHours"], [])
            self.assertFalse(tea["deliveryAvailable"])
            clock.return_value = 699
            self.assertEqual(source.search(["火锅"]), rows)
            request.assert_called_once()
            url = urlsplit(request.call_args.args[0])
            self.assertEqual((url.netloc, url.path), ("restapi.amap.com", "/v3/place/around"))
            query = parse_qs(url.query)
            for key, expected in (("key", "fixture"), ("types", "050000"),
                                  ("location", "113.479,22.890"), ("keywords", "火锅")):
                self.assertEqual(query[key], [expected])
            self.assertEqual(request.call_args.kwargs, {"timeout": 5})
            clock.return_value = 700
            self.assertEqual(source.search(["火锅"]), [])
            self.assertEqual(source.search([]), [])
            self.assertNotIn("keywords", parse_qs(urlsplit(request.call_args.args[0]).query))
            with patch.dict("os.environ", {"AMAP_MAPS_API_KEY": ""}):
                self.assertEqual(source.search(["火锅"]), [])
            self.assertEqual(request.call_count, 3)

    def test_amap_multi_brand_queries_are_separate_and_sources_are_merged(self):
        source = dining.AmapDiningSource()

        def fetch(url, *, timeout):
            keyword = parse_qs(urlsplit(url).query)["keywords"][0]
            matches = {"KFC": [{"id": "kfc-campus", "name": "肯德基（香港科技大学店）", "address": "2A 栋"}],
                       "麦当劳": [
                           {"id": "mcd-q", "name": "McDonald's(庆盛安置区店)", "distance": "1300"},
                           {"id": "mcd-d", "name": "麦当劳(东涌店)", "distance": "2000"},
                       ]}
            return response({"status": "1", "pois": matches[keyword]})

        with (patch.dict("os.environ", {"AMAP_MAPS_API_KEY": "fixture", "MILKBIRD_DISABLE_LIVE_WEATHER": "1"}),
              patch.object(dining, "urlopen", side_effect=fetch) as request,
              patch.object(dining, "LIVE_SOURCES", (source,))):
            result = find_meal_options({"brandsOrKeywords": ["KFC", "McDonald's"]})
            self.assertEqual(request.call_count, 2)
            self.assertEqual(find_meal_options({"brandsOrKeywords": ["麦当劳", "肯德基"]})["sources"],
                             result["sources"])
            recommendation = dining.recommend({"candidateBrands": ["麦当劳", "肯德基"], "atTime": "12:00"}, {})
            self.assertEqual([row["brand"] for row in picks(recommendation)], ["KFC", "麦当劳"])
            self.assertEqual(request.call_count, 2)
        self.assertEqual(result["source"], "curated_campus_catalog")
        self.assertEqual(result["confidence"], "mixed_sources")
        options = {row["placeId"]: row for row in result["options"]}
        self.assertEqual(set(options), {"campus-kfc-2a", "mcdonalds-qingsheng", "amap-mcd-d"})
        self.assertEqual(options["mcdonalds-qingsheng"]["sources"], ["curated_campus_catalog", "amap_live_poi"])
        self.assertIn("麦麸", options["mcdonalds-qingsheng"]["allergenHints"])
        self.assertEqual(options["amap-mcd-d"]["source"], "amap_live_poi")
        self.assertEqual(options["campus-kfc-2a"]["openHours"], ["07:30-23:00"])


class DiningProtocolTest(unittest.TestCase):
    def test_json_rpc_recommendation_and_expected_member_guard(self):
        for version, configured in (("2025-11-25", ""), ("2024-11-05", "alice")):
            with self.subTest(version=version):
                self.check_protocol(version, configured)

    def check_protocol(self, version, configured):
        frames = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": version}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "recommend_meal"}},
            {"id": 4, "method": "tools/call", "params": {"name": "recommend_meal",
                                                        "arguments": {"candidateBrands": "KFC"}}},
            {"id": 5, "method": "tools/call", "params": {"name": "recommend_meal",
                                                        "arguments": {"atTime": "12:00"}}},
        ]
        out = io.StringIO()

        def requests():
            for frame in frames:
                yield json.dumps({"jsonrpc": "2.0", **frame}).encode()
                if "id" in frame:
                    eventually(lambda: out.getvalue().count("\n"), lambda n: n >= frame["id"])

        replies = [
            {"ok": True, "action": "get_personal_memory", "data": {"homeBuilding": "E1",
                                                                  "diet": {"budgetDefault": 32}}},
            {"ok": False, "code": "session_changed", "message": "Account changed."},
        ]
        if not configured:
            replies.insert(0, {"ok": True, "action": "status", "data": {"member": {"id": "alice"}}})
        env = {"MILKBIRD_EXPECTED_MEMBER_ID": configured, "MILKBIRD_DISABLE_LIVE_WEATHER": "1",
               "AMAP_MAPS_API_KEY": ""}
        with (patch.dict("os.environ", env), patch("sys.stdin", buffer=requests()), patch("sys.stdout", out),
              patch.object(dining, "datetime", wraps=datetime) as clock,
              patch("apps.mcp.milkbird_mcp.socket.socket") as socket):
            clock.now.return_value = NOW
            client = socket.return_value.__enter__.return_value
            stream = client.makefile.return_value.__enter__.return_value
            stream.readline.side_effect = [(json.dumps(reply) + "\n").encode() for reply in replies]
            serve()
        results = {reply["id"]: reply for reply in map(json.loads, out.getvalue().splitlines())}
        tool = next(tool for tool in results[2]["result"]["tools"] if tool["name"] == "recommend_meal")
        self.assertEqual(tool["inputSchema"]["required"], [])
        success, switched = (results[i]["result"] for i in (3, 5))
        self.assertFalse(success["isError"])
        output = json.loads(success["content"][0]["text"])
        self.assertIsNotNone(output["pick"])
        self.assertEqual(output["contextUsed"]["nearBuilding"], "E1")
        self.assertEqual(output["contextUsed"]["budgetMax"], 32)
        self.assertEqual("structuredContent" in success, version == "2025-11-25")
        if version == "2025-11-25":
            self.assertEqual(success["structuredContent"], output)
        self.assertEqual(results[4]["error"]["code"], -32602)
        self.assertTrue(switched["isError"])
        self.assertEqual(json.loads(switched["content"][0]["text"])["code"], "session_changed")
        sent = [json.loads(call.args[0]) for call in client.sendall.call_args_list]
        expected = [{"version": 1, "action": "get_personal_memory", "payload": {}, "expectedMemberId": "alice"}] * 2
        if not configured:
            expected.insert(0, {"version": 1, "action": "status", "payload": {}})
        self.assertEqual(sent, expected)
