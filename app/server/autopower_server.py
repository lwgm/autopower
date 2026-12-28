"""HTTP gateway service for AutoPower 2.0.

The service runs as the unprivileged package user behind the fnOS unified
gateway.  It owns the scheduler configuration, serves the static frontend and
exposes two JSON endpoints:

* ``GET  /api/state``      -- complete UI state, including holiday and executor
                              health information.
* ``POST /api/scheduler``  -- strictly validated configuration writes with
                              executor gating and a bounded sync wait.

All writes go through the shared pure core (``autopower_core``) so the web
service and the root executor make identical scheduling decisions.  No root
operation is ever performed here.

The module can listen on a Unix domain socket (production) or on a loopback
TCP port (local development/tests).  ``--socket`` and ``--host/--port`` are
mutually exclusive on the command line.
"""

from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import http.server
import ipaddress
import json
import logging
import math
import mimetypes
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import socketserver
import stat
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

# When started with ``python3 -I`` the script directory is not on sys.path.
_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

import autopower_core as core  # noqa: E402
from autopower_holidays import HolidayStore  # noqa: E402

LOGGER_NAME = "autopower.server"
logger = logging.getLogger(LOGGER_NAME)

GATEWAY_PREFIX = "/app/AutoPower"
PRODUCTION_EXECUTOR_LIB_DIR = "/usr/local/lib/autopower"
DEFAULT_EXECUTOR_LIB_DIR = PRODUCTION_EXECUTOR_LIB_DIR
DEFAULT_EXECUTOR_STATUS_DIR = "/var/lib/autopower"
DEFAULT_SYSTEMD_DIR = "/etc/systemd/system"
DEFAULT_SYNC_TIMEOUT = 4.0
DEFAULT_APP_DIR = Path(__file__).resolve().parent.parent

MAX_BODY_BYTES = 64 * 1024
MAX_CONFIG_BYTES = 128 * 1024
MAX_STATUS_BYTES = 256 * 1024
MAX_VERSION_BYTES = 256
EXECUTOR_HEALTH_SECONDS = 180
CONFIG_CACHE_MAX_AGE_SECONDS = 1.0
SYNC_POLL_INTERVAL = 0.05
HANDLER_TIMEOUT_SECONDS = 15.0

LEGACY_UNIT_NAMES = ("autopoweron.service", "autopoweroff.service")
STATUS_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_CONTENT_LENGTH_RE = re.compile(r"^[0-9]+$")


class ConfigError(RuntimeError):
    """The persisted scheduler configuration is unreadable or invalid."""


class StaticNotFound(Exception):
    """A static request does not map to a regular file inside the web root."""


