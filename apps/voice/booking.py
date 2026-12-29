"""In-process adapter to the sibling booking-assistant. No agent confirmation tool."""

import os
import sys
import time
import uuid
from pathlib import Path

from dialogue import Draft, clock

ROOT = Path(os.environ.get("BOOKING_ROOT") or Path(__file__).resolve().parents[3] / "booking-assistant")
sys.path.insert(0, str(ROOT))
from assistant import daemon as booking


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
        booking.ROOM_CACHE.clear()
        if not live:
            self.school = SchoolFixture()
            booking.bc.api = self.school.api
            booking._remember_booking = lambda _: None

    def prepare(self, d: Draft):
        day = d.date.strftime("%Y%m%d")
        start, end = clock(d.start), clock(d.start + d.minutes)
        slot = day + start.replace(":", "") + "-" + day + end.replace(":", "")
        if self.live and not (ROOT / ".token.json").exists():
            return "请先登录学校预约系统。", None
        if self.live:
            self.session_version = (ROOT / ".token.json").stat().st_mtime_ns
        options = []
        for r in booking._scan_rooms(day):
            if r.get("read_only") or "会议" not in (r.get("room_type_cn") or ""):
                continue
            capacity = int(r.get("capacity") or 0)
            if capacity >= d.people and slot in booking.bc.free_slots(r, day, d.minutes):
                options.append((capacity, r["room_path_cn"], r["room_key"]))
        if not options:
            return "没找到空房，换个时间？", None
        options.sort()
        capacity, name, key = options[d.index % len(options)]
        preview = booking.reserve_room(key, start, end, d.subject, day)
        if not isinstance(preview, booking.Confirmation):
            booking.ROOM_CACHE.clear()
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
        return "选好啦，请核对后点确认。", (card, preview, time.monotonic() + preview.timeout)

    def confirm(self, nonce):
        if not self.pending or self.pending[0]["id"] != nonce:
            return "确认已失效，请重新查询。"
        card, preview, deadline = self.pending
        self.pending = None
        if time.monotonic() >= deadline:
            return "确认已过期，请重新查询。"
        if self.live and self.session_version != (ROOT / ".token.json").stat().st_mtime_ns:
            booking.ROOM_CACHE.clear()
            return "登录状态有变化，请重新查询。"
        result = preview.submit("")
        if result["status"] != "booked":
            return "未订成功，请重新查询。"
        return "预约成功！" if self.live else "演示预约成功，没实际下单。"
