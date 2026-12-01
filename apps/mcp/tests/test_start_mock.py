from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shlex
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tray/dev"))
from start_mock import main, parse_args, print_mcp_config, private_profile


class LauncherTest(unittest.TestCase):
    def test_defaults_and_fixed_profile_database(self):
        default = parse_args([])
        self.assertEqual((default.tray_dir, default.db, default.port, default.booking_checkout),
                         (None, None, 0, None))
        fixed = parse_args(["--tray-dir", "profiles/room tray"])
        self.assertEqual(fixed.tray_dir, Path.cwd() / "profiles/room tray")
        self.assertEqual(fixed.db, fixed.tray_dir / "mock-hub.sqlite")

    def test_real_provider_options_and_explicit_database(self):
        args = parse_args(["--tray-dir", "profile", "--db", "real.sqlite", "--port", "8780",
                           "--booking-checkout", "booking", "--booking-session-dir", "session",
                           "--booking-member", "mock-user@hkust-gz.edu.cn"])
        self.assertEqual((args.db, args.port), (Path.cwd() / "real.sqlite", 8780))
        self.assertEqual((args.booking_checkout, args.booking_session_dir, args.booking_member),
                         (Path.cwd() / "booking", Path.cwd() / "session", "mock-user@hkust-gz.edu.cn"))
        for invalid in (["--booking-checkout", "booking"], ["--port", "65536"]):
            with self.subTest(invalid=invalid), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(invalid)

    def test_outlook_requires_explicit_opt_in_and_member_binding(self):
        self.assertFalse(parse_args([]).outlook_watch)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--outlook-watch"])
        args = parse_args(["--outlook-watch", "--outlook-member", "mock-alice@hkust-gz.edu.cn"])
        self.assertTrue(args.outlook_watch)
        self.assertEqual(args.outlook_member, "mock-alice@hkust-gz.edu.cn")

    def test_launcher_wires_real_provider_database_and_tray_profile(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            profile = Path(tmp) / "profile"
            provider = object()
            output = io.StringIO()
            with (patch("start_mock.booking_provider", return_value=provider) as load,
                  patch("start_mock.MockHub") as server, patch("start_mock.signal.signal"),
                  patch("start_mock.os.umask"), patch("start_mock.run_tray", return_value=0) as tray,
                  redirect_stdout(output)):
                hub = server.return_value.__enter__.return_value
                hub.server_port = 8780
                result = main(["--tray-dir", str(profile), "--port", "8780",
                               "--booking-checkout", tmp, "--booking-session-dir", tmp,
                               "--booking-member", "mock-user@hkust-gz.edu.cn"])
            self.assertEqual(result, 0)
            self.assertEqual(load.call_args.args[0].booking_member, "mock-user@hkust-gz.edu.cn")
            self.assertEqual(server.call_args.args, (8780, profile / "mock-hub.sqlite"))
            self.assertIs(server.call_args.kwargs["provider"], provider)
            env = tray.call_args.args[1]
            self.assertEqual(env["MILKBIRD_TRAY_DIR"], str(profile.resolve()))
            self.assertEqual(env["MILKBIRD_API_ORIGIN"], "http://127.0.0.1:8780")
            secret = server.call_args.kwargs["confirmation_secret"]
            self.assertEqual(env["MILKBIRD_DEVICE_CONFIRMATION_SECRET"], secret)
            self.assertNotIn(secret, output.getvalue())
            hub.shutdown.assert_called_once()

    def test_fixed_profile_is_private_and_printed_configuration_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tray's profile"
            profile = private_profile(path)
            self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o700)
            self.assertEqual(private_profile(path), profile)
            out = io.StringIO()
            with redirect_stdout(out):
                print_mcp_config(profile)
            _, command, label, config = out.getvalue().split("\n", 3)
            parsed = shlex.split(command)
            self.assertEqual(parsed[:4], ["claude", "mcp", "add", "--env"])
            self.assertEqual(parsed[4], f"MILKBIRD_TRAY_DIR={profile}")
            self.assertEqual(label, ".mcp.json")
            server = json.loads(config)["mcpServers"]["milkbird"]
            self.assertEqual(server["env"], {"MILKBIRD_TRAY_DIR": str(profile)})
            self.assertEqual(parsed[-2:], [server["command"], *server["args"]])
            self.assertTrue(Path(server["args"][0]).is_file())

            profile.chmod(0o755)
            with self.assertRaisesRegex(OSError, "0700"):
                private_profile(profile)
