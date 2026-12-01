"""Campus dining sources and explainable meal ranking."""
from abc import ABC, abstractmethod
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
import json
from math import isfinite
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from urllib.request import urlopen

CAMPUS_TZ = timezone(timedelta(hours=8))
CATALOG_PATH = Path(__file__).with_name("data") / "hkustgz_dining.json"
MEAL_TYPES = ("breakfast", "lunch", "dinner", "late_night", "coffee")
MEAL_LABELS = dict(zip(MEAL_TYPES, ("早餐", "午餐", "晚餐", "夜宵", "咖啡茶饮")))
BRAND_ALIASES = {
    "KFC": ("肯德基",), "麦当劳": ("McDonald's", "McDonalds", "麦记"),
    "汉堡王": ("Burger King", "BK"), "星巴克": ("Starbucks",),
    "瑞幸": ("瑞幸咖啡", "Luckin Coffee"),
}
ALLERGEN_ALIASES = (
    ("花生", "peanut", "peanuts"), ("坚果", "核桃", "腰果", "杏仁", "nut", "nuts", "tree nut"),
    ("海鲜", "虾", "蟹", "贝类", "鱼", "seafood", "shellfish"),
    ("乳制品", "牛奶", "奶制品", "奶茶", "乳糖", "dairy", "milk"),
    ("麦麸", "麸质", "小麦", "gluten", "wheat"),
    ("鸡蛋", "蛋类", "egg", "eggs"), ("大豆", "豆制品", "soy"),
)
TIME_WINDOW = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)"


def key(value):
    return re.sub(r"[\W_]+", "", value.casefold())


def brand_of(name):
    normalized = key(name)
    for brand, aliases in BRAND_ALIASES.items():
        if any(normalized.startswith(key(alias)) for alias in (brand, *aliases)):
            return brand
    return re.split(r"[（(]", name, maxsplit=1)[0].strip()


def brand_words(place):
    brand = place["brand"]
    return [brand, *BRAND_ALIASES.get(brand, ())]


def contains(term, words):
    # Exclude partial matches of Latin words such as "nut" in "peanut".
    if term.isascii():
        pattern = rf"(?<![a-z0-9]){re.escape(term.casefold())}(?![a-z0-9])"
        return any(re.search(pattern, word.casefold()) for word in words)
    return any(term.casefold() in word.casefold() for word in words)


def request_json(endpoint, params, timeout):
    with urlopen(f"{endpoint}?{urlencode(params)}", timeout=timeout) as response:
        return json.load(response)


class CachedLookup:
    def __init__(self, ttl, size):
        self.ttl = ttl
        self.size = size
        self.entries = OrderedDict()
        self.lock = Lock()

    def get(self, query, load):
        with self.lock:
            if query in self.entries:
                expires, value = self.entries[query]
                if monotonic() < expires:
                    self.entries.move_to_end(query)
                    return value
        try:
            value = load()
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            return None
        with self.lock:
            self.entries[query] = (monotonic() + self.ttl, value)
            self.entries.move_to_end(query)
            if len(self.entries) > self.size:
                self.entries.popitem(last=False)
        return value


class OpenMeteoWeatherSource:
    source = "open_meteo"

    def __init__(self):
        self.cache = CachedLookup(15 * 60, 1)

    def current(self):
        if os.getenv("MILKBIRD_DISABLE_LIVE_WEATHER") == "1":
            return None
        return self.cache.get(None, self.fetch)

    def fetch(self):
        payload = request_json("https://api.open-meteo.com/v1/forecast", {
            "latitude": "22.890", "longitude": "113.479", "timezone": "Asia/Shanghai",
            "current": "temperature_2m,precipitation,weather_code,wind_speed_10m",
        }, timeout=3)["current"]
        temp = float(payload["temperature_2m"])
        if not isfinite(temp):
            return None
        code = int(payload["weather_code"])
        raining = float(payload["precipitation"]) > 0 or code in {
            51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99,
        }
        condition = "下雨" if raining else {0: "晴", 1: "少云", 2: "多云", 3: "阴", 45: "雾", 48: "雾"}.get(code, "当前")
        observed = datetime.fromisoformat(payload["time"]).replace(tzinfo=CAMPUS_TZ)
        return {"tempC": temp, "raining": raining, "hot": temp >= 33,
                "summary": f"{condition} {temp:g}°C", "observedAt": observed.isoformat()}


