"""In-process adapter to the sibling booking-assistant. No agent confirmation tool."""

import datetime as dt
import os
import re
import sys
import time
import uuid
from pathlib import Path

from dialogue import Draft, clock

ROOT = Path(os.environ.get("BOOKING_ROOT") or Path(__file__).resolve().parents[3] / "booking-assistant")
# The sibling also inserts its root. Keep its tests and helpers from shadowing ours.
_paths = sys.path[:]
try:
    sys.path.insert(0, str(ROOT))
    from assistant import daemon as booking
    from assistant import mcp_server as campus
finally:
    sys.path[:] = _paths


def invalidate():
    # The new assistant split the catalogue out of daemon.py.
    if hasattr(booking, "rooms"):
        booking.rooms.invalidate()
    else:
        booking.ROOM_CACHE.clear()


class SchoolFixture:
    """Only replace the upstream HTTP boundary, keeping the real reservation checks."""

    def __init__(self):
        self.orders = []
        self.rooms = [
            dict(
                room_key=f"R000000000{i}",
                room_path_cn=name,
                room_type_cn="会议室",
                capacity=capacity,
                book_granularity=30,
                book_start_time=800,
                book_end_time=2300,
            )
            for i, (name, capacity) in enumerate(
                [
                    ("科研楼 E1 · 129", 8),
                    ("科研楼 E2 · 305", 10),
                    ("教学楼 C1 · 208", 16),
                    ("科研楼 E3 · 201", 24),
                    ("科研楼 E1 · 5楼 · 501", 8),
                    ("科研楼 E1 · 5楼 · 502", 12),
                ]
            )
        ]

    def api(self, path, payload, **kwargs):
        def room(r):
            return dict(
                r,
                timeslots=[
                    {"timeslot": o["timeslots"][0], "state": "booking"}
                    for o in self.orders
                    if o["room_key"] == r["room_key"]
                ],
            )

        if path.endswith("/get_room_list"):
            data = dict(rooms=list(map(room, self.rooms)), count=len(self.rooms))
        elif path.endswith("/get_book_detail"):
            data = room(next(r for r in self.rooms if r["room_key"] == payload["room_key"]))
        elif path.endswith("/do_booking"):
            self.orders.append(payload)
            data = dict(result=1, booking_key=f"demo-{len(self.orders)}")
        else:
            raise RuntimeError("No such demo endpoint")
        return dict(code=200, data=data)


