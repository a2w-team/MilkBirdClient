"""Local sign-in via the sibling booking client. No credentials in argv or logs."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent


def campus_network():
    # Use the campus route for these hosts only, preserving other system proxy settings.
    bypass = os.getenv("no_proxy") or os.getenv("NO_PROXY", "")
    hosts = ["sso.hkust-gz.edu.cn", "booking.hkust-gz.edu.cn", "2fa.hkust-gz.edu.cn", "127.0.0.1"]
    os.environ["no_proxy"] = ",".join(dict.fromkeys(filter(None, [*bypass.split(","), *hosts])))


def notice(message):
    subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            "activate",
            "-e",
            'display dialog "'
            + message
            + '" with title "奶鸟 · 校园预约" buttons {"好"} default button "好" giving up after 8',
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def login():
    campus_network()
    from booking import booking

    bc = booking.bc
    state = secrets.token_hex(24)
    auth_url = bc.AUTHZ + "&state=" + state
    env = {"MILKBIRD_LOGIN_PIPE": "1", "HOME": str(Path.home())}
    web = subprocess.run(
        [str(BASE / ".build/CampusSSO")],
        env=env,
        input=auth_url + "\n" + state + "\n",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        if web.returncode or not web.stdout:
            if web.returncode not in (0, 1):
                notice("学校登录页未能完成认证，请检查网络并重新打开奶鸟。")
            return False
        else:
            bc._exchange_code(bc._session(), web.stdout, state)
        booking.bc.load_token()
    except Exception as exc:
        print("Campus sign-in failed:", type(exc).__name__, file=sys.stderr)
        notice("校园认证没有完成，请重新打开奶鸟登录。")
        return False
    notice("校园登录成功。奶鸟现在可以查询真实房源。")
    return True


def ensure_login():
    campus_network()
    from booking import booking

    try:
        if booking.bc.ac.fresh(booking.bc.load_token(), 120):
            return True
    except Exception:
        pass
    return login()


if __name__ == "__main__":
    sys.exit(0 if login() else 1)