class DiningSource(ABC):
    source = ""

    @abstractmethod
    def search(self, terms):
        """Return normalized place dictionaries for the specified public search terms."""


class AmapDiningSource(DiningSource):
    source = "amap_live_poi"

    def __init__(self):
        self.cache = CachedLookup(10 * 60, 32)

    def search(self, terms):
        api_key = os.getenv("AMAP_MAPS_API_KEY", "").strip()
        if not api_key:
            return []
        keywords = sorted({brand_of(term.strip()) for term in terms}) or [""]

        def lookup(keyword):
            return self.cache.get((api_key, keyword), lambda: self.fetch(api_key, keyword)) or []

        if len(keywords) == 1:
            return lookup(keywords[0])
        with ThreadPoolExecutor(max_workers=4) as pool:
            return [place for rows in pool.map(lookup, keywords) for place in rows]

    def fetch(self, api_key, keywords):
        params = {"key": api_key, "location": "113.479,22.890", "radius": 6000,
                  "types": "050000", "offset": 25, "extensions": "all", "sortrule": "distance"}
        if keywords:
            params["keywords"] = keywords
        payload = request_json("https://restapi.amap.com/v3/place/around", params, timeout=5)
        if payload["status"] != "1" or not isinstance(payload.get("pois"), list):
            return []
        return [self.normalize(poi) for poi in payload["pois"] if isinstance(poi, dict)
                and all(isinstance(poi.get(field), str) and poi[field].strip() for field in ("id", "name"))]

    def normalize(self, poi):
        def field(name):
            value = poi.get(name)
            return value.strip() if isinstance(value, str) else ""

        name = field("name")
        brand = brand_of(name)
        tags = list(filter(None, field("type").split(";")))
        tags.extend(filter(None, re.split(r"[,，;]", field("tag"))))
        description = " ".join([name, *tags])
        beverage = any(word in description for word in ("咖啡", "奶茶", "茶饮", "冷饮", "星巴克", "霸王茶姬"))
        meals = ["coffee"] if beverage else ["lunch", "dinner"]
        if not beverage and any(word in description for word in ("早餐", "包子", "粥", "早点")):
            meals.append("breakfast")
        if any(word in description for word in ("夜宵", "宵夜", "烧烤", "大排档")):
            meals.append("late_night")
        if brand in ("KFC", "麦当劳", "汉堡王"):
            tags.extend(["汉堡", "快餐"])
            if brand in ("KFC", "麦当劳"):
                tags.append("炸鸡")
        biz = poi.get("biz_ext")
        biz = biz if isinstance(biz, dict) else {}
        cost = biz.get("cost")
        price = float(cost) if re.fullmatch(r"\d{1,5}(?:\.\d{1,2})?", str(cost)) else None
        hours = biz.get("opentime") or field("opentime")
        windows = hours.split(";") if isinstance(hours, str) else []
        # Date-specific text can't be represented by the catalog's daily windows.
        windows = windows if all(re.fullmatch(TIME_WINDOW, window) for window in windows) else []
        distance = field("distance")
        place = {"placeId": f"amap-{field('id')}", "name": name, "brand": brand,
                 "area": field("address") or "南沙周边", "indoorCampus": False, "deliveryAvailable": False,
                 "mealTypes": meals, "walkMinsByBuilding": {}, "openHours": windows, "avgPrice": price,
                 "tags": tags, "allergenHints": [], "source": self.source,
                 "estimated": True, "externalMcpHint": "mcd-mcp" if brand == "麦当劳" else "amap-maps"}
        if distance.isascii() and distance.isdecimal():
            place["distanceM"] = int(distance)
        return place


LIVE_SOURCES = (AmapDiningSource(),)
WEATHER = OpenMeteoWeatherSource()