class Rooms:
    """One instance per worker process. Only the click handler can call confirm()."""

    def __init__(self, live=False):
        self.live = live
        self.pending = None
        self.cache_owner = None
        invalidate()
        if live:
            from campus_login import campus_network

            campus_network()
        else:
            self.school = SchoolFixture()
            booking.bc.api = self.school.api
            booking._remember_booking = lambda _: None

    def account(self):
        if not self.live:
            return "demo"
        try:
            if not booking.bc.ac.fresh(booking.bc.load_token(), 0):
                return None
            return (ROOT / ".token.json").stat().st_mtime_ns
        except (FileNotFoundError, RuntimeError):
            return None

    def scan(self, date):
        """Read-only. All booking-assistant cache access runs on one I/O thread."""
        owner = self.account()
        if owner != self.cache_owner:
            invalidate()
            self.cache_owner = owner
        if owner is None:
            return []
        day = date.strftime("%Y%m%d")
        rooms = booking.rooms.scan(day)[0] if hasattr(booking, "rooms") else booking._scan_rooms(day)
        if self.account() != owner:
            invalidate()
            raise RuntimeError("Account changed during room scan")
        return rooms

    def prepare(self, d: Draft, selected=None):
        day = d.date.strftime("%Y%m%d")
        start, end = clock(d.start), clock(d.start + d.minutes)
        slot = day + start.replace(":", "") + "-" + day + end.replace(":", "")
        owner = self.account()
        if owner is None:
            return "请先登录学校预约系统。", None
        options = []
        for r in self.scan(d.date):
            if r.get("read_only") or "会议" not in (r.get("room_type_cn") or ""):
                continue
            capacity = int(r.get("capacity") or 0)
            if capacity >= d.people and slot in booking.bc.free_slots(r, day, d.minutes):
                options.append((capacity, r["room_path_cn"], r["room_key"]))
        if not options:
            return "没找到空房，换个时间？", None
        options.sort()
        if selected is not None:
            chosen = next((v for v in options if v[2] == selected), None)
            if chosen is None:
                return "这个房间的时段已变化。", None
        else:
            chosen = options[d.index % len(options)]
        capacity, name, key = chosen
        preview = booking.reserve_room(key, start, end, d.subject, day)
        if self.account() != owner:
            invalidate()
            return "登录已变更，请重新查询。", None
        if not isinstance(preview, booking.Confirmation):
            invalidate()
            return "这个时段不可约，请换一个。", None
        nonce = uuid.uuid4().hex
        details = {x["label"]: x["value"] for x in preview.details}
        card = dict(
            id=nonce,
            room=details["房间"],
            date=details["日期"],
            time=f"{start} – {end}",
            subject=details["标题"],
            seats=f"{d.people} 人 · 可坐 {capacity} 人",
            count=len(options),
        )
        return "选好啦，请核对后点确认。", (card, preview, time.monotonic() + preview.timeout, owner)

    def confirm(self, nonce):
        if not self.pending or self.pending[0]["id"] != nonce:
            return "确认已失效，请重新查询。"
        card, preview, deadline, owner = self.pending
        self.pending = None
        if time.monotonic() >= deadline:
            return "确认已过期，请重新查询。"
        if self.account() != owner:
            invalidate()
            return "登录状态有变化，请重新查询。"
        result = preview.submit("")
        if result["status"] != "booked":
            return "未订成功，请重新查询。"
        return "预约成功！" if self.live else "演示预约成功，没实际下单。"

    def status(self):
        if not self.live:
            return {"status": "demo"}
        if self.account() is None:
            return {"status": "login_required"}
        campus.ensure_daemon()
        state = campus.call_tool("booking_status", {})["auth"]["state"]
        return {"status": "login_required" if state == "auth_required" else state}

    def schedule(self, room, date, minutes):
        if self.live:
            if self.account() is None:
                return {"status": "login_required"}
            campus.ensure_daemon()
            data = campus.call_tool(
                "room_schedule", dict(room=room, date=date, duration_minutes=minutes)
            )
        else:
            data = booking.room_schedule(room, date, minutes)
        # Do not forward booking titles, occupants, internal keys or login metadata.
        return dict(
            status="ok", room=data["room"], date=data["date"], free=data["free"][:48], demo=not self.live
        )

    def _recent(self, fields, minutes, owner):
        """Use the authenticated assistant for its fast, cached next-eight-hours query."""
        campus.ensure_daemon()
        data = campus.call_tool("free_rooms", {"duration_minutes": minutes, "limit": 200})
        if self.account() != owner:
            raise RuntimeError("Account changed")
        items = []
        for slot in data["items"]:
            if "会议" not in (slot.get("type") or ""):
                continue
            if int(slot.get("capacity") or 0) < fields.get("people", 0) or not location_matches(
                {"room_path_cn": slot["room"]}, fields
            ):
                continue
            start = dt.datetime.strptime(slot["free_from_ts"], "%Y%m%d%H%M")
            items.append(
                dict(
                    id=str(len(items) + 1),
                    room=slot["room"],
                    capacity=slot.get("capacity"),
                    date=start.date().isoformat(),
                    start=slot["free_from"],
                    end=slot["free_until"],
                    exact=False,
                )
            )
            if len(items) == 12:
                break
        if items:
            return dict(
                status="ok",
                items=items,
                sample_minutes=minutes,
                demo=False,
                as_of_sec_ago=data.get("query", {}).get("as_of_sec_ago"),
            ), {}
        # After hours the daemon has no near-term slots. Continue with the daily catalogue.

    def availability(self, fields, today):
        """Bounded public projections only. No attendee, title, owner or key goes to the model."""
        owner = self.account()
        if owner is None:
            return {"status": "login_required", "items": []}, {}
        requested = fields.get("date")
        day = dt.date.fromisoformat(requested) if requested else today
        minutes = fields.get("minutes") or 30
        if self.live and not requested and not fields.get("start"):
            recent = self._recent(fields, minutes, owner)
            if recent:
                return recent
        start = fields.get("start")
        requested_time = int(start[:2]) * 60 + int(start[3:]) if start else None
        options = []
        for offset in range(1 if requested else 2):
            date = day + dt.timedelta(days=offset)
            stamp = date.strftime("%Y%m%d")
            for room in self.scan(date):
                if room.get("read_only") or "会议" not in (room.get("room_type_cn") or ""):
                    continue
                seats = int(room.get("capacity") or 0)
                if seats < (fields.get("people") or 0) or not location_matches(room, fields):
                    continue
                times = booking.bc.free_slots(room, stamp, minutes)
                if not times:
                    continue

                def rank(slot):
                    t = int(slot[8:10]) * 60 + int(slot[10:12])
                    return (abs(t - requested_time) if start else t, t)

                for slot in sorted(times, key=rank)[:2]:
                    distance, t = rank(slot)
                    actual_end = int(slot[-4:-2]) * 60 + int(slot[-2:])
                    exact = bool(
                        requested
                        and start
                        and not distance
                        and fields.get("minutes")
                        and actual_end - t == minutes
                    )
                    name = room["room_path_cn"].strip().rstrip(" ,，")
                    item = dict(
                        room=name,
                        capacity=seats,
                        date=date.isoformat(),
                        start=clock(t),
                        end=clock(actual_end),
                        exact=exact,
                    )
                    options.append(((not exact, distance, seats, name), item, room["room_key"]))
            if options:
                break
        if self.account() != owner:
            raise RuntimeError("Account changed")
        items, keys = [], {}
        for _, item, key in sorted(options, key=lambda o: o[0])[:16]:
            ref = str(len(items) + 1)
            items.append(dict(id=ref, **item))
            if item["exact"]:
                keys[ref] = (key, owner)
        return dict(status="ok", items=items, sample_minutes=minutes, demo=not self.live), keys


def location_matches(room, fields):
    """Compare structured constraints to catalogue metadata, never to the user's utterance."""
    name = room["room_path_cn"]
    building = fields.get("building")
    if building:
        catalogue = f"{room.get('building_name_cn') or ''} {name}"
        if not re.search(
            r"(?<![A-Za-z0-9])" + re.escape(building) + r"(?![A-Za-z0-9])", catalogue, re.I
        ):
            return False
    floor = fields.get("floor")
    if floor is not None:
        level = str(room.get("floor") or room.get("floor_name_cn") or "")
        if not (
            level == str(floor)
            or re.search(rf"(?<!\d){floor}\s*(?:楼|层|F\b)", level + " " + name, re.I)
        ):
            return False
    return True
