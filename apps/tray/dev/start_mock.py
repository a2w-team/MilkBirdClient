#!/usr/bin/env python3
"""Start MilkBird Tray and its loopback Hub in one command."""
import argparse
from contextlib import nullcontext
import json
import os
import secrets
from pathlib import Path
import shlex
import signal
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread

from mock_hub import CODE, DOMAINS, MockError, MockHub, add_booking_args, booking_provider, validate_booking_args
from apps.mcp.outlook_graph import DEFAULT_TOKEN_FILE, GraphAuth, GraphOutlookSource
from apps.mcp.outlook_watch import MacOutlookAppleScriptSource, TextClassifier, WatchRunner

TRAY = Path(__file__).resolve().parents[1]


def run_tray(command, env):
    with subprocess.Popen(command, env=env, start_new_session=True) as tray:
        try:
            return tray.wait()
        finally:
            if tray.poll() is None:
                os.killpg(tray.pid, signal.SIGTERM)
                try:
                    tray.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(tray.pid, signal.SIGKILL)


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tray-dir", type=Path, help="fixed private Tray profile directory")
    parser.add_argument("--db", type=Path, help="SQLite path (defaults to mock-hub.sqlite in a fixed profile)")
    parser.add_argument("--port", type=int, default=0, help="loopback port, 0 selects a free port")
    parser.add_argument("--outlook-watch", action="store_true", help="opt in to local Outlook automation")
    parser.add_argument("--outlook-member", help="Mock Hub member ID bound to the local Outlook account")
    parser.add_argument("--outlook-graph-client-id",
                        help="Microsoft Graph public client ID; uses Graph instead of local Outlook")
    parser.add_argument("--outlook-graph-tenant", default="common",
                        help="Entra tenant id or domain for the Graph login (default: common)")
    parser.add_argument("--outlook-graph-token", type=Path,
                        help=f"Graph token file (default: {DEFAULT_TOKEN_FILE})")
    add_booking_args(parser)
    args = parser.parse_args(argv)
    validate_booking_args(parser, args)
    args.outlook_member = args.outlook_member or args.booking_member
    if args.outlook_watch and (not args.outlook_member or not args.outlook_member.startswith("mock-")
                               or "@" not in args.outlook_member):
        parser.error("--outlook-watch requires --outlook-member (or --booking-member) with the Mock Hub member ID")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    for name in ("tray_dir", "db", "booking_checkout", "booking_session_dir", "outlook_graph_token"):
        path = getattr(args, name)
        if path is not None:
            setattr(args, name, path.expanduser().absolute())
    if args.tray_dir is not None and args.db is None:
        args.db = args.tray_dir / "mock-hub.sqlite"
    return args


def private_profile(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
        raise OSError(f"Tray profile must be a directory with mode 0700: {path}")
    return path.resolve()


def print_mcp_config(profile):
    script = TRAY.parent / "mcp" / "milkbird_mcp.py"
    env = {"MILKBIRD_TRAY_DIR": str(profile)}
    print("Claude Code · 在项目目录执行", flush=True)
    print(shlex.join(["claude", "mcp", "add", "--env", f"MILKBIRD_TRAY_DIR={profile}",
                      "--transport", "stdio", "--scope", "project", "milkbird", "--", "python3", str(script)]),
          flush=True)
    print(".mcp.json", flush=True)
    print(json.dumps({"mcpServers": {"milkbird": {
        "type": "stdio", "command": "python3", "args": [str(script)], "env": env,
    }}}, ensure_ascii=False, indent=2), flush=True)


def outlook_runner(hub, member, secret, source=None):
    if source is None:
        source = MacOutlookAppleScriptSource(member.removeprefix("mock-"))
    def active():
        with hub.changed:
            return [] if hub.personal.closed else hub.personal.watches.active(member)

    def report(watch_id, action, body):
        with hub.changed:
            if hub.personal.closed:
                return None
            try:
                with hub.personal.db:
                    result = hub.runner_action(member, watch_id, action, body, secret)
                hub.changed.notify_all()
                return result
            except MockError as error:
                if error.code != "stale_watch_lease":
                    raise
                return None

    return WatchRunner(source, active, report, classifier=TextClassifier.from_env())


def main(argv=None):
    args = parse_args(argv)
    signal.signal(signal.SIGTERM, terminate)
    os.umask(0o077)
    command = ["cargo", "run", "--locked", "--manifest-path", str(TRAY / "src-tauri" / "Cargo.toml")]
    try:
        secret = secrets.token_urlsafe(32)
        profile_context = (nullcontext(args.tray_dir) if args.tray_dir else
                           TemporaryDirectory(prefix="milkbird-mock-", dir="/tmp"))
        with profile_context as profile_path:
            profile = private_profile(Path(profile_path))
            provider = booking_provider(args)
            with MockHub(args.port, args.db or ":memory:", provider=provider, confirmation_secret=secret) as hub:
                origin = f"http://127.0.0.1:{hub.server_port}"
                env = {
                    **os.environ,
                    "MILKBIRD_API_ORIGIN": origin,
                    "MILKBIRD_DEVICE_CONFIRMATION_SECRET": secret,
                    "MILKBIRD_ALLOWED_EMAIL_DOMAINS": ",".join(DOMAINS),
                    "MILKBIRD_TRAY_DIR": str(profile),
                    "MILKBIRD_TRAY_TITLE": "MilkBird Booking" if provider else "a2w Mock",
                }
                env.pop("MILKBIRD_CLASSIFIER_API_KEY", None)
                for key in ("NO_PROXY", "no_proxy"):
                    env[key] = ",".join(filter(None, (env.get(key), "127.0.0.1")))
                stopped = Event()
                if args.outlook_watch:
                    source = None
                    if args.outlook_graph_client_id:
                        source = GraphOutlookSource(GraphAuth(
                            args.outlook_graph_client_id, args.outlook_graph_tenant,
                            args.outlook_graph_token or DEFAULT_TOKEN_FILE))
                    runner = outlook_runner(hub, args.outlook_member, secret, source)
                    Thread(target=runner.run, args=(stopped,), daemon=True, name="outlook-watch").start()
                server = Thread(target=hub.serve_forever, daemon=True)
                server.start()
                try:
                    print(f"MilkBird {'Booking' if provider else 'Mock'} · {origin}", flush=True)
                    print(f"MILKBIRD_TRAY_DIR={profile}", flush=True)
                    login = (args.booking_member or (args.outlook_member if args.outlook_watch else None)
                             or "校园邮箱").removeprefix("mock-")
                    print(f"用 {login} 登录，获取验证码后输入 {CODE}。按 Ctrl+C 退出。", flush=True)
                    if args.outlook_watch:
                        backend = "Microsoft Graph" if args.outlook_graph_client_id else "本机 Outlook"
                        print(f"Outlook 关注已启用（{backend}） · {args.outlook_member}", flush=True)
                    print_mcp_config(profile)
                    return run_tray(command, env)
                finally:
                    stopped.set()
                    hub.shutdown()
                    server.join()
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as error:
        raise SystemExit(f"无法启动 MilkBird：{error}") from error


if __name__ == "__main__":
    raise SystemExit(main())
