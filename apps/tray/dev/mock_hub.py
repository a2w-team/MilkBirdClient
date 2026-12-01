"""Loopback Hub for the Tray developer preview."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import json
import os
from pathlib import Path
import re
import secrets
from threading import Condition
from time import monotonic
from urllib.parse import parse_qs, unquote, urlsplit

from personal_hub import MockError, PersonalStore, sha256, timestamp
from apps.mcp.booking_provider import HkustgzBookingProvider, MockRoomProvider

DOMAINS = ("hkust-gz.edu.cn", "connect.hkust-gz.edu.cn")
CODE = "123456"
CODE_TTL = 600



class Demo:
    def __init__(self, member):
        self.member = member
        self.demands = {
            "food": {
                "id": "food", "title": "今晚南门约火锅", "status": "open", "version": 2,
                "category": "dining", "campus": "东校区", "location": "南门",
                "summary": "下课后一起吃火锅，人均 80 元以内。",
                "partySize": {"min": 2, "max": 4}, "preferences": {"预算": "¥80 / 人"},
                "expiresAt": timestamp(hours=6), "createdAt": timestamp(hours=-1),
            },
            "sports": {
                "id": "sports", "title": "周末双打缺一位搭档", "status": "open",
                "category": "sports", "campus": "东校区", "location": "体育馆",
                "expiresAt": timestamp(hours=28), "createdAt": timestamp(hours=-2),
            },
            "study": {
                "id": "study", "title": "找同学一起复习概率论", "status": "matched",
                "category": "study", "campus": "东校区", "location": "图书馆",
                "expiresAt": timestamp(hours=18), "createdAt": timestamp(hours=-3),
            },
            "coffee": {
                "id": "coffee", "title": "找一家课间能坐的咖啡店", "status": "completed",
                "category": "dining", "campus": "东校区", "createdAt": timestamp(days=-1),
            },
        }
        self.responses = {
            "food-link": {
                "id": "food-link", "kind": "link", "title": "南门餐饮指南", "source": "示例链接",
                "why": "从南门步行约 6 分钟，有双人套餐。", "url": "https://example.com/",
            },
            "food-note": {
                "id": "food-note", "kind": "richtext", "title": "来自同学的点单建议",
                "source": "校园互助", "content": "19:00 后通常要排队。\n想赶上晚自习的话，可以在 18:30 前到。",
            },
            "food-card": {
                "id": "food-card", "kind": "html_card", "title": "集合安排", "source": "示例卡片",
                "html": "<strong>18:30 · 东校区南门</strong><p>在门口长椅附近等，齐人后一起出发。</p>",
            },
        }
        self.matches = {}
        self.rooms = {}
        self.messages = {}
        self.events = []
        sports = self.demands["sports"]
        self.matches["sports-match"] = {
            "id": "sports-match", "myDemandId": sports["id"], "myDecision": "pending",
            "status": "pending", "reason": "同校区，周末都有空", "roomId": "",
            "participants": [
                {**self.participant(member), "demandId": sports["id"], "decision": "pending"},
                {"memberId": "peer", "displayName": "小陈", "decision": "accept"},
            ],
        }
        room = self.add_room("study", "概率论自习小组")
        self.add_message(room, "图书馆三楼靠窗有空位，带上第三章练习题～", "seed", peer=True)
        for response in self.responses.values():
            response["createdAt"] = timestamp(minutes=-20)
            self.emit("demand.response", demandId="food", response=response)
        self.emit("match.proposed", match=self.matches["sports-match"], demandId="sports")

    @staticmethod
    def participant(member):
        return {"memberId": member["id"], "displayName": member["displayName"]}

    def emit(self, kind, **payload):
        self.events.append({
            "type": kind,
            "createdAt": timestamp(), "payload": deepcopy(payload),
        })

    def add_room(self, demand_id, title, match_id=""):
        room_id = demand_id + "-room"
        room = self.rooms[room_id] = {
            "id": room_id, "demandId": demand_id, "matchId": match_id, "title": title,
            "status": "active", "members": [
                self.participant(self.member), {"memberId": "peer", "displayName": "小陈"},
            ],
            "createdAt": timestamp(), "expiresAt": timestamp(hours=24),
            "retentionStatus": "temporary",
            "retention": {"keepCount": 1, "requiredCount": 2, "totalMembers": 2, "myVote": ""},
        }
        self.messages[room_id] = []
        return room

    def add_message(self, room, body, client_id, peer=False):
        room_id = room["id"]
        sender = room["members"][1 if peer else 0]
        messages = self.messages[room_id]
        for message in messages:
            if (message["clientMsgId"], message["senderId"]) == (client_id, sender["memberId"]):
                return message
        seq = len(messages) + 1
        message = {
            "id": f"{room_id}-{seq}", "seq": seq, "roomId": room_id, "clientMsgId": client_id,
            "senderId": sender["memberId"], "senderName": sender["displayName"],
            "body": body, "createdAt": timestamp(),
        }
        messages.append(message)
        room["lastMessage"] = message
        self.emit("room.message", roomId=room_id, demandId=room["demandId"], message=message)
        return message

    def dispatch(self, method, path, query, body):
        match method, path:
            case ("GET", ["demands"]):
                status = query.get("status", [""])[0]
                return {
                    "demands": [d for d in self.demands.values() if not status or d["status"] == status],
                    "activeCount": sum(d["status"] == "open" for d in self.demands.values()),
                    "maxActive": 3,
                }
            case ("GET", ["demands", demand_id, "responses"]) if demand_id in self.demands:
                return {"responses": list(self.responses.values()) if demand_id == "food" else []}
            case ("GET", ["demands", demand_id, "revisions"]) if demand_id in self.demands:
                demand = self.demands[demand_id]
                if demand_id != "food":
                    return {"revisions": [{**demand, "version": 1, "changeNote": "创建需求"}]}
                return {"revisions": [
                    {**demand, "changeNote": "把集合地点改到南门"},
                    {**demand, "version": 1, "location": "东门", "changeNote": "创建需求"},
                ]}
            case ("POST", ["demands", demand_id, ("complete" | "cancel") as action]) if demand_id in self.demands:
                demand = self.demands[demand_id]
                demand["status"] = "completed" if action == "complete" else "cancelled"
                for match_item in self.matches.values():
                    if match_item["myDemandId"] == demand_id and match_item["status"] == "pending":
                        match_item["status"] = "cancelled"
                self.emit("demand.updated", demand=demand)
                return {"demand": demand}
            case ("POST", ["responses", response_id, "feedback"]) if response_id in self.responses:
                feedback = body.get("feedback")
                if feedback not in ("useful", "dismissed", ""):
                    raise MockError(400, "invalid_request")
                response = self.responses[response_id]
                response["feedback"] = feedback
                return {"response": response}
            case ("GET", ["matches"]):
                return {"matches": list(self.matches.values())}
            case ("POST", ["matches", match_id, "respond"]) if match_id in self.matches:
                return self.respond(match_id, body.get("decision"))
            case ("GET", ["rooms"]):
                return {"rooms": list(self.rooms.values())}
            case ("GET", ["rooms", room_id, "messages"]) if room_id in self.rooms:
                messages = self.messages[room_id]
                after = max(0, int(query.get("after", ["0"])[0]))
                return {"messages": messages[after:], "lastSeq": len(messages)}
            case ("POST", ["rooms", room_id, "messages"]) if room_id in self.rooms:
                text = body.get("body")
                client_id = body.get("clientMsgId")
                if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
                    raise MockError(400, "invalid_request")
                if not isinstance(client_id, str) or not client_id:
                    raise MockError(400, "invalid_request")
                return {"message": self.add_message(self.rooms[room_id], text.strip(), client_id)}
            case ("POST", ["rooms", room_id, "retention-vote"]) if room_id in self.rooms:
                room = self.rooms[room_id]
                if room["retentionStatus"] != "retained":
                    if not isinstance(body.get("keep"), bool):
                        raise MockError(400, "invalid_request")
                    keep = body["keep"]
                    room["retention"].update(myVote="keep" if keep else "drop", keepCount=2 if keep else 1)
                    room["retentionStatus"] = "retained" if keep else "temporary"
                    self.emit("room.updated", room=room)
                return {"room": room}
            case ("POST", ["rooms", room_id, "leave"]) if room_id in self.rooms:
                del self.rooms[room_id]
                del self.messages[room_id]
                self.emit("room.updated", roomId=room_id)
                return {"ok": True}
            case _:
                raise MockError(404, "not_found")

    def respond(self, match_id, decision):
        if decision not in ("accept", "decline"):
            raise MockError(400, "invalid_request")
        item = self.matches[match_id]
        demand = self.demands[item["myDemandId"]]
        room = self.rooms.get(item["roomId"])
        if item["status"] == "pending":
            item["myDecision"] = item["participants"][0]["decision"] = decision
            if decision == "accept":
                room = self.add_room(demand["id"], demand["title"], match_id)
                item.update(status="room_ready", roomId=room["id"])
                demand["status"] = "matched"
                self.emit("room.ready", room=room, match=item, demandId=demand["id"])
            else:
                item["status"] = "declined"
                self.emit("match.updated", match=item)
        return {"match": item, "room": room}


class MockHub(ThreadingHTTPServer):
    def __init__(self, port=0, db=":memory:", *, provider=None, confirmation_secret="",
                 approval_ttl=300, quote_ttl=120, timeout_rooms=(), bind_and_activate=True):
        self.personal = None
        super().__init__(("127.0.0.1", port), Handler, bind_and_activate=bind_and_activate)
        self.changed = Condition()
        self.codes = {}
        self.demos = {}
        self.mock_provider = MockRoomProvider(db, timeout_rooms=timeout_rooms) if provider is None else None
        self.personal = PersonalStore(
            db, provider or self.mock_provider, self.changed, confirmation_secret, approval_ttl, quote_ttl
        )

    def server_close(self):
        super().server_close()
        if self.personal is None or self.personal.closed:
            return
        self.personal.close()
        if self.mock_provider:
            self.mock_provider.close()

    def demo(self, member):
        if member["id"] not in self.demos:
            demo = self.demos[member["id"]] = Demo(member)
            if self.personal.db.execute("SELECT 1 FROM events WHERE member = ? LIMIT 1",
                                        (member["id"],)).fetchone():
                demo.events.clear()
            self.flush_demo_events(demo)
        return self.demos[member["id"]]

    def flush_demo_events(self, demo):
        for event in demo.events:
            self.personal.emit(demo.member["id"], event["type"], event["payload"], event["createdAt"])
        demo.events.clear()

    def member(self, token_hash):
        row = self.personal.db.execute("SELECT member FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
        if row is None:
            raise MockError(401, "unauthorized")
        return json.loads(row["member"])

    def dispatch(self, method, path, query, body, token, confirmation):
        token_hash = sha256(token)
        if method == "POST" and path == ["personal", "meeting-rooms", "search"]:
            with self.changed:
                member = self.member(token_hash)["id"]
            slot, rooms = self.personal.search(member, body)
            with self.changed, self.personal.db:
                self.member(token_hash)
                return 200, self.personal.issue_quotes(member, slot, rooms)
        if method == "GET" and path == ["events"]:
            try:
                after = max(0, int(query.get("after", ["0"])[0]))
                wait = max(0, min(25, int(query.get("wait", ["0"])[0])))
            except ValueError as error:
                raise MockError(400, "invalid_request") from error
            if after >= 2**63:
                raise MockError(400, "invalid_request")
            with self.changed:
                member = self.member(token_hash)["id"]
                self.changed.wait_for(lambda: self.personal.closed or self.personal.latest_seq() > after
                                      or not self.personal.db.execute(
                                          "SELECT 1 FROM sessions WHERE token_hash = ?", (token_hash,)
                                      ).fetchone(), wait)
                if self.personal.closed:
                    raise MockError(503, "server_unavailable")
                self.member(token_hash)
                return 200, self.personal.events(member, after)

        with self.changed:
            with self.personal.db:
                result = self.dispatch_transaction(method, path, query, body, token_hash, confirmation)
            if method != "GET":
                self.changed.notify_all()
            return result

    def dispatch_transaction(self, method, path, query, body, token_hash, confirmation):
        db = self.personal.db
        if method == "POST" and path in (["auth", "email", "code"], ["auth", "email", "verify"]):
            email = str(body.get("email", "")).strip().lower()
            local, _, domain = email.partition("@")
            if not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+", local) or domain not in DOMAINS:
                raise MockError(400, "invalid_campus_email")
            if path[-1] == "code":
                self.codes[email] = monotonic() + CODE_TTL
                return 200, {"sent": True, "expiresInSeconds": CODE_TTL, "devCode": CODE}
            if body.get("code") != CODE or self.codes.get(email, 0) <= monotonic():
                raise MockError(401, "invalid_or_expired_code")
            del self.codes[email]
            name = str(body.get("displayName") or "").strip() or local
            member = self.demo({"id": "mock-" + email, "email": email, "displayName": name}).member
            token = "mock_" + secrets.token_urlsafe(24)
            db.execute("INSERT INTO sessions VALUES (?, ?)", (sha256(token), json.dumps(member)))
            return 200, {"token": token, "member": member}

        member = self.member(token_hash)
        member_id = member["id"]
        match method, path:
            case ("GET", ["me"]):
                return 200, {"member": member}
            case ("POST", ["auth", "logout"]):
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                return 200, {"ok": True}
            case ("POST", ["personal", "meeting-bookings"]):
                return 202, self.personal.request(member_id, "book", body)
            case ("POST", ["personal", "meeting-bookings", booking, "cancel"]):
                return 202, self.personal.request(member_id, "cancel", body, booking)
            case ("GET", ["personal", "operations", operation]):
                return 200, self.personal.get_operation(member_id, operation)
            case ("GET", ["personal", "approvals"]):
                return 200, self.personal.list_approvals(member_id)
            case ("POST", ["personal", "approvals", approval, ("confirm" | "reject") as decision]):
                result = self.personal.decide(member_id, approval, decision, body, confirmation)
                return (202 if result["status"] == "queued" else 200), result
            case ("POST", ["personal", "watches", ("outlook" | "x") as source]):
                return 201, self.personal.watches.create(member_id, source, body)
            case ("GET", ["personal", "watches"]):
                return 200, self.personal.watches.list(member_id, query)
            case ("PATCH", ["personal", "watches", watch_id]):
                return self.personal.watches.update(member_id, watch_id, body)
            case ("POST", ["personal", "watches", watch_id, "stop"]):
                return 200, self.personal.watches.stop(member_id, watch_id, body)
            case ("GET", ["personal", "watch-hits"]):
                return 200, self.personal.watches.hits(member_id, query)
            case ("POST", ["personal", "watches", watch_id,
                           ("report-hits" | "runner-state" | "flush-digest") as action]):
                return 200, self.runner_action(member_id, watch_id, action, body, confirmation)
            case _:
                demo = self.demo(member)
                result = demo.dispatch(method, path, query, body)
                self.flush_demo_events(demo)
                return 200, result


    def runner_action(self, member, watch_id, action, body, secret):
        self.personal.require_device(secret)
        watches = self.personal.watches
        if action == "flush-digest":
            if body:
                raise MockError(400, "invalid_request")
            return watches.flush(member, watch_id)
        handler = watches.report if action == "report-hits" else watches.runner_state
        return handler(member, watch_id, body)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.handle_api()

    def do_POST(self):
        self.handle_api()

    def do_PATCH(self):
        self.handle_api()

    def handle_api(self):
        url = urlsplit(self.path)
        status = 200
        try:
            if not url.path.startswith("/api/v1/"):
                raise MockError(404, "not_found")
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 32 * 1024:
                raise MockError(413, "invalid_request")
            body = json.loads(self.rfile.read(size)) if size else {}
            if not isinstance(body, dict):
                raise MockError(400, "invalid_request")
            auth = self.headers.get("Authorization", "")
            token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
            path = [unquote(part) for part in url.path.removeprefix("/api/v1/").split("/")]
            confirmation = self.headers.get("X-MilkBird-Device-Confirmation", "")
            keep_blank = path in (["events"], ["personal", "watches"], ["personal", "watch-hits"])
            query = parse_qs(url.query, keep_blank_values=keep_blank)
            status, result = self.server.dispatch(self.command, path, query, body, token, confirmation)
            encoded = json.dumps(result, ensure_ascii=False).encode()
        except MockError as error:
            status = error.status
            encoded = json.dumps({"error": error.code}).encode()
        except ValueError:
            status = 400
            encoded = b'{"error":"invalid_request"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):
        # Long-poll requests otherwise fill the launcher terminal.
        if urlsplit(self.path).path != "/api/v1/events":
            super().log_message(fmt, *args)


def add_booking_args(parser):
    parser.add_argument("--booking-checkout", type=Path, help="local checkout containing booking_client.py")
    parser.add_argument("--booking-session-dir", type=Path, help="directory for the local .token.json and .session.json")
    parser.add_argument("--booking-member", help="only this Mock Hub member may use the local SSO session")


def validate_booking_args(parser, args):
    options = (args.booking_checkout, args.booking_member, args.booking_session_dir)
    if any(options) and not all(options):
        parser.error("use --booking-checkout, --booking-member and --booking-session-dir together")


def booking_provider(args):
    if args.booking_checkout:
        return HkustgzBookingProvider.from_checkout(
            args.booking_member, args.booking_checkout, args.booking_session_dir
        )
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--db", default=":memory:", help="persist Personal data and event sequence in SQLite")
    parser.add_argument("--approval-ttl", type=int, default=300)
    parser.add_argument("--quote-ttl", type=int, default=120)
    parser.add_argument("--mock-timeout-room", action="append", default=[])
    add_booking_args(parser)
    args = parser.parse_args()
    validate_booking_args(parser, args)
    if args.approval_ttl < 1 or args.quote_ttl < 1:
        parser.error("TTLs must be positive")
    provider = booking_provider(args)
    secret = os.environ.get("MILKBIRD_DEVICE_CONFIRMATION_SECRET", "")
    os.umask(0o077)
    with MockHub(args.port, args.db, provider=provider, confirmation_secret=secret,
                 approval_ttl=args.approval_ttl, quote_ttl=args.quote_ttl,
                 timeout_rooms=args.mock_timeout_room) as hub:
        print(f"http://127.0.0.1:{hub.server_port}", flush=True)
        hub.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
