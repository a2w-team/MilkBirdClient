"""Watch configuration, lease arbitration, durable hits, and digest delivery."""
from datetime import datetime, timedelta, timezone
import json
import re
import secrets
from urllib.parse import urlsplit

from personal_hub import MockError, canonical, field, fields, integer, sha256, timestamp

CAMPUS = timezone(timedelta(hours=8))
FILTERS = {
    "outlook": {"folders", "senders", "subjectKeywords", "onlyUnread", "includeBody"},
    "x": {"handles", "keywords"},
}
COMMON = {"title", "filterRubric", "deliveryMode", "digestTimeLocal", "cooldownMinutes", "quietHours", "expiresAt"}
SCOPES = {"outlook": ("senders", "folders"), "x": ("handles",)}
TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def clock(value):
    if not isinstance(value, str) or not TIME.fullmatch(value):
        raise MockError(400, "invalid_request")
    return value


def date(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise MockError(400, "invalid_request")
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def quiet(config, now):
    hours = config["quietHours"]
    if hours is None or hours["start"] == hours["end"]:
        return False
    start, end = hours["start"], hours["end"]
    current = now.astimezone(CAMPUS).strftime("%H:%M")
    return start <= current < end if start < end else current >= start or current < end


def public(row):
    return {
        "watchId": row["id"], "source": row["source"], "title": row["title"],
        **json.loads(row["config_json"]), "status": row["status"], "version": row["version"],
        "leaseEpoch": row["active_lease_epoch"], "runnerState": row["runner_state"],
        "runnerMessage": row["runner_message"], "lastSyncAt": row["last_sync_at"],
        "expiresAt": row["expires_at"], "stoppedAt": row["stopped_at"], "timezone": row["timezone"],
    }


def checked_config(source, body, base):
    config = {key: base[key] for key in FILTERS[source] | COMMON | {"status"}}
    allowed = FILTERS[source] | COMMON | {"status"}
    if body.keys() - allowed:
        raise MockError(400, "invalid_request")
    for key, value in body.items():
        if key in ("title", "filterRubric"):
            config[key] = field(body, key, 160 if key == "title" else 400) if value != "" or key == "title" else ""
        elif key in ("onlyUnread", "includeBody"):
            if type(value) is not bool:
                raise MockError(400, "invalid_request")
            config[key] = value
        elif key in ("folders", "senders", "subjectKeywords", "handles", "keywords"):
            if not isinstance(value, list) or len(value) > 8:
                raise MockError(400, "invalid_request")
            config[key] = list(dict.fromkeys(field({"entry": item}, "entry", 96) for item in value))
            if key == "folders" and (not config[key] or any(part in ("", ".", "..")
                    for folder in config[key] for part in folder.split("/"))):
                raise MockError(400, "invalid_request")
        elif key == "deliveryMode":
            if value not in ("instant", "daily_digest"):
                raise MockError(400, "invalid_request")
            config[key] = value
        elif key == "status":
            if value not in ("active", "paused"):
                raise MockError(400, "invalid_request")
            config[key] = value
        elif key == "digestTimeLocal":
            config[key] = clock(value)
        elif key == "quietHours":
            if value is not None:
                if not isinstance(value, dict) or value.keys() != {"start", "end"}:
                    raise MockError(400, "invalid_request")
                value = {part: clock(value[part]) for part in ("start", "end")}
            config[key] = value
        elif key == "cooldownMinutes":
            if type(value) is not int or not 0 <= value <= 1440:
                raise MockError(400, "invalid_request")
            config[key] = value
        elif key == "expiresAt":
            config[key] = date(field(body, key, 40)) if value is not None else None
    return config


def widens(source, old, new):
    for key in SCOPES[source]:
        before = {item.casefold() for item in old[key]}
        after = {item.casefold() for item in new[key]}
        if key == "folders":
            if set(new[key]) - set(old[key]):
                return True
        elif key == "handles":
            if before and (not after or after - before):
                return True
        elif before and (not after or any(not any(old_term in term for old_term in before) for term in after)):
            return True
    # Wider subject or read filters also expose more mail.
    if source == "outlook":
        before = [term.casefold() for term in old["subjectKeywords"]]
        after = [term.casefold() for term in new["subjectKeywords"]]
        return ((not old["includeBody"] and new["includeBody"])
                or (old["onlyUnread"] and not new["onlyUnread"])
                or (bool(before) and (not after or any(not any(old_term in term for old_term in before)
                                                      for term in after))))
    return False


def plain(body, key, limit):
    value = body.get(key, "")
    if not isinstance(value, str):
        raise MockError(400, "invalid_request")
    return " ".join(value.split())[:limit]


class WatchStore:
    def __init__(self, personal):
        self.personal = personal
        self.db = personal.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS watches (
                id TEXT PRIMARY KEY, member TEXT NOT NULL, source TEXT NOT NULL, title TEXT NOT NULL,
                config_json TEXT NOT NULL, delivery_mode TEXT NOT NULL, digest_time_local TEXT NOT NULL,
                timezone TEXT NOT NULL, quiet_hours_json TEXT NOT NULL, cooldown_minutes INTEGER NOT NULL,
                status TEXT NOT NULL, version INTEGER NOT NULL, active_lease_epoch INTEGER NOT NULL,
                runner_state TEXT NOT NULL, runner_message TEXT NOT NULL, last_sync_at TEXT,
                expires_at TEXT, stopped_at TEXT
            );
            CREATE TABLE IF NOT EXISTS watch_requests (
                member TEXT NOT NULL, source TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL,
                watch_id TEXT NOT NULL, PRIMARY KEY(member, source, key)
            );
            CREATE TABLE IF NOT EXISTS watch_hits (
                id TEXT PRIMARY KEY, watch_id TEXT NOT NULL, member TEXT NOT NULL, source TEXT NOT NULL,
                dedup_key TEXT NOT NULL, watch_version INTEGER NOT NULL, lease_epoch INTEGER NOT NULL,
                item_json TEXT NOT NULL, summary TEXT NOT NULL, why_matched TEXT NOT NULL,
                action_by TEXT NOT NULL, url TEXT, received_at TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(watch_id, dedup_key)
            );
            CREATE TABLE IF NOT EXISTS watch_digest_queue (
                hit_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL, watch_version INTEGER NOT NULL,
                lease_epoch INTEGER NOT NULL, deliver_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS watches_member ON watches(member);
            CREATE INDEX IF NOT EXISTS watch_hits_member ON watch_hits(member, created_at);
            CREATE INDEX IF NOT EXISTS watch_queue_due ON watch_digest_queue(deliver_at);
            UPDATE watches SET runner_state = 'device_offline', runner_message = '等待本机 Runner 同步'
                WHERE runner_state = 'running';
        """)

    def row(self, member, watch_id):
        row = self.db.execute("SELECT * FROM watches WHERE member = ? AND id = ?", (member, watch_id)).fetchone()
        if row is None:
            raise MockError(404, "not_found")
        return row

    def event(self, row, kind="watch.updated", **data):
        self.personal.emit(row["member"], kind, {"watchId": row["id"], "title": row["title"], **data})

    def create(self, member, source, body):
        key = field(body, "idempotencyKey", 120)
        changes = {name: value for name, value in body.items() if name != "idempotencyKey"}
        if changes.keys() & {"includeBody", "status"}:
            raise MockError(400, "invalid_request")
        config = checked_config(source, changes, {
            "title": field(body, "title", 160), "folders": ["Inbox"], "senders": [],
            "subjectKeywords": [], "onlyUnread": False, "includeBody": False, "handles": [], "keywords": [],
            "filterRubric": "", "deliveryMode": "instant", "digestTimeLocal": "18:00",
            "quietHours": None, "cooldownMinutes": 0, "expiresAt": None, "status": "active",
        })
        digest = sha256(canonical(config))
        saved = self.db.execute("SELECT * FROM watch_requests WHERE member = ? AND source = ? AND key = ?",
                                (member, source, key)).fetchone()
        if saved:
            if saved["digest"] != digest:
                raise MockError(409, "idempotency_conflict")
            return {"watch": public(self.row(member, saved["watch_id"]))}
        watch_id = secrets.token_urlsafe(18)
        state, message = ("device_offline", "等待本机 Outlook Runner") if source == "outlook" else (
            "degraded", "当前切片尚未接入 X Runner")
        self.db.execute("""INSERT INTO watches VALUES (?, ?, ?, ?, ?, ?, ?, 'Asia/Shanghai', ?, ?,
                         'active', 1, 1, ?, ?, NULL, ?, NULL)""",
                        (watch_id, member, source, config["title"], self.filters(source, config),
                         config["deliveryMode"], config["digestTimeLocal"], canonical(config["quietHours"]),
                         config["cooldownMinutes"], state, message, config["expiresAt"]))
        self.db.execute("INSERT INTO watch_requests VALUES (?, ?, ?, ?, ?)", (member, source, key, digest, watch_id))
        row = self.row(member, watch_id)
        self.event(row)
        return {"watch": public(row)}

    @staticmethod
    def filters(source, config):
        return canonical({key: config[key] for key in FILTERS[source] | {"filterRubric"}})

    def list(self, member, query):
        offset, limit = page(query, 8)
        rows = self.db.execute("""SELECT * FROM watches WHERE member = ?
            ORDER BY status = 'stopped', rowid DESC LIMIT ? OFFSET ?""", (member, limit + 1, offset)).fetchall()
        items = [view(row) for row in rows[:limit]]
        return {"watches": items, "nextOffset": offset + limit if len(rows) > limit else None}

    def active(self, member):
        return [{**view(row), "lastHitAt": row["last_hit"]} for row in self.db.execute("""
            SELECT w.*, (SELECT max(created_at) FROM watch_hits WHERE watch_id = w.id) AS last_hit
            FROM watches w WHERE member = ? AND source = 'outlook'
            AND status = 'active' AND (expires_at IS NULL OR expires_at > ?)""",
            (member, timestamp()))]

    def version(self, row, body):
        expected = integer(body, "expectedVersion", None, 2**53 - 1)
        if expected != row["version"]:
            raise MockError(409, "version_conflict")
        if row["status"] == "stopped":
            raise MockError(409, "watch_stopped")
        return expected

    def update(self, member, watch_id, body):
        row = self.row(member, watch_id)
        expected = self.version(row, body)
        changes = {key: value for key, value in body.items() if key != "expectedVersion"}
        if not changes:
            raise MockError(400, "invalid_request")
        before = view(row)
        config = checked_config(row["source"], changes, before)
        if widens(row["source"], before, config):
            preview = {"action": "watch_scope_expand", "title": config["title"], "watchId": watch_id,
                       "source": row["source"], "expectedVersion": expected,
                       "before": {key: before[key] for key in changes}, "changes": {key: config[key] for key in changes}}
            return 202, self.personal.receipt(self.personal.create_approval(member, "watch_scope_expand", preview))
        return 200, self.change(row, config)

    def approve(self, member, preview, approval):
        row = self.row(member, preview["watchId"])
        self.version(row, preview)
        config = checked_config(row["source"], preview["changes"], view(row))
        self.change(row, config, approval_id=approval)

    def change(self, row, config, approval_id=None):
        self.db.execute("""UPDATE watches SET title = ?, config_json = ?, delivery_mode = ?, digest_time_local = ?,
            quiet_hours_json = ?, cooldown_minutes = ?, status = ?, expires_at = ?,
            version = version + 1, active_lease_epoch = active_lease_epoch + 1 WHERE id = ?""",
            (config["title"], self.filters(row["source"], config), config["deliveryMode"], config["digestTimeLocal"],
             canonical(config["quietHours"]), config["cooldownMinutes"], config["status"],
             config["expiresAt"], row["id"]))
        self.clear_queue(row)
        updated = self.row(row["member"], row["id"])
        if approval_id:
            self.event(updated, approvalId=approval_id, status="applied")
        else:
            self.event(updated)
        return {"watch": view(updated)}

    def clear_queue(self, row):
        self.db.execute("DELETE FROM watch_digest_queue WHERE watch_id = ?", (row["id"],))

    def stop(self, member, watch_id, body):
        fields(body, "expectedVersion")
        row = self.row(member, watch_id)
        self.version(row, body)
        self.db.execute("""UPDATE watches SET status = 'stopped', stopped_at = ?, version = version + 1,
                         active_lease_epoch = active_lease_epoch + 1, runner_state = 'device_offline',
                         runner_message = '规则已停止' WHERE id = ?""", (timestamp(), watch_id))
        self.clear_queue(row)
        updated = self.row(member, watch_id)
        self.event(updated)
        return {"watch": view(updated)}

    def lease(self, member, watch_id, body, *, require_version=True):
        row = self.row(member, watch_id)
        version = body.get("watchVersion", None if require_version else row["version"])
        if (row["status"] != "active" or row["expires_at"] and row["expires_at"] <= timestamp()
                or type(body.get("leaseEpoch")) is not int or body["leaseEpoch"] != row["active_lease_epoch"]
                or type(version) is not int or version != row["version"]):
            raise MockError(409, "stale_watch_lease")
        return row

    def report(self, member, watch_id, body):
        fields(body, "watchVersion leaseEpoch hits")
        row = self.lease(member, watch_id, body)
        hits = body.get("hits")
        if not isinstance(hits, list) or len(hits) > 20:
            raise MockError(400, "invalid_request")
        config = view(row)
        now = datetime.now(timezone.utc)
        if quiet(config, now):
            return {"acceptedHitIds": [], "processedDedupKeys": []}
        last = self.db.execute("SELECT max(created_at) FROM watch_hits WHERE watch_id = ?", (watch_id,)).fetchone()[0]
        too_soon = row["cooldown_minutes"] and last and (now - datetime.fromisoformat(last)) < timedelta(
            minutes=row["cooldown_minutes"])
        accepted, processed = [], []
        for hit in hits:
            if not isinstance(hit, dict):
                raise MockError(400, "invalid_request")
            fields(hit, "dedupKey from subject summary whyMatched actionBy url receivedAt")
            dedup = field(hit, "dedupKey", 256)
            if not dedup.startswith(row["source"] + ":") or len(dedup) <= len(row["source"]) + 1:
                raise MockError(400, "invalid_request")
            if self.db.execute("SELECT 1 FROM watch_hits WHERE watch_id = ? AND dedup_key = ?",
                               (watch_id, dedup)).fetchone():
                processed.append(dedup)
                continue
            if too_soon:
                continue
            received = date(field(hit, "receivedAt", 40))
            item = {key: plain(hit, key, 180) for key in ("from", "subject")}
            summary, why, action = (plain(hit, key, length) for key, length in
                                    (("summary", 500), ("whyMatched", 220), ("actionBy", 80)))
            url = hit.get("url")
            if url is not None:
                url = field(hit, "url", 300)
                parsed = urlsplit(url)
                if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None:
                    raise MockError(400, "invalid_request")
            hit_id = secrets.token_urlsafe(18)
            created = now.isoformat(timespec="milliseconds")
            saved = self.db.execute("""INSERT INTO watch_hits VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(watch_id, dedup_key) DO NOTHING""",
                (hit_id, watch_id, member, row["source"], dedup, row["version"], row["active_lease_epoch"],
                 canonical(item), summary, why, action, url, received, created))
            if not saved.rowcount:
                continue
            accepted.append(hit_id)
            processed.append(dedup)
            if row["delivery_mode"] == "instant":
                self.event(row, "watch.triggered", hitId=hit_id, count=1)
            else:
                local = now.astimezone(CAMPUS)
                hour, minute = map(int, row["digest_time_local"].split(":"))
                due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if local >= due:
                    due += timedelta(days=1)
                self.db.execute("INSERT INTO watch_digest_queue VALUES (?, ?, ?, ?, ?)",
                                (hit_id, watch_id, row["version"], row["active_lease_epoch"],
                                 due.astimezone(timezone.utc).isoformat(timespec="milliseconds")))
            too_soon = bool(row["cooldown_minutes"])
        return {"acceptedHitIds": accepted, "processedDedupKeys": processed}

    def runner_state(self, member, watch_id, body):
        fields(body, "watchVersion leaseEpoch runnerState runnerMessage lastSyncAt")
        row = self.lease(member, watch_id, body, require_version=False)
        state = body.get("runnerState")
        if state not in ("running", "device_offline", "needs_consent", "degraded"):
            raise MockError(400, "invalid_request")
        message = plain(body, "runnerMessage", 240)
        synced = date(field(body, "lastSyncAt", 40)) if "lastSyncAt" in body else row["last_sync_at"]
        self.db.execute("UPDATE watches SET runner_state = ?, runner_message = ?, last_sync_at = ? WHERE id = ?",
                        (state, message, synced, watch_id))
        if (state, message) != (row["runner_state"], row["runner_message"]):
            self.event(row)
        return {"watch": view(self.row(member, watch_id))}

    def flush(self, member, watch_id):
        row = self.row(member, watch_id)
        now = datetime.now(timezone.utc)
        if row["status"] != "active" or row["expires_at"] and row["expires_at"] <= timestamp():
            self.clear_queue(row)
            return {"delivered": 0}
        self.db.execute("""DELETE FROM watch_digest_queue WHERE watch_id = ?
            AND (watch_version != ? OR lease_epoch != ?)""", (watch_id, row["version"], row["active_lease_epoch"]))
        if row["delivery_mode"] != "daily_digest" or quiet(view(row), now):
            return {"delivered": 0}
        pending = self.db.execute("""DELETE FROM watch_digest_queue WHERE watch_id = ? AND deliver_at <= ?
            RETURNING hit_id""", (watch_id, now.isoformat(timespec="milliseconds"))).fetchall()
        if pending:
            self.event(row, "watch.triggered", hitId=pending[-1]["hit_id"], count=len(pending))
        return {"delivered": len(pending)}

    def flush_due(self):
        rows = self.db.execute("""SELECT DISTINCT q.watch_id, w.member FROM watch_digest_queue q
            JOIN watches w ON w.id = q.watch_id WHERE q.deliver_at <= ?""", (timestamp(),)).fetchall()
        delivered = sum(self.flush(row["member"], row["watch_id"])["delivered"] for row in rows)
        return delivered

    def hits(self, member, query):
        shared = query.get("includeSharedContent", ["false"])[0]
        if shared not in ("true", "false"):
            raise MockError(400, "invalid_request")
        watch_id, hit_id = (query.get(key, [None])[0] for key in ("watchId", "hitId"))
        offset, limit = page(query, 8)
        rows = self.db.execute("""SELECT h.*, w.title FROM watch_hits h JOIN watches w ON w.id = h.watch_id
            WHERE h.member = ? AND (? IS NULL OR h.watch_id = ?) AND (? IS NULL OR h.id = ?)
            ORDER BY h.created_at DESC, h.rowid DESC LIMIT ? OFFSET ?""",
            (member, watch_id, watch_id, hit_id, hit_id, limit + 1, offset)).fetchall()
        hits = []
        for row in rows[:limit]:
            hit = {"hitId": row["id"], "watchId": row["watch_id"], "title": row["title"], "source": row["source"],
                   "receivedAt": row["received_at"], "url": row["url"]}
            if shared == "true":
                hit.update(json.loads(row["item_json"]), summary=row["summary"], whyMatched=row["why_matched"],
                           actionBy=row["action_by"], untrustedExternalContent=True)
            hits.append(hit)
        return {"hits": hits, "nextOffset": offset + limit if len(rows) > limit else None}


def view(row):
    return {**public(row), "deliveryMode": row["delivery_mode"], "digestTimeLocal": row["digest_time_local"],
            "quietHours": json.loads(row["quiet_hours_json"]), "cooldownMinutes": row["cooldown_minutes"]}


def page(query, default):
    offset, limit = (int(query.get(key, [fallback])[0]) for key, fallback in (("offset", 0), ("limit", default)))
    if not 0 <= offset <= 2**31 - 1 or not 1 <= limit <= 20:
        raise MockError(400, "invalid_request")
    return offset, limit
