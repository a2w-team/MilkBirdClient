"""SQLite state and local workers for the Mock Hub Personal routes."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import sys
from threading import Thread
from time import time

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from apps.mcp.booking_provider import Outcome, ProviderError, Slot


class MockError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


def timestamp(**offset):
    return (datetime.now(timezone.utc) + timedelta(**offset)).isoformat(timespec="milliseconds")


def field(body, name, limit):
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise MockError(400, "invalid_request")
    return value.strip()


def fields(body, allowed):
    if body.keys() - set(allowed.split()):
        raise MockError(400, "invalid_request")


def integer(body, key, default, maximum):
    value = body.get(key, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise MockError(400, "invalid_request")
    return value


class PersonalStore:
    def __init__(self, path, provider, changed, secret, approval_ttl=300, quote_ttl=120):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, member TEXT NOT NULL,
                kind TEXT NOT NULL, data TEXT NOT NULL, created TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, member TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quotes (
                id TEXT PRIMARY KEY, member TEXT NOT NULL, room TEXT NOT NULL,
                slot TEXT NOT NULL, expires TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, member TEXT NOT NULL, action TEXT NOT NULL,
                quote TEXT UNIQUE, booking TEXT, approval TEXT NOT NULL UNIQUE,
                preview TEXT NOT NULL, digest TEXT NOT NULL, nonce TEXT NOT NULL,
                expires TEXT NOT NULL, status TEXT NOT NULL, next_check REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS idempotency (
                member TEXT NOT NULL, action TEXT NOT NULL, key TEXT NOT NULL,
                digest TEXT NOT NULL, operation TEXT NOT NULL, PRIMARY KEY (member, action, key)
            );
            CREATE TABLE IF NOT EXISTS bookings (
                id TEXT PRIMARY KEY, member TEXT NOT NULL, provider_id TEXT NOT NULL,
                status TEXT NOT NULL, preview TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS operations_status ON operations(status, next_check);
            CREATE INDEX IF NOT EXISTS events_member ON events(member, seq);
        """)
        from watch_store import WatchStore
        self.watches = WatchStore(self)
        self.provider = provider
        self.changed = changed
        self.secret = secret
        self.approval_ttl = approval_ttl
        self.quote_ttl = quote_ttl
        self.closed = False
        self.checking = set()
        # A process may have died after sending a provider mutation. Reconcile instead of replaying.
        with self.db:
            for op in self.db.execute("SELECT * FROM operations WHERE status = 'submitting'").fetchall():
                self.finish(op, Outcome("outcome_unknown"), None, delay=0)
        for _ in range(2):
            Thread(target=self.work, daemon=True, name="personal-booking").start()

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify_all()
            self.db.close()

    def emit(self, member, kind, data, created=None):
        self.db.execute("INSERT INTO events(member, kind, data, created) VALUES (?, ?, ?, ?)",
                        (member, kind, canonical(data), created or timestamp()))

    def latest_seq(self):
        return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]

    def events(self, member, after):
        rows = self.db.execute("SELECT * FROM events WHERE member = ? AND seq > ? ORDER BY seq",
                               (member, after))
        return {"events": [{"seq": row["seq"], "type": row["kind"], "createdAt": row["created"],
                            "payload": json.loads(row["data"])} for row in rows],
                "lastSeq": max(after, self.latest_seq())}

    def search(self, member, body):
        fields(body, "date start end building minCapacity limit")
        slot = Slot(*(field(body, key, 10) for key in ("date", "start", "end")))
        building = field(body, "building", 120) if "building" in body else None
        capacity = integer(body, "minCapacity", 1, 1000)
        limit = integer(body, "limit", 20, 20)
        try:
            return slot, self.provider.search(member, slot, building, capacity, limit)
        except ProviderError as error:
            code = str(error)
            raise MockError(403 if code == "booking_account_not_configured" else 502, code) from error

    def issue_quotes(self, member, slot, rooms):
        expires = timestamp(seconds=self.quote_ttl)
        results = []
        for room in rooms:
            quote = secrets.token_urlsafe(18)
            self.db.execute("INSERT INTO quotes VALUES (?, ?, ?, ?, ?)",
                            (quote, member, canonical(room), canonical(vars(slot)), expires))
            results.append({**room, "quoteId": quote, "expiresAt": expires})
        return {"rooms": results, "slot": vars(slot)}

    @staticmethod
    def receipt(op):
        return {"operationId": op["id"], "status": "awaiting_approval", "expiresAt": op["expires"]}

    @staticmethod
    def operation(op):
        status = op["status"]
        if status == "awaiting_approval" and op["expires"] <= timestamp():
            status = "expired"
        return {"operationId": op["id"], "status": status, "action": op["action"],
                "expiresAt": op["expires"], "bookingId": op["booking"],
                "canonicalPreview": json.loads(op["preview"])}

    @staticmethod
    def approval(op):
        return {"id": op["approval"], "operationId": op["id"], "expiresAt": op["expires"],
                "canonicalPreview": json.loads(op["preview"]), "previewSha256": op["digest"],
                "approvalNonce": op["nonce"]}

    def get_operation(self, member, operation):
        op = self.db.execute("SELECT * FROM operations WHERE id = ? AND member = ?",
                             (operation, member)).fetchone()
        if op is None:
            raise MockError(404, "not_found")
        return self.operation(op)

    def list_approvals(self, member):
        return {"approvals": [self.approval(op) for op in self.db.execute("""SELECT * FROM operations
            WHERE member = ? AND status = 'awaiting_approval' AND expires > ? ORDER BY expires, id""",
            (member, timestamp()))]}

    def request(self, member, action, body, booking=None):
        key = field(body, "idempotencyKey", 120)
        quote = None
        if action == "book":
            fields(body, "idempotencyKey quoteId title")
            quote = field(body, "quoteId", 120)
            title = field(body, "title", 120)
            request = {"quoteId": quote, "title": title}
        else:
            fields(body, "idempotencyKey")
            request = {"bookingId": booking}
        digest = sha256(canonical(request))
        existing = self.db.execute("""SELECT i.digest AS request_digest, o.* FROM idempotency i
            JOIN operations o ON i.operation = o.id WHERE i.member = ? AND i.action = ? AND i.key = ?""",
            (member, action, key)).fetchone()
        if existing is not None:
            if existing["request_digest"] != digest:
                raise MockError(409, "idempotency_conflict")
            return self.receipt(existing)

        if action == "book":
            saved = self.db.execute("SELECT * FROM quotes WHERE id = ? AND member = ?",
                                    (quote, member)).fetchone()
            if saved is None:
                raise MockError(404, "not_found")
            existing = self.db.execute("SELECT * FROM operations WHERE quote = ?", (quote,)).fetchone()
            if existing is not None:
                operation = self.operation(existing)
                if operation["status"] in ("rejected", "expired") or operation["canonicalPreview"]["title"] != title:
                    raise MockError(409, "quote_consumed")
            else:
                if saved["expires"] <= timestamp():
                    raise MockError(409, "quote_expired")
                preview = {**json.loads(saved["room"]), **json.loads(saved["slot"]),
                           "action": action, "title": title}
        else:
            saved = self.db.execute("SELECT * FROM bookings WHERE id = ? AND member = ?",
                                    (booking, member)).fetchone()
            if saved is None:
                raise MockError(404, "not_found")
            existing = self.db.execute("""SELECT * FROM operations WHERE booking = ? AND action = 'cancel'
                AND (status IN ('queued', 'submitting', 'outcome_unknown', 'cancelled')
                     OR (status = 'awaiting_approval' AND expires > ?)) ORDER BY rowid DESC LIMIT 1""",
                (booking, timestamp())).fetchone()
            if existing is None:
                if saved["status"] not in ("booked", "provider_pending"):
                    raise MockError(409, "booking_not_cancellable")
                preview = {**json.loads(saved["preview"]), "action": action, "bookingId": booking}

        if existing is None:
            existing = self.create_approval(member, action, preview, quote, booking)
        self.db.execute("INSERT INTO idempotency VALUES (?, ?, ?, ?, ?)",
                        (member, action, key, digest, existing["id"]))
        return self.receipt(existing)

    def create_approval(self, member, action, preview, quote=None, booking=None):
        operation, approval, nonce = (secrets.token_urlsafe(18) for _ in range(3))
        expires = timestamp(seconds=self.approval_ttl)
        encoded = canonical(preview)
        self.db.execute("""INSERT INTO operations
            (id, member, action, quote, booking, approval, preview, digest, nonce, expires, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_approval')""",
            (operation, member, action, quote, booking, approval, encoded, sha256(encoded), nonce, expires))
        self.emit(member, "approval.requested", {"approvalId": approval, "operationId": operation})
        return self.db.execute("SELECT * FROM operations WHERE id = ?", (operation,)).fetchone()

    def require_device(self, secret):
        # shortcut: in dev the loopback device secret enables confirmation and runner reporting.
        if not self.secret or not hmac.compare_digest(self.secret.encode(), secret.encode()):
            raise MockError(403, "confirmation_required")

    def decide(self, member, approval, decision, body, secret):
        # shortcut: a loopback device secret for the Dev slice. Production requires Keychain +
        # LAContext or Hub same-origin WebAuthn, bound to the member and the approval challenge.
        self.require_device(secret)
        fields(body, "previewSha256 approvalNonce")
        digest = field(body, "previewSha256", 64)
        nonce = field(body, "approvalNonce", 120)
        op = self.db.execute("SELECT * FROM operations WHERE approval = ? AND member = ?",
                             (approval, member)).fetchone()
        if op is None:
            raise MockError(404, "not_found")
        if not (hmac.compare_digest(op["digest"].encode(), digest.encode())
                and hmac.compare_digest(op["nonce"].encode(), nonce.encode())):
            raise MockError(409, "approval_preview_mismatch")
        if op["status"] != "awaiting_approval":
            raise MockError(409, "approval_already_decided")
        now = timestamp()
        if op["expires"] <= now:
            raise MockError(409, "approval_expired")
        watch = op["action"] == "watch_scope_expand"
        if decision == "confirm" and watch:
            self.watches.approve(member, json.loads(op["preview"]), approval)
        status = ("applied" if watch else "queued") if decision == "confirm" else "rejected"
        changed = self.db.execute("""UPDATE operations SET status = ?
            WHERE id = ? AND status = 'awaiting_approval' AND expires > ?""", (status, op["id"], now))
        if not changed.rowcount:
            raise MockError(409, "approval_already_decided")
        if not watch:
            self.emit(member, "booking.updated",
                      {"operationId": op["id"], "approvalId": approval, "status": status})
        elif status == "rejected":
            self.emit(member, "watch.updated", {"watchId": json.loads(op["preview"])["watchId"],
                                                "approvalId": approval, "status": status})
        return {"operationId": op["id"], "status": status}

    def finish(self, op, outcome, provider_id, *, delay=5):
        status = outcome.status
        booking = op["booking"]
        if op["action"] == "book" and outcome.provider_id:
            booking = op["id"]
            self.db.execute("""INSERT INTO bookings VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET provider_id = excluded.provider_id,
                status = excluded.status WHERE bookings.status != 'cancelled'""",
                (booking, op["member"], outcome.provider_id, status, op["preview"]))
        elif status == "cancelled" and booking and provider_id:
            self.db.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking,))
            pending = self.db.execute("""UPDATE operations SET status = 'cancelled'
                WHERE id = ? AND status = 'provider_pending' RETURNING approval""", (booking,)).fetchone()
            if pending:
                self.emit(op["member"], "booking.updated",
                          {"operationId": booking, "approvalId": pending[0], "bookingId": booking,
                           "status": "cancelled"})
        self.db.execute("UPDATE operations SET status = ?, booking = ?, next_check = ? WHERE id = ?",
                        (status, booking, time() + delay, op["id"]))
        if status != op["status"] or booking != op["booking"]:
            self.emit(op["member"], "booking.updated",
                      {"operationId": op["id"], "approvalId": op["approval"], "bookingId": booking,
                       "status": status})

    def work(self):
        while True:
            with self.changed:
                if self.closed:
                    return
                with self.db:
                    if self.watches.flush_due():
                        self.changed.notify_all()
                op = self.db.execute("SELECT * FROM operations WHERE status = 'queued' ORDER BY rowid LIMIT 1").fetchone()
                submit = op is not None
                if not submit:
                    op = next((row for row in self.db.execute("""SELECT * FROM operations
                         WHERE status IN ('outcome_unknown', 'provider_pending') AND next_check <= ?
                         ORDER BY next_check""", (time(),)) if row["id"] not in self.checking), None)
                if op is None:
                    self.changed.wait(timeout=1)
                    continue
                self.checking.add(op["id"])
                row = self.db.execute("SELECT provider_id FROM bookings WHERE id = ?",
                                      (op["booking"],)).fetchone()
                provider_id = row[0] if row else None
                if submit:
                    with self.db:
                        self.db.execute("UPDATE operations SET status = 'submitting' WHERE id = ?", (op["id"],))

            preview = json.loads(op["preview"])
            action = self.provider.submit if submit else self.provider.reconcile
            try:
                outcome = action(op["member"], op["id"], preview, provider_id)
            except Exception as error:
                # Keep the worker alive without logging provider response bodies or credentials.
                print(f"Booking provider error ({type(error).__name__})", file=sys.stderr)
                outcome = Outcome("outcome_unknown")
            if not submit and outcome.status == "outcome_unknown":
                outcome = Outcome(op["status"])
            with self.changed:
                if self.closed:
                    return
                self.checking.remove(op["id"])
                with self.db:
                    current = self.db.execute("SELECT * FROM operations WHERE id = ?", (op["id"],)).fetchone()
                    if current["status"] == ("submitting" if submit else op["status"]):
                        self.finish(current, outcome, provider_id, delay=5 if submit else 30)
                self.changed.notify_all()
