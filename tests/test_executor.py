"""Tests for the AutoPower root executor.

Run with either::

    python -m unittest discover -s tests -p "test_executor.py" -v
    python tests/test_executor.py

No test ever invokes a real systemctl/poweroff/rtcwake binary or touches the
real ``/etc/systemd/system``, ``/var/lib/autopower`` or ``/usr/local/lib``
paths: every path and subprocess is injected through :class:`Executor`.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import autopower_core as core  # noqa: E402
import autopower_executor as apx  # noqa: E402

EXECUTOR_SCRIPT = SERVER_DIR / "autopower_executor.py"

ON_RULE = {
    "dayType": ["1"],
    "powerAction": "ON",
    "hour": "18",
    "minute": "00",
    "skipHolidays": False,
}
OFF_RULE = {
    "dayType": ["1"],
    "powerAction": "OFF",
    "hour": "01",
    "minute": "40",
    "skipHolidays": False,
}

STATUS_KEYS = {
    "version",
    "varDir",
    "lastTickAt",
    "lastResult",
    "message",
    "warnings",
    "configSha256",
    "holidaySha256",
    "nextOn",
    "nextOff",
    "rtcTarget",
    "lastPoweroffKey",
}

UNIT_NAMES = (
    "autopower-rtc.service",
    "autopower-tick.service",
    "autopower-tick.timer",
    "autopower-tick.path",
)


def config_doc(rules=None, enabled=True):
    if rules is None:
        rules = [dict(ON_RULE), dict(OFF_RULE)]
    return {"enabled": enabled, "rules": rules}


def holiday_doc(days_2026=(), days_2027=()):
    return {
        "schemaVersion": 1,
        "updatedAt": "2026-12-27 22:40:00",
        "years": {
            "2026": {
                "fetchedAt": "2026-12-27 22:40:00",
                "source": "test",
                "days": [dict(day) for day in days_2026],
            },
            "2027": {
                "fetchedAt": "2026-12-27 22:40:00",
                "source": "test",
                "days": [dict(day) for day in days_2027],
            },
        },
    }


def epoch_of(dt: datetime) -> int:
    return int(time.mktime(dt.timetuple()))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_symlink(link, target, *, is_dir: bool = False) -> None:
    if os.name == "nt":
        os.symlink(target, link, target_is_directory=is_dir)
    else:
        os.symlink(target, link)


def is_symlink_supported() -> bool:
    if not hasattr(os, "symlink"):
        return False
    probe_dir = tempfile.mkdtemp(prefix="autopower-symlink-probe-")
    try:
        target = os.path.join(probe_dir, "target")
        link = os.path.join(probe_dir, "link")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("x")
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            return False
        return True
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


class FakeCommands:
    """In-memory subprocess stubs that record every invocation."""

    def __init__(self):
        self.run_calls: list[list[str]] = []
        self.spawn_attempts: list[list[str]] = []
        self.spawn_calls: list[list[str]] = []
        self.spawn_error: Exception | None = None
        self.rtc_fail = False
        self.rtc_stderr = "stub rtc failure"
        self.systemctl_stderr = "stub systemctl failure"
        self.fail_predicates: list = []
        self.observer = None

    def run(self, argv, **kwargs):
        argv = list(argv)
        if self.observer is not None:
            self.observer("run", argv)
        self.run_calls.append(argv)
        name = os.path.basename(argv[0])
        if name == "rtcwake":
            if self.rtc_fail:
                return subprocess.CompletedProcess(argv, 1, "", self.rtc_stderr)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if name == "systemctl":
            for predicate in self.fail_predicates:
                if predicate(argv[1:]):
                    return subprocess.CompletedProcess(
                        argv, 1, "", self.systemctl_stderr
                    )
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def spawn(self, argv, **kwargs):
        argv = list(argv)
        if self.observer is not None:
            self.observer("spawn", argv)
        self.spawn_attempts.append(argv)
        if self.spawn_error is not None:
            raise self.spawn_error
        self.spawn_calls.append(argv)
        return None

    def rtc_calls(self):
        return [
            argv
            for argv in self.run_calls
            if os.path.basename(argv[0]) == "rtcwake"
        ]

    def systemctl_calls(self):
        return [
            argv
            for argv in self.run_calls
            if os.path.basename(argv[0]) == "systemctl"
        ]


class Harness:
    """Temporary directory layout + injected executor factory."""

    STUB_POWEROFF = "/stub/sbin/poweroff"
    STUB_RTCWAKE = "/stub/usr/sbin/rtcwake"
    STUB_SYSTEMCTL = "/stub/bin/systemctl"

    def __init__(self, testcase: unittest.TestCase):
        self.tmp = Path(tempfile.mkdtemp(prefix="autopower-executor-"))
        testcase.addCleanup(shutil.rmtree, self.tmp, True)
        self.var_dir = self.tmp / "var"
        self.var_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.lib_dir = self.tmp / "lib" / "autopower"
        self.systemd_dir = self.tmp / "systemd"
        self.systemd_dir.mkdir()
        self.fake = FakeCommands()
        # 2026-12-28 is a Monday.
        self.now = datetime(2026, 12, 28, 1, 39, 0)

    def options(self, **overrides):
        opts = dict(
            var_dir=self.var_dir,
            state_dir=self.state_dir,
            lib_dir=self.lib_dir,
            systemd_dir=self.systemd_dir,
            poweroff_candidates=(self.STUB_POWEROFF,),
            rtcwake_candidates=(self.STUB_RTCWAKE,),
            systemctl_candidates=(self.STUB_SYSTEMCTL,),
            is_executable=lambda path: path.startswith("/stub/"),
            runner=self.fake.run,
            spawner=self.fake.spawn,
            now_fn=lambda: self.now,
            euid_fn=lambda: 0,
        )
        opts.update(overrides)
        return opts

    def executor(self, **overrides):
        return apx.Executor(**self.options(**overrides))

    def write_config(self, config=None):
        if config is None:
            config = config_doc()
        data = json.dumps(config, ensure_ascii=False).encode("utf-8")
        (self.var_dir / "setscheduler.json").write_bytes(data)
        return data

    def write_holiday(self, doc=None):
        if doc is None:
            doc = holiday_doc()
        data = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        (self.var_dir / "holiday-data.json").write_bytes(data)
        return data

    def seed_status(self, **fields):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": core.EXECUTOR_VERSION,
            "varDir": str(self.var_dir),
            "lastTickAt": "2026-12-28 01:38:00",
            "lastResult": "ok",
            "message": "",
            "warnings": [],
            "configSha256": "",
            "holidaySha256": "",
            "nextOn": None,
            "nextOff": None,
            "rtcTarget": None,
            "lastPoweroffKey": None,
        }
        payload.update(fields)
        (self.state_dir / "status.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        return payload

    def read_status(self):
        return json.loads(
            (self.state_dir / "status.json").read_text(encoding="utf-8")
        )


def run_main(argv, euid=0, **options):
    """Call apx.main with root injected, capturing stderr."""

    options.pop("euid_fn", None)
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        rc = apx.main(argv, euid_fn=lambda: euid, **options)
    return rc, stderr.getvalue()


class TestRootAndCli(unittest.TestCase):
    def test_fixed_command_candidates(self):
        self.assertEqual(
            apx.POWEROFF_CANDIDATES, ("/sbin/poweroff", "/usr/sbin/poweroff")
        )
        self.assertEqual(
            apx.RTCWAKE_CANDIDATES, ("/usr/sbin/rtcwake", "/sbin/rtcwake")
        )
        self.assertEqual(
            apx.SYSTEMCTL_CANDIDATES, ("/usr/bin/systemctl", "/bin/systemctl")
        )
        defaults = apx.Executor()
        self.assertEqual(defaults.poweroff_candidates, apx.POWEROFF_CANDIDATES)
        self.assertEqual(defaults.rtcwake_candidates, apx.RTCWAKE_CANDIDATES)
        self.assertEqual(defaults.state_dir, "/var/lib/autopower")
        self.assertEqual(defaults.lib_dir, "/usr/local/lib/autopower")
        self.assertEqual(defaults.systemd_dir, "/etc/systemd/system")

    def test_resolve_executable_uses_candidate_order(self):
        self.assertEqual(
            apx.resolve_executable(
                ("/first", "/second"), is_executable=lambda p: True
            ),
            "/first",
        )
        self.assertEqual(
            apx.resolve_executable(
                ("/first", "/second"), is_executable=lambda p: p == "/second"
            ),
            "/second",
        )
        self.assertIsNone(
            apx.resolve_executable(("/a", "/b"), is_executable=lambda p: False)
        )
        self.assertEqual(
            apx.resolve_executable(apx.RTCWAKE_CANDIDATES, is_executable=lambda p: True),
            "/usr/sbin/rtcwake",
        )
        self.assertEqual(
            apx.resolve_executable(apx.POWEROFF_CANDIDATES, is_executable=lambda p: True),
            "/sbin/poweroff",
        )

    def test_non_root_tick_refused_via_main(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, err = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=1, **h.options()
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("root", err)
        self.assertFalse((h.state_dir / "status.json").exists())
        self.assertEqual(h.fake.run_calls, [])
        self.assertEqual(h.fake.spawn_attempts, [])

    def test_non_root_methods_raise_and_do_nothing(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        bad = h.executor(euid_fn=lambda: 1000)
        for name in ("on_boot", "tick", "on_shutdown", "install", "uninstall"):
            with self.subTest(method=name):
                with self.assertRaises(apx.ExecutorError):
                    getattr(bad, name)()
        self.assertEqual(h.fake.run_calls, [])
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertFalse((h.state_dir / "status.json").exists())
        self.assertFalse((h.lib_dir / "VERSION").exists())
        self.assertEqual(list(h.systemd_dir.iterdir()), [])

    def test_help_works_under_python_isolated_mode(self):
        # -I ignores PYTHONUTF8/PYTHONIOENCODING, so a cp1252 Windows pipe
        # would fail encoding the Chinese help text.  Force UTF-8 in the child
        # with "-X utf8" (still isolated) and decode explicitly in the parent
        # so the test is independent of the parent's locale/PYTHONUTF8 too.
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", str(EXECUTOR_SCRIPT), "--help"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for mode in ("on-boot", "tick", "on-shutdown", "install", "uninstall"):
            self.assertIn(mode, proc.stdout)

    def test_isolated_mode_cli_rejects_relative_var_dir(self):
        # Safe on every platform: non-root exits at the root check, root exits
        # at var-dir validation before touching any path.  "-X utf8" keeps the
        # isolated child's Chinese stderr encodable on cp1252 Windows pipes.
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(EXECUTOR_SCRIPT),
                "install",
                "--var-dir",
                "relative/var",
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(proc.stderr.strip())

    def test_main_requires_var_dir_argument(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                apx.main(["tick"], euid_fn=lambda: 0)
        self.assertEqual(ctx.exception.code, 2)

    def test_main_dispatches_tick_with_injected_deps(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 40, 30)
        rc, err = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
        status = h.read_status()
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(status["lastResult"], "ok")

    def test_main_dispatches_on_boot_and_on_shutdown(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        rc, err = run_main(
            ["on-boot", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        status = h.read_status()
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:39:00")
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")
        self.assertEqual(h.fake.spawn_attempts, [])

        # Switch to an OFF-only config so shutdown clears the alarm.
        h.write_config(config_doc(rules=[dict(OFF_RULE)]))
        h.now = datetime(2026, 12, 28, 1, 39, 30)
        rc, err = run_main(
            ["on-shutdown", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(
            h.fake.rtc_calls()[-1], [h.STUB_RTCWAKE, "-m", "disable"]
        )
        status = h.read_status()
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:39:30")
        self.assertIsNone(status["nextOn"])
        self.assertEqual(status["nextOff"], "2026-12-28 01:40:00")

    def test_systemd_quote(self):
        q = apx._systemd_quote
        self.assertEqual(q("/usr/local/lib/autopower/autopower_executor.py"),
                         "/usr/local/lib/autopower/autopower_executor.py")
        self.assertEqual(q("/vol1/@appdata/AutoPower"), "/vol1/@appdata/AutoPower")
        self.assertEqual(q("/tmp/var with space"), '"/tmp/var with space"')
        # % is doubled to defeat specifier expansion; the resulting value is
        # no longer a "plain safe" token, so it is quoted as well (%% parses
        # back to a literal % inside systemd quotes).
        self.assertEqual(q("/tmp/a%b"), '"/tmp/a%%b"')
        self.assertEqual(q('/tmp/a"b'), '"/tmp/a\\"b"')
        self.assertEqual(q("/tmp/a\\b"), '"/tmp/a\\\\b"')


class TestInputSafety(unittest.TestCase):
    def test_config_symlink_rejected(self):
        if not is_symlink_supported():
            self.skipTest("symlinks are not supported on this platform")
        h = Harness(self)
        real = h.tmp / "real-config.json"
        real.write_bytes(
            json.dumps(config_doc(), ensure_ascii=False).encode("utf-8")
        )
        make_symlink(h.var_dir / "setscheduler.json", real)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, err = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("符号链接", status["message"])
        self.assertEqual(status["configSha256"], "")
        self.assertEqual(status["nextOn"], None)
        # Unknown RTC state + corrupt config -> attempt to clear the alarm.
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])

    def test_config_symlink_branch_detected_via_lstat(self):
        # Cross-platform coverage of the symlink guard even on hosts where
        # creating symlinks needs extra privileges.
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        target = os.path.realpath(str(h.var_dir / "setscheduler.json"))
        wanted = os.path.normcase(os.path.abspath(target))
        real_lstat = os.lstat

        def fake_lstat(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if os.path.normcase(os.path.abspath(os.fspath(path))) == wanted:
                return os.stat_result((stat.S_IFLNK | 0o777,) + tuple(st)[1:])
            return st

        h.now = datetime(2026, 12, 28, 1, 40, 0)
        with mock.patch.object(apx.os, "lstat", side_effect=fake_lstat):
            rc, _ = run_main(
                ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
            )
        self.assertEqual(rc, 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("符号链接", status["message"])

    def test_config_oversize_rejected(self):
        h = Harness(self)
        (h.var_dir / "setscheduler.json").write_bytes(b" " * (128 * 1024 + 1))
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("过大", status["message"])
        self.assertEqual(status["configSha256"], "")

    def test_config_non_regular_rejected(self):
        h = Harness(self)
        (h.var_dir / "setscheduler.json").mkdir()
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("普通文件", status["message"])

    def test_config_corrupt_or_invalid_rejected(self):
        cases = {
            "invalid-json": b"{not json",
            "invalid-utf8": b"\xff\xfe{}",
            "deep-nesting": b"[" * 2000 + b"]" * 2000,
            "enabled-not-bool": json.dumps(
                {"enabled": "true", "rules": []}
            ).encode("utf-8"),
            "injection-hour": json.dumps(
                {
                    "enabled": True,
                    "rules": [
                        {
                            "dayType": ["1"],
                            "powerAction": "OFF",
                            "hour": "01; touch /tmp/autopower-pwned",
                            "minute": "40",
                        }
                    ],
                }
            ).encode("utf-8"),
            "injection-daytype": json.dumps(
                {
                    "enabled": True,
                    "rules": [
                        {
                            "dayType": ["1; poweroff"],
                            "powerAction": "OFF",
                            "hour": "01",
                            "minute": "40",
                        }
                    ],
                }
            ).encode("utf-8"),
        }
        for label, raw in cases.items():
            with self.subTest(case=label):
                h = Harness(self)
                (h.var_dir / "setscheduler.json").write_bytes(raw)
                h.now = datetime(2026, 12, 28, 1, 40, 0)
                rc, _ = run_main(
                    ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
                )
                self.assertEqual(rc, 1)
                self.assertEqual(h.fake.spawn_attempts, [])
                status = h.read_status()
                self.assertEqual(status["lastResult"], "error")
                self.assertIn("配置无效", status["message"])
                self.assertEqual(status["configSha256"], sha256_bytes(raw))
                self.assertIsNone(status["nextOn"])
                self.assertIsNone(status["nextOff"])
                self.assertEqual(
                    h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]]
                )
                # Only the fixed rtcwake path was ever invoked.
                self.assertTrue(
                    all(
                        os.path.basename(call[0]) == "rtcwake"
                        for call in h.fake.run_calls
                    )
                )

    def test_config_missing_is_disabled_with_warning(self):
        h = Harness(self)
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["configSha256"], "")
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])
        self.assertIsNone(status["rtcTarget"])
        self.assertTrue(any("配置文件不存在" in w for w in status["warnings"]))
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])

        # Next tick: RTC already known to be cleared -> no extra rtcwake call.
        h.now = datetime(2026, 12, 28, 1, 40, 30)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        self.assertEqual(h.fake.spawn_attempts, [])

    def test_disabled_config_clears_prev_rtc_then_stops_calling(self):
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        h.seed_status(rtcTarget=123456)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])
        h.now = datetime(2026, 12, 28, 1, 41, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])

    def test_holiday_missing_fails_open_with_warning(self):
        # docs/ARCHITECTURE.md 4.2: missing/corrupt holiday data fails open
        # (treated as non-holiday), with a warning.  Section 8's summary bullet
        # mentions holidays too; 4.2 is the explicit scheduling contract used
        # by core.next_events and the server.
        h = Harness(self)
        off_skip = dict(OFF_RULE, skipHolidays=True)
        h.write_config(config_doc(rules=[off_skip]))
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["holidaySha256"], "")
        self.assertTrue(
            any("节假日数据不存在" in w for w in status["warnings"])
        )
        self.assertEqual(status["nextOff"], "2027-01-04 01:40:00")

    def test_holiday_corrupt_fails_open_with_warning(self):
        h = Harness(self)
        off_skip = dict(OFF_RULE, skipHolidays=True)
        h.write_config(config_doc(rules=[off_skip]))
        raw = b'{"schemaVersion": 1, "years": {}}'
        (h.var_dir / "holiday-data.json").write_bytes(raw)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["holidaySha256"], sha256_bytes(raw))
        self.assertTrue(any("节假日数据无效" in w for w in status["warnings"]))

    def test_holiday_deeply_nested_or_invalid_utf8_fails_open(self):
        cases = {
            "deep-nesting": b"[" * 2000 + b"]" * 2000,
            "invalid-utf8": b"\xff\xfe{}",
        }
        for label, raw in cases.items():
            with self.subTest(case=label):
                h = Harness(self)
                off_skip = dict(OFF_RULE, skipHolidays=True)
                h.write_config(config_doc(rules=[off_skip]))
                (h.var_dir / "holiday-data.json").write_bytes(raw)
                h.now = datetime(2026, 12, 28, 1, 40, 0)
                rc, _ = run_main(
                    ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
                )
                self.assertEqual(rc, 0)
                self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
                status = h.read_status()
                self.assertEqual(status["lastResult"], "ok")
                self.assertEqual(status["holidaySha256"], sha256_bytes(raw))
                self.assertTrue(
                    any("节假日数据无效" in w for w in status["warnings"])
                )

    def test_holiday_oversize_rejected_with_warning(self):
        h = Harness(self)
        h.write_config()
        (h.var_dir / "holiday-data.json").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["holidaySha256"], "")
        self.assertTrue(any("文件过大" in w for w in status["warnings"]))
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")

    def test_holiday_symlink_rejected_with_warning(self):
        if not is_symlink_supported():
            self.skipTest("symlinks are not supported on this platform")
        h = Harness(self)
        h.write_config()
        real = h.tmp / "real-holiday.json"
        real.write_bytes(
            json.dumps(holiday_doc(), ensure_ascii=False).encode("utf-8")
        )
        make_symlink(h.var_dir / "holiday-data.json", real)
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["holidaySha256"], "")
        self.assertTrue(any("符号链接" in w for w in status["warnings"]))

    def test_marker_blocks_poweroff_and_clears_rtc(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        (h.var_dir / ".autopower-uninstalled").write_text("1", encoding="utf-8")
        h.seed_status(rtcTarget=None)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        # Marker always forces an RTC clear attempt, even if state said None.
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("卸载标记", status["message"])
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])
        self.assertIsNone(status["rtcTarget"])

    def test_corrupt_status_file_is_ignored_and_replaced(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.state_dir.mkdir(parents=True, exist_ok=True)
        (h.state_dir / "status.json").write_text("{broken", encoding="utf-8")
        h.now = datetime(2026, 12, 28, 1, 40, 30)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        status = h.read_status()
        self.assertTrue(any("状态文件无效" in w for w in status["warnings"]))
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])

    def test_status_symlink_is_not_followed_on_read_or_write(self):
        if not is_symlink_supported():
            self.skipTest("symlinks are not supported on this platform")
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        outside = h.tmp / "outside-status.json"
        outside.write_text(
            json.dumps({"lastPoweroffKey": "2026-12-28 01:40", "rtcTarget": 999}),
            encoding="utf-8",
        )
        h.state_dir.mkdir(parents=True, exist_ok=True)
        make_symlink(h.state_dir / "status.json", outside)
        h.now = datetime(2026, 12, 28, 1, 40, 30)
        rc, _ = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0)
        status_path = h.state_dir / "status.json"
        self.assertFalse(status_path.is_symlink())
        status = h.read_status()
        self.assertTrue(any("状态文件无效" in w for w in status["warnings"]))
        # The planted lastPoweroffKey must not have been trusted: poweroff ran.
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
        # The outside file was never overwritten through the link.
        self.assertEqual(
            json.loads(outside.read_text(encoding="utf-8"))["rtcTarget"], 999
        )

    def test_tick_var_dir_not_a_directory_is_safe_disabled(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        not_a_dir = h.tmp / "var-is-a-file"
        not_a_dir.write_text("x", encoding="utf-8")
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        rc, err = run_main(
            ["tick", "--var-dir", str(not_a_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["rtcTarget"])
        self.assertTrue(any("配置文件不存在" in w for w in status["warnings"]))

    def test_tick_state_dir_unusable_fails_before_any_action(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        state_file = h.tmp / "state-as-file"
        state_file.write_text("x", encoding="utf-8")
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        opts = h.options(state_dir=state_file)
        rc, err = run_main(
            ["tick", "--var-dir", str(h.var_dir)], euid=0, **opts
        )
        self.assertEqual(rc, 1)
        self.assertIn("错误", err)
        self.assertEqual(h.fake.run_calls, [])
        self.assertEqual(h.fake.spawn_attempts, [])


class TestOnBoot(unittest.TestCase):
    def test_on_boot_sets_rtc_and_never_powers_off(self):
        h = Harness(self)
        config_raw = h.write_config()
        holiday_raw = h.write_holiday()
        # Exactly on the OFF minute: on-boot must still never power off.
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        ex = h.executor()
        self.assertEqual(ex.on_boot(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        target_dt = datetime(2026, 12, 28, 18, 0, 0)
        target = epoch_of(target_dt)
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        status = h.read_status()
        self.assertEqual(set(status), STATUS_KEYS)
        self.assertEqual(status["version"], core.EXECUTOR_VERSION)
        self.assertEqual(status["varDir"], os.path.realpath(str(h.var_dir)))
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:40:00")
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["message"], "")
        self.assertEqual(status["warnings"], [])
        self.assertEqual(status["configSha256"], sha256_bytes(config_raw))
        self.assertEqual(status["holidaySha256"], sha256_bytes(holiday_raw))
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")
        self.assertEqual(status["nextOff"], "2027-01-04 01:40:00")
        self.assertEqual(status["rtcTarget"], target)
        self.assertIsNone(status["lastPoweroffKey"])

    def test_on_boot_rearms_rtc_even_when_target_unchanged(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        h.seed_status(rtcTarget=target, lastPoweroffKey="2026-12-28 01:40")
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        self.assertEqual(h.executor().on_boot(), 0)
        # Boot always re-arms the hardware alarm explicitly; only tick skips
        # unchanged targets.
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["rtcTarget"], target)
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:39:00")

    def test_on_boot_disabled_clears_explicitly_even_if_state_says_cleared(self):
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        h.seed_status(rtcTarget=None)
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        self.assertEqual(h.executor().on_boot(), 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        self.assertIsNone(h.read_status()["rtcTarget"])

    def test_on_boot_disabled_clears_rtc(self):
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        h.seed_status(rtcTarget=12345)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        self.assertEqual(h.executor().on_boot(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])

    def test_on_boot_missing_config_clears_rtc_with_warning(self):
        h = Harness(self)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        self.assertEqual(h.executor().on_boot(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["configSha256"], "")
        self.assertIsNone(status["nextOn"])
        self.assertTrue(any("配置文件不存在" in w for w in status["warnings"]))

    def test_on_boot_corrupt_config_never_sets_rtc(self):
        h = Harness(self)
        raw = b'{"enabled": true, "rules": [{"dayType": ["1"], "powerAction": "ON", "hour": "99", "minute": "00"}]}'
        (h.var_dir / "setscheduler.json").write_bytes(raw)
        h.write_holiday()
        h.seed_status(rtcTarget=None)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        self.assertEqual(h.executor().on_boot(), 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("配置无效", status["message"])
        self.assertEqual(status["configSha256"], sha256_bytes(raw))
        self.assertIsNone(status["rtcTarget"])
        self.assertIsNone(status["nextOn"])

    def test_on_boot_marker_present_stops_scheduling(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        (h.var_dir / ".autopower-uninstalled").write_text("1", encoding="utf-8")
        h.seed_status(rtcTarget=555)
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        self.assertEqual(h.executor().on_boot(), 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("卸载标记", status["message"])
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])
        self.assertIsNone(status["rtcTarget"])

    def test_on_boot_rtc_failure_is_warning_and_retried(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        # Previous state already names the same target; a failed boot-time
        # re-arm must still be retried by tick rather than assumed armed.
        h.seed_status(rtcTarget=target)
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        h.fake.rtc_fail = True
        ex = h.executor()
        self.assertEqual(ex.on_boot(), 0)
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertTrue(
            any("设置 RTC 唤醒时间失败" in w for w in status["warnings"])
        )
        self.assertEqual(h.fake.spawn_attempts, [])

        # Next tick retries the set even though the old target equalled the
        # desired target, because rtcTarget was reset to null on failure.
        h.fake.rtc_fail = False
        h.now = datetime(2026, 12, 28, 1, 39, 30)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(h.read_status()["rtcTarget"], target)
        self.assertEqual(len(h.fake.rtc_calls()), 2)

        # A later boot also explicitly re-arms and succeeds.
        h.now = datetime(2026, 12, 28, 1, 39, 45)
        self.assertEqual(ex.on_boot(), 0)
        self.assertEqual(h.read_status()["rtcTarget"], target)
        self.assertEqual(len(h.fake.rtc_calls()), 3)

    def test_on_boot_without_on_rules_clears_rtc(self):
        h = Harness(self)
        h.write_config(config_doc(rules=[dict(OFF_RULE)]))
        h.write_holiday()
        h.seed_status(rtcTarget=777)
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        self.assertEqual(h.executor().on_boot(), 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertIsNone(status["nextOn"])
        self.assertEqual(status["nextOff"], "2026-12-28 01:40:00")
        self.assertIsNone(status["rtcTarget"])


class TestTick(unittest.TestCase):
    def test_tick_exact_minute_poweroff_once(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 40, 30)
        ex = h.executor()
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:40:30")
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")
        self.assertEqual(status["nextOff"], "2027-01-04 01:40:00")
        self.assertEqual(status["rtcTarget"], target)

        # Same minute again: deduplicated, no second poweroff, no RTC churn.
        h.now = datetime(2026, 12, 28, 1, 40, 50)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.spawn_calls), 1)
        self.assertEqual(len(h.fake.rtc_calls()), 1)
        self.assertEqual(
            h.read_status()["lastPoweroffKey"], "2026-12-28 01:40"
        )

        # Next minute: not due.
        h.now = datetime(2026, 12, 28, 1, 41, 0)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.spawn_calls), 1)

        # Next Monday at 01:40: a fresh key triggers again.
        h.now = datetime(2027, 1, 4, 1, 40, 0)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.spawn_calls), 2)
        status = h.read_status()
        self.assertEqual(status["lastPoweroffKey"], "2027-01-04 01:40")
        self.assertEqual(status["nextOn"], "2027-01-04 18:00:00")
        self.assertEqual(status["nextOff"], "2027-01-11 01:40:00")

    def test_tick_not_due_other_minutes(self):
        for minute, second in ((39, 59), (41, 0)):
            with self.subTest(minute=minute):
                h = Harness(self)
                h.write_config()
                h.write_holiday()
                h.now = datetime(2026, 12, 28, 1, minute, second)
                self.assertEqual(h.executor().tick(), 0)
                self.assertEqual(h.fake.spawn_attempts, [])
                self.assertIsNone(h.read_status()["lastPoweroffKey"])

    def test_tick_resolves_default_fixed_candidates(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        opts = h.options()
        for key in (
            "poweroff_candidates",
            "rtcwake_candidates",
            "systemctl_candidates",
        ):
            opts.pop(key)
        opts["is_executable"] = lambda path: path in (
            "/sbin/poweroff",
            "/usr/sbin/rtcwake",
        )
        ex = apx.Executor(**opts)
        self.assertEqual(ex.tick(), 0)
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        self.assertEqual(h.fake.spawn_calls, [["/sbin/poweroff"]])
        self.assertEqual(
            h.fake.rtc_calls(),
            [["/usr/sbin/rtcwake", "-m", "no", "-l", "-t", str(target)]],
        )

        # Fallback to the second documented candidate when the first is absent.
        h2 = Harness(self)
        h2.write_config()
        h2.write_holiday()
        h2.now = datetime(2026, 12, 28, 1, 40, 0)
        opts2 = h2.options()
        for key in (
            "poweroff_candidates",
            "rtcwake_candidates",
            "systemctl_candidates",
        ):
            opts2.pop(key)
        opts2["is_executable"] = lambda path: path in (
            "/usr/sbin/poweroff",
            "/sbin/rtcwake",
        )
        ex2 = apx.Executor(**opts2)
        self.assertEqual(ex2.tick(), 0)
        self.assertEqual(h2.fake.spawn_calls, [["/usr/sbin/poweroff"]])
        self.assertEqual(
            h2.fake.rtc_calls(),
            [["/sbin/rtcwake", "-m", "no", "-l", "-t", str(target)]],
        )

    def test_tick_previous_key_prevents_poweroff(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.seed_status(lastPoweroffKey="2026-12-28 01:40")
        h.now = datetime(2026, 12, 28, 1, 40, 20)
        self.assertEqual(h.executor().tick(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(status["lastResult"], "ok")

    def test_tick_rtc_updates_only_when_target_changes(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        ex = h.executor()
        self.assertEqual(ex.tick(), 0)
        target_18 = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target_18)]],
        )
        self.assertEqual(h.read_status()["rtcTarget"], target_18)

        h.now = datetime(2026, 12, 28, 1, 39, 30)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.rtc_calls()), 1)

        # Change ON rule to 19:00 -> target changes -> rtcwake set again.
        on_19 = dict(ON_RULE, hour="19")
        h.write_config(config_doc(rules=[on_19, dict(OFF_RULE)]))
        h.now = datetime(2026, 12, 28, 1, 39, 45)
        self.assertEqual(ex.tick(), 0)
        target_19 = epoch_of(datetime(2026, 12, 28, 19, 0, 0))
        self.assertEqual(len(h.fake.rtc_calls()), 2)
        self.assertEqual(
            h.fake.rtc_calls()[-1],
            [h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target_19)],
        )
        self.assertEqual(h.read_status()["rtcTarget"], target_19)

        # Disable -> clear once.
        h.write_config(config_doc(enabled=False, rules=[on_19, dict(OFF_RULE)]))
        h.now = datetime(2026, 12, 28, 1, 39, 50)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.rtc_calls()), 3)
        self.assertEqual(
            h.fake.rtc_calls()[-1], [h.STUB_RTCWAKE, "-m", "disable"]
        )
        self.assertIsNone(h.read_status()["rtcTarget"])

        h.now = datetime(2026, 12, 28, 1, 39, 55)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.rtc_calls()), 3)

    def test_tick_rtc_set_failure_warns_and_retries(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        h.fake.rtc_fail = True
        ex = h.executor()
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertTrue(
            any("设置 RTC 唤醒时间失败" in w for w in status["warnings"])
        )

        h.fake.rtc_fail = False
        h.now = datetime(2026, 12, 28, 1, 39, 30)
        self.assertEqual(ex.tick(), 0)
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        status = h.read_status()
        self.assertEqual(status["rtcTarget"], target)
        self.assertFalse(any("RTC" in w for w in status["warnings"]))
        self.assertEqual(len(h.fake.rtc_calls()), 2)

    def test_tick_rtc_clear_failure_keeps_target_and_retries(self):
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        h.seed_status(rtcTarget=123456)
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        h.fake.rtc_fail = True
        ex = h.executor()
        self.assertEqual(ex.tick(), 0)
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["rtcTarget"], 123456)
        self.assertTrue(
            any("清除 RTC 唤醒闹钟失败" in w for w in status["warnings"])
        )

        h.fake.rtc_fail = False
        h.now = datetime(2026, 12, 28, 1, 39, 30)
        self.assertEqual(ex.tick(), 0)
        status = h.read_status()
        self.assertIsNone(status["rtcTarget"])
        self.assertEqual(
            h.fake.rtc_calls(),
            [
                [h.STUB_RTCWAKE, "-m", "disable"],
                [h.STUB_RTCWAKE, "-m", "disable"],
            ],
        )

    def test_tick_skip_holidays(self):
        off_skip = dict(OFF_RULE, skipHolidays=True)
        # Legal holiday (isOffDay=true): rule skipped, next OFF one week later.
        h = Harness(self)
        h.write_config(config_doc(rules=[off_skip]))
        h.write_holiday(
            holiday_doc(
                days_2026=[
                    {"date": "2026-12-28", "isOffDay": True, "name": "测试假日"}
                ]
            )
        )
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        self.assertEqual(h.executor().tick(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["nextOff"], "2027-01-04 01:40:00")
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["lastPoweroffKey"])

        # Make-up workday (isOffDay=false): not skipped, poweroff happens.
        h2 = Harness(self)
        h2.write_config(config_doc(rules=[off_skip]))
        h2.write_holiday(
            holiday_doc(
                days_2026=[
                    {"date": "2026-12-28", "isOffDay": False, "name": "调休补班"}
                ]
            )
        )
        h2.now = datetime(2026, 12, 28, 1, 40, 0)
        self.assertEqual(h2.executor().tick(), 0)
        self.assertEqual(h2.fake.spawn_calls, [[h2.STUB_POWEROFF]])

        # Ordinary weekend is governed by dayType, not holiday data: Tuesday
        # 2026-12-29 with no holiday entry and a Tuesday OFF rule fires.
        h3 = Harness(self)
        tuesday_off = dict(OFF_RULE, dayType=["2"])
        h3.write_config(config_doc(rules=[tuesday_off]))
        h3.write_holiday()
        h3.now = datetime(2026, 12, 29, 1, 40, 0)
        self.assertEqual(h3.executor().tick(), 0)
        self.assertEqual(h3.fake.spawn_calls, [[h3.STUB_POWEROFF]])

    def test_tick_next_events_skip_holidays_in_status(self):
        on_skip = dict(ON_RULE, skipHolidays=True)
        off_skip = dict(OFF_RULE, skipHolidays=True)
        h = Harness(self)
        h.write_config(config_doc(rules=[on_skip, off_skip]))
        h.write_holiday(
            holiday_doc(
                days_2026=[
                    {"date": "2026-12-28", "isOffDay": True, "name": "测试假日"}
                ]
            )
        )
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        self.assertEqual(h.executor().tick(), 0)
        status = h.read_status()
        # Monday 2026-12-28 is a legal holiday and skipped for both ON/OFF;
        # the next eligible Monday is 2027-01-04.
        self.assertEqual(status["nextOn"], "2027-01-04 18:00:00")
        self.assertEqual(status["nextOff"], "2027-01-04 01:40:00")
        target = epoch_of(datetime(2027, 1, 4, 18, 0, 0))
        self.assertEqual(status["rtcTarget"], target)
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        self.assertEqual(h.fake.spawn_attempts, [])

    def test_tick_poweroff_binary_missing_records_error_and_key(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        opts = h.options(
            poweroff_candidates=("/no/such/sbin/poweroff",),
            is_executable=lambda path: path == h.STUB_RTCWAKE,
        )
        ex = apx.Executor(**opts)
        self.assertEqual(ex.tick(), 1)
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("poweroff", status["message"])
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")

        # Same minute: key already recorded -> no retry / no error loop.
        h.now = datetime(2026, 12, 28, 1, 40, 40)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(h.read_status()["lastResult"], "ok")

    def test_tick_spawn_failure_records_error_and_key(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        h.fake.spawn_error = OSError("boom")
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        ex = h.executor()
        self.assertEqual(ex.tick(), 1)
        self.assertEqual(len(h.fake.spawn_attempts), 1)
        self.assertEqual(h.fake.spawn_calls, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("无法触发关机", status["message"])
        self.assertIn("boom", status["message"])
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")
        self.assertEqual(status["rtcTarget"], epoch_of(datetime(2026, 12, 28, 18, 0, 0)))

        # Not retried within the same minute.
        h.now = datetime(2026, 12, 28, 1, 40, 45)
        self.assertEqual(ex.tick(), 0)
        self.assertEqual(len(h.fake.spawn_attempts), 1)
        self.assertEqual(h.read_status()["lastResult"], "ok")

    def test_tick_writes_hashes_and_state_shape(self):
        h = Harness(self)
        config = config_doc()
        config_raw = (
            "{\n  \"rules\": [\n"
            + ",\n".join(json.dumps(r) for r in config["rules"])
            + "\n  ],\n  \"enabled\": true\n}\n"
        ).encode("utf-8")
        # Include non-canonical whitespace to prove raw-byte hashing.
        (h.var_dir / "setscheduler.json").write_bytes(config_raw)
        holiday_raw = json.dumps(
            holiday_doc(), ensure_ascii=False, indent=1
        ).encode("utf-8")
        (h.var_dir / "holiday-data.json").write_bytes(holiday_raw)
        h.now = datetime(2026, 12, 28, 1, 39, 0)
        self.assertEqual(h.executor().tick(), 0)
        status = h.read_status()
        self.assertEqual(set(status), STATUS_KEYS)
        self.assertEqual(status["version"], core.EXECUTOR_VERSION)
        self.assertEqual(status["varDir"], os.path.realpath(str(h.var_dir)))
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:39:00")
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["configSha256"], sha256_bytes(config_raw))
        self.assertEqual(status["holidaySha256"], sha256_bytes(holiday_raw))
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")
        self.assertEqual(status["nextOff"], "2026-12-28 01:40:00")
        self.assertEqual(
            status["rtcTarget"], epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        )
        self.assertIsNone(status["lastPoweroffKey"])
        # Atomic write leaves no temp files behind.
        leftovers = [
            p.name for p in h.state_dir.iterdir() if p.name != "status.json"
        ]
        self.assertEqual(leftovers, [])
        if os.name != "nt":
            self.assertEqual(
                stat.S_IMODE(h.state_dir.stat().st_mode), 0o755
            )
            self.assertEqual(
                stat.S_IMODE((h.state_dir / "status.json").stat().st_mode),
                0o644,
            )

        # Changing the config bytes changes the hash on the next tick.
        new_raw = h.write_config(config_doc(enabled=False))
        h.now = datetime(2026, 12, 28, 1, 39, 30)
        self.assertEqual(h.executor().tick(), 0)
        status = h.read_status()
        self.assertEqual(status["configSha256"], sha256_bytes(new_raw))
        self.assertEqual(status["holidaySha256"], sha256_bytes(holiday_raw))
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])


class TestOnShutdown(unittest.TestCase):
    def test_on_shutdown_sets_next_alarm_explicitly(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        # Even though state already records the same target, shutdown always
        # re-arms the hardware alarm explicitly.
        h.seed_status(
            rtcTarget=target,
            lastPoweroffKey="2026-12-28 01:40",
            lastTickAt="2026-12-28 01:40:00",
        )
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        self.assertEqual(h.executor().on_shutdown(), 0)
        self.assertEqual(h.fake.spawn_attempts, [])
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        status = h.read_status()
        self.assertEqual(status["lastTickAt"], "2026-12-28 01:40:10")
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["rtcTarget"], target)
        self.assertEqual(status["nextOn"], "2026-12-28 18:00:00")
        self.assertEqual(status["nextOff"], "2027-01-04 01:40:00")
        self.assertEqual(status["lastPoweroffKey"], "2026-12-28 01:40")

    def test_on_shutdown_disabled_always_clears(self):
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        h.seed_status(rtcTarget=None)
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        self.assertEqual(h.executor().on_shutdown(), 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        self.assertEqual(h.fake.spawn_attempts, [])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertIsNone(status["nextOn"])
        self.assertIsNone(status["nextOff"])

    def test_on_shutdown_corrupt_config_clears_and_records_error(self):
        h = Harness(self)
        (h.var_dir / "setscheduler.json").write_bytes(b"not-json")
        h.write_holiday()
        h.seed_status(rtcTarget=999)
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        self.assertEqual(h.executor().on_shutdown(), 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("配置无效", status["message"])
        self.assertIsNone(status["rtcTarget"])

    def test_on_shutdown_marker_present_clears(self):
        h = Harness(self)
        h.write_config()
        h.write_holiday()
        (h.var_dir / ".autopower-uninstalled").write_text("1", encoding="utf-8")
        h.seed_status(rtcTarget=999)
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        self.assertEqual(h.executor().on_shutdown(), 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "error")
        self.assertIn("卸载标记", status["message"])
        self.assertIsNone(status["rtcTarget"])

    def test_on_shutdown_rtc_failure_warns_and_returns_zero(self):
        # Clear failure: keep the previous non-null target so the clear is
        # retried; shutdown itself still returns zero.
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        h.seed_status(rtcTarget=999)
        h.fake.rtc_fail = True
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        self.assertEqual(h.executor().on_shutdown(), 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertEqual(status["rtcTarget"], 999)
        self.assertTrue(
            any("清除 RTC 唤醒闹钟失败" in w for w in status["warnings"])
        )

        # Set failure: record no confirmed target (even if old state named the
        # same epoch) so a following tick/on-boot re-arms the hardware.
        h2 = Harness(self)
        h2.write_config()
        h2.write_holiday()
        target = epoch_of(datetime(2026, 12, 28, 18, 0, 0))
        h2.seed_status(rtcTarget=target)
        h2.fake.rtc_fail = True
        h2.now = datetime(2026, 12, 28, 1, 40, 10)
        self.assertEqual(h2.executor().on_shutdown(), 0)
        self.assertEqual(len(h2.fake.rtc_calls()), 1)
        status = h2.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertTrue(
            any("设置 RTC 唤醒时间失败" in w for w in status["warnings"])
        )
        h2.fake.rtc_fail = False
        h2.now = datetime(2026, 12, 28, 1, 41, 0)
        self.assertEqual(h2.executor().tick(), 0)
        self.assertEqual(h2.read_status()["rtcTarget"], target)

    def test_on_shutdown_state_write_failure_returns_zero_and_clears_rtc(self):
        h = Harness(self)
        h.write_config(config_doc(enabled=False))
        h.write_holiday()
        state_file = h.tmp / "state-as-file"
        state_file.write_text("x", encoding="utf-8")
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        ex = h.executor(state_dir=state_file)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = ex.on_shutdown()
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        self.assertIn("警告", stderr.getvalue())

    def test_on_shutdown_var_dir_not_a_directory_degrades_to_disabled(self):
        h = Harness(self)
        not_a_dir = h.tmp / "var-is-a-file"
        not_a_dir.write_text("x", encoding="utf-8")
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        ex = h.executor(var_dir=not_a_dir)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = ex.on_shutdown()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        status = h.read_status()
        self.assertEqual(status["lastResult"], "ok")
        self.assertIsNone(status["rtcTarget"])
        self.assertTrue(any("配置文件不存在" in w for w in status["warnings"]))

    def test_on_shutdown_invalid_var_dir_path_still_clears_rtc(self):
        h = Harness(self)
        h.now = datetime(2026, 12, 28, 1, 40, 10)
        ex = h.executor(var_dir="relative/var")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = ex.on_shutdown()
        self.assertEqual(rc, 0)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        self.assertIn("警告", stderr.getvalue())

    def test_on_shutdown_holiday_skip_affects_next_alarm(self):
        on_skip = dict(ON_RULE, skipHolidays=True)
        h = Harness(self)
        h.write_config(config_doc(rules=[on_skip]))
        h.write_holiday(
            holiday_doc(
                days_2026=[
                    {"date": "2026-12-28", "isOffDay": True, "name": "测试假日"}
                ]
            )
        )
        h.now = datetime(2026, 12, 27, 23, 0, 0)
        self.assertEqual(h.executor().on_shutdown(), 0)
        target = epoch_of(datetime(2027, 1, 4, 18, 0, 0))
        self.assertEqual(
            h.fake.rtc_calls(),
            [[h.STUB_RTCWAKE, "-m", "no", "-l", "-t", str(target)]],
        )
        status = h.read_status()
        self.assertEqual(status["nextOn"], "2027-01-04 18:00:00")
        self.assertEqual(status["rtcTarget"], target)


class TestInstall(unittest.TestCase):
    def _expected_commands(self, h):
        return [
            [h.STUB_SYSTEMCTL, "daemon-reload"],
            [
                h.STUB_SYSTEMCTL,
                "enable",
                "--now",
                "autopower-rtc.service",
                "autopower-tick.timer",
                "autopower-tick.path",
            ],
        ]

    def test_install_fresh_writes_version_and_units(self):
        h = Harness(self)
        h.write_config()
        self.assertEqual(h.executor().install(), None)

        version_path = h.lib_dir / "VERSION"
        self.assertTrue(version_path.is_file())
        self.assertEqual(
            version_path.read_text(encoding="utf-8").strip(),
            core.EXECUTOR_VERSION,
        )
        for name in UNIT_NAMES:
            self.assertTrue((h.systemd_dir / name).is_file(), name)
        self.assertEqual(
            sorted(p.name for p in h.systemd_dir.iterdir()), sorted(UNIT_NAMES)
        )

        real_var = os.path.realpath(str(h.var_dir))
        lib = os.path.normpath(os.path.abspath(str(h.lib_dir)))
        exec_path = os.path.join(lib, "autopower_executor.py")
        q = apx._systemd_quote
        base = f"/usr/bin/python3 -I {q(exec_path)}"
        var_q = q(real_var)

        def lines_of(name):
            return (h.systemd_dir / name).read_text(encoding="utf-8").splitlines()

        rtc_lines = lines_of("autopower-rtc.service")
        for line in [
            "Description=AutoPower RTC Wakeup Scheduler",
            "DefaultDependencies=no",
            "Conflicts=shutdown.target",
            "After=local-fs.target",
            "Before=shutdown.target reboot.target halt.target",
            "Type=oneshot",
            "RemainAfterExit=yes",
            f"ExecStart={base} on-boot --var-dir {var_q}",
            f"ExecStop={base} on-shutdown --var-dir {var_q}",
            "TimeoutStopSec=30",
            "WantedBy=multi-user.target",
        ]:
            self.assertIn(line, rtc_lines, f"missing in rtc service: {line}")
        if os.name != "nt":
            # Production Linux shape: plain paths, no quoting needed.
            self.assertIn(
                f"ExecStart=/usr/bin/python3 -I {exec_path} on-boot --var-dir {real_var}",
                rtc_lines,
            )
            self.assertIn(
                f"ExecStop=/usr/bin/python3 -I {exec_path} on-shutdown --var-dir {real_var}",
                rtc_lines,
            )
            self.assertEqual(
                stat.S_IMODE((h.systemd_dir / "autopower-rtc.service").stat().st_mode),
                0o644,
            )
            self.assertEqual(stat.S_IMODE(version_path.stat().st_mode), 0o644)

        tick_lines = lines_of("autopower-tick.service")
        for line in [
            "Type=oneshot",
            f"ExecStart={base} tick --var-dir {var_q}",
        ]:
            self.assertIn(line, tick_lines)
        self.assertIn("KillMode=process", tick_lines)
        self.assertIn("StartLimitIntervalSec=0", tick_lines)
        self.assertFalse(any(line.startswith("WantedBy=") for line in tick_lines))
        self.assertFalse(any("on-boot" in line for line in tick_lines))
        self.assertFalse(any("poweroff" in line.lower() for line in tick_lines))

        timer_lines = lines_of("autopower-tick.timer")
        for line in [
            "OnCalendar=*-*-* *:*:00",
            "AccuracySec=1s",
            "Persistent=false",
            "Unit=autopower-tick.service",
            "WantedBy=timers.target",
        ]:
            self.assertIn(line, timer_lines)

        path_lines = lines_of("autopower-tick.path")
        sync_q = q(os.path.join(real_var, ".autopower-sync"))
        self.assertIn(f"PathChanged={sync_q}", path_lines)
        self.assertFalse(any(line.startswith("PathModified=") for line in path_lines))
        self.assertEqual(
            [line for line in path_lines if line.startswith("Path")],
            [f"PathChanged={sync_q}"],
        )
        self.assertTrue((h.var_dir / ".autopower-sync").is_dir())
        self.assertTrue((h.var_dir / ".autopower-sync" / "trigger").is_file())
        self.assertIn("Unit=autopower-tick.service", path_lines)
        self.assertIn("WantedBy=multi-user.target", path_lines)

        self.assertEqual(h.fake.systemctl_calls(), self._expected_commands(h))
        self.assertEqual(h.fake.rtc_calls(), [])
        self.assertEqual(h.fake.spawn_attempts, [])
        # Never invokes a tick/poweroff directly during install: the only
        # commands are daemon-reload and enable --now for the rtc/timer/path
        # units (autopower-tick.service is started only by timer/path units).
        self.assertEqual(len(h.fake.run_calls), 2)
        for call in h.fake.run_calls:
            self.assertEqual(os.path.basename(call[0]), "systemctl")
        enable_args = h.fake.run_calls[1][1:]
        self.assertNotIn("autopower-tick.service", enable_args)
        self.assertEqual(
            enable_args,
            [
                "enable",
                "--now",
                "autopower-rtc.service",
                "autopower-tick.timer",
                "autopower-tick.path",
            ],
        )

    def test_install_cleans_legacy_and_stops_existing_new_units(self):
        h = Harness(self)
        h.write_config()
        for legacy in ("autopoweron.service", "autopoweroff.service"):
            (h.systemd_dir / legacy).write_text("legacy", encoding="utf-8")
        for name in UNIT_NAMES:
            (h.systemd_dir / name).write_text("old-unit", encoding="utf-8")

        observed = {}

        def observer(kind, argv):
            if kind == "run" and len(argv) >= 3 and argv[1] == "stop":
                observed[argv[2]] = (
                    h.systemd_dir / "autopower-rtc.service"
                ).read_text(encoding="utf-8")

        h.fake.observer = observer
        h.executor().install()

        self.assertFalse((h.systemd_dir / "autopoweron.service").exists())
        self.assertFalse((h.systemd_dir / "autopoweroff.service").exists())
        for name in UNIT_NAMES:
            content = (h.systemd_dir / name).read_text(encoding="utf-8")
            self.assertNotEqual(content, "old-unit", name)
            self.assertIn("[Unit]", content)
        # Existing units were stopped before their files were overwritten.
        self.assertEqual(observed.get("autopower-rtc.service"), "old-unit")
        self.assertEqual(observed.get("autopower-tick.service"), "old-unit")

        expected = [
            # Existing unit files on disk are loaded before stop/disable.
            ["daemon-reload"],
            ["stop", "autopoweron.service"],
            ["stop", "autopoweroff.service"],
            ["disable", "autopoweron.service"],
            ["disable", "autopoweroff.service"],
            ["stop", "autopower-tick.timer"],
            ["stop", "autopower-tick.path"],
            ["stop", "autopower-tick.service"],
            ["stop", "autopower-rtc.service"],
            ["disable", "autopower-tick.timer"],
            ["disable", "autopower-tick.path"],
            ["disable", "autopower-rtc.service"],
            ["daemon-reload"],
            [
                "enable",
                "--now",
                "autopower-rtc.service",
                "autopower-tick.timer",
                "autopower-tick.path",
            ],
        ]
        self.assertEqual(
            [call[1:] for call in h.fake.systemctl_calls()], expected
        )
        self.assertEqual(h.fake.rtc_calls(), [])
        self.assertEqual(h.fake.spawn_attempts, [])

    def test_install_daemon_reload_failure_is_reported(self):
        h = Harness(self)
        h.write_config()
        h.fake.fail_predicates = [lambda args: "daemon-reload" in args]
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertIn("错误", err)
        self.assertIn("daemon-reload", err)
        # Files were written before the failed reload, for a simple retry.
        self.assertTrue((h.lib_dir / "VERSION").is_file())
        for name in UNIT_NAMES:
            self.assertTrue((h.systemd_dir / name).is_file(), name)
        self.assertFalse(any("enable" in call[1:] for call in h.fake.run_calls))
        self.assertEqual(h.fake.spawn_attempts, [])

    def test_install_enable_failure_is_reported(self):
        h = Harness(self)
        h.write_config()
        h.fake.fail_predicates = [lambda args: "enable" in args]
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertIn("错误", err)
        self.assertIn("enable", err)
        self.assertIn("systemctl", err)
        for name in UNIT_NAMES:
            self.assertTrue((h.systemd_dir / name).is_file(), name)
        self.assertEqual(h.fake.spawn_attempts, [])

    def test_install_legacy_stop_and_disable_failure_is_tolerated(self):
        # A 1.x unit's ExecStop may reference scripts deleted by the 2.0
        # package, so stopping the legacy unit can fail during migration.  The
        # install must still remove it and install the new units.
        h = Harness(self)
        h.write_config()
        (h.systemd_dir / "autopoweron.service").write_text("legacy", encoding="utf-8")
        (h.systemd_dir / "autopoweroff.service").write_text("legacy", encoding="utf-8")
        wants = h.systemd_dir / "multi-user.target.wants"
        wants.mkdir()
        (wants / "autopoweron.service").write_text("legacy-link", encoding="utf-8")
        (wants / "autopoweroff.service").write_text("legacy-link", encoding="utf-8")
        (wants / "otherapp.service").write_text("keep", encoding="utf-8")
        h.fake.fail_predicates = [
            lambda args: args
            in (["stop", "autopoweron.service"], ["disable", "autopoweron.service"])
        ]
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("警告", err)
        self.assertIn("autopoweron.service", err)
        self.assertFalse((h.systemd_dir / "autopoweron.service").exists())
        self.assertFalse((h.systemd_dir / "autopoweroff.service").exists())
        self.assertFalse((wants / "autopoweron.service").exists())
        self.assertFalse((wants / "autopoweroff.service").exists())
        self.assertTrue((wants / "otherapp.service").exists())
        self.assertTrue((h.lib_dir / "VERSION").is_file())
        for name in UNIT_NAMES:
            self.assertTrue((h.systemd_dir / name).is_file(), name)
        self.assertEqual(
            [call[1:] for call in h.fake.systemctl_calls()],
            [
                ["daemon-reload"],
                ["stop", "autopoweron.service"],
                ["stop", "autopoweroff.service"],
                ["disable", "autopoweron.service"],
                ["disable", "autopoweroff.service"],
                ["daemon-reload"],
                [
                    "enable",
                    "--now",
                    "autopower-rtc.service",
                    "autopower-tick.timer",
                    "autopower-tick.path",
                ],
            ],
        )

    def test_install_new_unit_stop_failure_aborts_before_writing(self):
        h = Harness(self)
        h.write_config()
        (h.systemd_dir / "autopower-rtc.service").write_text(
            "old-unit", encoding="utf-8"
        )
        (h.systemd_dir / "autopower-tick.timer").write_text(
            "old-unit", encoding="utf-8"
        )
        h.fake.fail_predicates = [
            lambda args: args == ["stop", "autopower-rtc.service"]
        ]
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertIn("停止单元 autopower-rtc.service", err)
        self.assertFalse((h.lib_dir / "VERSION").exists())
        self.assertEqual(
            (h.systemd_dir / "autopower-rtc.service").read_text(encoding="utf-8"),
            "old-unit",
        )
        self.assertFalse((h.systemd_dir / "autopower-tick.service").exists())
        self.assertFalse(any("enable" in call[1:] for call in h.fake.run_calls))
        calls = [call[1:] for call in h.fake.systemctl_calls()]
        # Only the initial reload (needed to load existing files) happened;
        # the post-write reload/enable were never reached.
        self.assertEqual(calls, [["daemon-reload"], ["stop", "autopower-tick.timer"], ["stop", "autopower-rtc.service"]])

    def test_install_retries_after_partial_previous_install(self):
        # Simulate a previous install that wrote the unit files but failed at
        # its daemon-reload: the files exist on disk but systemd has not loaded
        # them, so a naive retry's "systemctl stop" would fail with "Unit not
        # loaded".  The initial daemon-reload must make the retry succeed.
        h = Harness(self)
        h.write_config()
        for name in UNIT_NAMES:
            (h.systemd_dir / name).write_text("partial-unit", encoding="utf-8")
        reloaded = {"value": False}

        def observer(kind, argv):
            if kind == "run" and "daemon-reload" in argv[1:]:
                reloaded["value"] = True

        def fail_unloaded(args):
            if args and args[0] in ("stop", "disable") and args[1].startswith(
                "autopower-"
            ):
                return not reloaded["value"]
            return False

        h.fake.observer = observer
        h.fake.fail_predicates = [fail_unloaded]
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        calls = [call[1:] for call in h.fake.systemctl_calls()]
        self.assertEqual(calls[0], ["daemon-reload"])
        self.assertEqual(calls[-2], ["daemon-reload"])
        self.assertEqual(calls[-1][0], "enable")
        for name in UNIT_NAMES:
            content = (h.systemd_dir / name).read_text(encoding="utf-8")
            self.assertNotEqual(content, "partial-unit", name)
        self.assertTrue((h.lib_dir / "VERSION").is_file())

    def test_install_rejects_unsafe_var_dirs(self):
        h = Harness(self)
        real_var = h.tmp / "real-var"
        real_var.mkdir()
        not_a_dir = h.tmp / "not-a-dir"
        not_a_dir.write_text("x", encoding="utf-8")
        symlink_case = None
        if is_symlink_supported():
            link = h.tmp / "var-link"
            make_symlink(link, real_var, is_dir=True)
            symlink_case = ("symlink", str(link), "符号链接")

        cases = [
            ("relative", "relative/var", "绝对路径"),
            ("dotdot", os.path.join(str(h.tmp), "sub", ".."), ".."),
            ("newline", os.path.join(str(h.tmp), "bad\nvar"), "控制字符"),
            ("missing", str(h.tmp / "missing-var"), "目录不存在"),
            ("file-not-dir", str(not_a_dir), "目录不存在"),
        ]
        if symlink_case is not None:
            cases.append(symlink_case)

        for label, bad_path, expected in cases:
            with self.subTest(case=label):
                ex = h.executor(var_dir=bad_path)
                with self.assertRaises(apx.ExecutorError) as ctx:
                    ex.install()
                self.assertIn(expected, str(ctx.exception))
        self.assertEqual(h.fake.run_calls, [])
        self.assertFalse((h.lib_dir / "VERSION").exists())
        self.assertEqual(list(h.systemd_dir.iterdir()), [])

    def test_install_rejects_symlinked_var_dir_parent(self):
        if not is_symlink_supported():
            self.skipTest("symlinks are not supported on this platform")
        h = Harness(self)
        real_parent = h.tmp / "real-parent"
        (real_parent / "var").mkdir(parents=True)
        link_parent = h.tmp / "link-parent"
        make_symlink(link_parent, real_parent, is_dir=True)
        ex = h.executor(var_dir=str(link_parent / "var"))
        with self.assertRaises(apx.ExecutorError) as ctx:
            ex.install()
        self.assertIn("符号链接", str(ctx.exception))
        self.assertEqual(h.fake.run_calls, [])
        self.assertFalse((h.lib_dir / "VERSION").exists())

    def test_install_rejects_var_dir_when_realpath_differs(self):
        # Cross-platform coverage of the realpath-based symlink rejection used
        # by install (a real symlink would make realpath differ exactly so).
        h = Harness(self)
        h.write_config()
        apparent = h.tmp / "apparent-var"
        apparent.mkdir()
        target = h.tmp / "real-var-target"
        target.mkdir()
        requested = os.path.normcase(os.path.abspath(str(apparent)))
        real_realpath = os.path.realpath

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.path.abspath(os.fspath(path))) == requested:
                return str(target)
            return real_realpath(path, *args, **kwargs)

        with mock.patch.object(apx.os.path, "realpath", side_effect=fake_realpath):
            ex = h.executor(var_dir=str(apparent))
            with self.assertRaises(apx.ExecutorError) as ctx:
                ex.install()
        self.assertIn("符号链接", str(ctx.exception))
        self.assertEqual(h.fake.run_calls, [])
        self.assertFalse((h.lib_dir / "VERSION").exists())
        self.assertEqual(list(h.systemd_dir.iterdir()), [])

    def test_install_rejects_tab_in_var_dir(self):
        h = Harness(self)
        ex = h.executor(var_dir=os.path.join(str(h.tmp), "bad\tvar"))
        with self.assertRaises(apx.ExecutorError) as ctx:
            ex.install()
        self.assertIn("控制字符", str(ctx.exception))
        self.assertEqual(h.fake.run_calls, [])

    def test_install_non_root_refused(self):
        h = Harness(self)
        h.write_config()
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=1, **h.options()
        )
        self.assertEqual(rc, 1)
        self.assertIn("root", err)
        self.assertEqual(h.fake.run_calls, [])
        self.assertFalse((h.lib_dir / "VERSION").exists())
        self.assertEqual(list(h.systemd_dir.iterdir()), [])

    def test_install_via_main_success(self):
        h = Harness(self)
        h.write_config()
        rc, err = run_main(
            ["install", "--var-dir", str(h.var_dir)], euid=0, **h.options()
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertTrue((h.lib_dir / "VERSION").is_file())
        for name in UNIT_NAMES:
            self.assertTrue((h.systemd_dir / name).is_file(), name)

    def test_install_quotes_var_dir_with_spaces(self):
        h = Harness(self)
        spaced_var = h.tmp / "var with space"
        spaced_var.mkdir()
        raw = h.write_config()
        (spaced_var / "setscheduler.json").write_bytes(raw)
        h.executor(var_dir=spaced_var).install()
        q = apx._systemd_quote
        real_spaced = os.path.realpath(str(spaced_var))
        tick_lines = (h.systemd_dir / "autopower-tick.service").read_text(
            encoding="utf-8"
        ).splitlines()
        lib = os.path.normpath(os.path.abspath(str(h.lib_dir)))
        exec_path = os.path.join(lib, "autopower_executor.py")
        expected_line = (
            f"ExecStart=/usr/bin/python3 -I {q(exec_path)} tick --var-dir {q(real_spaced)}"
        )
        self.assertIn(expected_line, tick_lines)
        if os.name != "nt":
            # On POSIX the path contains only spaces as special characters, so
            # it is double-quoted for systemd.
            self.assertIn(f'--var-dir "{real_spaced}"', "\n".join(tick_lines))


class TestUninstall(unittest.TestCase):
    def _install_and_populate(self, h):
        h.write_config()
        h.write_holiday()
        h.executor().install()
        h.now = datetime(2026, 12, 28, 1, 40, 0)
        h.executor().tick()
        self.assertEqual(h.fake.spawn_calls, [[h.STUB_POWEROFF]])
        h.fake.run_calls.clear()
        h.fake.spawn_calls.clear()
        h.fake.spawn_attempts.clear()

    def test_uninstall_full_cleanup_and_rtc_order(self):
        h = Harness(self)
        self._install_and_populate(h)
        config_raw = (h.var_dir / "setscheduler.json").read_bytes()
        holiday_raw = (h.var_dir / "holiday-data.json").read_bytes()
        extra = h.var_dir / "keep.txt"
        extra.write_text("app-data", encoding="utf-8")
        (h.systemd_dir / "autopoweron.service").write_text("legacy", encoding="utf-8")
        (h.systemd_dir / "autopoweroff.service").write_text("legacy", encoding="utf-8")
        (h.systemd_dir / "autopower-old.service").write_text("stale", encoding="utf-8")
        (h.systemd_dir / "unrelated.service").write_text("keep", encoding="utf-8")
        wants = h.systemd_dir / "multi-user.target.wants"
        wants.mkdir()
        (wants / "autopower-rtc.service").write_text("link", encoding="utf-8")
        (wants / "autopoweron.service").write_text("link", encoding="utf-8")
        (wants / "autopower-old.service").write_text("link", encoding="utf-8")
        (wants / "otherapp.service").write_text("keep", encoding="utf-8")

        events = []

        def observer(kind, argv):
            events.append(
                (
                    kind,
                    list(argv),
                    (h.systemd_dir / "autopower-rtc.service").exists(),
                )
            )

        h.fake.observer = observer
        rc, err = run_main(["uninstall"], euid=0, **h.options())
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")

        # App data / var dir is never touched.
        self.assertTrue(h.var_dir.is_dir())
        self.assertEqual((h.var_dir / "setscheduler.json").read_bytes(), config_raw)
        self.assertEqual((h.var_dir / "holiday-data.json").read_bytes(), holiday_raw)
        self.assertEqual(extra.read_text(encoding="utf-8"), "app-data")

        # Own units + legacy + stale autopower-* removed; unrelated kept.
        for name in UNIT_NAMES:
            self.assertFalse((h.systemd_dir / name).exists(), name)
        self.assertFalse((h.systemd_dir / "autopoweron.service").exists())
        self.assertFalse((h.systemd_dir / "autopoweroff.service").exists())
        self.assertFalse((h.systemd_dir / "autopower-old.service").exists())
        self.assertTrue((h.systemd_dir / "unrelated.service").exists())
        # Stale enable links for our units are removed; other apps are kept.
        self.assertFalse((wants / "autopower-rtc.service").exists())
        self.assertFalse((wants / "autopoweron.service").exists())
        self.assertFalse((wants / "autopower-old.service").exists())
        self.assertTrue((wants / "otherapp.service").exists())
        self.assertFalse(h.lib_dir.exists())
        self.assertFalse(h.state_dir.exists())
        self.assertEqual(h.fake.spawn_attempts, [])

        # rtcwake disable happened after stopping/disabling the rtc unit and
        # before the unit file was removed.
        rtcwake_index = next(
            i
            for i, (kind, argv, _) in enumerate(events)
            if kind == "run" and os.path.basename(argv[0]) == "rtcwake"
        )
        self.assertEqual(events[rtcwake_index][1][1:], ["-m", "disable"])
        self.assertTrue(events[rtcwake_index][2])
        rtc_stop_index = next(
            i
            for i, (kind, argv, _) in enumerate(events)
            if kind == "run" and argv[1:] == ["stop", "autopower-rtc.service"]
        )
        rtc_disable_index = next(
            i
            for i, (kind, argv, _) in enumerate(events)
            if kind == "run" and argv[1:] == ["disable", "autopower-rtc.service"]
        )
        self.assertLess(rtc_stop_index, rtcwake_index)
        self.assertLess(rtc_disable_index, rtcwake_index)
        self.assertEqual(
            os.path.basename(events[-1][1][0]), "systemctl"
        )
        self.assertEqual(events[-1][1][1:], ["daemon-reload"])

        expected_systemctl = [
            ["stop", "autopower-tick.timer"],
            ["stop", "autopower-tick.path"],
            ["stop", "autopower-tick.service"],
            ["stop", "autopower-rtc.service"],
            ["stop", "autopoweron.service"],
            ["stop", "autopoweroff.service"],
            ["disable", "autopower-tick.timer"],
            ["disable", "autopower-tick.path"],
            ["disable", "autopower-rtc.service"],
            ["disable", "autopoweron.service"],
            ["disable", "autopoweroff.service"],
            ["daemon-reload"],
        ]
        self.assertEqual(
            [call[1:] for call in h.fake.systemctl_calls()], expected_systemctl
        )

    def test_uninstall_when_nothing_installed(self):
        h = Harness(self)
        config_raw = h.write_config()
        holiday_raw = h.write_holiday()
        rc, err = run_main(["uninstall"], euid=0, **h.options())
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            [call[1:] for call in h.fake.systemctl_calls()],
            [["daemon-reload"]],
        )
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        self.assertEqual((h.var_dir / "setscheduler.json").read_bytes(), config_raw)
        self.assertEqual((h.var_dir / "holiday-data.json").read_bytes(), holiday_raw)

    def test_uninstall_rtcwake_failure_reported_but_cleanup_continues(self):
        h = Harness(self)
        self._install_and_populate(h)
        config_raw = (h.var_dir / "setscheduler.json").read_bytes()
        h.fake.rtc_fail = True
        rc, err = run_main(["uninstall"], euid=0, **h.options())
        self.assertEqual(rc, 1)
        self.assertIn("清除 RTC 唤醒闹钟失败", err)
        for name in UNIT_NAMES:
            self.assertFalse((h.systemd_dir / name).exists(), name)
        self.assertFalse(h.lib_dir.exists())
        self.assertFalse(h.state_dir.exists())
        self.assertEqual((h.var_dir / "setscheduler.json").read_bytes(), config_raw)

        # Direct API call also raises a clear error.
        h2 = Harness(self)
        h2.write_config()
        h2.executor().install()
        h2.fake.rtc_fail = True
        with self.assertRaises(apx.ExecutorError) as ctx:
            h2.executor().uninstall()
        self.assertIn("卸载未完全成功", str(ctx.exception))

    def test_uninstall_missing_rtcwake_binary_reported(self):
        h = Harness(self)
        self._install_and_populate(h)
        opts = h.options(
            rtcwake_candidates=("/no/such/rtcwake",),
            is_executable=lambda path: path == h.STUB_SYSTEMCTL,
        )
        rc, err = run_main(["uninstall"], euid=0, **opts)
        self.assertEqual(rc, 1)
        self.assertIn("未找到 rtcwake", err)
        for name in UNIT_NAMES:
            self.assertFalse((h.systemd_dir / name).exists(), name)
        self.assertFalse(h.lib_dir.exists())
        self.assertFalse(h.state_dir.exists())
        self.assertTrue((h.var_dir / "setscheduler.json").exists())

    def test_uninstall_daemon_reload_failure_still_cleans(self):
        h = Harness(self)
        self._install_and_populate(h)
        h.fake.fail_predicates = [lambda args: "daemon-reload" in args]
        rc, err = run_main(["uninstall"], euid=0, **h.options())
        self.assertEqual(rc, 1)
        self.assertIn("daemon-reload", err)
        for name in UNIT_NAMES:
            self.assertFalse((h.systemd_dir / name).exists(), name)
        self.assertFalse(h.lib_dir.exists())
        self.assertFalse(h.state_dir.exists())
        self.assertTrue((h.var_dir / "setscheduler.json").exists())

    def test_uninstall_stop_failure_still_clears_rtc_and_removes(self):
        h = Harness(self)
        self._install_and_populate(h)
        h.fake.fail_predicates = [
            lambda args: args == ["stop", "autopower-rtc.service"]
        ]
        rc, err = run_main(["uninstall"], euid=0, **h.options())
        self.assertEqual(rc, 1)
        self.assertIn("停止单元 autopower-rtc.service", err)
        self.assertEqual(h.fake.rtc_calls(), [[h.STUB_RTCWAKE, "-m", "disable"]])
        for name in UNIT_NAMES:
            self.assertFalse((h.systemd_dir / name).exists(), name)
        self.assertFalse(h.lib_dir.exists())
        self.assertFalse(h.state_dir.exists())
        self.assertTrue((h.var_dir / "setscheduler.json").exists())

    def test_uninstall_refuses_to_delete_protected_paths(self):
        h = Harness(self)
        self._install_and_populate(h)
        config_raw = (h.var_dir / "setscheduler.json").read_bytes()
        # Misconfiguration: state dir points at the application var dir.
        ex = h.executor(state_dir=h.var_dir)
        with self.assertRaises(apx.ExecutorError) as ctx:
            ex.uninstall()
        self.assertIn("拒绝删除", str(ctx.exception))
        self.assertIn("状态目录", str(ctx.exception))
        self.assertEqual((h.var_dir / "setscheduler.json").read_bytes(), config_raw)
        self.assertTrue((h.var_dir / "holiday-data.json").exists())

        # Ancestor of var dir is also refused.
        h2 = Harness(self)
        h2.write_config()
        h2.executor().install()
        ex2 = h2.executor(state_dir=h2.var_dir.parent)
        with self.assertRaises(apx.ExecutorError) as ctx2:
            ex2.uninstall()
        self.assertIn("拒绝删除", str(ctx2.exception))
        self.assertTrue((h2.var_dir / "setscheduler.json").exists())
        self.assertFalse(h2.lib_dir.exists())

    def test_uninstall_non_root_refused(self):
        h = Harness(self)
        self._install_and_populate(h)
        rc, err = run_main(["uninstall"], euid=1, **h.options())
        self.assertEqual(rc, 1)
        self.assertIn("root", err)
        self.assertEqual(h.fake.run_calls, [])
        for name in UNIT_NAMES:
            self.assertTrue((h.systemd_dir / name).exists(), name)
        self.assertTrue(h.lib_dir.exists())
        self.assertTrue(h.state_dir.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