def same_place(local, live):
    if live["placeId"] in (local["placeId"], local.get("poiId")):
        return True
    if key(local["name"]) == key(live["name"]) and (
            local["source"] == "curated_campus_catalog" or key(local["area"]) == key(live["area"])):
        return True
    if (key(local["brand"]) != key(live["brand"])
            and not key(live["name"]).startswith(key(local["brand"]))):
        return False
    # Match a shared branch marker while keeping different branches of a chain.
    branches = [re.search(r"[（(]([^）)]+)", p["name"]) for p in (local, live)]
    local_branch, live_branch = [key(branch[1]).removesuffix("店") if branch else "" for branch in branches]
    if min(len(local_branch), len(live_branch)) >= 2 and (
            local_branch in live_branch or live_branch in local_branch):
        return True
    for marker in local.get("branchKeywords", []):
        if contains(marker, [live["name"], live["area"]]):
            return True
    return False


def collect(terms, live_sources=None):
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    places = [{**place, "source": catalog["source"]} for place in catalog["places"]]
    sources = [catalog["source"]]
    for source in LIVE_SOURCES if live_sources is None else live_sources:
        rows = source.search(terms)
        if rows:
            sources.append(source.source)
        for row in rows:
            match = next((i for i, place in enumerate(places) if same_place(place, row)), None)
            if match is None:
                places.append(row)
                continue
            place = places[match]
            merged = {**place, "sources": list(dict.fromkeys([*place.get("sources", [place["source"]]), row["source"]])),
                      "poiId": row["placeId"], "tags": list(dict.fromkeys([*place["tags"], *row["tags"]])),
                      "allergenHints": list(dict.fromkeys([*place["allergenHints"], *row["allergenHints"]]))}
            if row["openHours"] and (not place["openHours"] or place.get("hoursEstimated")):
                merged.update(openHours=row["openHours"], hoursEstimated=False)
            if place["avgPrice"] is None:
                merged["avgPrice"] = row["avgPrice"]
            if "distanceM" in row:
                merged["distanceM"] = row["distanceM"]
            merged.pop("availabilityNote", None)
            places[match] = merged
    return catalog, places, sources


def is_open(place, clock, weekday):
    special = place.get("openHoursByDay", {})
    windows = special.get(str(weekday), special.get("weekdays" if weekday < 5 else "weekend", place["openHours"]))
    for window in windows:
        start, end = window.split("-")
        if (start <= clock < end if start <= end else clock >= start or clock < end):
            return True
    return False


def place_words(place):
    return [place["name"], *brand_words(place), *place["tags"]]


def find_options(arguments):
    building = arguments.get("nearBuilding", "").strip().upper()
    terms = {term.strip().casefold() for term in arguments.get("brandsOrKeywords", [])}
    clock = arguments.get("atTime")
    now = datetime.now(CAMPUS_TZ)
    if arguments.get("openNow") and clock is None:
        clock = now.strftime("%H:%M")
    walk_limit = arguments.get("maxWalkMins")
    budget = arguments.get("budgetMax")
    catalog, places, sources = collect(terms)
    matches = []
    for place in places:
        walk, price = place["walkMinsByBuilding"].get(building), place["avgPrice"]
        if walk_limit is not None and (walk is None or walk > walk_limit):
            continue
        if budget is not None and (price is None or price > budget):
            continue
        if clock and not is_open(place, clock, now.weekday()):
            continue
        words = [word.casefold() for word in place_words(place)]
        score = sum(2 if term in words else int(any(term in word for word in words)) for term in terms)
        if terms and score == 0:
            continue
        rank = (walk is None, walk or 0, -score, place["placeId"])
        matches.append((rank, {**place, "walkMins": walk}))
    matches.sort(key=lambda item: item[0])
    return {"source": catalog["source"], "observedAt": catalog["observedAt"],
            "confidence": "catalog_static" if len(sources) == 1 else "mixed_sources",
            "sources": sources, "dataNotes": catalog["dataNotes"], "atTime": clock,
            "options": [place for _, place in matches[:arguments.get("limit", 5)]]}


def infer_meal(clock):
    if "05:00" <= clock < "10:30":
        return "breakfast"
    if "10:30" <= clock < "14:00":
        return "lunch"
    if "14:00" <= clock < "17:00":
        return "coffee"
    if "17:00" <= clock < "21:00":
        return "dinner"
    return "late_night"