class FileReadError(Exception):
    """Internal helper error carrying a machine-readable reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _error_payload(code: str, message: str) -> dict:
    return {"status": "error", "error": code, "message": message}


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"非标准 JSON 常量：{value}")


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _absolute_path(value: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(os.path.expanduser(os.fspath(value))))


def _is_loopback_host(host: str) -> bool:
    text = host.strip()
    if not text:
        return False
    if text.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and address.is_loopback


def _path_present(path: Path) -> bool:
    """Return True when a path exists; err on the side of True on EACCES."""

    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _read_regular_file(path: Path, max_bytes: int) -> bytes:
    """Read a regular file without following it into a FIFO/device.

    Raises ``FileReadError`` with reasons ``missing``, ``not_regular``,
    ``too_large`` or ``unreadable``.
    """

    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise FileReadError("missing") from exc
    except OSError as exc:
        raise FileReadError("unreadable") from exc
    if not stat.S_ISREG(st.st_mode):
        raise FileReadError("not_regular")
    if st.st_size > max_bytes:
        raise FileReadError("too_large")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise FileReadError("missing") from exc
    except OSError as exc:
        raise FileReadError("unreadable") from exc

    chunks: list[bytes] = []
    try:
        st_opened = os.fstat(fd)
        if not stat.S_ISREG(st_opened.st_mode):
            raise FileReadError("not_regular")
        if st_opened.st_size > max_bytes:
            raise FileReadError("too_large")
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except FileReadError:
        raise
    except OSError as exc:
        raise FileReadError("unreadable") from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise FileReadError("too_large")
    return data


def _parse_status_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), STATUS_TIME_FORMAT)
    except ValueError:
        return None


def _guess_mime(filename: str) -> str:
    extension = os.path.splitext(filename)[1].lower()
    overrides = {
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".ico": "image/x-icon",
    }
    if extension in overrides:
        return overrides[extension]
    guessed, _encoding = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


_HTTP_ERROR_INFO: dict[int, tuple[str, str]] = {
    400: ("bad_request", "请求格式无效"),
    401: ("unauthorized", "未认证"),
    403: ("forbidden", "无权限访问"),
    404: ("not_found", "资源不存在"),
    405: ("method_not_allowed", "不支持的请求方法"),
    408: ("request_timeout", "请求超时"),
    411: ("length_required", "缺少 Content-Length"),
    413: ("payload_too_large", "请求体过大"),
    414: ("uri_too_long", "请求路径过长"),
    417: ("expectation_failed", "不支持的 Expect 请求头"),
    431: ("headers_too_large", "请求头过大"),
    500: ("internal_error", "服务器内部错误"),
    501: ("not_implemented", "不支持的方法或功能"),
    505: ("http_version_not_supported", "不支持的 HTTP 版本"),
}


@dataclass
class ServerConfig:
    """Resolved runtime configuration for the web service."""

    var_dir: Path
    app_dir: Path | None = None
    web_dir: Path | None = None
    executor_lib_dir: Path = field(
        default_factory=lambda: Path(DEFAULT_EXECUTOR_LIB_DIR)
    )
    executor_status_dir: Path = field(
        default_factory=lambda: Path(DEFAULT_EXECUTOR_STATUS_DIR)
    )
    systemd_dir: Path = field(default_factory=lambda: Path(DEFAULT_SYSTEMD_DIR))
    sync_timeout: float = DEFAULT_SYNC_TIMEOUT

    def __post_init__(self) -> None:
        self.var_dir = _absolute_path(self.var_dir)
        app_dir = self.app_dir if self.app_dir is not None else DEFAULT_APP_DIR
        self.app_dir = _absolute_path(app_dir)
        web_dir = (
            self.web_dir if self.web_dir is not None else self.app_dir / "www"
        )
        self.web_dir = _absolute_path(web_dir)
        self.executor_lib_dir = _absolute_path(self.executor_lib_dir)
        self.executor_status_dir = _absolute_path(self.executor_status_dir)
        self.systemd_dir = _absolute_path(self.systemd_dir)
        try:
            timeout = float(self.sync_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("sync_timeout 必须是数字") from exc
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("sync_timeout 必须是非负有限数字")
        self.sync_timeout = timeout


class AutoPowerApp:
    """Framework-independent application logic; testable without sockets."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        holiday_store: Any = None,
        now_fn: Any = None,
        log: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.now_fn = now_fn or (lambda: datetime.now().replace(microsecond=0))
        self.log = log or logger
        if holiday_store is None:
            holiday_store = HolidayStore(config.var_dir)
        self.holiday_store = holiday_store
        self._config_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._config_cache_sig: tuple | None = None
        self._config_cache: dict | None = None
        self._config_cache_at: float | None = None
        self.deploy_command = self._build_deploy_command()
        self.uninstall_command = self._build_uninstall_command()

    # -- lifecycle -----------------------------------------------------

    def start(self) -> None:
        starter = getattr(self.holiday_store, "start", None)
        if callable(starter):
            starter()

    def stop(self) -> None:
        stopper = getattr(self.holiday_store, "stop", None)
        if callable(stopper):
            stopper()

    # -- commands shown to the administrator ---------------------------

    def _build_deploy_command(self) -> str:
        # The deployment command always targets the production executor
        # location; --executor-lib-dir only overrides health probes for
        # tests/development.
        lib = PRODUCTION_EXECUTOR_LIB_DIR
        core_path = self.config.app_dir / "server" / "autopower_core.py"
        executor_path = self.config.app_dir / "server" / "autopower_executor.py"
        return (
            f"sudo /usr/bin/install -d -m 0755 {shlex.quote(lib)} && "
            f"sudo /usr/bin/install -m 0644 {shlex.quote(str(core_path))} "
            f"{shlex.quote(str(executor_path))} {shlex.quote(lib)}/ && "
            f"sudo /usr/bin/python3 -I "
            f"{shlex.quote(lib + '/autopower_executor.py')} install "
            # The root installer rejects symlinked paths; the app may see
            # TRIM_PKGVAR through the stable /var/apps/.../var symlink.
            f"--var-dir {shlex.quote(os.path.realpath(self.config.var_dir))}"
        )

    def _build_uninstall_command(self) -> str:
        lib = PRODUCTION_EXECUTOR_LIB_DIR
        return (
            "sudo /usr/bin/python3 -I "
            f"{shlex.quote(lib + '/autopower_executor.py')} uninstall"
        )

    # -- time helpers --------------------------------------------------

    def _coerce_now(self, now: datetime | None = None) -> datetime:
        value = self.now_fn() if now is None else now
        if not isinstance(value, datetime):
            raise TypeError("now 必须是本地 naive datetime")
        return value.replace(microsecond=0)

    # -- scheduler configuration ---------------------------------------

    def _invalidate_config_cache(self) -> None:
        with self._config_lock:
            self._config_cache = None
            self._config_cache_sig = None
            self._config_cache_at = None

    def load_config(self) -> dict:
        """Load the persisted configuration using an mtime/size/inode cache.

        A missing file means the feature is disabled with no rules.  A corrupt
        file raises ``ConfigError`` and is never silently treated as empty.
        """

        path = self.config.var_dir / "setscheduler.json"
        with self._config_lock:
            try:
                st = os.stat(path)
            except (FileNotFoundError, NotADirectoryError):
                self._config_cache = None
                self._config_cache_sig = None
                self._config_cache_at = None
                return {"enabled": False, "rules": []}
            except OSError as exc:
                self._config_cache = None
                self._config_cache_sig = None
                self._config_cache_at = None
                raise ConfigError("无法读取配置文件") from exc

            if not stat.S_ISREG(st.st_mode):
                self._config_cache = None
                self._config_cache_sig = None
                self._config_cache_at = None
                raise ConfigError("配置文件不是普通文件")

            signature = (
                st.st_dev,
                st.st_ino,
                st.st_mtime_ns,
                st.st_ctime_ns,
                st.st_size,
            )
            cache_age = (
                time.monotonic() - self._config_cache_at
                if self._config_cache_at is not None
                else None
            )
            if (
                self._config_cache is not None
                and self._config_cache_sig == signature
                and cache_age is not None
                and cache_age <= CONFIG_CACHE_MAX_AGE_SECONDS
            ):
                return copy.deepcopy(self._config_cache)

            # Do not keep a cache entry while the file is being re-read.
            self._config_cache = None
            self._config_cache_sig = None
            self._config_cache_at = None
            try:
                raw_bytes = _read_regular_file(path, MAX_CONFIG_BYTES)
            except FileReadError as exc:
                raise ConfigError("无法读取配置文件") from exc
            try:
                document = json.loads(
                    raw_bytes.decode("utf-8-sig"),
                    parse_constant=_reject_json_constant,
                )
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise ConfigError("配置文件不是合法 JSON") from exc
            try:
                normalized = core.normalize_config(document, require_enabled=False)
            except core.ValidationError as exc:
                raise ConfigError("配置文件格式无效") from exc
            self._config_cache = normalized
            self._config_cache_sig = signature
            self._config_cache_at = time.monotonic()
            return copy.deepcopy(normalized)

    def _write_config_atomic(self, config: dict) -> tuple[bytes, str]:
        payload = core.canonical_json_bytes(config) + b"\n"
        var_dir = self.config.var_dir
        var_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".setscheduler-", suffix=".tmp", dir=str(var_dir)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_name, 0o644)
            os.replace(temp_name, var_dir / "setscheduler.json")
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        # Best-effort directory fsync so the rename is durable after power loss.
        try:
            dir_fd = os.open(str(var_dir), os.O_RDONLY)
        except OSError:
            dir_fd = -1
        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
        return payload, hashlib.sha256(payload).hexdigest()

    def _notify_executor(self) -> None:
        """Nudge the systemd path unit after an atomic config/holiday write.

        systemd PathChanged/PathModified does not reliably observe an existing
        file being replaced by rename; the Web service therefore appends to
        this dedicated file in place.  Failure is non-fatal: the executor will
        still pick the configuration up on the next minute tick.
        """

        sync_dir = self.config.var_dir / ".autopower-sync"
        path = sync_dir / "trigger"
        try:
            sync_dir.mkdir(mode=0o750, exist_ok=True)
            flags = (
                os.O_WRONLY
                | os.O_APPEND
                | os.O_CREAT
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(os.fspath(path), flags, 0o644)
            try:
                os.write(fd, f"{time.time():.6f}\n".encode("ascii"))
            finally:
                os.close(fd)
        except OSError as exc:
            self.log.warning("无法通知执行器立即同步（%s）；将在下一分钟同步", exc)

    # -- holiday integration -------------------------------------------

    def _load_calendar(self) -> Any:
        try:
            return self.holiday_store.load_calendar()
        except Exception:
            self.log.exception("读取节假日日历失败，按无节假日数据继续")
            return core.empty_calendar()

    def _holiday_state(self, config: dict, calendar: Any, now: datetime) -> dict:
        try:
            years = sorted({int(year) for year in calendar.years})
        except Exception:
            years = []
        updated_at = getattr(calendar, "updated_at", "") or None
        if not isinstance(updated_at, str):
            updated_at = None

        warning: str | None = None
        has_skip_rules = any(
            bool(rule.get("skipHolidays")) for rule in config.get("rules", [])
        )
        if has_skip_rules:
            today = now.date()
            # Strong warnings are only for years that actually intersect the
            # look-ahead window.  A next-year cache that is merely not published
            # yet must not raise an alarm during the whole current year; once
            # the window crosses into next year it is reported here.
            window_end = today + timedelta(days=max(0, core.LOOKAHEAD_DAYS - 1))
            window_years = sorted({today.year, window_end.year})
            cached_years = set(years)
            missing = [year for year in window_years if year not in cached_years]
            if missing:
                missing_text = "、".join(str(year) for year in missing)
                warning = (
                    f"节假日数据缺少 {missing_text} 年，"
                    "法定节假日跳过可能不生效"
                )
        return {"years": years, "updated_at": updated_at, "warning": warning}

    # -- executor health -----------------------------------------------

    def _read_version(self, path: Path) -> tuple[bool, str | None]:
        try:
            raw = _read_regular_file(path, MAX_VERSION_BYTES)
        except FileReadError:
            return False, None
        try:
            return True, raw.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            return False, None

    def _read_status(self) -> tuple[dict | None, str | None]:
        path = self.config.executor_status_dir / "status.json"
        try:
            raw = _read_regular_file(path, MAX_STATUS_BYTES)
        except FileReadError as exc:
            if exc.reason == "missing":
                return None, "missing"
            return None, "invalid"
        try:
            document = json.loads(
                raw.decode("utf-8-sig"),
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None, "invalid"
        if not isinstance(document, dict):
            return None, "invalid"
        return document, None

    def _executor_state(self, now: datetime) -> dict:
        expected = core.EXECUTOR_VERSION
        installed, version = self._read_version(
            self.config.executor_lib_dir / "VERSION"
        )
        legacy_units = any(
            _path_present(self.config.systemd_dir / name)
            for name in LEGACY_UNIT_NAMES
        )
        status_obj, status_failure = self._read_status()

        status_version: str | None = None
        status_message = ""
        last_tick: str | None = None
        last_result: str | None = None
        status_warnings: list[str] = []
        status_var_dir: str | None = None
        if status_obj is not None:
            value = status_obj.get("version")
            status_version = value if isinstance(value, str) else None
            value = status_obj.get("lastTickAt")
            last_tick = value if isinstance(value, str) else None
            value = status_obj.get("lastResult")
            last_result = value if isinstance(value, str) else None
            value = status_obj.get("message")
            status_message = value if isinstance(value, str) else ""
            value = status_obj.get("warnings")
            if isinstance(value, list):
                status_warnings = [
                    item for item in value if isinstance(item, str)
                ]
            value = status_obj.get("varDir")
            status_var_dir = value.strip() if isinstance(value, str) else None

        reasons: list[str] = []
        var_dir_mismatch = False
        if not installed:
            reasons.append("执行器未安装或 VERSION 文件不可读")
        elif version != expected:
            reasons.append(
                f"执行器版本为 {_shorten(version or '空', 40)}，需要 {expected}"
            )
        if legacy_units:
            reasons.append(
                "检测到旧版 autopoweron.service/autopoweroff.service 单元，"
                "需要重新部署执行器"
            )
        if status_failure == "missing":
            reasons.append("执行器状态文件不存在，执行器可能尚未部署或未运行")
        elif status_failure == "invalid":
            reasons.append("执行器状态文件无法读取或格式无效")
        elif status_obj is not None:
            if status_version != expected:
                reasons.append(
                    "执行器状态版本为 "
                    f"{_shorten(status_version or '空', 40)}，需要 {expected}"
                )
            if last_result != "ok":
                reasons.append(
                    f"执行器最近一次运行结果为 {_shorten(last_result or '空', 40)}"
                )
            tick_dt = _parse_status_time(last_tick)
            if tick_dt is None:
                reasons.append("执行器最近运行时间缺失或格式无效")
            elif abs((now - tick_dt).total_seconds()) > EXECUTOR_HEALTH_SECONDS:
                reasons.append("执行器最近运行时间已超过 180 秒未更新或时间异常")
            if status_var_dir:
                expected_var = os.path.normcase(os.path.realpath(self.config.var_dir))
                if os.path.normcase(os.path.realpath(status_var_dir)) != expected_var:
                    var_dir_mismatch = True
                    reasons.append(
                        "执行器监控的数据目录与当前应用不一致，需要重新部署执行器"
                    )

        healthy = not reasons
        status_version_mismatch = (
            status_version is not None and status_version != expected
        )
        update_required = bool(
            installed
            and (
                version != expected
                or status_version_mismatch
                or legacy_units
                or var_dir_mismatch
            )
        )
        if status_failure in ("missing", "invalid"):
            message = "；".join(reasons)
        elif status_message:
            # Mirror the executor's own diagnostic message when it provided one.
            message = status_message
        elif not healthy:
            message = "；".join(reasons)
        else:
            message = ""
        message = _shorten(message, 1000)

        return {
            "installed": installed,
            "healthy": healthy,
            "version": version,
            "expected_version": expected,
            "update_required": update_required,
            "legacy_units": legacy_units,
            "last_tick": last_tick,
            "last_result": last_result,
            "message": message,
            "warnings": status_warnings,
            "deploy_command": self.deploy_command,
            "uninstall_command": self.uninstall_command,
        }

    def _wait_for_executor(
        self,
        expected_sha: str,
        saved_at: datetime,
        timeout: float,
    ) -> bool:
        """Poll status.json until the executor confirms the new configuration."""

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            status_obj, failure = self._read_status()
            if status_obj is not None and failure is None:
                config_sha = status_obj.get("configSha256")
                last_result = status_obj.get("lastResult")
                tick_dt = _parse_status_time(status_obj.get("lastTickAt"))
                if (
                    isinstance(config_sha, str)
                    and config_sha == expected_sha
                    and last_result == "ok"
                    and tick_dt is not None
                    and tick_dt >= saved_at
                ):
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(SYNC_POLL_INTERVAL, remaining))

    # -- state and writes ----------------------------------------------

    def _build_state(self, now: datetime | None = None) -> dict:
        current = self._coerce_now(now)
        config = self.load_config()
        calendar = self._load_calendar()
        try:
            events = core.next_events(config, calendar, current)
        except Exception:
            # If a misbehaving/stale holiday cache breaks planning, fall back to
            # fail-open (no holiday exclusions) rather than taking the API down.
            self.log.exception("计算下次开关机时间失败，按无节假日数据重试")
            calendar = core.empty_calendar()
            events = core.next_events(config, calendar, current)
        holiday = self._holiday_state(config, calendar, current)
        executor = self._executor_state(current)
        try:
            last_on = core.format_local(core.get_last_boot_time())
        except Exception:
            self.log.exception("读取上次开机时间失败")
            last_on = None
        return {
            "enabled": config["enabled"],
            "rules": copy.deepcopy(config["rules"]),
            "next_on": core.format_local(events["next_on"]),
            "next_off": core.format_local(events["next_off"]),
            "last_on": last_on,
            "holiday": holiday,
            "executor": executor,
            "server_time": core.format_local(current),
        }

    def get_state(self) -> tuple[int, dict]:
        try:
            return 200, self._build_state()
        except ConfigError as exc:
            self.log.warning("读取配置失败：%s", exc)
            return 500, _error_payload(
                "config_invalid",
                "配置文件损坏或格式无效，请修复后重试",
            )
        except Exception:
            self.log.exception("生成状态失败")
            return 500, _error_payload("internal_error", "服务器内部错误")

    def _executor_not_ready_message(self, executor: dict) -> str:
        message = "执行器未就绪或需要更新，无法启用自动开关机"
        detail = executor.get("message") or ""
        if detail:
            message += f"：{_shorten(detail, 200)}"
        command = executor.get("deploy_command") or ""
        return (
            message
            + "。请以 root 身份运行以下部署命令后重试："
            + command
        )

    def save_scheduler(self, raw: Any) -> tuple[int, dict]:
        try:
            normalized = core.normalize_config(raw, require_enabled=True)
        except core.ValidationError as exc:
            return 400, _error_payload("invalid_config", f"配置无效：{exc}")
        except (ValueError, TypeError):
            return 400, _error_payload("invalid_config", "配置无效")

        with self._write_lock:
            check_now = self._coerce_now()
            if normalized["enabled"]:
                executor = self._executor_state(check_now)
                if (
                    not executor["healthy"]
                    or executor["update_required"]
                    or executor["legacy_units"]
                ):
                    try:
                        state = self._build_state(check_now)
                    except ConfigError as exc:
                        self.log.warning("当前配置损坏，无法生成 409 状态：%s", exc)
                        return 500, _error_payload(
                            "config_invalid",
                            "当前配置文件损坏，无法生成状态；"
                            "可先保存为停用状态再修复",
                        )
                    return 409, {
                        "status": "error",
                        "error": "executor_not_ready",
                        "message": self._executor_not_ready_message(executor),
                        "state": state,
                    }

            saved_at = self._coerce_now()
            try:
                _payload, new_sha = self._write_config_atomic(normalized)
            except Exception:
                self.log.exception("保存配置文件失败")
                return 500, _error_payload(
                    "save_failed",
                    "保存配置失败，请检查数据目录权限后重试",
                )
            self._invalidate_config_cache()
            self._notify_executor()

            synced = True
            if normalized["enabled"]:
                synced = self._wait_for_executor(
                    new_sha, saved_at, self.config.sync_timeout
                )

            try:
                state = self._build_state()
            except Exception:
                self.log.exception("配置已保存，但读取最新状态失败")
                return 500, _error_payload(
                    "internal_error",
                    "规则已保存，但读取最新状态失败，请刷新页面重试",
                )

            if not normalized["enabled"]:
                message = "规则已保存"
            elif synced:
                message = "规则已保存并生效"
            else:
                message = "规则已保存，等待执行器同步"
            return 200, {
                "status": "ok",
                "message": message,
                "synced": synced,
                "state": state,
            }

    # -- static files --------------------------------------------------

    def read_static(self, subpath: str) -> tuple[str, bytes]:
        """Resolve and read a regular file strictly inside ``web_dir``."""

        try:
            decoded = unquote(subpath, encoding="utf-8", errors="strict")
        except (UnicodeDecodeError, ValueError) as exc:
            raise StaticNotFound() from exc
        if not decoded.startswith("/") or "\x00" in decoded or "\\" in decoded:
            raise StaticNotFound()
        if decoded == "/":
            segments = ["index.html"]
        else:
            parts = decoded[1:].split("/")
            if any(part in ("", ".", "..") for part in parts):
                raise StaticNotFound()
            # Reject drive letters / NTFS alternate data streams outright.
            if any(":" in part for part in parts):
                raise StaticNotFound()
            segments = parts

        root = os.path.realpath(os.fspath(self.config.web_dir))
        candidate = os.path.realpath(os.path.join(root, *segments))
        try:
            common = os.path.commonpath([root, candidate])
        except ValueError as exc:
            raise StaticNotFound() from exc
        if os.path.normcase(common) != os.path.normcase(root):
            raise StaticNotFound()
        if os.path.normcase(candidate) == os.path.normcase(root):
            raise StaticNotFound()

        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            fd = os.open(candidate, flags)
        except OSError as exc:
            raise StaticNotFound() from exc
        data_chunks: list[bytes] = []
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise StaticNotFound()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                data_chunks.append(chunk)
        except StaticNotFound:
            raise
        except OSError as exc:
            raise StaticNotFound() from exc
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        return _guess_mime(segments[-1]), b"".join(data_chunks)


class AutoPowerRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP/1.1 request handler shared by the Unix and TCP servers."""

    protocol_version = "HTTP/1.1"
    server_version = "AutoPower"
    sys_version = ""
    timeout = HANDLER_TIMEOUT_SECONDS

    # -- low-level helpers --------------------------------------------

    def setup(self) -> None:
        self._response_sent = False
        self._body_consumed = False
        super().setup()

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, TimeoutError, OSError):
            # Clients (including the readiness probe) may disconnect at any
            # time; never let that surface as a traceback.
            self.close_connection = True

    def version_string(self) -> str:
        return self.server_version

    def address_string(self) -> str:
        address = self.client_address
        if isinstance(address, tuple) and address:
            return str(address[0])
        return "unix"

    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            app = getattr(getattr(self, "server", None), "app", None)
            log = getattr(app, "log", None) or logger
            log.info("%s - %s", self.address_string(), fmt % args)
        except Exception:
            pass

    def __getattr__(self, name: str) -> Any:
        # BaseHTTPRequestHandler dispatches to ``do_<METHOD>`` and otherwise
        # emits a 501 HTML error.  Route every method (including unknown ones)
        # through our own dispatcher so unsupported methods get a JSON 405.
        if name.startswith("do_"):
            return self._handle_request
        raise AttributeError(name)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # Override the stdlib HTML error page so malformed requests also get the
        # stable JSON error contract and never leak internals.
        if getattr(self, "_response_sent", False):
            return
        if getattr(self, "request_version", None) in (None, "HTTP/0.9"):
            self.request_version = "HTTP/1.1"
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 400
        error_code, text = _HTTP_ERROR_INFO.get(
            status, ("http_error", "请求无效")
        )
        try:
            self._send_json(status, _error_payload(error_code, text), close=True)
        except Exception:
            self.close_connection = True

    def _request_may_have_body(self) -> bool:
        if self.headers.get("Transfer-Encoding") is not None:
            return True
        for value in self.headers.get_all("Content-Length") or []:
            if value.strip() not in ("", "0"):
                return True
        return False

    def _close_for_unread_body(self) -> bool:
        if self._body_consumed:
            return False
        if self.command in ("POST", "PUT", "PATCH"):
            return True
        return self._request_may_have_body()

    def _send_json(
        self,
        status: int,
        payload: dict,
        *,
        allow: str | None = None,
        close: bool = False,
    ) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if allow:
            self.send_header("Allow", allow)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self._response_sent = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_redirect(self, location: str) -> None:
        close = self._close_for_unread_body()
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self._response_sent = True

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        data: bytes,
        *,
        close: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self._response_sent = True
        if self.command != "HEAD":
            self.wfile.write(data)

    def _safe_internal_error(self) -> None:
        try:
            app = getattr(getattr(self, "server", None), "app", None)
            log = getattr(app, "log", None) or logger
            log.exception("处理请求时发生未预期异常")
        except Exception:
            pass
        if getattr(self, "_response_sent", False):
            return
        try:
            self._send_json(
                500,
                _error_payload("internal_error", "服务器内部错误"),
                close=True,
            )
        except Exception:
            self.close_connection = True

    # -- routing -------------------------------------------------------

    def _handle_request(self) -> None:
        try:
            self._dispatch_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except Exception:
            self._safe_internal_error()

    def _dispatch_request(self) -> None:
        method = self.command
        target = self.path or "/"
        if target.startswith("/"):
            # Origin-form request target (what the gateway sends).  Splitting
            # manually avoids urlsplit() treating a leading "//" as a netloc.
            raw_path, _separator, raw_query = target.partition("?")
            if not raw_path:
                raw_path = "/"
        else:
            try:
                parsed = urlsplit(target)
            except ValueError:
                self._send_json(
                    400,
                    _error_payload("bad_request", "请求路径无效"),
                    close=True,
                )
                return
            raw_path = parsed.path or "/"
            raw_query = parsed.query

        if raw_path == GATEWAY_PREFIX:
            location = GATEWAY_PREFIX + "/"
            if raw_query:
                location += "?" + raw_query
            self._send_redirect(location.replace("\r", "").replace("\n", ""))
            return

        if raw_path.startswith(GATEWAY_PREFIX + "/"):
            subpath = raw_path[len(GATEWAY_PREFIX):]
        else:
            subpath = raw_path

        if subpath == "/api" or subpath.startswith("/api/"):
            self._handle_api(method, subpath)
        else:
            self._handle_static(method, subpath)

    def _handle_api(self, method: str, path: str) -> None:
        if not self._is_admin():
            self._send_json(
                403,
                _error_payload("forbidden", "无权限访问：需要可信网关的管理员身份"),
                close=self._close_for_unread_body(),
            )
            return
        if path == "/api/state":
            if method != "GET":
                self._send_json(
                    405,
                    _error_payload("method_not_allowed", "不支持的请求方法"),
                    allow="GET",
                    close=self._close_for_unread_body(),
                )
                return
            status, payload = self.server.app.get_state()
            self._send_json(status, payload, close=self._close_for_unread_body())
            return
        if path == "/api/scheduler":
            if method != "POST":
                self._send_json(
                    405,
                    _error_payload("method_not_allowed", "仅支持 POST 请求"),
                    allow="POST",
                    close=self._close_for_unread_body(),
                )
                return
            self._handle_scheduler_post()
            return
        self._send_json(
            404,
            _error_payload("not_found", "接口不存在"),
            close=self._close_for_unread_body(),
        )

    def _is_admin(self) -> bool:
        userid = self.headers.get("X-Trim-Userid")
        is_admin = self.headers.get("X-Trim-Isadmin")
        if userid is None or not userid.strip():
            return False
        if is_admin is None or is_admin.strip().lower() != "true":
            return False
        return True

    def _is_json_content_type(self) -> bool:
        raw = self.headers.get("Content-Type")
        if not raw:
            return False
        mime = raw.split(";", 1)[0].strip().lower()
        return mime == "application/json"

    def _parse_content_length(self) -> tuple[int | None, str | None]:
        if self.headers.get("Transfer-Encoding") is not None:
            return None, "不支持分块传输，请提供 Content-Length"
        values = self.headers.get_all("Content-Length") or []
        if not values:
            return None, "缺少 Content-Length"
        if len(values) != 1:
            return None, "Content-Length 无效"
        text = values[0].strip()
        if not _CONTENT_LENGTH_RE.fullmatch(text):
            return None, "Content-Length 无效"
        normalized = text.lstrip("0") or "0"
        if len(normalized) > 18:
            # Enormous declared body: reject as too large without converting.
            return MAX_BODY_BYTES + 1, None
        return int(normalized, 10), None

    def _handle_scheduler_post(self) -> None:
        if not self._is_json_content_type():
            self._send_json(
                415,
                _error_payload(
                    "unsupported_media_type", "Content-Type 必须为 application/json"
                ),
                close=self._close_for_unread_body(),
            )
            return
        length, problem = self._parse_content_length()
        if problem is not None or length is None:
            self._send_json(
                400,
                _error_payload("bad_request", problem or "Content-Length 无效"),
                close=self._close_for_unread_body(),
            )
            return
        if length > MAX_BODY_BYTES:
            self._send_json(
                413,
                _error_payload("payload_too_large", "请求体不能超过 64 KiB"),
                close=True,
            )
            return
        try:
            body = self.rfile.read(length)
        except (OSError, ValueError):
            self._send_json(
                400,
                _error_payload("bad_request", "读取请求体失败"),
                close=True,
            )
            return
        if len(body) != length:
            self._send_json(
                400,
                _error_payload("bad_request", "请求体不完整"),
                close=True,
            )
            return
        self._body_consumed = True
        try:
            raw = json.loads(
                body.decode("utf-8"),
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._send_json(
                400,
                _error_payload("invalid_json", "请求体不是合法的 JSON"),
                close=False,
            )
            return
        try:
            status, payload = self.server.app.save_scheduler(raw)
        except Exception:
            self._safe_internal_error()
            return
        self._send_json(status, payload, close=False)

    def _handle_static(self, method: str, path: str) -> None:
        if method not in ("GET", "HEAD"):
            self._send_json(
                405,
                _error_payload("method_not_allowed", "不支持的请求方法"),
                allow="GET, HEAD",
                close=self._close_for_unread_body(),
            )
            return
        close = self._close_for_unread_body()
        try:
            content_type, data = self.server.app.read_static(path)
        except StaticNotFound:
            self._send_json(
                404, _error_payload("not_found", "资源不存在"), close=close
            )
            return
        except Exception:
            try:
                self.server.app.log.exception("读取静态文件失败")
            except Exception:
                pass
            self._send_json(
                500, _error_payload("internal_error", "服务器内部错误"), close=close
            )
            return
        self._send_bytes(200, content_type, data, close=close)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    block_on_close = False
    # SO_REUSEADDR on Windows allows binding over an active listener, which
    # would break the "port already in use" startup failure.  On POSIX it only
    # permits quick restarts over TIME_WAIT sockets.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64


if hasattr(socket, "AF_UNIX") and hasattr(socketserver, "UnixStreamServer"):

    class _ThreadingUnixHTTPServer(
        socketserver.ThreadingMixIn, socketserver.UnixStreamServer
    ):
        """Threaded HTTP server over a Unix domain socket."""

        daemon_threads = True
        block_on_close = False
        allow_reuse_address = False
        request_queue_size = 64
        server_name = "localhost"
        server_port = 0

        def __init__(self, socket_path: str, handler: Any) -> None:
            self._socket_path = socket_path
            self._socket_identity: tuple[int, int] | None = None
            super().__init__(socket_path, handler)

        def server_bind(self) -> None:
            path = self._socket_path
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            if os.path.lexists(path):
                try:
                    st = os.lstat(path)
                except OSError as exc:
                    raise OSError(f"无法检查 Unix socket 路径：{path}") from exc
                if not stat.S_ISSOCK(st.st_mode):
                    raise OSError(f"路径已存在且不是 Unix socket：{path}")
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.settimeout(0.2)
                try:
                    probe.connect(path)
                except (ConnectionRefusedError, FileNotFoundError):
                    try:
                        os.unlink(path)
                    except OSError as exc:
                        raise OSError(f"无法清理陈旧 Unix socket：{path}") from exc
                except OSError as exc:
                    raise OSError(f"Unix socket 已被占用或无法访问：{path}") from exc
                else:
                    raise OSError(f"Unix socket 已被占用：{path}")
                finally:
                    probe.close()
            # The API trusts gateway-injected headers, so the socket must never
            # be reachable by other local users regardless of the process umask.
            # Create it with a restrictive umask, then verify/chmod to 0600.
            previous_umask = os.umask(0o177)
            try:
                super().server_bind()
            finally:
                os.umask(previous_umask)
            try:
                os.chmod(path, 0o600)
                st = os.lstat(path)
                if not stat.S_ISSOCK(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
                    raise OSError("Unix socket 权限未生效")
            except OSError as exc:
                try:
                    self.socket.close()
                except OSError:
                    pass
                try:
                    os.unlink(path)
                except OSError:
                    pass
                raise OSError(f"无法将 Unix socket 权限设置为 0600：{path}") from exc
            self._socket_identity = (st.st_dev, st.st_ino)

        def get_request(self) -> tuple[Any, Any]:
            request, _client_address = super().get_request()
            # BaseHTTPRequestHandler expects a tuple for client_address.
            return request, ("unix", 0)

        def server_close(self) -> None:
            try:
                super().server_close()
            finally:
                path = getattr(self, "_socket_path", None)
                identity = getattr(self, "_socket_identity", None)
                if path and identity is not None:
                    try:
                        st = os.lstat(path)
                    except OSError:
                        st = None
                    if st is not None and (st.st_dev, st.st_ino) == identity:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                    self._socket_identity = None

else:  # pragma: no cover - exercised only on platforms without AF_UNIX

    class _ThreadingUnixHTTPServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise OSError(
                "当前平台不支持 Unix domain socket，请使用 --host/--port 本地 TCP 模式"
            )


def create_server(
    config: ServerConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    socket_path: str | None = None,
    holiday_store: Any = None,
    now_fn: Any = None,
    log: logging.Logger | None = None,
) -> Any:
    """Create (but do not start serving) a TCP or Unix HTTP server."""

    if not isinstance(config, ServerConfig):
        raise TypeError("config 必须是 ServerConfig")
    app = AutoPowerApp(
        config, holiday_store=holiday_store, now_fn=now_fn, log=log
    )
    if socket_path is not None:
        if host is not None or port is not None:
            raise ValueError("socket_path 与 host/port 不能同时指定")
        resolved = os.path.abspath(os.fspath(socket_path))
        server = _ThreadingUnixHTTPServer(resolved, AutoPowerRequestHandler)
    else:
        bind_host = "127.0.0.1" if host is None else host
        bind_port = 0 if port is None else int(port)
        server = _ThreadingHTTPServer(
            (bind_host, bind_port), AutoPowerRequestHandler
        )
    server.app = app
    return server


# -- command line ------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autopower_server.py",
        description="AutoPower 统一网关后端服务",
    )
    parser.add_argument(
        "--socket",
        dest="socket_path",
        default=None,
        help="Unix domain socket 路径（生产模式，与 --host/--port 互斥）",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="TCP 监听地址，仅支持本地回环地址（开发/测试）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP 监听端口（开发/测试）",
    )
    parser.add_argument(
        "--app-dir",
        default=None,
        help="应用目录（包含 server/ 与 www/，默认脚本上级目录）",
    )
    parser.add_argument(
        "--var-dir",
        required=True,
        help="可变数据目录（setscheduler.json、holiday-data.json）",
    )
    parser.add_argument(
        "--web-dir",
        default=None,
        help="静态资源目录（默认 <app-dir>/www）",
    )
    parser.add_argument(
        "--executor-lib-dir",
        default=DEFAULT_EXECUTOR_LIB_DIR,
        help="执行器安装目录（测试/开发覆盖）",
    )
    parser.add_argument(
        "--executor-status-dir",
        default=DEFAULT_EXECUTOR_STATUS_DIR,
        help="执行器状态目录（测试/开发覆盖）",
    )
    parser.add_argument(
        "--systemd-dir",
        default=DEFAULT_SYSTEMD_DIR,
        help="systemd 单元目录（测试/开发覆盖）",
    )
    parser.add_argument(
        "--sync-timeout",
        type=float,
        default=DEFAULT_SYNC_TIMEOUT,
        help="保存后等待执行器同步的秒数（默认 4.0）",
    )
    return parser


def _configure_logging() -> None:
    # Configure the shared "autopower" logger so HolidayStore warnings and the
    # server's own startup/request logs all reach stderr (redirected to
    # server.log by cmd/main).
    target = logging.getLogger("autopower")
    if target.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    target.propagate = False


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    _configure_logging()
    log = logging.getLogger(LOGGER_NAME)

    socket_path = args.socket_path
    host = args.host
    port = args.port
    if socket_path is not None:
        if host is not None or port is not None:
            parser.error("--socket 不能与 --host/--port 同时使用")
    else:
        if port is None:
            parser.error("必须提供 --socket，或同时提供 --host 与 --port")
        if host is None:
            host = "127.0.0.1"
        if not _is_loopback_host(host):
            parser.error("--host 仅支持本地回环地址（127.0.0.1 或 localhost）")
        if not 0 <= port <= 65535:
            parser.error("--port 必须在 0-65535 之间")

    try:
        config = ServerConfig(
            var_dir=args.var_dir,
            app_dir=args.app_dir,
            web_dir=args.web_dir,
            executor_lib_dir=args.executor_lib_dir,
            executor_status_dir=args.executor_status_dir,
            systemd_dir=args.systemd_dir,
            sync_timeout=args.sync_timeout,
        )
    except (ValueError, TypeError, OSError) as exc:
        parser.error(str(exc))

    try:
        os.makedirs(config.var_dir, exist_ok=True)
    except OSError as exc:
        log.error("无法创建数据目录 %s：%s", config.var_dir, exc)
        return 1
    if not os.path.isdir(config.web_dir):
        log.warning("静态资源目录不存在：%s", config.web_dir)

    try:
        server = create_server(
            config, host=host, port=port, socket_path=socket_path
        )
    except OSError as exc:
        log.error("服务启动失败：%s", exc)
        return 1
    except Exception as exc:
        log.error("服务启动失败：%s", exc)
        return 1

    app: AutoPowerApp = server.app
    stop_requested = threading.Event()
    previous_handlers: dict[int, Any] = {}

    def _request_shutdown(signum: int, _frame: Any) -> None:
        if stop_requested.is_set():
            return
        stop_requested.set()
        log.info("收到信号 %s，正在停止服务", signum)
        threading.Thread(
            target=server.shutdown,
            name="AutoPower-Shutdown",
            daemon=True,
        ).start()

    for signal_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, signal_name, None)
        if sig is None:
            continue
        try:
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _request_shutdown)
        except (ValueError, OSError):
            previous_handlers.pop(sig, None)

    exit_code = 0
    try:
        if socket_path is not None:
            log.info(
                "AutoPower 服务已启动（pid=%s）：unix socket=%s，web-dir=%s，var-dir=%s",
                os.getpid(),
                getattr(server, "_socket_path", os.path.abspath(socket_path)),
                config.web_dir,
                config.var_dir,
            )
        else:
            actual_host, actual_port = server.server_address[:2]
            log.info(
                "AutoPower 服务已启动（pid=%s）：http://%s:%s，web-dir=%s，var-dir=%s",
                os.getpid(),
                actual_host,
                actual_port,
                config.web_dir,
                config.var_dir,
            )
        try:
            app.start()
        except Exception:
            log.exception("启动节假日后台刷新失败，服务继续以现有缓存运行")
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        log.info("收到键盘中断，正在停止服务")
    except Exception:
        log.exception("服务运行异常")
        exit_code = 1
    finally:
        try:
            app.stop()
        except Exception:
            log.exception("停止节假日后台刷新失败")
        try:
            server.server_close()
        except Exception:
            log.exception("关闭服务端套接字失败")
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, TypeError):
                pass
        log.info("AutoPower 服务已停止")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
