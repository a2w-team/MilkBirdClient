"""Microsoft Graph mail source for the opt-in Outlook watcher.

Implements the delegated OAuth (public client + PKCE loopback) and delta-query
read path described for route A.  The refresh token is stored in a 0600 JSON
file outside the repository; nothing here needs the password.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from apps.mcp.outlook_watch import SCAN_LIMIT, OutlookMailSource, SourceError, plain

GRAPH = "https://graph.microsoft.com/v1.0"
AUTHORITY = "https://login.microsoftonline.com"
SCOPES = "offline_access openid profile User.Read Mail.Read"
DEFAULT_TOKEN_FILE = Path.home() / ".milkbird-outlook-graph.json"
REFRESH_MARGIN = 120
RECENT = timedelta(hours=24)
PAGE_LIMIT = 5
FIELDS = "id,subject,from,receivedDateTime,isRead"


def _matches(needles, text):
    return not needles or any(word.casefold() in text.casefold() for word in needles)


class GraphAuth:
    """Delegated token cache with loopback PKCE login and refresh-token renewal."""

    def __init__(self, client_id=None, tenant="common", token_file=DEFAULT_TOKEN_FILE):
        self.token_file = Path(token_file).expanduser()
        self.tenant = tenant or "common"
        if not client_id:
            try:
                client_id = json.loads(self.token_file.read_text()).get("client_id")
            except (OSError, ValueError):
                client_id = None
        if not client_id:
            raise ValueError("需要提供 Microsoft Graph 应用的 client_id")
        self.client_id = client_id
        self.lock = threading.Lock()

    def _load(self):
        try:
            data = json.loads(self.token_file.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise SourceError("needs_consent", f"Graph 令牌文件无法读取: {self.token_file}") from exc
        if data.get("client_id") not in (None, self.client_id):
            raise SourceError("needs_consent", "Graph 令牌属于另一个 client_id，请重新登录。")
        return data

    def _save(self, data):
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_name(self.token_file.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, self.token_file)

    def _post_json(self, url, form):
        body = urllib.parse.urlencode(form).encode()
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read())
            except ValueError as error:
                raise SourceError("degraded", f"Microsoft 登录服务返回异常: HTTP {exc.code}") from error
        except (OSError, ValueError) as exc:
            raise SourceError("degraded", "无法连接 Microsoft 登录服务。") from exc

    def _token_request(self, form):
        payload = self._post_json(f"{AUTHORITY}/{self.tenant}/oauth2/v2.0/token", form)
        if payload.get("error") or not payload.get("access_token"):
            detail = payload.get("error_description") or payload.get("error") or "未返回访问令牌"
            raise SourceError("needs_consent", f"Graph 登录失败: {detail}")
        return payload

    def _store_tokens(self, data, payload):
        if not payload.get("access_token"):
            detail = payload.get("error_description") or payload.get("error") or "未返回访问令牌"
            raise SourceError("needs_consent", f"Graph 登录失败: {detail}")
        data["client_id"] = self.client_id
        data["tenant"] = self.tenant
        data["access_token"] = payload["access_token"]
        data["expires_at"] = int(time.time()) + int(payload.get("expires_in") or 3600)
        if payload.get("refresh_token"):
            data["refresh_token"] = payload["refresh_token"]
        self._save(data)

    def access_token(self):
        with self.lock:
            data = self._load()
            token, expires = data.get("access_token"), int(data.get("expires_at") or 0)
            if token and expires - time.time() > REFRESH_MARGIN:
                return token
            refresh = data.get("refresh_token")
            if not refresh:
                raise SourceError("needs_consent", "Graph 尚未登录，请先运行 outlook_graph.py login。")
            payload = self._token_request({
                "client_id": self.client_id, "grant_type": "refresh_token",
                "refresh_token": refresh, "scope": SCOPES})
            self._store_tokens(data, payload)
            return data["access_token"]

    def identity(self, token):
        payload = _graph_get(f"{GRAPH}/me?$select=userPrincipalName,mail", token)
        return payload

    def cursor(self, key):
        with self.lock:
            return (self._load().get("delta") or {}).get(key)

    def set_cursor(self, key, url):
        with self.lock:
            data = self._load()
            data.setdefault("delta", {})[key] = url
            self._save(data)

    def clear_cursor(self, key):
        with self.lock:
            data = self._load()
            if key in (data.get("delta") or {}):
                del data["delta"][key]
                self._save(data)

    def login(self, open_browser=True):
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        result = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                result.update({key: values[0] for key, values in
                               urllib.parse.parse_qs(parsed.query).items()})
                ok = "code" in result and result.get("state") == state
                body = ("<h3>MilkBird：Graph 登录完成，可以关闭此页面。</h3>" if ok
                        else "<h3>MilkBird：登录失败，请回到终端查看原因。</h3>")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        redirect = f"http://localhost:{server.server_address[1]}/callback"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"{AUTHORITY}/{self.tenant}/oauth2/v2.0/authorize?" + urllib.parse.urlencode({
                "client_id": self.client_id, "response_type": "code", "redirect_uri": redirect,
                "response_mode": "query", "scope": SCOPES, "state": state,
                "code_challenge": challenge, "code_challenge_method": "S256",
                "prompt": "select_account"})
            print("在浏览器中登录 Microsoft（选港科广账号）：", flush=True)
            print(url, flush=True)
            if open_browser:
                try:
                    subprocess.run(["open", url], check=False, timeout=10)
                except OSError:
                    pass
            deadline = time.time() + 300
            while time.time() < deadline and not result:
                time.sleep(0.25)
            if not result:
                raise SourceError("needs_consent", "等待浏览器登录超时（5 分钟）。")
            if result.get("error"):
                raise SourceError("needs_consent", "Graph 登录被拒绝: " + (
                    result.get("error_description") or result["error"]))
            if result.get("state") != state or "code" not in result:
                raise SourceError("needs_consent", "OAuth 回调校验失败，请重试。")
            payload = self._token_request({
                "client_id": self.client_id, "grant_type": "authorization_code",
                "code": result["code"], "redirect_uri": redirect,
                "code_verifier": verifier, "scope": SCOPES})
        finally:
            server.shutdown()
            server.server_close()
        return self._finish(payload)

    def _finish(self, payload):
        data = self._load()
        self._store_tokens(data, payload)
        data = self._load()
        me = self.identity(data["access_token"])
        data["upn"] = me.get("userPrincipalName") or me.get("mail") or ""
        self._save(data)
        return data

    def login_device(self):
        payload = self._post_json(f"{AUTHORITY}/{self.tenant}/oauth2/v2.0/devicecode",
                                  {"client_id": self.client_id, "scope": SCOPES})
        if payload.get("error") or not payload.get("device_code"):
            detail = payload.get("error_description") or payload.get("error") or "未返回设备码"
            raise SourceError("needs_consent", f"设备码流程不可用: {detail}")
        device_code = payload["device_code"]
        interval = int(payload.get("interval") or 5)
        deadline = time.time() + int(payload.get("expires_in") or 900)
        print(payload.get("message") or "请在浏览器中打开验证地址并输入设备码。", flush=True)
        print(f"验证地址: {payload.get('verification_uri')}  代码: {payload.get('user_code')}", flush=True)
        while time.time() < deadline:
            time.sleep(interval)
            result = self._post_json(f"{AUTHORITY}/{self.tenant}/oauth2/v2.0/token", {
                "client_id": self.client_id,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code})
            error = result.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            if error:
                raise SourceError("needs_consent", "设备码登录失败: " + (
                    result.get("error_description") or error))
            return self._finish(result)
        raise SourceError("needs_consent", "设备码登录超时，请重试。")


def _graph_get(url, token):
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
        "Prefer": "odata.maxpagesize=50"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read())
        except ValueError:
            payload = {}
        detail = (payload.get("error") or {}).get("message") or f"HTTP {exc.code}"
        if exc.code == 410:
            raise SourceError("resync", "Graph delta 游标已失效，需要重新同步。") from exc
        if exc.code in (401, 403):
            raise SourceError("needs_consent", f"Graph 拒绝访问: {detail}") from exc
        raise SourceError("degraded", f"Graph 请求失败: {detail}") from exc
    except (OSError, ValueError) as exc:
        raise SourceError("degraded", "无法连接 graph.microsoft.com。") from exc


class GraphOutlookSource(OutlookMailSource):
    def __init__(self, auth, account=None):
        self.auth = auth
        self.account = account

    def _folder_id(self, path, token):
        parts = [part for part in path.split("/") if part]
        if not parts:
            parts = ["Inbox"]
        parent = "msgfolderroot"
        for index, part in enumerate(parts):
            if index == 0 and part.casefold() in ("inbox", "收件箱"):
                parent = "inbox"
                continue
            url = (f"{GRAPH}/me/mailFolders/{parent}/childFolders"
                   "?$select=id,displayName&$top=200")
            children = _graph_get(url, token).get("value") or []
            match = next((child for child in children
                          if str(child.get("displayName") or "").casefold() == part.casefold()), None)
            if not match:
                raise SourceError("degraded", f"Graph 找不到邮件文件夹: {path}")
            parent = match["id"]
        return parent

    def _read_folder(self, path, watch, token, key):
        folder_id = self._folder_id(path, token)
        cursor_key = f"{key}:{folder_id}"
        include_body = bool(watch.get("includeBody"))
        select = FIELDS + (",bodyPreview" if include_body else "")
        url = self.auth.cursor(cursor_key) or (
            f"{GRAPH}/me/mailFolders/{folder_id}/messages/delta?$select={select}&$top=50")
        records, pages = [], 0
        resynced = False
        while url and pages < PAGE_LIMIT:
            try:
                data = _graph_get(url, token)
            except SourceError as error:
                if error.state == "resync" and resynced:
                    raise SourceError("degraded", "Graph delta 游标失效，重新同步也失败。") from error
                if error.state != "resync":
                    raise
                self.auth.clear_cursor(cursor_key)
                url = f"{GRAPH}/me/mailFolders/{folder_id}/messages/delta?$select={select}&$top=50"
                resynced = True
                continue
            for message in data.get("value") or []:
                if "@removed" in message:
                    continue
                record = self._record(message, path, watch, include_body)
                if record:
                    records.append(record)
            next_link, delta_link = data.get("@odata.nextLink"), data.get("@odata.deltaLink")
            if delta_link:
                self.auth.set_cursor(cursor_key, delta_link)
                url = None
            elif next_link:
                self.auth.set_cursor(cursor_key, next_link)
                url = next_link
            else:
                url = None
            pages += 1
        return records

    @staticmethod
    def _record(message, folder, watch, include_body):
        received = message.get("receivedDateTime")
        if not received:
            return None
        try:
            when = datetime.fromisoformat(received.replace("Z", "+00:00"))
        except ValueError:
            return None
        if when < datetime.now(timezone.utc) - RECENT:
            return None
        sender = (((message.get("from") or {}).get("emailAddress") or {}).get("address") or "")
        subject = str(message.get("subject") or "")
        if watch.get("onlyUnread") and message.get("isRead"):
            return None
        if not _matches(watch.get("senders"), sender) or not _matches(watch.get("subjectKeywords"), subject):
            return None
        identity = str(message.get("id") or "")
        if not identity:
            return None
        if len(identity) > 200:
            identity = "h:" + hashlib.sha256(identity.encode()).hexdigest()
        return {
            "id": identity, "sender": sender, "subject": subject[:512],
            "receivedAt": when.isoformat(), "isRead": bool(message.get("isRead")),
            "folder": folder,
            "preview": plain(str(message.get("bodyPreview") or ""), 1500) if include_body else "",
        }

    def read(self, watch):
        token = self.auth.access_token()
        key = watch.get("watchId") or "watch"
        records = []
        for folder in watch.get("folders") or ["Inbox"]:
            records.extend(self._read_folder(folder, watch, token, key))
        records.sort(key=lambda item: item["receivedAt"], reverse=True)
        return records[:SCAN_LIMIT]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("login", "whoami"):
        command = commands.add_parser(name)
        command.add_argument("--client-id", default=os.environ.get("MILKBIRD_GRAPH_CLIENT_ID"))
        command.add_argument("--tenant", default=os.environ.get("MILKBIRD_GRAPH_TENANT", "common"))
        command.add_argument("--token-file",
                             default=os.environ.get("MILKBIRD_GRAPH_TOKEN") or DEFAULT_TOKEN_FILE)
        if name == "login":
            command.add_argument("--device-code", action="store_true",
                                 help="use the device code flow (no loopback redirect URI needed)")
    args = parser.parse_args(argv)
    auth = GraphAuth(args.client_id, args.tenant, args.token_file)
    if args.command == "login":
        data = auth.login_device() if args.device_code else auth.login()
        print("登录成功:", data.get("upn") or "(未返回账号)")
        print("令牌文件:", auth.token_file)
        return 0
    me = auth.identity(auth.access_token())
    print(json.dumps(me, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SourceError as error:
        print("ERROR:", error, file=sys.stderr)
        raise SystemExit(1)
