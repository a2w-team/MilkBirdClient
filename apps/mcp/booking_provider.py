"""Local room inventory and HKUST-GZ Booking protocol adapter."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re
import sqlite3
from threading import Lock
from urllib.error import HTTPError


@dataclass(frozen=True)
class Slot:
    date: str
    start: str
    end: str

    def __post_init__(self):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.date):
            raise ValueError("invalid date")
        date.fromisoformat(self.date)
        for value in (self.start, self.end):
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("invalid time")
        if self.start >= self.end:
            raise ValueError("invalid time range")

    @property
    def day(self):
        return self.date.replace("-", "")

    @property
    def whole_day(self):
        return f"{self.day}0000-{self.day}2359"

    @property
    def compact(self):
        return f"{self.day}{self.start.replace(':', '')}-{self.day}{self.end.replace(':', '')}"

    @classmethod
    def from_preview(cls, preview):
        return cls(preview["date"], preview["start"], preview["end"])


@dataclass(frozen=True)
class Outcome:
    status: str
    provider_id: str | None = None


class ProviderError(Exception):
    """The provider did not return a usable result."""


class RoomProvider(ABC):
    @abstractmethod
    def search(self, member, slot, building=None, capacity=1, limit=20):
        """Return available rooms with normalized metadata."""

    @abstractmethod
    def submit(self, member, operation_id, preview, provider_id=None):
        """Attempt an approved mutation once."""

    @abstractmethod
    def reconcile(self, member, operation_id, preview, provider_id=None):
        """Observe the result of an earlier mutation without resubmitting."""


class MockRoomProvider(RoomProvider):
    ROOMS = (
        {"roomId": "e1-201", "name": "E1-201 会议室", "building": "E1", "capacity": 6, "hasWorkflow": False},
        {"roomId": "e1-308", "name": "E1-308 研讨室", "building": "E1", "capacity": 12, "hasWorkflow": True},
        {"roomId": "w2-102", "name": "W2-102 会议室", "building": "W2", "capacity": 8, "hasWorkflow": False},
    )

    def __init__(self, db=":memory:", *, timeout_rooms=()):
        self.db = sqlite3.connect(db, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS mock_provider_bookings (
            id TEXT PRIMARY KEY, member TEXT, room TEXT, day TEXT, start TEXT, end TEXT, status TEXT
        )""")
        self.lock = Lock()
        self.timeout_rooms = timeout_rooms

    def close(self):
        with self.lock:
            self.db.close()

    def _occupied(self, room, slot):
        return self.db.execute("""SELECT 1 FROM mock_provider_bookings
            WHERE room = ? AND day = ? AND start < ? AND end > ? AND status != 'cancelled'""",
            (room, slot.date, slot.end, slot.start)).fetchone() is not None

    def search(self, member, slot, building=None, capacity=1, limit=20):
        with self.lock:
            return [room.copy() for room in self.ROOMS
                    if (not building or room["building"] == building)
                    and room["capacity"] >= capacity and not self._occupied(room["roomId"], slot)][:limit]

    def submit(self, member, operation_id, preview, provider_id=None):
        room = next(room for room in self.ROOMS if room["roomId"] == preview["roomId"])
        slot = Slot.from_preview(preview)
        with self.lock, self.db:
            if preview["action"] == "cancel":
                cursor = self.db.execute("""UPDATE mock_provider_bookings SET status = 'cancelled'
                    WHERE id = ? AND member = ? AND status != 'cancelled'""", (provider_id, member))
                return Outcome("cancelled", provider_id) if cursor.rowcount else Outcome("failed")
            if self._occupied(room["roomId"], slot):
                return Outcome("failed")
            status = "provider_pending" if room["hasWorkflow"] else "booked"
            self.db.execute("INSERT INTO mock_provider_bookings VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (operation_id, member, room["roomId"], slot.date, slot.start, slot.end, status))
            if room["roomId"] in self.timeout_rooms:
                return Outcome("outcome_unknown")
            return Outcome(status, operation_id)

    def reconcile(self, member, operation_id, preview, provider_id=None):
        key = provider_id if preview["action"] == "cancel" else operation_id
        with self.lock:
            row = self.db.execute("SELECT status FROM mock_provider_bookings WHERE id = ? AND member = ?",
                                  (key, member)).fetchone()
        if row and (preview["action"] == "book" or row[0] == "cancelled"):
            return Outcome(row[0], key)
        return Outcome("outcome_unknown")


class HkustgzBookingProvider(RoomProvider):
    PREFIX = "/api/booking/booking/"
    PAGE_SIZE = 30
    REFRESH_MARGIN = 120

    def __init__(self, member, client):
        self.member = member
        self.client = client
        self.session_lock = Lock()

    @classmethod
    def from_checkout(cls, member, checkout, session_dir):
        checkout = Path(checkout).resolve()
        session_dir = Path(session_dir).resolve(strict=True)
        if not session_dir.is_dir() or session_dir == checkout:
            raise ValueError("Booking requires a separate local session directory")
        source = checkout / "booking_client.py"
        spec = spec_from_file_location("milkbird_local_booking_client", source)
        client = module_from_spec(spec)
        # Load source directly so the reference checkout stays read-only.
        exec(compile(source.read_bytes(), str(source), "exec"), vars(client))
        client.TOKEN_FILE = str(session_dir / ".token.json")
        client.SESSION_FILE = str(session_dir / ".session.json")
        return cls(member, client)

    def _token(self, member):
        if member != self.member:
            raise ProviderError("booking_account_not_configured")
        # Only use the local Booking access token or saved SSO session.
        with self.session_lock:
            try:
                token = self.client.load_token()
            except (RuntimeError, OSError, ValueError, KeyError):
                token = None
            if token and (self.client._exp_of(token) or 0) - datetime.now().timestamp() > self.REFRESH_MARGIN:
                return token
            try:
                token = self.client.refresh_from_session(verbose=False)["accessToken"]
            except (RuntimeError, OSError, ValueError, KeyError) as exc:
                raise ProviderError("booking_login_required") from exc
            if not token:
                raise ProviderError("booking_login_required")
            return token

    def _call(self, endpoint, body, token):
        try:
            response = self.client.api(self.PREFIX + endpoint, body, token=token, _retry=False)
        except HTTPError as error:
            error.close()
            raise
        if not isinstance(response, dict) or response.get("code") != 200:
            raise ProviderError("booking_provider_rejected")
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValueError("invalid Booking response")
        return data

    def _pages(self, endpoint, key, body, token):
        count = 0
        for page in range(1, 1001):
            data = self._call(endpoint, {**body, "page": page, "page_size": self.PAGE_SIZE}, token)
            rows = data[key]
            if not isinstance(rows, list):
                raise ValueError("invalid Booking pagination")
            yield from rows
            count += len(rows)
            total = data.get("count", data.get("total"))
            if not rows or (count >= total if total is not None else len(rows) < self.PAGE_SIZE):
                return
        raise ProviderError("booking_pagination_limit")

    def _detail(self, room, slot, token):
        return self._call("get_book_detail", {"room_key": room, "timeslot": slot.whole_day}, token)

    @staticmethod
    def _available(detail, slot):
        def minutes(hhmm):
            value = int(str(hhmm).replace(":", ""))
            return value // 100 * 60 + value % 100

        start, end = minutes(slot.start), minutes(slot.end)
        first = minutes(detail.get("book_start_time", 0))
        last = minutes(detail.get("book_end_time", 2359))
        granularity = int(detail.get("book_granularity") or 1)
        length = end - start
        minimum = int(detail.get("book_min_time") or 0)
        maximum = int(detail.get("book_max_time") or -1)
        if (detail.get("read_only") or start < first or end > last
                or (start - first) % granularity or length % granularity
                or length < minimum or (maximum > 0 and length > maximum)):
            return False
        for item in detail.get("timeslots") or []:
            if item.get("state") in ("", None, "deleted"):
                continue
            booked = _compact(item["timeslot"])
            if booked[:12] < slot.compact[13:] and booked[13:] > slot.compact[:12]:
                return False
        return True

    @staticmethod
    def _workflow(detail, slot):
        start, end = (int(t[:2]) * 60 + int(t[3:]) for t in (slot.start, slot.end))
        return bool(detail.get("has_workflow")) and end - start > int(detail.get("workflow_min_time") or 0)

    def search(self, member, slot, building=None, capacity=1, limit=20):
        token = self._token(member)
        rooms = []
        filters = {"building": building or "", "facility": [], "capacity": [], "floor": [],
                   "search_key": "", "room_type": [], "timeslot": [slot.whole_day],
                   "booking_timeslot": [slot.compact], "is_periodic": 0}
        try:
            for room in self._pages("get_room_list", "rooms", filters, token):
                room_capacity = int(room.get("capacity") or room.get("room_capacity") or 0)
                if room_capacity < capacity or room.get("read_only"):
                    continue
                key = room["room_key"]
                has_slots = bool(room.get("timeslots"))
                if has_slots and not self._available(room, slot):
                    continue
                detail = room
                if not has_slots or (room.get("has_workflow") and "workflow_min_time" not in room):
                    detail = {**room, **self._detail(key, slot, token)}
                    if not self._available(detail, slot):
                        continue
                rooms.append({
                    "roomId": key, "name": room.get("room_name_cn") or room.get("room_name") or room["room_code"],
                    "building": room.get("building_key") or room.get("room_path_cn") or building or "",
                    "capacity": room_capacity, "hasWorkflow": self._workflow(detail, slot),
                })
                if len(rooms) == limit:
                    break
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ProviderError("booking_provider_unavailable") from exc
        return rooms

    def submit(self, member, operation_id, preview, provider_id=None):
        slot = Slot.from_preview(preview)
        try:
            token = self._token(member)
            if preview["action"] == "cancel":
                if not provider_id:
                    return Outcome("failed")
                endpoint = "modify_account_booking"
                body = {"booking_key": provider_id, "subject": preview["title"],
                        "detail": "", "participants": [], "delete": 1}
                status = "cancelled"
            else:
                detail = self._detail(preview["roomId"], slot, token)
                if not self._available(detail, slot):
                    return Outcome("failed")
                pending = self._workflow(detail, slot)
                if pending != preview["hasWorkflow"]:
                    return Outcome("failed")
                endpoint = "do_booking"
                body = {"room_key": preview["roomId"], "subject": preview["title"],
                        "timeslots": [slot.compact], "detail": f"MilkBird {operation_id}",
                        "participants": [], "is_periodic": 0}
                status = "provider_pending" if pending else "booked"
        except (ProviderError, OSError, ValueError, TypeError, KeyError):
            return Outcome("failed")
        try:
            result = self._call(endpoint, body, token)
        except HTTPError as error:
            return Outcome("failed" if 400 <= error.code < 500 and error.code != 408 else "outcome_unknown")
        except ProviderError:
            return Outcome("failed")
        except (OSError, ValueError):
            return Outcome("outcome_unknown")
        if result.get("result") == 0:
            return Outcome("failed")
        if result.get("result") != 1:
            return Outcome("outcome_unknown")
        key = provider_id or result.get("booking_key")
        return Outcome(status, key) if key else self.reconcile(member, operation_id, preview)

    def reconcile(self, member, operation_id, preview, provider_id=None):
        try:
            token = self._token(member)
            slot = Slot.from_preview(preview)
            cancel = preview["action"] == "cancel"
            params = {"search_type": "canceled" if cancel else "all"}
            if not cancel:
                params.update(subject=preview["title"], timeslot=slot.compact)
            matches = []
            for record in self._pages("get_account_booking", "bookings", params, token):
                key = record["booking_key"]
                if cancel and key == provider_id:
                    return Outcome("cancelled", key)
                if cancel or record.get("detail") != f"MilkBird {operation_id}":
                    continue
                slots = record.get("timeslots", []) + record.get("request_timeslots", [])
                if not any(_compact(item["timeslot"]) == slot.compact
                           and (item.get("space_key") or item.get("room_key") or record.get("room_key")) == preview["roomId"]
                           for item in slots):
                    continue
                state = record.get("state")
                if state == "rejected":
                    matches.append(Outcome("failed"))
                elif state == "deleted":
                    matches.append(Outcome("cancelled", key))
                else:
                    pending = bool(record.get("request_timeslots")) and not record.get("timeslots")
                    matches.append(Outcome("provider_pending" if pending else "booked", key))
            if len(matches) == 1:
                return matches[0]
        except (ProviderError, OSError, ValueError, TypeError, KeyError):
            pass
        return Outcome("outcome_unknown")


def _compact(slot):
    if re.fullmatch(r"\d{12}-\d{12}", slot):
        return slot
    start, end = slot.split("~")
    initial = datetime.fromisoformat(start.strip())
    end = end.strip()
    final = datetime.fromisoformat(end if len(end) > 5 else f"{initial:%Y-%m-%d} {end}")
    return f"{initial:%Y%m%d%H%M}-{final:%Y%m%d%H%M}"