def recent_meals(memory, today):
    history = []
    for meal in memory.get("recentMeals", []):
        age = (today - date.fromisoformat(meal["date"])).days
        if 0 <= age < 7:
            history.append((age, meal["place"]))
    return sorted(history)


def allergen_match(allergy, words):
    aliases = next((group for group in ALLERGEN_ALIASES if key(allergy) in map(key, group)), (allergy,))
    return any(contains(term, words) for term in aliases)


def rank_place(place, walk, price, budget, meal, diet, craving, history, weather, prefer_delivery):
    score, reasons, warnings = 0, [], []

    def adjust(points, message):
        nonlocal score
        score += points
        (reasons if points >= 0 else warnings).append(message)

    words = place_words(place)
    for age, past_place in history:
        if key(past_place) == key(place["name"]) or key(brand_of(past_place)) == key(place["brand"]) or any(
                contains(alias, [past_place]) for alias in brand_words(place)):
            when = ("今天", "昨天", "前天", "3 天前")[age] if age <= 3 else f"{age} 天前"
            penalty = (45, 28, 12, 12)[age] if age <= 3 else 0
            if penalty:
                adjust(-penalty, f"{when}刚吃过 {past_place}")
            else:
                warnings.append(f"{when}吃过 {past_place}")
            break

    likes = [term for term in diet.get("likes", []) if contains(term, words)]
    dislikes = [term for term in diet.get("dislikes", []) if contains(term, words)]
    if likes:
        adjust(15, f"符合偏好：{'、'.join(likes)}")
    if dislikes:
        adjust(-40, f"命中忌口：{'、'.join(dislikes)}")
    craving_words = re.split(r"[、，,；;\s]+", craving)
    craving_matches = [term for term in craving_words if term and contains(
        {"喝汤": "汤", "想喝汤": "汤"}.get(term, term), words)]
    if craving_matches:
        adjust(22, f"符合今天想吃的：{'、'.join(craving_matches)}")

    if meal in place["mealTypes"]:
        adjust(20, f"适合{MEAL_LABELS[meal]}")
    else:
        adjust(-15, f"目录未标注{MEAL_LABELS[meal]}供应")
    if budget is not None:
        if price is None:
            warnings.append("人均价未知，无法核对预算")
        elif price <= budget:
            adjust(12, f"人均约 ¥{price:g}，在 ¥{budget} 预算内")
        else:
            adjust(-min(28, 12 + round(price - budget)), f"人均约 ¥{price:g}，超过 ¥{budget} 预算")
    if walk is not None:
        points = max(-22, 17 - walk)
        adjust(points, f"步行约 {walk} 分钟")
    elif place["indoorCampus"]:
        adjust(4, "校内室内可达")

    delivery = place["deliveryAvailable"]
    if prefer_delivery and delivery:
        adjust(18, "符合外卖偏好")
    if weather and (weather["raining"] or weather["hot"]):
        condition = "下雨" if weather["raining"] else "高温"
        if place["indoorCampus"]:
            adjust(18, f"当前{condition}，优先校内室内可达")
        if delivery:
            adjust(10, f"当前{condition}，可考虑外卖")
        known_walk = walk if walk is not None else min(place["walkMinsByBuilding"].values(), default=0)
        if not place["indoorCampus"] and (known_walk > 15 or place.get("distanceM", 0) > 1000):
            adjust(-20, f"当前{condition}，校外路程较远")
    if not place["openHours"]:
        adjust(-8, "营业时段未知，出发前核对")
    elif place.get("hoursEstimated"):
        warnings.append("营业时段为估算")
    if place.get("availabilityNote"):
        warnings.append(place["availabilityNote"])
    if diet.get("allergies"):
        warnings.append("点餐前向门店核对配料和交叉接触")
    return score, reasons, warnings


