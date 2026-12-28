"""Tests for the AutoPower gateway backend (autopower_server.py).

Everything runs against temporary directories and an ephemeral loopback TCP
server.  The holiday store is a real ``HolidayStore`` with a fetcher that
asserts it is never called, so no test touches the network or system services.
Unix domain socket tests run only on platforms that provide ``AF_UNIX``.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
import hashlib
import http.client
import io
import json
import logging
import os
from pathlib import Path
import shlex
import signal
import socket
import socketserver
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import autopower_core as core  # noqa: E402
from autopower_holidays import HolidayStore  # noqa: E402
import autopower_server as server_mod  # noqa: E402

QUIET_LOGGER = logging.getLogger("autopower.tests.server")
QUIET_LOGGER.addHandler(logging.NullHandler())
QUIET_LOGGER.propagate = False

UNIX_SOCKETS_AVAILABLE = hasattr(socket, "AF_UNIX") and hasattr(
    socketserver, "UnixStreamServer"
)

ADMIN_HEADERS = {"X-Trim-Userid": "admin", "X-Trim-Isadmin": "true"}
DEFAULT_SHA = "0" * 64
_UNSET = object()

STATE_KEYS = {
    "enabled",
    "rules",
    "next_on",
    "next_off",
    "last_on",
    "holiday",
    "executor",
    "server_time",
}
HOLIDAY_KEYS = {"years", "updated_at", "warning"}
EXECUTOR_KEYS = {
    "installed",
    "healthy",
    "version",
    "expected_version",
    "update_required",
    "legacy_units",
    "last_tick",
    "last_result",
    "message",
    "warnings",
    "deploy_command",
    "uninstall_command",
}

DEFAULT_HOLIDAY_DAYS = {
    2026: [{"date": "2026-05-01", "isOffDay": True, "name": "劳动节"}],
    2027: [
        {"date": "2027-01-01", "isOffDay": True, "name": "元旦"},
        {"date": "2027-01-04", "isOffDay": False, "name": "调休补班"},
    ],
}


def make_rule(
    days=("1", "2", "3", "4", "5"),
    action="OFF",
    hour="01",
    minute="40",
    skip=False,
):
    return {
        "dayType": list(days),
        "powerAction": action,
        "hour": hour,
        "minute": minute,
        "skipHolidays": skip,
    }


def make_config(*rules, enabled=True):
    return {"enabled": enabled, "rules": list(rules)}


def config_payload(config_obj):
    """Canonical file bytes (with trailing newline) and its sha256."""

    normalized = core.normalize_config(config_obj, require_enabled=True)
    payload = core.canonical_json_bytes(normalized) + b"\n"
    return payload, hashlib.sha256(payload).hexdigest()


def parse_raw_response(data):
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        headers[key.decode("latin-1").strip().lower()] = value.decode(
            "latin-1"
        ).strip()
    return HttpResponse(status, headers, body)


class HttpResponse:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def text(self):
        return self.body.decode("utf-8", errors="replace")

    @property
    def json(self):
        return json.loads(self.body.decode("utf-8"))


class FakeHolidayStore:
    """Offline stand-in used only by the CLI ``main()`` signal test."""

    instances = []

    def __init__(self, var_dir, **_kwargs):
        self.var_dir = var_dir
        self.started = False
        self.stopped = False
        FakeHolidayStore.instances.append(self)

    def load_calendar(self):
        return core.empty_calendar()

    def status(self):
        return {
            "years": [],
            "updated_at": None,
            "last_attempt_at": None,
            "last_error": None,
            "next_year": 2027,
            "missing_years": [2026, 2027],
        }

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class ServerTestBase(unittest.TestCase):
    NOW = datetime(2026, 12, 27, 22, 45, 0)
    BOOT_TIME = datetime(2026, 12, 27, 18, 1, 42)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autopower-server-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.var_dir = self.root / "var"
        self.var_dir.mkdir()
        self.app_dir = self.root / "app"
        (self.app_dir / "server").mkdir(parents=True)
        (self.app_dir / "server" / "autopower_core.py").write_text(
            "# placeholder for deploy command tests\n", encoding="utf-8"
        )
        (self.app_dir / "server" / "autopower_executor.py").write_text(
            "# placeholder for deploy command tests\n", encoding="utf-8"
        )
        self.web_dir = self.root / "www"
        self.web_dir.mkdir()
        (self.web_dir / "index.html").write_text(
            "<!doctype html><html><body><h1>AutoPower index</h1></body></html>",
            encoding="utf-8",
        )
        (self.web_dir / "styles.css").write_text(
            "body { color: #123456; }\n", encoding="utf-8"
        )
        (self.web_dir / "app.js").write_text(
            "console.log('autopower');\n", encoding="utf-8"
        )
        (self.web_dir / "sub").mkdir()
        (self.web_dir / "sub" / "note.txt").write_text(
            "nested static note", encoding="utf-8"
        )
        # A file outside web_dir that traversal/symlink attacks would target.
        self.secret_path = self.root / "secret.txt"
        self.secret_text = "TOP-SECRET-MARKER-DO-NOT-SERVE"
        self.secret_path.write_text(self.secret_text, encoding="utf-8")

        self.lib_dir = self.root / "executor-lib"
        self.lib_dir.mkdir()
        self.status_dir = self.root / "executor-status"
        self.status_dir.mkdir()
        self.systemd_dir = self.root / "systemd"
        self.systemd_dir.mkdir()

        self.now = self.NOW
        self.write_holiday((2026, 2027), days=DEFAULT_HOLIDAY_DAYS)
        self._servers = []
        self.server = None
        self.port = None
        self.config = None

    # -- filesystem helpers -------------------------------------------

    def atomic_write(self, path, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / (".test-" + path.name + ".tmp")
        tmp.write_bytes(data)
        for _ in range(50):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.01)
        os.replace(tmp, path)

    def write_holiday(self, years, *, updated_at="2026-12-27 22:40:00", days=None):
        days = days or {}
        document = {
            "schemaVersion": 1,
            "updatedAt": updated_at,
            "years": {
                str(year): {
                    "fetchedAt": updated_at,
                    "source": "test",
                    "days": list(days.get(year, [])),
                }
                for year in years
            },
        }
        self.atomic_write(
            self.var_dir / "holiday-data.json",
            json.dumps(document, ensure_ascii=False),
        )

    def config_path(self):
        return self.var_dir / "setscheduler.json"

    def write_config(self, config_obj):
        self.atomic_write(self.config_path(), json.dumps(config_obj, ensure_ascii=False))

    def write_config_raw(self, raw):
        self.atomic_write(self.config_path(), raw)

    def remove_config(self):
        try:
            self.config_path().unlink()
        except FileNotFoundError:
            pass

    def read_saved_config(self):
        return json.loads(self.config_path().read_text(encoding="utf-8"))

    def status_path(self):
        return self.status_dir / "status.json"

    def version_path(self):
        return self.lib_dir / "VERSION"

    def reset_executor_files(self):
        for path in (
            self.version_path(),
            self.status_path(),
            self.systemd_dir / "autopoweron.service",
            self.systemd_dir / "autopoweroff.service",
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def write_status_raw(self, content):
        if isinstance(content, str):
            content = content.encode("utf-8")
        self.atomic_write(self.status_path(), content)

    def write_status(
        self,
        *,
        config_sha256=DEFAULT_SHA,
        last_result="ok",
        last_tick="now",
        message="",
        version="same",
        warnings=None,
    ):
        if version == "same":
            version = core.EXECUTOR_VERSION
        if last_tick == "now":
            last_tick = core.format_local(self.now)
        document = {
            "version": version,
            "varDir": str(self.var_dir),
            "lastTickAt": last_tick,
            "lastResult": last_result,
            "message": message,
            "warnings": list(warnings) if warnings is not None else [],
            "configSha256": config_sha256,
            "holidaySha256": "",
            "nextOn": None,
            "nextOff": None,
            "rtcTarget": 0,
            "lastPoweroffKey": "",
        }
        self.write_status_raw(json.dumps(document, ensure_ascii=False))

    def install_executor(
        self,
        *,
        version=core.EXECUTOR_VERSION,
        status_version="same",
        legacy=False,
        write_status=True,
        **status_kwargs,
    ):
        if version is None:
            try:
                self.version_path().unlink()
            except FileNotFoundError:
                pass
        else:
            self.version_path().write_text(f"{version}\n", encoding="utf-8")
        if legacy:
            (self.systemd_dir / "autopoweron.service").write_text(
                "[Unit]\nDescription=legacy\n", encoding="utf-8"
            )
        if write_status:
            if status_version == "same":
                status_version = core.EXECUTOR_VERSION
            status_kwargs.setdefault("version", status_version)
            self.write_status(**status_kwargs)

    def make_holiday_store(self, now_fn=None):
        # The fetcher must never be called: the store is never started here.
        def _no_network(year):
            raise AssertionError("测试不应触发节假日网络抓取")

        return HolidayStore(
            self.var_dir,
            fetcher=_no_network,
            now_fn=now_fn or (lambda: self.now),
            refresh_interval=3600,
            retry_interval=3600,
        )

    def make_server_config(self, *, sync_timeout=0.25):
        return server_mod.ServerConfig(
            var_dir=self.var_dir,
            app_dir=self.app_dir,
            web_dir=self.web_dir,
            executor_lib_dir=self.lib_dir,
            executor_status_dir=self.status_dir,
            systemd_dir=self.systemd_dir,
            sync_timeout=sync_timeout,
        )

    # -- server/request helpers ---------------------------------------

    @staticmethod
    def _stop_server(server, thread):
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        try:
            thread.join(timeout=5)
        except Exception:
            pass

    def start_server(
        self,
        *,
        sync_timeout=0.25,
        now_fn=None,
        holiday_store=None,
        config=None,
    ):
        if config is None:
            config = self.make_server_config(sync_timeout=sync_timeout)
        if now_fn is None:
            now_fn = lambda: self.now  # noqa: E731
        if holiday_store is None:
            holiday_store = self.make_holiday_store(now_fn=now_fn)
        server = server_mod.create_server(
            config,
            host="127.0.0.1",
            port=0,
            holiday_store=holiday_store,
            now_fn=now_fn,
            log=QUIET_LOGGER,
        )
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="autopower-test-server",
            daemon=True,
        )
        thread.start()
        self.addCleanup(self._stop_server, server, thread)
        self._servers.append(server)
        self.server = server
        self.config = config
        self.port = server.server_address[1]
        return server

    def request(
        self,
        method,
        path,
        *,
        body=_UNSET,
        headers=None,
        auth=True,
        content_type="application/json",
        timeout=5.0,
    ):
        request_headers = {}
        if auth is True:
            request_headers.update(ADMIN_HEADERS)
        elif isinstance(auth, dict):
            request_headers.update(auth)
        if headers:
            request_headers.update(headers)
        body_bytes = None
        if body is not _UNSET:
            if isinstance(body, (dict, list)):
                body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                body_bytes = body.encode("utf-8")
            else:
                body_bytes = body
            if content_type is not None:
                request_headers.setdefault("Content-Type", content_type)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=body_bytes, headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            response_headers = {
                key.lower(): value for key, value in response.getheaders()
            }
            return HttpResponse(response.status, response_headers, data)
        finally:
            connection.close()

    def raw_request(self, raw, *, timeout=5.0):
        if isinstance(raw, str):
            raw = raw.encode("latin-1")
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as sock:
            sock.sendall(raw)
            chunks = []
            while True:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
        return parse_raw_response(b"".join(chunks))

    def raw_http(
        self,
        method,
        path,
        *,
        headers=None,
        body=b"",
        include_content_length=True,
        admin=True,
    ):
        lines = [f"{method} {path} HTTP/1.1", "Host: localhost", "Connection: close"]
        if admin:
            for key, value in ADMIN_HEADERS.items():
                lines.append(f"{key}: {value}")
        for key, value in (headers or {}).items():
            lines.append(f"{key}: {value}")
        if include_content_length:
            lines.append(f"Content-Length: {len(body)}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        return self.raw_request(raw + body)

    def get_state(self, path="/api/state", **kwargs):
        response = self.request("GET", path, **kwargs)
        self.assertEqual(
            response.status,
            200,
            f"GET {path} -> {response.status}: {response.text[:400]}",
        )
        return response, response.json

    def post_scheduler(self, config_obj, **kwargs):
        return self.request("POST", "/api/scheduler", body=config_obj, **kwargs)

    def assert_json_error(self, response, status, error_code=None):
        self.assertEqual(
            response.status,
            status,
            f"expected {status}, got {response.status}: {response.text[:400]}",
        )
        self.assertEqual(
            response.headers.get("content-type", "").split(";")[0],
            "application/json",
        )
        payload = response.json
        self.assertEqual(payload.get("status"), "error")
        if error_code is not None:
            self.assertEqual(payload.get("error"), error_code)
        self.assertIsInstance(payload.get("message"), str)
        self.assertTrue(payload.get("message"))
        self.assertNotIn("Traceback", response.text)
        return payload

    def assert_state_shape(self, state):
        self.assertEqual(set(state.keys()), STATE_KEYS)
        self.assertIsInstance(state["enabled"], bool)
        self.assertIsInstance(state["rules"], list)
        self.assertEqual(set(state["holiday"].keys()), HOLIDAY_KEYS)
        self.assertEqual(set(state["executor"].keys()), EXECUTOR_KEYS)
        self.assertIsInstance(state["server_time"], str)
        self.assertRegex(
            state["server_time"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"
        )


class AuthAndRoutingTests(ServerTestBase):
    def setUp(self):
        super().setUp()
        self.start_server()

    def test_api_requires_trusted_admin_headers(self):
        for headers in (
            None,
            {"X-Trim-Userid": "admin"},
            {"X-Trim-Isadmin": "true"},
            {"X-Trim-Userid": "   ", "X-Trim-Isadmin": "true"},
            {"X-Trim-Userid": "admin", "X-Trim-Isadmin": "false"},
            {"X-Trim-Userid": "admin", "X-Trim-Isadmin": ""},
            {"X-Trim-Userid": "admin", "X-Trim-Isadmin": "1"},
            {"X-Trim-Userid": "admin", "X-Trim-Isadmin": "yes"},
        ):
            with self.subTest(headers=headers):
                response = self.request("GET", "/api/state", auth=headers or {})
                payload = self.assert_json_error(response, 403, "forbidden")
                self.assertNotIn("enabled", payload)

    def test_auth_failure_does_not_write_config(self):
        response = self.post_scheduler(
            make_config(make_rule(), enabled=False), auth=False
        )
        self.assert_json_error(response, 403, "forbidden")
        self.assertFalse(self.config_path().exists())

    def test_admin_header_values_are_case_insensitive_and_trimmed(self):
        for is_admin in ("TRUE", "True", " true ", "tRuE"):
            with self.subTest(is_admin=is_admin):
                response, state = self.get_state(
                    auth={"X-Trim-Userid": "admin", "X-Trim-Isadmin": is_admin}
                )
                self.assertEqual(response.status, 200)
                self.assert_state_shape(state)

    def test_auth_header_names_are_case_insensitive(self):
        raw = (
            "GET /api/state HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "x-trim-userid: alice\r\n"
            "x-trim-isadmin: TRUE\r\n"
            "Connection: close\r\n\r\n"
        )
        response = self.raw_request(raw)
        self.assertEqual(response.status, 200)
        self.assert_state_shape(response.json)

    def test_auth_is_checked_before_method_content_type_and_route(self):
        cases = [
            ("GET", "/api/scheduler"),
            ("GET", "/api/unknown"),
            ("GET", "/api"),
            ("POST", "/api/state"),
        ]
        for method, path in cases:
            with self.subTest(method=method, path=path):
                response = self.request(method, path, auth=False)
                self.assert_json_error(response, 403, "forbidden")
        response = self.request(
            "POST",
            "/api/scheduler",
            body={"enabled": False, "rules": []},
            auth=False,
            content_type="text/plain",
        )
        self.assert_json_error(response, 403, "forbidden")

    def test_api_method_errors_return_405_json_with_allow(self):
        response = self.request("GET", "/api/scheduler")
        self.assert_json_error(response, 405, "method_not_allowed")
        self.assertEqual(response.headers.get("allow"), "POST")

        response = self.request(
            "POST", "/api/state", body=make_config(enabled=False)
        )
        self.assert_json_error(response, 405, "method_not_allowed")
        self.assertEqual(response.headers.get("allow"), "GET")
        self.assertFalse(self.config_path().exists())

        for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
            with self.subTest(method=method):
                response = self.request(method, "/api/state")
                self.assert_json_error(response, 405, "method_not_allowed")
                self.assertEqual(response.headers.get("allow"), "GET")
                response = self.request(method, "/api/scheduler")
                self.assert_json_error(response, 405, "method_not_allowed")
                self.assertEqual(response.headers.get("allow"), "POST")

    def test_unknown_http_method_gets_json_405_not_html_501(self):
        for path in ("/api/state", "/api/scheduler", "/"):
            with self.subTest(path=path):
                response = self.request("BREW", path)
                self.assert_json_error(response, 405, "method_not_allowed")

    def test_unknown_api_routes_return_404_json(self):
        for path in ("/api/unknown", "/api", "/api/", "/api/state/extra"):
            with self.subTest(path=path):
                response = self.request("GET", path)
                self.assert_json_error(response, 404, "not_found")

    def test_prefixed_api_state_works(self):
        response, state = self.get_state("/app/AutoPower/api/state")
        self.assertEqual(response.status, 200)
        self.assert_state_shape(state)

    def test_prefix_without_trailing_slash_redirects_302(self):
        for path, expected in (
            ("/app/AutoPower", "/app/AutoPower/"),
            ("/app/AutoPower?x=1&y=2", "/app/AutoPower/?x=1&y=2"),
        ):
            with self.subTest(path=path):
                response = self.request("GET", path, auth=False)
                self.assertEqual(response.status, 302)
                self.assertEqual(response.headers.get("location"), expected)
                self.assertEqual(response.body, b"")

    def test_redirect_does_not_require_admin_headers(self):
        response = self.request("GET", "/app/AutoPower", auth=False)
        self.assertEqual(response.status, 302)

    def test_state_response_content_type_and_no_store(self):
        response, _state = self.get_state()
        self.assertEqual(
            response.headers.get("content-type"), "application/json; charset=utf-8"
        )
        self.assertIn("no-store", response.headers.get("cache-control", ""))
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")


class RequestBodyValidationTests(ServerTestBase):
    def setUp(self):
        super().setUp()
        self.start_server()

    def test_content_type_must_be_json(self):
        config_obj = make_config(enabled=False)
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded", "application/json-patch+json", ""):
            with self.subTest(content_type=content_type):
                response = self.post_scheduler(
                    config_obj, content_type=content_type
                )
                self.assert_json_error(response, 415, "unsupported_media_type")
                self.assertFalse(self.config_path().exists())

    def test_content_type_accepts_charset_and_case(self):
        for content_type in (
            "application/json; charset=utf-8",
            "Application/JSON; charset=UTF-8",
            "application/json;charset=utf-8",
        ):
            with self.subTest(content_type=content_type):
                self.remove_config()
                response = self.post_scheduler(
                    make_config(enabled=False), content_type=content_type
                )
                self.assertEqual(response.status, 200, response.text)
                self.assertTrue(self.config_path().exists())

    def test_invalid_json_returns_400_without_writing(self):
        for raw in (
            b"{not json",
            b"",
            b"\xff\xfe\x00",
            b'{"enabled": true, "rules": [NaN]}',
            b'{"enabled": true, "rules": [], "x": Infinity}',
            b"null",
        ):
            with self.subTest(raw=raw[:30]):
                response = self.request(
                    "POST",
                    "/api/scheduler",
                    body=raw,
                    content_type="application/json",
                )
                payload = self.assert_json_error(response, 400)
                self.assertIn(payload["error"], ("invalid_json", "invalid_config"))
                self.assertFalse(self.config_path().exists())

    def test_malformed_json_types_are_invalid_config_not_crash(self):
        for raw in (b"null", b"[]", b'"text"', b"123"):
            with self.subTest(raw=raw):
                response = self.request(
                    "POST",
                    "/api/scheduler",
                    body=raw,
                    content_type="application/json",
                )
                self.assert_json_error(response, 400, "invalid_config")
                self.assertFalse(self.config_path().exists())

    def test_config_schema_validation_errors(self):
        valid_rule = make_rule()
        invalid_payloads = {
            "missing fields": {},
            "missing rules": {"enabled": True},
            "missing enabled": {"rules": []},
            "enabled not bool": {"enabled": "yes", "rules": []},
            "rules not list": {"enabled": True, "rules": {}},
            "rule not object": {"enabled": True, "rules": ["x"]},
            "duplicate day/action": {
                "enabled": True,
                "rules": [valid_rule, make_rule(hour="02")],
            },
            "bad action": {
                "enabled": True,
                "rules": [make_rule(action="REBOOT")],
            },
            "bad day": {"enabled": True, "rules": [make_rule(days=("8",))]},
            "injection day": {
                "enabled": True,
                "rules": [make_rule(days=("1;rm -rf /",))],
            },
            "injection action": {
                "enabled": True,
                "rules": [make_rule(action="OFF; reboot")],
            },
            "injection hour": {
                "enabled": True,
                "rules": [make_rule(hour="01;rm -rf /")],
            },
            "hour out of range": {
                "enabled": True,
                "rules": [make_rule(hour="24")],
            },
            "minute out of range": {
                "enabled": True,
                "rules": [make_rule(minute="60")],
            },
            "negative hour": {
                "enabled": True,
                "rules": [make_rule(hour="-1")],
            },
            "skipHolidays not bool": {
                "enabled": True,
                "rules": [make_rule(skip="true")],
            },
            "empty dayType": {"enabled": True, "rules": [make_rule(days=())]},
        }
        for label, payload in invalid_payloads.items():
            with self.subTest(label=label):
                self.remove_config()
                response = self.post_scheduler(payload)
                body = self.assert_json_error(response, 400, "invalid_config")
                self.assertRegex(body["message"], r"[\u4e00-\u9fff]")
                self.assertFalse(self.config_path().exists())

    def test_invalid_config_is_rejected_before_executor_gate(self):
        # Executor is not installed, but validation failures must stay 400.
        response = self.post_scheduler(
            make_config(make_rule(action="REBOOT"), enabled=True)
        )
        self.assert_json_error(response, 400, "invalid_config")
        self.assertFalse(self.config_path().exists())

    def test_legacy_fields_are_normalized_and_ignored(self):
        raw = {
            "enabled": False,
            "extra": "ignored",
            "rules": [
                {
                    "dayType": "workday",
                    "powerAction": "off",
                    "hour": 1,
                    "minute": "4",
                    "skipHolidays": False,
                    "priority": 1,
                    "smartSkip": "workday",
                },
                {
                    "dayType": ["6", "7"],
                    "powerAction": "ON",
                    "hour": "18",
                    "minute": 0,
                },
            ],
        }
        response = self.post_scheduler(raw)
        self.assertEqual(response.status, 200, response.text)
        payload = response.json
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["synced"])
        normalized = core.normalize_config(raw, require_enabled=True)
        self.assertEqual(payload["state"]["rules"], normalized["rules"])
        saved = self.read_saved_config()
        self.assertEqual(saved, normalized)
        self.assertNotIn("extra", saved)
        self.assertNotIn("priority", saved["rules"][0])
        self.assertNotIn("smartSkip", saved["rules"][0])
        # Canonical, UTF-8, no BOM, single trailing newline.
        raw_bytes = self.config_path().read_bytes()
        self.assertEqual(
            raw_bytes, core.canonical_json_bytes(normalized) + b"\n"
        )
        self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertFalse(raw_bytes.endswith(b"\n\n"))
        self.assertNotIn(b"smartSkip", raw_bytes)

    def test_body_size_limit_boundary_and_413(self):
        # Exactly 64 KiB of valid JSON is accepted (unknown padding is ignored).
        prefix = b'{"enabled":false,"rules":[],"pad":"'
        suffix = b'"}'
        padding_len = 64 * 1024 - len(prefix) - len(suffix)
        body = prefix + b"x" * padding_len + suffix
        self.assertEqual(len(body), 64 * 1024)
        response = self.request(
            "POST",
            "/api/scheduler",
            body=body,
            content_type="application/json",
        )
        self.assertEqual(response.status, 200, response.text[:300])
        self.assertTrue(response.json["synced"])
        self.assertNotIn("pad", self.read_saved_config())
        self.remove_config()

        # One byte over the limit is rejected before reading the body.
        raw = (
            "POST /api/scheduler HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "X-Trim-Userid: admin\r\n"
            "X-Trim-Isadmin: true\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 65537\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        response = self.raw_request(raw)
        self.assert_json_error(response, 413, "payload_too_large")
        self.assertFalse(self.config_path().exists())

    def test_invalid_or_missing_content_length_returns_400(self):
        base = (
            "POST /api/scheduler HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "X-Trim-Userid: admin\r\n"
            "X-Trim-Isadmin: true\r\n"
            "Content-Type: application/json\r\n"
            "Connection: close\r\n"
        )
        for extra in (
            "",
            "Content-Length: abc\r\n",
            "Content-Length: -1\r\n",
            "Content-Length: +5\r\n",
            "Content-Length: 1\r\nContent-Length: 1\r\n",
            "Transfer-Encoding: chunked\r\n",
        ):
            with self.subTest(extra=extra):
                raw = (base + extra + "\r\n").encode("latin-1")
                response = self.raw_request(raw)
                self.assert_json_error(response, 400, "bad_request")
                self.assertFalse(self.config_path().exists())

    def test_wrong_content_type_precedes_body_size_check(self):
        raw = (
            "POST /api/scheduler HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "X-Trim-Userid: admin\r\n"
            "X-Trim-Isadmin: true\r\n"
            "Content-Type: text/plain\r\n"
            "Content-Length: 65537\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        response = self.raw_request(raw)
        self.assert_json_error(response, 415, "unsupported_media_type")


class StateTests(ServerTestBase):
    def test_state_shape_when_config_missing(self):
        self.start_server()
        with mock.patch.object(
            core, "get_last_boot_time", return_value=self.BOOT_TIME
        ):
            response, state = self.get_state()
        self.assert_state_shape(state)
        self.assertEqual(state["enabled"], False)
        self.assertEqual(state["rules"], [])
        self.assertIsNone(state["next_on"])
        self.assertIsNone(state["next_off"])
        self.assertEqual(state["last_on"], "2026-12-27 18:01:42")
        self.assertEqual(
            state["holiday"],
            {
                "years": [2026, 2027],
                "updated_at": "2026-12-27 22:40:00",
                "warning": None,
            },
        )
        self.assertEqual(state["server_time"], "2026-12-27 22:45:00")
        executor = state["executor"]
        self.assertFalse(executor["installed"])
        self.assertFalse(executor["healthy"])
        self.assertIsNone(executor["version"])
        self.assertEqual(executor["expected_version"], core.EXECUTOR_VERSION)
        self.assertFalse(executor["update_required"])
        self.assertFalse(executor["legacy_units"])
        self.assertIsNone(executor["last_tick"])
        self.assertIsNone(executor["last_result"])
        self.assertTrue(executor["message"])
        self.assertEqual(executor["warnings"], [])
        self.assertFalse(self.config_path().exists())

    def test_last_on_is_null_when_boot_time_unavailable(self):
        self.start_server()
        with mock.patch.object(core, "get_last_boot_time", return_value=None):
            _response, state = self.get_state()
        self.assertIsNone(state["last_on"])

    def test_next_times_follow_core_and_holiday_skip(self):
        # Late on Thursday 2026-12-31, so the next candidate OFF/ON is the
        # statutory holiday Friday 2027-01-01.
        self.now = datetime(2026, 12, 31, 22, 0, 0)
        config_obj = make_config(
            make_rule(action="OFF", hour="01", minute="40", skip=True),
            make_rule(action="ON", hour="18", minute="00", skip=True),
            enabled=True,
        )
        self.write_config(config_obj)
        self.start_server()
        _response, state = self.get_state()
        normalized = core.normalize_config(config_obj, require_enabled=False)
        store = self.make_holiday_store()
        calendar = store.load_calendar()
        events = core.next_events(normalized, calendar, self.now)
        self.assertEqual(state["next_on"], core.format_local(events["next_on"]))
        self.assertEqual(state["next_off"], core.format_local(events["next_off"]))
        # 2027-01-01 is Friday and a statutory off day: both rules are skipped,
        # so the next occurrences fall on Monday 2027-01-04.
        self.assertEqual(state["next_off"], "2027-01-04 01:40:00")
        self.assertEqual(state["next_on"], "2027-01-04 18:00:00")
        self.assertIsNone(state["holiday"]["warning"])

        # Same rules without skipHolidays fire on the statutory holiday.
        self.write_config(
            make_config(
                make_rule(action="OFF", hour="01", minute="40", skip=False),
                make_rule(action="ON", hour="18", minute="00", skip=False),
                enabled=True,
            )
        )
        _response2, state2 = self.get_state()
        self.assertEqual(state2["next_off"], "2027-01-01 01:40:00")
        self.assertEqual(state2["next_on"], "2027-01-01 18:00:00")

    def test_config_reads_reflect_external_changes_and_cache_hits(self):
        old = make_config(make_rule(hour="01", minute="40"), enabled=False)
        new = make_config(make_rule(hour="02", minute="10"), enabled=False)
        self.write_config(old)
        self.start_server()
        original = server_mod._read_regular_file
        reads = []

        def counting(path, max_bytes):
            if Path(path).name == "setscheduler.json":
                reads.append(Path(path))
            return original(path, max_bytes)

        with mock.patch.object(
            server_mod, "CONFIG_CACHE_MAX_AGE_SECONDS", 60.0
        ), mock.patch.object(
            server_mod, "_read_regular_file", side_effect=counting
        ):
            _r1, state1 = self.get_state()
            self.assertEqual(state1["rules"], old["rules"])
            self.assertEqual(len(reads), 1)
            # Second read is served from the mtime/size/inode cache.
            _r2, state2 = self.get_state()
            self.assertEqual(state2["rules"], old["rules"])
            self.assertEqual(len(reads), 1)
            # Atomic replacement changes the signature and is observed.
            self.write_config(new)
            _r3, state3 = self.get_state()
            self.assertEqual(state3["rules"], new["rules"])
            self.assertEqual(len(reads), 2)

    def test_missing_config_appearing_is_observed(self):
        self.start_server()
        _r1, state1 = self.get_state()
        self.assertFalse(state1["enabled"])
        self.write_config(
            make_config(make_rule(action="ON", hour="07", minute="05"), enabled=True)
        )
        _r2, state2 = self.get_state()
        self.assertTrue(state2["enabled"])
        self.assertEqual(len(state2["rules"]), 1)
        self.assertEqual(state2["rules"][0]["hour"], "07")

    def test_corrupt_config_returns_500_json_without_leaking(self):
        cases = {
            "bad json": "{oops",
            "empty": "",
            "not object": "[]",
            "bad enabled": '{"enabled":"yes","rules":[]}',
            "bad rule": '{"enabled":true,"rules":[{"dayType":["1"],"powerAction":"X","hour":"1","minute":"0"}]}',
            "duplicate pair": json.dumps(
                make_config(
                    make_rule(action="OFF"),
                    make_rule(action="OFF", hour="02"),
                )
            ),
            "huge json": "x" * (server_mod.MAX_CONFIG_BYTES + 10),
        }
        self.start_server()
        for label, raw in cases.items():
            with self.subTest(label=label):
                self.write_config_raw(raw)
                response = self.request("GET", "/api/state")
                payload = self.assert_json_error(response, 500, "config_invalid")
                self.assertEqual(set(payload.keys()), {"status", "error", "message"})
                self.assertNotIn("enabled", payload)
                for marker in ("Traceback", "json.decoder", "Expecting", "Errno", "setscheduler.json"):
                    self.assertNotIn(marker, response.text)

    def test_config_path_as_directory_returns_500(self):
        self.config_path().mkdir()
        self.start_server()
        response = self.request("GET", "/api/state")
        self.assert_json_error(response, 500, "config_invalid")

    def test_holiday_warning_matrix(self):
        skip_config = make_config(
            make_rule(skip=True), enabled=True
        )
        plain_config = make_config(make_rule(skip=False), enabled=True)

        # Both current and next year cached: no warning.
        self.write_config(skip_config)
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [2026, 2027])
        self.assertIsNone(state["holiday"]["warning"])

        # Next year missing (window crosses into 2027): warn.
        self.write_holiday((2026,), days=DEFAULT_HOLIDAY_DAYS)
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [2026])
        self.assertIsNotNone(state["holiday"]["warning"])
        self.assertIn("2027", state["holiday"]["warning"])
        self.assertIn("节假日", state["holiday"]["warning"])

        # Mid-year: the 32-day window is fully inside 2026, so a next-year cache
        # that is not published yet must NOT raise an alarm for the whole year.
        self.write_holiday((2026,), days=DEFAULT_HOLIDAY_DAYS)
        june = datetime(2026, 6, 15, 9, 0, 0)
        self.now = june
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [2026])
        self.assertIsNone(state["holiday"]["warning"])

        # 2026-11-30: today + 31 days is still 2026-12-31, so no warning.
        self.now = datetime(2026, 11, 30, 9, 0, 0)
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [2026])
        self.assertIsNone(state["holiday"]["warning"])

        # 2026-12-01: today + 31 days is 2027-01-01, so the missing 2027 cache
        # now matters and is reported.
        self.now = datetime(2026, 12, 1, 9, 0, 0)
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [2026])
        self.assertIsNotNone(state["holiday"]["warning"])
        self.assertIn("2027", state["holiday"]["warning"])

        # Current year missing, next year present: warn.
        self.write_holiday((2027,), days=DEFAULT_HOLIDAY_DAYS)
        self.now = self.NOW
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [2027])
        self.assertIsNotNone(state["holiday"]["warning"])
        self.assertIn("2026", state["holiday"]["warning"])
        self.assertNotIn("2027", state["holiday"]["warning"])

        # No skipHolidays rule: no warning even when data is absent.
        self.remove_config()
        self.write_config(plain_config)
        try:
            (self.var_dir / "holiday-data.json").unlink()
        except FileNotFoundError:
            pass
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [])
        self.assertIsNone(state["holiday"]["updated_at"])
        self.assertIsNone(state["holiday"]["warning"])

    def test_missing_holiday_data_warns_with_skip_rules_and_fails_open(self):
        # Only a Friday OFF rule with skipHolidays; holiday cache is missing.
        self.write_config(
            make_config(
                make_rule(days=("5",), action="OFF", hour="01", minute="40", skip=True),
                enabled=True,
            )
        )
        try:
            (self.var_dir / "holiday-data.json").unlink()
        except FileNotFoundError:
            pass
        self.start_server()
        _r, state = self.get_state()
        self.assertEqual(state["holiday"]["years"], [])
        self.assertIsNone(state["holiday"]["updated_at"])
        self.assertIsNotNone(state["holiday"]["warning"])
        self.assertIn("2026", state["holiday"]["warning"])
        self.assertIn("2027", state["holiday"]["warning"])
        # Fail-open: 2027-01-01 (Friday) is not skipped without holiday data.
        self.assertEqual(state["next_off"], "2027-01-01 01:40:00")

    def test_holiday_store_failure_fails_open_with_warning(self):
        self.write_config(
            make_config(
                make_rule(days=("5",), action="OFF", hour="01", minute="40", skip=True),
                enabled=True,
            )
        )

        class BrokenHolidayStore:
            def load_calendar(self):
                raise RuntimeError("holiday store exploded")

            def start(self):
                pass

            def stop(self):
                pass

        self.start_server(holiday_store=BrokenHolidayStore())
        response = self.request("GET", "/api/state")
        self.assertEqual(response.status, 200, response.text[:300])
        state = response.json
        self.assert_state_shape(state)
        self.assertEqual(state["holiday"]["years"], [])
        self.assertIsNotNone(state["holiday"]["warning"])
        self.assertIn("节假日", state["holiday"]["warning"])
        self.assertEqual(state["next_off"], "2027-01-01 01:40:00")

    def test_deploy_and_uninstall_commands(self):
        self.start_server()
        with mock.patch.object(core, "get_last_boot_time", return_value=None):
            _r, state = self.get_state()
        executor = state["executor"]
        lib = "/usr/local/lib/autopower"
        expected_deploy = (
            f"sudo /usr/bin/install -d -m 0755 {shlex.quote(lib)} && "
            f"sudo /usr/bin/install -m 0644 "
            f"{shlex.quote(str(self.app_dir / 'server' / 'autopower_core.py'))} "
            f"{shlex.quote(str(self.app_dir / 'server' / 'autopower_executor.py'))} "
            f"{shlex.quote(lib)}/ && "
            f"sudo /usr/bin/python3 -I {shlex.quote(lib + '/autopower_executor.py')} "
            f"install --var-dir {shlex.quote(os.path.realpath(self.var_dir))}"
        )
        expected_uninstall = (
            f"sudo /usr/bin/python3 -I {shlex.quote(lib + '/autopower_executor.py')} uninstall"
        )
        self.assertEqual(executor["deploy_command"], expected_deploy)
        self.assertEqual(executor["uninstall_command"], expected_uninstall)


class ExecutorHealthTests(ServerTestBase):
    def setUp(self):
        super().setUp()
        self.start_server()

    def state_executor(self):
        _response, state = self.get_state()
        return state["executor"]

    def test_healthy_executor_state(self):
        self.install_executor()
        executor = self.state_executor()
        self.assertEqual(executor["installed"], True)
        self.assertEqual(executor["healthy"], True)
        self.assertEqual(executor["version"], core.EXECUTOR_VERSION)
        self.assertEqual(executor["expected_version"], core.EXECUTOR_VERSION)
        self.assertEqual(executor["update_required"], False)
        self.assertEqual(executor["legacy_units"], False)
        self.assertEqual(executor["last_tick"], "2026-12-27 22:45:00")
        self.assertEqual(executor["last_result"], "ok")
        self.assertEqual(executor["message"], "")
        self.assertEqual(executor["warnings"], [])

    def test_version_is_stripped_from_version_file(self):
        self.install_executor()
        self.version_path().write_text(
            f"  {core.EXECUTOR_VERSION}  \r\n", encoding="utf-8"
        )
        executor = self.state_executor()
        self.assertEqual(executor["installed"], True)
        self.assertEqual(executor["version"], core.EXECUTOR_VERSION)
        self.assertTrue(executor["healthy"])

    def test_status_missing_is_unhealthy_and_explained(self):
        self.install_executor(write_status=False)
        executor = self.state_executor()
        self.assertTrue(executor["installed"])
        self.assertFalse(executor["healthy"])
        # Missing status alone means "not running", not "needs update".
        self.assertFalse(executor["update_required"])
        self.assertIsNone(executor["last_tick"])
        self.assertIsNone(executor["last_result"])
        self.assertEqual(executor["warnings"], [])
        self.assertIn("状态", executor["message"])
        self.assertIn("不存在", executor["message"])

    def test_status_without_version_is_unhealthy_but_not_update_required(self):
        self.install_executor(write_status=False)
        self.write_status_raw(
            json.dumps(
                {
                    "lastTickAt": core.format_local(self.now),
                    "lastResult": "ok",
                    "message": "",
                }
            )
        )
        executor = self.state_executor()
        self.assertTrue(executor["installed"])
        self.assertFalse(executor["healthy"])
        self.assertFalse(executor["update_required"])
        self.assertEqual(executor["last_result"], "ok")
        self.assertIn("状态版本", executor["message"])

    def test_not_installed_is_unhealthy(self):
        # Even a perfect-looking status file cannot make an uninstalled
        # executor healthy.
        self.write_status()
        executor = self.state_executor()
        self.assertFalse(executor["installed"])
        self.assertFalse(executor["healthy"])
        self.assertIsNone(executor["version"])
        self.assertFalse(executor["update_required"])
        self.assertIn("未安装", executor["message"])

    def test_status_data_dir_mismatch_requires_update(self):
        # If the app was moved to another volume while the installed units still
        # watch the old directory, a fresh tick must not make it look healthy.
        self.install_executor()
        status_doc = json.loads(self.status_path().read_text(encoding="utf-8"))
        status_doc["varDir"] = str(self.var_dir) + "-old-volume"
        self.write_status_raw(json.dumps(status_doc, ensure_ascii=False))
        executor = self.state_executor()
        self.assertTrue(executor["installed"])
        self.assertFalse(executor["healthy"])
        self.assertTrue(executor["update_required"])
        self.assertIn("数据目录", executor["message"])

    def test_installed_version_mismatch_requires_update(self):
        self.install_executor(version="1.9.0", status_version="1.9.0")
        executor = self.state_executor()
        self.assertTrue(executor["installed"])
        self.assertEqual(executor["version"], "1.9.0")
        self.assertTrue(executor["update_required"])
        self.assertFalse(executor["healthy"])
        self.assertIn("1.9.0", executor["message"])

    def test_status_version_mismatch_requires_update(self):
        self.install_executor(status_version="1.9.0")
        executor = self.state_executor()
        self.assertTrue(executor["installed"])
        self.assertEqual(executor["version"], core.EXECUTOR_VERSION)
        self.assertEqual(executor["last_result"], "ok")
        self.assertTrue(executor["update_required"])
        self.assertFalse(executor["healthy"])
        self.assertIn("状态版本", executor["message"])

    def test_empty_version_file_is_installed_but_requires_update(self):
        self.install_executor(version="")
        executor = self.state_executor()
        self.assertTrue(executor["installed"])
        self.assertEqual(executor["version"], "")
        self.assertTrue(executor["update_required"])
        self.assertFalse(executor["healthy"])

    def test_last_result_error_is_unhealthy_but_not_update_required(self):
        self.install_executor(last_result="error", message="boom")
        executor = self.state_executor()
        self.assertFalse(executor["healthy"])
        self.assertFalse(executor["update_required"])
        self.assertEqual(executor["last_result"], "error")
        self.assertEqual(executor["message"], "boom")

    def test_status_message_is_mirrored_when_provided(self):
        self.install_executor(message="一切正常")
        executor = self.state_executor()
        self.assertTrue(executor["healthy"])
        self.assertEqual(executor["message"], "一切正常")
        self.install_executor(last_result="error", message="配置读取失败")
        executor = self.state_executor()
        self.assertFalse(executor["healthy"])
        self.assertEqual(executor["message"], "配置读取失败")

    def test_health_tick_age_boundary_and_future_skew(self):
        for label, offset, expected_healthy in (
            ("fresh", 0, True),
            ("180s old", 180, True),
            ("181s old", 181, False),
            ("in future 30s", -30, True),
            ("in future 181s", -181, False),
        ):
            with self.subTest(label=label):
                tick = core.format_local(self.now - timedelta(seconds=offset))
                self.install_executor(last_tick=tick)
                executor = self.state_executor()
                self.assertEqual(executor["healthy"], expected_healthy)
                self.assertEqual(executor["last_tick"], tick)
                if not expected_healthy:
                    self.assertIn("180", executor["message"])

    def test_unparseable_or_missing_tick_is_unhealthy(self):
        for value in (None, "", "not-a-time", "2026/12/27 22:45:00", "2026-12-27T22:45:00"):
            with self.subTest(value=value):
                self.install_executor(last_tick=value)
                executor = self.state_executor()
                self.assertFalse(executor["healthy"])
                self.assertFalse(executor["update_required"])

    def test_invalid_status_file_is_unhealthy(self):
        for label, raw in (
            ("bad json", b"{oops"),
            ("empty", b""),
            ("list", b"[]"),
            ("string", b'"hello"'),
            ("nan", b'{"version": NaN}'),
        ):
            with self.subTest(label=label):
                self.install_executor(write_status=False)
                self.write_status_raw(raw)
                executor = self.state_executor()
                self.assertFalse(executor["healthy"])
                self.assertTrue(executor["installed"])
                self.assertFalse(executor["update_required"])
                self.assertIn("状态", executor["message"])
                self.assertIsNone(executor["last_tick"])
                self.assertEqual(executor["warnings"], [])

    def test_non_object_fields_are_tolerated_as_unhealthy(self):
        self.install_executor(write_status=False)
        self.write_status_raw(
            json.dumps(
                {
                    "version": 2,
                    "lastTickAt": 12345,
                    "lastResult": None,
                    "message": {"x": 1},
                }
            )
        )
        executor = self.state_executor()
        self.assertFalse(executor["healthy"])
        self.assertFalse(executor["update_required"])
        self.assertIsNone(executor["last_tick"])
        self.assertIsNone(executor["last_result"])
        self.assertTrue(executor["message"])

    def test_status_warnings_are_exposed_when_healthy_and_unhealthy(self):
        warnings = ["RTC 设置失败：rtcwake 返回非零状态", "另一条硬件警告"]
        self.install_executor(warnings=warnings)
        executor = self.state_executor()
        self.assertTrue(executor["healthy"])
        self.assertEqual(executor["warnings"], warnings)
        # Warnings are independent from the executor's own message.
        self.assertEqual(executor["message"], "")

        self.install_executor(
            last_result="error", message="", warnings=warnings
        )
        executor = self.state_executor()
        self.assertFalse(executor["healthy"])
        self.assertEqual(executor["warnings"], warnings)
        self.assertTrue(executor["message"])

        # Non-string entries are ignored and malformed containers yield [].
        self.install_executor(write_status=False)
        self.write_status_raw(
            json.dumps(
                {
                    "version": core.EXECUTOR_VERSION,
                    "lastTickAt": core.format_local(self.now),
                    "lastResult": "ok",
                    "warnings": ["有效警告", 123, None, {"x": 1}, ""],
                }
            )
        )
        executor = self.state_executor()
        self.assertTrue(executor["healthy"])
        self.assertEqual(executor["warnings"], ["有效警告", ""])
        self.write_status_raw(
            json.dumps(
                {
                    "version": core.EXECUTOR_VERSION,
                    "lastTickAt": core.format_local(self.now),
                    "lastResult": "ok",
                    "warnings": "not-a-list",
                }
            )
        )
        self.assertEqual(self.state_executor()["warnings"], [])

    def test_legacy_units_block_health_and_require_update(self):
        for unit_name in ("autopoweron.service", "autopoweroff.service"):
            with self.subTest(unit=unit_name):
                self.reset_executor_files()
                unit = self.systemd_dir / unit_name
                unit.write_text("[Unit]\n", encoding="utf-8")
                self.install_executor(legacy=False)
                executor = self.state_executor()
                self.assertTrue(executor["legacy_units"])
                self.assertTrue(executor["installed"])
                self.assertTrue(executor["update_required"])
                self.assertFalse(executor["healthy"])
                self.assertIn("旧版", executor["message"])
                unit.unlink()

    def test_both_legacy_units_and_not_installed(self):
        (self.systemd_dir / "autopoweron.service").write_text("[Unit]\n")
        (self.systemd_dir / "autopoweroff.service").write_text("[Unit]\n")
        executor = self.state_executor()
        self.assertTrue(executor["legacy_units"])
        self.assertFalse(executor["installed"])
        self.assertFalse(executor["update_required"])
        self.assertFalse(executor["healthy"])

    def test_status_file_as_directory_is_invalid(self):
        self.install_executor(write_status=False)
        self.status_path().mkdir()
        executor = self.state_executor()
        self.assertFalse(executor["healthy"])
        self.assertFalse(executor["update_required"])
        self.assertIn("状态", executor["message"])


class SchedulerPostTests(ServerTestBase):
    def test_enabled_true_rejected_when_executor_not_ready(self):
        self.start_server()
        valid = make_config(
            make_rule(action="OFF", hour="01", minute="40", skip=True),
            enabled=True,
        )
        response = self.post_scheduler(valid)
        payload = self.assert_json_error(response, 409, "executor_not_ready")
        self.assertIn("执行器", payload["message"])
        self.assertIn("部署", payload["message"])
        self.assertIn(
            payload["state"]["executor"]["deploy_command"], payload["message"]
        )
        self.assertIn("state", payload)
        self.assert_state_shape(payload["state"])
        self.assertFalse(payload["state"]["executor"]["healthy"])
        self.assertIn("/usr/local/lib/autopower", payload["state"]["executor"]["deploy_command"])
        self.assertFalse(self.config_path().exists())

    def test_gate_covers_all_unhealthy_executor_states(self):
        self.start_server()
        valid = make_config(make_rule(), enabled=True)
        for label, setup in (
            ("not installed", lambda: self.reset_executor_files()),
            ("status missing", lambda: (self.reset_executor_files(), self.install_executor(write_status=False))),
            ("version mismatch", lambda: (self.reset_executor_files(), self.install_executor(version="1.9.0", status_version="1.9.0"))),
            ("status version mismatch", lambda: (self.reset_executor_files(), self.install_executor(status_version="1.9.0"))),
            ("last result error", lambda: (self.reset_executor_files(), self.install_executor(last_result="error"))),
            ("stale tick", lambda: (self.reset_executor_files(), self.install_executor(last_tick="2026-12-27 22:00:00"))),
            ("legacy unit", lambda: (self.reset_executor_files(), self.install_executor(legacy=True))),
        ):
            with self.subTest(label=label):
                setup()
                response = self.post_scheduler(valid)
                payload = self.assert_json_error(response, 409, "executor_not_ready")
                self.assert_state_shape(payload["state"])
                self.assertFalse(self.config_path().exists())

    def test_gate_does_not_overwrite_existing_config(self):
        old = make_config(make_rule(hour="03", minute="30"), enabled=False)
        self.write_config(old)
        original = self.config_path().read_bytes()
        self.start_server()
        response = self.post_scheduler(
            make_config(make_rule(hour="01", minute="40"), enabled=True)
        )
        self.assert_json_error(response, 409, "executor_not_ready")
        self.assertEqual(self.config_path().read_bytes(), original)

    def test_disabled_save_skips_executor_gate_and_sync(self):
        self.start_server(sync_timeout=3.0)
        started = time.monotonic()
        response = self.post_scheduler(
            make_config(make_rule(action="ON", hour="07", minute="05"), enabled=False)
        )
        elapsed = time.monotonic() - started
        self.assertEqual(response.status, 200, response.text[:300])
        payload = response.json
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["synced"])
        self.assertEqual(payload["message"], "规则已保存")
        self.assertLess(elapsed, 1.5)
        self.assert_state_shape(payload["state"])
        self.assertFalse(payload["state"]["enabled"])
        self.assertIsNone(payload["state"]["next_on"])
        self.assertIsNone(payload["state"]["next_off"])
        self.assertEqual(len(payload["state"]["rules"]), 1)
        self.assertTrue(self.config_path().exists())

    def test_enabled_true_waits_for_executor_and_returns_full_state(self):
        self.install_executor()
        config_obj = make_config(
            make_rule(
                days=("1", "2", "3", "4", "5"),
                action="OFF",
                hour="01",
                minute="40",
                skip=True,
            ),
            make_rule(action="ON", hour="18", minute="00", skip=True),
            enabled=True,
        )
        expected_bytes, expected_sha = config_payload(config_obj)
        self.start_server(sync_timeout=3.0)
        stop_thread = threading.Event()

        def fake_executor():
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and not stop_thread.is_set():
                try:
                    current = self.config_path().read_bytes()
                except OSError:
                    current = b""
                if hashlib.sha256(current).hexdigest() == expected_sha:
                    break
                time.sleep(0.01)
            else:
                return
            time.sleep(0.12)  # let the HTTP handler actually poll
            self.write_status(
                config_sha256=expected_sha,
                last_result="ok",
                last_tick=core.format_local(self.now),
                version=core.EXECUTOR_VERSION,
            )

        thread = threading.Thread(target=fake_executor, daemon=True)
        thread.start()
        started = time.monotonic()
        try:
            response = self.post_scheduler(config_obj)
        finally:
            stop_thread.set()
            thread.join(timeout=3)
        elapsed = time.monotonic() - started
        self.assertEqual(response.status, 200, response.text[:400])
        payload = response.json
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["synced"])
        self.assertEqual(payload["message"], "规则已保存并生效")
        self.assertGreaterEqual(elapsed, 0.1)
        self.assertLess(elapsed, 2.5)
        state = payload["state"]
        self.assert_state_shape(state)
        self.assertTrue(state["enabled"])
        normalized = core.normalize_config(config_obj, require_enabled=True)
        self.assertEqual(state["rules"], normalized["rules"])
        self.assertEqual(self.config_path().read_bytes(), expected_bytes)
        self.assertEqual(state["server_time"], "2026-12-27 22:45:00")
        self.assertEqual(state["executor"]["last_result"], "ok")
        self.assertEqual(state["executor"]["last_tick"], "2026-12-27 22:45:00")
        self.assertTrue(state["executor"]["healthy"])
        # Next times are recomputed against the fresh config + holiday cache.
        calendar = self.make_holiday_store().load_calendar()
        events = core.next_events(normalized, calendar, self.now)
        self.assertEqual(state["next_on"], core.format_local(events["next_on"]))
        self.assertEqual(state["next_off"], core.format_local(events["next_off"]))

    def test_sync_timeout_returns_synced_false_but_saves(self):
        self.install_executor()
        config_obj = make_config(make_rule(action="OFF", hour="02", minute="10"), enabled=True)
        expected_bytes, _expected_sha = config_payload(config_obj)
        self.start_server(sync_timeout=0.25)
        started = time.monotonic()
        response = self.post_scheduler(config_obj)
        elapsed = time.monotonic() - started
        self.assertEqual(response.status, 200, response.text[:300])
        payload = response.json
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["synced"])
        self.assertEqual(payload["message"], "规则已保存，等待执行器同步")
        self.assert_state_shape(payload["state"])
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self.config_path().read_bytes(), expected_bytes)

    def test_sync_accepts_same_second_and_rejects_earlier_tick(self):
        config_obj = make_config(make_rule(hour="02", minute="10"), enabled=True)
        expected_bytes, expected_sha = config_payload(config_obj)
        self.start_server(sync_timeout=0.2)
        # Tick exactly at the save second (and sha already matching) -> synced.
        self.install_executor(
            config_sha256=expected_sha,
            last_tick=core.format_local(self.now),
            last_result="ok",
        )
        response = self.post_scheduler(config_obj)
        self.assertEqual(response.status, 200, response.text[:300])
        self.assertTrue(response.json["synced"])
        self.assertEqual(response.json["message"], "规则已保存并生效")

        # Tick one second before the save second -> must wait and time out,
        # even though configSha256 already matches.
        other = make_config(make_rule(hour="02", minute="11"), enabled=True)
        expected_bytes2, expected_sha2 = config_payload(other)
        self.install_executor(
            config_sha256=expected_sha2,
            last_tick=core.format_local(self.now - timedelta(seconds=1)),
            last_result="ok",
        )
        response = self.post_scheduler(other)
        self.assertEqual(response.status, 200, response.text[:300])
        self.assertFalse(response.json["synced"])
        self.assertEqual(self.config_path().read_bytes(), expected_bytes2)

    def test_sync_requires_last_result_ok(self):
        self.install_executor()
        config_obj = make_config(make_rule(hour="02", minute="12"), enabled=True)
        _bytes, expected_sha = config_payload(config_obj)
        self.start_server(sync_timeout=0.25)

        def fake_executor_fails():
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                try:
                    current = self.config_path().read_bytes()
                except OSError:
                    current = b""
                if hashlib.sha256(current).hexdigest() == expected_sha:
                    break
                time.sleep(0.01)
            else:
                return
            self.write_status(
                config_sha256=expected_sha,
                last_result="error",
                last_tick=core.format_local(self.now),
                message="执行器处理失败",
            )

        thread = threading.Thread(target=fake_executor_fails, daemon=True)
        thread.start()
        try:
            response = self.post_scheduler(config_obj)
        finally:
            thread.join(timeout=3)
        self.assertEqual(response.status, 200, response.text[:400])
        payload = response.json
        self.assertFalse(payload["synced"])
        self.assertEqual(payload["message"], "规则已保存，等待执行器同步")
        self.assertEqual(payload["state"]["executor"]["last_result"], "error")
        self.assertFalse(payload["state"]["executor"]["healthy"])
        self.assertEqual(payload["state"]["executor"]["message"], "执行器处理失败")

    def test_healthy_executor_allows_healing_corrupt_config(self):
        self.write_config_raw("{broken")
        config_obj = make_config(make_rule(action="OFF", hour="03", minute="05"), enabled=True)
        _bytes, expected_sha = config_payload(config_obj)
        self.install_executor(
            config_sha256=expected_sha,
            last_tick=core.format_local(self.now),
            last_result="ok",
        )
        self.start_server(sync_timeout=0.2)
        response = self.post_scheduler(config_obj)
        self.assertEqual(response.status, 200, response.text[:400])
        payload = response.json
        self.assertTrue(payload["synced"])
        self.assertTrue(payload["state"]["enabled"])
        self.assertEqual(payload["state"]["rules"][0]["hour"], "03")
        self.assertEqual(self.read_saved_config()["rules"][0]["minute"], "05")

    def test_disabled_save_can_heal_corrupt_config_without_executor(self):
        self.write_config_raw("{broken")
        self.start_server(sync_timeout=0.2)
        config_obj = make_config(make_rule(), enabled=False)
        response = self.post_scheduler(config_obj)
        self.assertEqual(response.status, 200, response.text[:400])
        self.assertTrue(response.json["synced"])
        self.assertFalse(response.json["state"]["enabled"])
        self.assertEqual(self.read_saved_config(), core.normalize_config(config_obj, require_enabled=True))

    def test_corrupt_current_config_with_409_returns_500_without_writing(self):
        self.write_config_raw("{broken")
        self.start_server()
        before = self.config_path().read_bytes()
        response = self.post_scheduler(make_config(make_rule(), enabled=True))
        self.assert_json_error(response, 500, "config_invalid")
        self.assertEqual(self.config_path().read_bytes(), before)

    def test_atomic_write_failure_returns_500_json(self):
        self.config_path().mkdir()  # makes os.replace(temp, target) fail
        self.start_server()
        response = self.post_scheduler(
            make_config(make_rule(), enabled=False)
        )
        payload = self.assert_json_error(response, 500, "save_failed")
        self.assertEqual(set(payload.keys()), {"status", "error", "message"})
        for marker in ("Traceback", "PermissionError", "IsADirectoryError", "Errno"):
            self.assertNotIn(marker, response.text)
        leftovers = list(self.var_dir.glob(".setscheduler-*.tmp"))
        self.assertEqual(leftovers, [])

    def test_save_is_atomic_canonical_and_leaves_no_temp_files(self):
        self.start_server()
        config_obj = {
            "enabled": False,
            "rules": [make_rule(days=("7", "1"), action="on", hour=7, minute=5, skip=True)],
        }
        response = self.post_scheduler(config_obj)
        self.assertEqual(response.status, 200, response.text[:300])
        normalized = core.normalize_config(config_obj, require_enabled=True)
        self.assertEqual(self.read_saved_config(), normalized)
        self.assertEqual(
            self.config_path().read_bytes(),
            core.canonical_json_bytes(normalized) + b"\n",
        )
        self.assertEqual(list(self.var_dir.glob(".setscheduler-*.tmp")), [])
        trigger = self.var_dir / ".autopower-sync" / "trigger"
        self.assertTrue(trigger.is_file())
        self.assertTrue(trigger.read_text(encoding="utf-8").strip())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.config_path().stat().st_mode), 0o644)

    def test_prefixed_scheduler_post_works(self):
        self.start_server()
        response = self.request(
            "POST",
            "/app/AutoPower/api/scheduler",
            body=make_config(enabled=False),
        )
        self.assertEqual(response.status, 200, response.text[:300])
        self.assertTrue(response.json["synced"])
        self.assertFalse(self.read_saved_config()["enabled"])


class StaticAndErrorTests(ServerTestBase):
    def setUp(self):
        super().setUp()
        self.start_server()

    def test_static_files_are_served(self):
        cases = (
            ("/", "text/html", "AutoPower index"),
            ("/index.html", "text/html", "AutoPower index"),
            ("/styles.css", "text/css", "color: #123456"),
            ("/app.js", "javascript", "console.log('autopower')"),
            ("/sub/note.txt", "text/plain", "nested static note"),
        )
        for path, expected_type, expected_body in cases:
            with self.subTest(path=path):
                response = self.request("GET", path, auth=False)
                self.assertEqual(response.status, 200, response.text[:200])
                self.assertIn(expected_type, response.headers.get("content-type", ""))
                self.assertIn(expected_body, response.text)
                self.assertEqual(
                    int(response.headers["content-length"]), len(response.body)
                )
                self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")

    def test_query_string_is_ignored_for_static(self):
        response = self.request("GET", "/styles.css?v=123", auth=False)
        self.assertEqual(response.status, 200)
        self.assertIn("color: #123456", response.text)

    def test_head_requests(self):
        response = self.request("HEAD", "/styles.css", auth=False)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"")
        expected_size = (self.web_dir / "styles.css").stat().st_size
        self.assertEqual(int(response.headers["content-length"]), expected_size)
        # HEAD is not GET, so the API state endpoint rejects it with 405.
        response = self.request("HEAD", "/api/state")
        self.assertEqual(response.status, 405)
        self.assertEqual(response.headers.get("allow"), "GET")
        self.assertEqual(response.body, b"")

    def test_static_methods_not_allowed(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            with self.subTest(method=method):
                response = self.request(method, "/", auth=False)
                self.assert_json_error(response, 405, "method_not_allowed")
                self.assertEqual(response.headers.get("allow"), "GET, HEAD")

    def test_gateway_prefix_static_and_redirect(self):
        for path in (
            "/app/AutoPower/",
            "/app/AutoPower/index.html",
            "/app/AutoPower/styles.css",
            "/app/AutoPower/app.js",
            "/app/AutoPower/sub/note.txt",
        ):
            with self.subTest(path=path):
                response = self.request("GET", path, auth=False)
                self.assertEqual(response.status, 200, response.text[:200])
        response = self.request("GET", "/app/AutoPower", auth=False)
        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers.get("location"), "/app/AutoPower/")
        response = self.request("GET", "/app/AutoPower?x=1", auth=False)
        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers.get("location"), "/app/AutoPower/?x=1")
        # A sibling path with the same textual prefix must not be rewritten.
        response = self.request("GET", "/app/AutoPowerX/api/state", auth=False)
        self.assertEqual(response.status, 404)

    def test_static_traversal_and_escape_attempts_are_rejected(self):
        attacks = [
            "/../secret.txt",
            "/%2e%2e/secret.txt",
            "/..%2fsecret.txt",
            "/%2e%2e%2fsecret.txt",
            "/sub/../../secret.txt",
            "/sub/%2e%2e/%2e%2e/secret.txt",
            "/..%5csecret.txt",
            "/%2e%2e%5csecret.txt",
            "/app/AutoPower/../secret.txt",
            "/app/AutoPower/%2e%2e/secret.txt",
            "/app/AutoPower/..%2fsecret.txt",
            "/secret.txt%00.html",
            "/styles.css/",
            "/sub",
            "/missing.file",
            "//../secret.txt",
            "/./styles.css",
            "/%2fetc/passwd",
            "/C:/Windows/win.ini",
            "/styles.css::$DATA",
        ]
        for path in attacks:
            with self.subTest(path=path):
                response = self.raw_http("GET", path, admin=False)
                self.assertIn(response.status, (400, 403, 404), f"{path}: {response.status}")
                self.assertNotIn(self.secret_text, response.text)
                self.assertNotIn("root:x:", response.text)
                self.assertEqual(response.headers.get("content-type", "").split(";")[0], "application/json")

    def test_leading_double_slash_cannot_escape_web_root(self):
        # Python's http.server collapses a leading "//" to "/" before handlers
        # see it (gh-87389).  Serving the in-root file or rejecting are both
        # safe; what matters is that nothing outside web_dir is exposed.
        response = self.raw_http("GET", "//styles.css", admin=False)
        self.assertIn(response.status, (200, 404))
        self.assertNotIn(self.secret_text, response.text)
        if response.status == 200:
            self.assertIn("color: #123456", response.text)
        response = self.raw_http("GET", "//../secret.txt", admin=False)
        self.assertEqual(response.status, 404)
        self.assertNotIn(self.secret_text, response.text)

    def test_symlink_escape_is_rejected_and_internal_symlink_is_served(self):
        outside_link = self.web_dir / "escape.txt"
        try:
            os.symlink(self.secret_path, outside_link)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境无法创建符号链接")
        response = self.request("GET", "/escape.txt", auth=False)
        self.assertEqual(response.status, 404)
        self.assertNotIn(self.secret_text, response.text)
        self.assert_json_error(response, 404, "not_found")

        inside_link = self.web_dir / "inside.css"
        try:
            os.symlink(self.web_dir / "styles.css", inside_link)
        except (OSError, NotImplementedError):
            return
        response = self.request("GET", "/inside.css", auth=False)
        self.assertEqual(response.status, 200)
        self.assertIn("color: #123456", response.text)

    def test_static_errors_are_json(self):
        response = self.request("GET", "/definitely-missing", auth=False)
        payload = self.assert_json_error(response, 404, "not_found")
        self.assertEqual(set(payload.keys()), {"status", "error", "message"})
        self.assertNotIn("Traceback", response.text)

    def test_internal_exception_is_not_leaked(self):
        original_get_state = self.server.app.get_state
        self.server.app.get_state = mock.Mock(
            side_effect=RuntimeError("SECRET-LEAK-MARKER")
        )
        response = self.request("GET", "/api/state")
        payload = self.assert_json_error(response, 500, "internal_error")
        self.assertEqual(set(payload.keys()), {"status", "error", "message"})
        self.assertNotIn("SECRET-LEAK-MARKER", response.text)
        self.assertNotIn("RuntimeError", response.text)
        # The server must remain usable after the error.
        self.server.app.get_state = original_get_state
        _response, state = self.get_state()
        self.assert_state_shape(state)

    def test_internal_exception_in_save_is_not_leaked(self):
        self.server.app.save_scheduler = mock.Mock(
            side_effect=RuntimeError("SECRET-SAVE-MARKER")
        )
        response = self.post_scheduler(make_config(enabled=False))
        payload = self.assert_json_error(response, 500, "internal_error")
        self.assertEqual(set(payload.keys()), {"status", "error", "message"})
        self.assertNotIn("SECRET-SAVE-MARKER", response.text)
        self.assertFalse(self.config_path().exists())

    def test_static_read_exception_does_not_leak(self):
        self.server.app.read_static = mock.Mock(
            side_effect=RuntimeError("SECRET-STATIC-MARKER")
        )
        response = self.request("GET", "/styles.css", auth=False)
        payload = self.assert_json_error(response, 500, "internal_error")
        self.assertNotIn("SECRET-STATIC-MARKER", response.text)


class TransportAndLifecycleTests(ServerTestBase):
    def test_keep_alive_connection_serves_multiple_requests(self):
        self.start_server()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", "/api/state", headers=ADMIN_HEADERS)
            first = connection.getresponse()
            first_body = first.read()
            self.assertEqual(first.status, 200)
            self.assert_state_shape(json.loads(first_body.decode("utf-8")))

            body = json.dumps(make_config(enabled=False)).encode("utf-8")
            headers = dict(ADMIN_HEADERS)
            headers["Content-Type"] = "application/json"
            connection.request("POST", "/api/scheduler", body=body, headers=headers)
            second = connection.getresponse()
            second_body = second.read()
            self.assertEqual(second.status, 200, second_body[:300])
            self.assertTrue(json.loads(second_body.decode("utf-8"))["synced"])

            connection.request("GET", "/api/state", headers=ADMIN_HEADERS)
            third = connection.getresponse()
            third_body = third.read()
            self.assertEqual(third.status, 200)
            self.assertEqual(json.loads(third_body.decode("utf-8"))["rules"], [])
        finally:
            connection.close()

    def test_connection_probe_and_empty_connections_do_not_break_server(self):
        self.start_server()
        # Readiness probe: connect and immediately close without sending bytes.
        for _ in range(5):
            probe = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            probe.close()
        # Partial request then close.
        for partial in (b"", b"GET / HT", b"\r\n\r\n"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
                if partial:
                    sock.sendall(partial)
        time.sleep(0.05)
        response, state = self.get_state()
        self.assertEqual(response.status, 200)
        self.assert_state_shape(state)

    def test_malformed_http_requests_get_json_errors(self):
        self.start_server()
        cases = (
            (b"NOT-HTTP\r\n\r\n", 400),
            (b"GET /api/state HTTP/9.9\r\nHost: localhost\r\n\r\n", 505),
        )
        for raw, expected_status in cases:
            with self.subTest(raw=raw[:20]):
                response = self.raw_request(raw)
                self.assertEqual(response.status, expected_status)
                self.assertEqual(
                    response.headers.get("content-type", "").split(";")[0],
                    "application/json",
                )
                payload = response.json
                self.assertEqual(payload.get("status"), "error")
                self.assertTrue(payload.get("message"))
                self.assertNotIn("Traceback", response.text)

    def test_graceful_shutdown_stops_serving(self):
        config = self.make_server_config(sync_timeout=0.1)
        store = FakeHolidayStore(self.var_dir)
        server = server_mod.create_server(
            config,
            host="127.0.0.1",
            port=0,
            holiday_store=store,
            now_fn=lambda: self.now,
            log=QUIET_LOGGER,
        )
        server.app.start()
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        port = server.server_address[1]
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/state", headers=ADMIN_HEADERS)
            response = conn.getresponse()
            response.read()
            conn.close()
            self.assertEqual(response.status, 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            server.app.stop()
        self.assertFalse(thread.is_alive())
        self.assertTrue(store.started)
        self.assertTrue(store.stopped)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()

    def test_unix_socket_unavailable_error_on_unsupported_platforms(self):
        if UNIX_SOCKETS_AVAILABLE:
            self.skipTest("本平台支持 AF_UNIX，见 Unix socket 测试")
        with self.assertRaises(OSError) as ctx:
            server_mod.create_server(
                self.make_server_config(),
                socket_path=str(self.root / "app.sock"),
                holiday_store=self.make_holiday_store(),
                now_fn=lambda: self.now,
                log=QUIET_LOGGER,
            )
        self.assertIn("Unix", str(ctx.exception))
        self.assertFalse((self.root / "app.sock").exists())

    @unittest.skipUnless(UNIX_SOCKETS_AVAILABLE, "当前平台不支持 Unix domain socket")
    def test_unix_socket_server_roundtrip_and_cleanup(self):
        socket_path = self.root / "app.sock"
        config = self.make_server_config(sync_timeout=0.1)
        store = self.make_holiday_store()
        # Even with a maximally permissive umask the socket must be owner-only:
        # the API trusts gateway headers, so other local users must not connect.
        previous_umask = os.umask(0)
        try:
            server = server_mod.create_server(
                config,
                socket_path=str(socket_path),
                holiday_store=store,
                now_fn=lambda: self.now,
                log=QUIET_LOGGER,
            )
        finally:
            os.umask(previous_umask)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            self.assertTrue(socket_path.exists())
            self.assertTrue(stat.S_ISSOCK(os.lstat(socket_path).st_mode))
            self.assertEqual(stat.S_IMODE(os.lstat(socket_path).st_mode), 0o600)
            # Readiness probe: connect and close immediately.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(2)
            probe.connect(str(socket_path))
            probe.close()
            # Real HTTP request over the Unix socket.
            request_bytes = (
                "GET /app/AutoPower/api/state HTTP/1.1\r\n"
                "Host: localhost\r\n"
                "X-Trim-Userid: admin\r\n"
                "X-Trim-Isadmin: true\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(3)
                sock.connect(str(socket_path))
                sock.sendall(request_bytes)
                chunks = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            response = parse_raw_response(b"".join(chunks))
            self.assertEqual(response.status, 200, response.text[:300])
            self.assert_state_shape(response.json)
            # A second request still works after the empty probe connection.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(3)
                sock.connect(str(socket_path))
                sock.sendall(
                    "GET /styles.css HTTP/1.1\r\nHost: localhost\r\n"
                    "Connection: close\r\n\r\n".encode("latin-1")
                )
                data = b""
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            response = parse_raw_response(data)
            self.assertEqual(response.status, 200)
            self.assertIn("color: #123456", response.text)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(socket_path.exists())

    @unittest.skipUnless(UNIX_SOCKETS_AVAILABLE, "当前平台不支持 Unix domain socket")
    def test_unix_socket_stale_cleanup_and_refuses_non_socket_path(self):
        config = self.make_server_config(sync_timeout=0.1)
        # A stale socket file (bound then closed without unlink) is cleaned up.
        stale_path = self.root / "stale.sock"
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(stale_path))
        stale.close()
        self.assertTrue(stale_path.exists())
        previous_umask = os.umask(0)
        try:
            server = server_mod.create_server(
                config,
                socket_path=str(stale_path),
                holiday_store=self.make_holiday_store(),
                now_fn=lambda: self.now,
                log=QUIET_LOGGER,
            )
        finally:
            os.umask(previous_umask)
        try:
            self.assertTrue(stat.S_ISSOCK(os.lstat(stale_path).st_mode))
            self.assertEqual(stat.S_IMODE(os.lstat(stale_path).st_mode), 0o600)
        finally:
            server.server_close()
        self.assertFalse(stale_path.exists())
        # A regular file at the socket path is never deleted or overwritten.
        regular = self.root / "not-a-socket"
        regular.write_text("keep me", encoding="utf-8")
        with self.assertRaises(OSError):
            server_mod.create_server(
                config,
                socket_path=str(regular),
                holiday_store=self.make_holiday_store(),
                now_fn=lambda: self.now,
                log=QUIET_LOGGER,
            )
        self.assertEqual(regular.read_text(encoding="utf-8"), "keep me")
        # An active listener at the path is reported as occupied.
        active_path = self.root / "active.sock"
        active = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        active.bind(str(active_path))
        active.listen(1)
        try:
            with self.assertRaises(OSError) as ctx:
                server_mod.create_server(
                    config,
                    socket_path=str(active_path),
                    holiday_store=self.make_holiday_store(),
                    now_fn=lambda: self.now,
                    log=QUIET_LOGGER,
                )
            self.assertIn("占用", str(ctx.exception))
            self.assertTrue(active_path.exists())
        finally:
            active.close()
            try:
                active_path.unlink()
            except OSError:
                pass

    def test_cli_parser_defaults_and_validation(self):
        parser = server_mod.build_arg_parser()
        args = parser.parse_args(
            [
                "--socket",
                "/tmp/autopower.sock",
                "--app-dir",
                "/tmp/app",
                "--var-dir",
                "/tmp/var",
                "--web-dir",
                "/tmp/www",
            ]
        )
        self.assertEqual(args.socket_path, "/tmp/autopower.sock")
        self.assertEqual(args.sync_timeout, 4.0)
        self.assertEqual(args.executor_lib_dir, "/usr/local/lib/autopower")
        self.assertEqual(args.executor_status_dir, "/var/lib/autopower")
        self.assertEqual(args.systemd_dir, "/etc/systemd/system")

        invalid_arg_sets = [
            ["--var-dir", str(self.var_dir)],  # neither socket nor host/port
            ["--socket", "/tmp/a.sock", "--host", "127.0.0.1", "--port", "1", "--var-dir", str(self.var_dir)],
            ["--socket", "/tmp/a.sock", "--port", "1", "--var-dir", str(self.var_dir)],
            ["--host", "0.0.0.0", "--port", "8000", "--var-dir", str(self.var_dir)],
            ["--host", "example.com", "--port", "8000", "--var-dir", str(self.var_dir)],
            ["--host", "127.0.0.1", "--var-dir", str(self.var_dir)],
            ["--host", "127.0.0.1", "--port", "70000", "--var-dir", str(self.var_dir)],
            ["--host", "127.0.0.1", "--port", "8000", "--sync-timeout", "-1", "--var-dir", str(self.var_dir)],
            ["--host", "127.0.0.1", "--port", "8000", "--sync-timeout", "nan", "--var-dir", str(self.var_dir)],
        ]
        for argv in invalid_arg_sets:
            with self.subTest(argv=argv):
                with mock.patch.object(server_mod, "_configure_logging"):
                    with contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx:
                            server_mod.main(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_server_config_rejects_bad_timeout(self):
        for bad in (-1, float("nan"), float("inf"), "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server_mod.ServerConfig(
                        var_dir=self.var_dir, app_dir=self.app_dir, web_dir=self.web_dir, sync_timeout=bad
                    )

    def test_create_server_rejects_socket_and_tcp_combination(self):
        with self.assertRaises(ValueError):
            server_mod.create_server(
                self.make_server_config(),
                host="127.0.0.1",
                port=0,
                socket_path=str(self.root / "x.sock"),
                holiday_store=self.make_holiday_store(),
                now_fn=lambda: self.now,
                log=QUIET_LOGGER,
            )

    def test_main_signal_graceful_shutdown(self):
        # Reserve a free port, then let main() bind it after we release it.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        FakeHolidayStore.instances.clear()
        argv = [
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--app-dir",
            str(self.app_dir),
            "--var-dir",
            str(self.var_dir),
            "--web-dir",
            str(self.web_dir),
            "--executor-lib-dir",
            str(self.lib_dir),
            "--executor-status-dir",
            str(self.status_dir),
            "--systemd-dir",
            str(self.systemd_dir),
            "--sync-timeout",
            "0.1",
        ]
        started = threading.Event()
        error = []

        def stopper():
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        started.set()
                        break
                except OSError:
                    time.sleep(0.02)
            if not started.is_set():
                error.append("server did not start")
                return
            time.sleep(0.15)
            try:
                signal.raise_signal(signal.SIGTERM)
            except Exception as exc:  # pragma: no cover - platform dependent
                error.append(repr(exc))

        timer = threading.Thread(target=stopper, daemon=True)
        timer.start()
        try:
            with mock.patch.object(server_mod, "HolidayStore", FakeHolidayStore):
                with mock.patch.object(server_mod, "_configure_logging"):
                    rc = server_mod.main(argv)
        finally:
            timer.join(timeout=10)
        self.assertEqual(error, [])
        self.assertEqual(rc, 0)
        self.assertTrue(FakeHolidayStore.instances)
        store = FakeHolidayStore.instances[-1]
        self.assertTrue(store.started)
        self.assertTrue(store.stopped)
        # Port is released after shutdown.
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        rebind = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        rebind.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            rebind.bind(("127.0.0.1", port))
        finally:
            rebind.close()

    def test_main_returns_nonzero_when_port_is_occupied(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                with mock.patch.object(server_mod, "HolidayStore", FakeHolidayStore):
                    with mock.patch.object(server_mod, "_configure_logging"):
                        rc = server_mod.main(
                            [
                                "--host",
                                "127.0.0.1",
                                "--port",
                                str(port),
                                "--var-dir",
                                str(self.var_dir),
                                "--web-dir",
                                str(self.web_dir),
                                "--executor-lib-dir",
                                str(self.lib_dir),
                                "--executor-status-dir",
                                str(self.status_dir),
                                "--systemd-dir",
                                str(self.systemd_dir),
                            ]
                        )
        finally:
            blocker.close()
        self.assertNotEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