def recommend(arguments, memory):
    now = datetime.now(CAMPUS_TZ)
    clock = arguments.get("atTime", now.strftime("%H:%M"))
    meal = arguments.get("mealType", infer_meal(clock))
    diet = memory.get("diet", {})
    memory_fields = [f"diet.{field}" for field in ("allergies", "likes", "dislikes") if diet.get(field)]
    building = arguments.get("nearBuilding", memory.get("homeBuilding", "")).strip().upper()
    if building and "nearBuilding" not in arguments:
        memory_fields.append("homeBuilding")
    budget = arguments.get("budgetMax", diet.get("budgetDefault"))
    if budget is not None and "budgetMax" not in arguments:
        memory_fields.append("diet.budgetDefault")
    history = recent_meals(memory, now.date())
    if history:
        memory_fields.append("recentMeals")

    terms = [term.strip() for term in arguments.get("brandsOrKeywords", [])]
    brands = {key(brand_of(term.strip())) for term in arguments.get("candidateBrands", [])}
    craving = arguments.get("craving", "").strip()
    # Memory and free-form cravings stay local. Only explicit search terms go to Amap.
    _, places, sources = collect(arguments.get("candidateBrands") or terms)
    weather = WEATHER.current()
    if weather:
        sources.append(WEATHER.source)
    walk_limit = arguments.get("maxWalkMins")
    ranked, excluded = [], []
    for place in places:
        if brands and key(place["brand"]) not in brands:
            continue
        words = place_words(place)
        if terms and not any(contains(term, words) for term in terms):
            continue
        allergens = [term for term in diet.get("allergies", [])
                     if allergen_match(term, [*place["allergenHints"], *words])]
        walk, price = place["walkMinsByBuilding"].get(building), place["avgPrice"]
        reason = None
        if allergens:
            reason = f"过敏原提示：{'、'.join(allergens)}"
        elif diet.get("allergies") and not place["allergenHints"]:
            reason = "缺少过敏原资料"
        elif place["openHours"] and not is_open(place, clock, now.weekday()):
            qualifier = "估算" if place.get("hoursEstimated") else "目录所列"
            reason = f"{clock} 超出{qualifier}营业时段"
        elif walk_limit is not None and (walk is None or walk > walk_limit):
            reason = "步行时间未知" if walk is None else f"步行约 {walk} 分钟，超过 {walk_limit} 分钟限制"
        if reason:
            excluded.append({"placeId": place["placeId"], "name": place["name"], "reason": reason})
            continue
        score, reasons, warnings = rank_place(place, walk, price, budget, meal, diet, craving, history,
                                             weather, arguments.get("preferDelivery", False))
        ranked.append({**{field: place[field] for field in ("placeId", "name", "brand", "area", "source",
                       "indoorCampus", "deliveryAvailable", "estimated")}, "avgPrice": price, "walkMins": walk,
                       "hoursUnknown": not place["openHours"], "score": score, "reasons": reasons,
                       "warnings": warnings, "sources": place.get("sources", [place["source"]]),
                       "externalMcpHint": place.get("externalMcpHint"), "distanceM": place.get("distanceM")})
    ranked.sort(key=lambda row: (-row["score"], row["walkMins"] is None, row["walkMins"] or 0,
                                 row["distanceM"] is None, row["distanceM"] or 0, row["placeId"]))
    if len(brands) > 1:
        best_by_brand = {}
        for place in ranked:
            best_by_brand.setdefault(key(place["brand"]), place)
        ranked = list(best_by_brand.values())
    ranked = ranked[:arguments.get("limit", 3)]
    hints = {}
    for place in ranked[:2]:
        hint = place["externalMcpHint"]
        if hint == "mcd-mcp":
            hints[hint] = "查询优惠、活动、菜单或热量；下单、领券或核销前须由用户确认。"
        elif hint and hint != "amap-maps":
            hints[hint] = "可只读查询菜单、价位或配送；写操作须由用户确认。"
        if hint == "amap-maps" or not place["indoorCampus"]:
            hints["amap-maps"] = "查询步行路线或探索周边门店。"
    return {"pick": ranked[0] if ranked else None, "backup": ranked[1] if len(ranked) > 1 else None,
            "alternatives": ranked[2:], "excluded": excluded, "externalMcpHints": hints,
            "contextUsed": {"memoryFields": memory_fields, "mealType": meal, "nearBuilding": building or None,
                            "budgetMax": budget, "atTime": clock, "weather": weather, "sources": sources}}
