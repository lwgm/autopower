#!/usr/bin/env python3
"""AutoPower root executor.

Installed as an immutable root copy under ``/usr/local/lib/autopower`` and
invoked by systemd.  It only performs a fixed, small set of privileged
actions:

* read and validate ``<var-dir>/setscheduler.json`` / ``holiday-data.json``
  through :mod:`autopower_core` (never execute anything from the config);
* set or clear the RTC wake alarm via fixed ``rtcwake`` paths;
* trigger a fixed ``poweroff`` path at the exact scheduled minute (deduplicated
  through ``lastPoweroffKey`` in the status file);
* install/uninstall its own systemd units and root-owned files.

The command line interface is the production contract (see
``docs/ARCHITECTURE.md`` section 8).  For unit tests every path, clock, uid,
and subprocess entry point is injectable through :class:`Executor` and
:func:`main`.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# ``python3 -I`` does not add the script directory to sys.path; do it
# explicitly before importing the sibling core module.  Keep it first so a
# hostile module elsewhere on sys.path cannot shadow autopower_core.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if not sys.path or sys.path[0] != _SCRIPT_DIR:
    try:
        sys.path.remove(_SCRIPT_DIR)
    except ValueError:
        pass
    sys.path.insert(0, _SCRIPT_DIR)

import autopower_core as core  # noqa: E402  (must follow the sys.path fix)


# ---------------------------------------------------------------------------
# Production constants
# ---------------------------------------------------------------------------

DEFAULT_STATE_DIR = "/var/lib/autopower"
DEFAULT_LIB_DIR = "/usr/local/lib/autopower"
DEFAULT_SYSTEMD_DIR = "/etc/systemd/system"
PYTHON_EXECUTABLE = "/usr/bin/python3"

VERSION_FILE_NAME = "VERSION"
STATUS_FILE_NAME = "status.json"
CONFIG_FILE_NAME = "setscheduler.json"
HOLIDAY_FILE_NAME = "holiday-data.json"
UNINSTALL_MARKER_NAME = ".autopower-uninstalled"
SYNC_DIR_NAME = ".autopower-sync"
TRIGGER_FILE_NAME = "trigger"

CONFIG_MAX_BYTES = 128 * 1024
HOLIDAY_MAX_BYTES = 2 * 1024 * 1024
STATE_MAX_BYTES = 256 * 1024

# Fixed, root-controlled command candidates (never resolved through PATH).
POWEROFF_CANDIDATES = ("/sbin/poweroff", "/usr/sbin/poweroff")
RTCWAKE_CANDIDATES = ("/usr/sbin/rtcwake", "/sbin/rtcwake")
SYSTEMCTL_CANDIDATES = ("/usr/bin/systemctl", "/bin/systemctl")

RTC_COMMAND_TIMEOUT = 15
SYSTEMCTL_TIMEOUT = 120

NEW_UNIT_NAMES = (
    "autopower-rtc.service",
    "autopower-tick.service",
    "autopower-tick.timer",
    "autopower-tick.path",
)
ENABLE_UNITS = (
    "autopower-rtc.service",
    "autopower-tick.timer",
    "autopower-tick.path",
)
LEGACY_UNIT_NAMES = ("autopoweron.service", "autopoweroff.service")

# Stop order: stop the trigger units first, then the tick service, then the
# RTC unit whose ExecStop re-arms the alarm on shutdown, then legacy units.
UNIT_STOP_ORDER = (
    "autopower-tick.timer",
    "autopower-tick.path",
    "autopower-tick.service",
    "autopower-rtc.service",
    "autopoweron.service",
    "autopoweroff.service",
)
# autopower-tick.service has no [Install] section and is never enabled, so it
# is intentionally absent from this list.
UNIT_DISABLE_ORDER = (
    "autopower-tick.timer",
    "autopower-tick.path",
    "autopower-rtc.service",
    "autopoweron.service",
    "autopoweroff.service",
)
UNIT_GLOB_PATTERNS = (
    "autopower-*.service",
    "autopower-*.timer",
    "autopower-*.path",
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ExecutorError(RuntimeError):
    """Operational failure that must be reported to the CLI caller."""


class PermissionDeniedError(ExecutorError):
    """Raised when the executor is not running as root."""


class _FileReadError(Exception):
    """A protected input file could not be read safely."""


class _MissingFile(_FileReadError):
    """A protected input file does not exist (not an error by itself)."""


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _local_now() -> datetime:
    """Current local time as a naive datetime truncated to whole seconds."""

    return datetime.now().replace(microsecond=0)


def _default_euid() -> int:
    """Return the effective uid, or a non-root sentinel on non-Unix hosts."""

    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return 1000
    try:
        return int(geteuid())
    except Exception:
        return 1000


def _is_executable_file(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.access(path, os.X_OK)
    except OSError:
        return False


def resolve_executable(
    candidates: Iterable[str],
    *,
    is_executable: Callable[[str], bool] | None = None,
) -> str | None:
    """Return the first existing executable from fixed candidate paths."""

    check = is_executable if is_executable is not None else _is_executable_file
    for candidate in candidates:
        try:
            if check(candidate):
                return candidate
        except Exception:
            continue
    return None


def _has_control_chars(raw: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw)


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))


def _same_path(first: Path | str, second: Path | str) -> bool:
    return _norm(first) == _norm(second)


def _path_contains_symlink(path: Path | str) -> bool:
    """Check path components without confusing Windows 8.3 short aliases."""

    parts = Path(os.path.normpath(os.path.abspath(os.fspath(path)))).parts
    if not parts:
        return False
    current = Path(parts[0])
    try:
        if current.is_symlink():
            return True
        for part in parts[1:]:
            current = current / part
            if current.is_symlink():
                return True
    except OSError:
        # If a component cannot be inspected, fail closed like a symlink.
        return True
    return False


def _is_ancestor(parent: Path | str, child: Path | str) -> bool:
    try:
        parent_norm = _norm(parent)
        child_norm = _norm(child)
        return (
            parent_norm != child_norm
            and os.path.commonpath([parent_norm, child_norm]) == parent_norm
        )
    except ValueError:
        return False


_SAFE_SYSTEMD_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/._-@:+~,"
)


def _systemd_quote(value: str) -> str:
    """Quote a value/argument for a systemd unit file.

    ``%`` specifiers are always escaped by doubling, even inside quotes.
    """

    escaped = value.replace("%", "%%")
    if escaped and all(ch in _SAFE_SYSTEMD_CHARS for ch in escaped):
        return escaped
    escaped = escaped.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _read_regular_file(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular, non-symlink file with a hard size limit.

    Rejects symlinks twice (lstat + O_NOFOLLOW) and reads at most
    ``max_bytes + 1`` bytes so a file growing between stat and read cannot
    bypass the limit.
    """

    path_text = os.fspath(path)
    try:
        st = os.lstat(path_text)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _MissingFile(str(exc)) from exc
    except OSError as exc:
        raise _FileReadError(f"无法访问：{exc.strerror or exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise _FileReadError("不允许是符号链接")
    if not stat.S_ISREG(st.st_mode):
        raise _FileReadError("必须是普通文件")
    if st.st_size > max_bytes:
        raise _FileReadError(
            f"文件过大（{st.st_size} 字节，上限 {max_bytes} 字节）"
        )

    flags = os.O_RDONLY
    for flag_name in ("O_NOFOLLOW", "O_BINARY", "O_CLOEXEC"):
        flags |= getattr(os, flag_name, 0)

    try:
        fd = os.open(path_text, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _FileReadError("不允许是符号链接") from exc
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise _MissingFile(str(exc)) from exc
        raise _FileReadError(f"无法打开：{exc.strerror or exc}") from exc

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise _FileReadError("必须是普通文件")
        if fst.st_size > max_bytes:
            raise _FileReadError(
                f"文件过大（{fst.st_size} 字节，上限 {max_bytes} 字节）"
            )

        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                raise _FileReadError(f"读取失败：{exc.strerror or exc}") from exc
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise _FileReadError(f"文件过大（超过 {max_bytes} 字节上限）")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Snapshot data structures
# ---------------------------------------------------------------------------


@dataclass
class _LoadedConfig:
    config: dict | None
    error: str | None
    missing: bool
    sha256: str


@dataclass
class _Snapshot:
    var_dir: Path
    now: datetime
    previous: dict
    last_poweroff_key: str | None
    prev_rtc: int | None
    prev_rtc_known: bool
    marker_present: bool
    config: dict | None
    config_error: str | None
    config_missing: bool
    config_sha256: str
    calendar: Any
    holiday_sha256: str
    warnings: list[str]


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


@dataclass
class Executor:
    """Root executor with injectable clock, uid, paths and subprocess hooks.

    Production code constructs it with defaults (plus ``var_dir`` from the
    CLI).  Tests override ``state_dir``/``lib_dir``/``systemd_dir``, spawn
    ``*_candidates`` paths with ``is_executable``, and supply ``runner`` and
    ``spawner`` stubs so no real command or system path is ever touched.
    """

    var_dir: Path | str | None = None
    state_dir: Path | str = DEFAULT_STATE_DIR
    lib_dir: Path | str = DEFAULT_LIB_DIR
    systemd_dir: Path | str = DEFAULT_SYSTEMD_DIR
    poweroff_candidates: Sequence[str] = POWEROFF_CANDIDATES
    rtcwake_candidates: Sequence[str] = RTCWAKE_CANDIDATES
    systemctl_candidates: Sequence[str] = SYSTEMCTL_CANDIDATES
    now_fn: Callable[[], datetime] = _local_now
    euid_fn: Callable[[], int] = _default_euid
    runner: Callable[..., Any] = subprocess.run
    spawner: Callable[..., Any] = subprocess.Popen
    is_executable: Callable[[str], bool] = _is_executable_file

    # -- generic helpers ---------------------------------------------------

    def require_root(self) -> None:
        try:
            euid = int(self.euid_fn())
        except Exception as exc:  # pragma: no cover - defensive
            raise ExecutorError(f"无法确认当前用户权限：{exc}") from exc
        if euid != 0:
            raise PermissionDeniedError(
                f"必须使用 root 身份运行 AutoPower 执行器（当前 euid={euid}）"
            )

    def _resolve(self, candidates: Sequence[str]) -> str | None:
        return resolve_executable(candidates, is_executable=self.is_executable)

    def _resolve_absolute(self, value: Path | str, label: str) -> Path:
        try:
            raw = os.fspath(value)
        except TypeError as exc:
            raise ExecutorError(f"{label} 必须是路径") from exc
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not raw:
            raise ExecutorError(f"{label} 不能为空")
        if _has_control_chars(raw):
            raise ExecutorError(f"{label} 不能包含控制字符或换行")
        if not os.path.isabs(raw):
            raise ExecutorError(f"{label} 必须是绝对路径：{raw}")
        return Path(os.path.normpath(raw))

    def _resolve_var_dir(self, *, for_install: bool) -> Path:
        if self.var_dir is None:
            raise ExecutorError("缺少 --var-dir 参数")
        try:
            raw = os.fspath(self.var_dir)
        except TypeError as exc:
            raise ExecutorError("--var-dir 必须是路径") from exc
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not raw:
            raise ExecutorError("--var-dir 不能为空")
        if _has_control_chars(raw):
            raise ExecutorError("--var-dir 不能包含控制字符或换行")
        if not os.path.isabs(raw):
            raise ExecutorError("--var-dir 必须是绝对路径")
        if ".." in Path(raw).parts:
            raise ExecutorError("--var-dir 不允许包含 ..")

        normalized = os.path.normpath(raw)
        real = os.path.realpath(normalized)

        if for_install:
            if not os.path.isdir(normalized):
                raise ExecutorError(f"--var-dir 目录不存在：{raw}")
            if _path_contains_symlink(normalized):
                raise ExecutorError(
                    "--var-dir 不允许是符号链接或包含符号链接"
                )
            # Windows 8.3 short paths (RUNNER~1) resolve to a different spelling
            # in realpath although they are the same directory.  Reject only a
            # real alias/symlink; a genuine symlink was already caught above.
            try:
                same_directory = os.path.samefile(normalized, real)
            except OSError:
                same_directory = False
            if not same_directory:
                raise ExecutorError(
                    "--var-dir 不允许是符号链接或包含符号链接"
                )
            return Path(real)

        # Read modes tolerate a missing or non-directory var dir: the protected
        # files then simply count as missing and the executor fails safe
        # (disabled, no shutdown, RTC cleared, warning/error in status).
        return Path(real)

    # -- input loading -----------------------------------------------------

    def _has_marker(self, var_dir: Path) -> tuple[bool, str | None]:
        marker = var_dir / UNINSTALL_MARKER_NAME
        try:
            os.lstat(marker)
        except (FileNotFoundError, NotADirectoryError):
            return False, None
        except OSError as exc:
            # Fail safe: if the marker cannot be inspected, behave as if the
            # application asked the executor to stop scheduling.
            return True, f"无法检查卸载标记（{exc.strerror or exc}），已按已卸载处理"
        return True, None

    def _load_previous_state(self) -> tuple[dict, str | None]:
        try:
            state_dir = os.fspath(self.state_dir)
        except TypeError:
            return {}, "状态目录配置无效，已忽略历史状态"
        if not os.path.isabs(state_dir):
            return {}, "状态目录不是绝对路径，已忽略历史状态"
        status_path = Path(os.path.join(state_dir, STATUS_FILE_NAME))
        try:
            raw = _read_regular_file(status_path, max_bytes=STATE_MAX_BYTES)
        except _MissingFile:
            return {}, None
        except _FileReadError as exc:
            return {}, f"状态文件无效（{exc}），已忽略历史状态"
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return {}, "状态文件无效（无法解析 JSON），已忽略历史状态"
        if not isinstance(doc, dict):
            return {}, "状态文件无效（不是 JSON 对象），已忽略历史状态"
        return doc, None

    def _load_config(self, var_dir: Path) -> _LoadedConfig:
        config_path = var_dir / CONFIG_FILE_NAME
        try:
            raw = _read_regular_file(config_path, max_bytes=CONFIG_MAX_BYTES)
        except _MissingFile:
            return _LoadedConfig(
                config={"enabled": False, "rules": []},
                error=None,
                missing=True,
                sha256="",
            )
        except _FileReadError as exc:
            return _LoadedConfig(
                config=None,
                error=f"配置无效：{exc}",
                missing=False,
                sha256="",
            )

        digest = hashlib.sha256(raw).hexdigest()
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            return _LoadedConfig(
                config=None,
                error=f"配置无效：无法解析 JSON（{exc}）",
                missing=False,
                sha256=digest,
            )
        try:
            normalized = core.normalize_config(document)
        except (core.ValidationError, ValueError, TypeError, RecursionError) as exc:
            return _LoadedConfig(
                config=None,
                error=f"配置无效：{exc}",
                missing=False,
                sha256=digest,
            )
        return _LoadedConfig(
            config=normalized, error=None, missing=False, sha256=digest
        )

    def _load_holiday(self, var_dir: Path) -> tuple[Any, str, list[str]]:
        """Load holiday data; missing/invalid data fails open with warnings."""

        warnings: list[str] = []
        holiday_path = var_dir / HOLIDAY_FILE_NAME
        try:
            raw = _read_regular_file(holiday_path, max_bytes=HOLIDAY_MAX_BYTES)
        except _MissingFile:
            warnings.append("节假日数据不存在，已按非节假日执行")
            return core.empty_calendar(), "", warnings
        except _FileReadError as exc:
            warnings.append(f"节假日数据无法读取（{exc}），已按非节假日执行")
            return core.empty_calendar(), "", warnings

        digest = hashlib.sha256(raw).hexdigest()
        try:
            document = json.loads(raw.decode("utf-8"))
            calendar = core.parse_holiday_document(document)
        except (
            UnicodeDecodeError,
            ValueError,
            TypeError,
            RecursionError,
        ) as exc:
            warnings.append(f"节假日数据无效（{exc}），已按非节假日执行")
            return core.empty_calendar(), digest, warnings
        return calendar, digest, warnings

    def _snapshot(self) -> _Snapshot:
        var_dir = self._resolve_var_dir(for_install=False)
        now = self.now_fn()
        if not isinstance(now, datetime):
            raise ExecutorError("内部错误：now_fn 必须返回 datetime")
        if now.tzinfo is not None:
            raise ExecutorError("内部错误：now 必须是本地 naive 时间")
        now = now.replace(microsecond=0)

        previous, state_warning = self._load_previous_state()

        last_key_raw = previous.get("lastPoweroffKey")
        last_key = (
            last_key_raw
            if isinstance(last_key_raw, str) and last_key_raw
            else None
        )

        prev_rtc: int | None = None
        prev_rtc_known = False
        if "rtcTarget" in previous:
            rtc_raw = previous.get("rtcTarget")
            if rtc_raw is None:
                prev_rtc_known = True
            elif isinstance(rtc_raw, int) and not isinstance(rtc_raw, bool):
                prev_rtc = rtc_raw
                prev_rtc_known = True

        marker_present, marker_warning = self._has_marker(var_dir)
        warnings: list[str] = []
        if state_warning:
            warnings.append(state_warning)
        if marker_warning:
            warnings.append(marker_warning)

        loaded = self._load_config(var_dir)
        calendar, holiday_sha, holiday_warnings = self._load_holiday(var_dir)

        if not marker_present:
            if loaded.missing:
                warnings.append(
                    f"配置文件不存在（{CONFIG_FILE_NAME}），已按未启用处理"
                )
            warnings.extend(holiday_warnings)

        return _Snapshot(
            var_dir=var_dir,
            now=now,
            previous=previous,
            last_poweroff_key=last_key,
            prev_rtc=prev_rtc,
            prev_rtc_known=prev_rtc_known,
            marker_present=marker_present,
            config=loaded.config,
            config_error=loaded.error,
            config_missing=loaded.missing,
            config_sha256=loaded.sha256,
            calendar=calendar,
            holiday_sha256=holiday_sha,
            warnings=warnings,
        )

    # -- fixed commands ----------------------------------------------------

    def _run_rtc_command(
        self, argv: Sequence[str], label: str
    ) -> tuple[bool, str]:
        try:
            proc = self.runner(
                list(argv),
                capture_output=True,
                text=True,
                timeout=RTC_COMMAND_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False, f"{label}失败：rtcwake 执行超时"
        except Exception as exc:
            return False, f"{label}失败：{exc}"
        returncode = getattr(proc, "returncode", 1)
        if returncode != 0:
            detail = ""
            try:
                detail = (proc.stderr or proc.stdout or "").strip()
            except Exception:
                detail = ""
            if len(detail) > 300:
                detail = detail[:300] + "…"
            message = f"{label}失败：rtcwake 退出码 {returncode}"
            if detail:
                message += f"：{detail}"
            return False, message
        return True, ""

    def _rtcwake_set(self, epoch: int) -> tuple[bool, str]:
        path = self._resolve(self.rtcwake_candidates)
        if path is None:
            return False, "设置 RTC 唤醒时间失败：未找到 rtcwake 可执行文件"
        argv = [path, "-m", "no", "-l", "-t", str(int(epoch))]
        return self._run_rtc_command(argv, "设置 RTC 唤醒时间")

    def _rtcwake_disable(self) -> tuple[bool, str]:
        path = self._resolve(self.rtcwake_candidates)
        if path is None:
            return False, "清除 RTC 唤醒闹钟失败：未找到 rtcwake 可执行文件"
        argv = [path, "-m", "disable"]
        return self._run_rtc_command(argv, "清除 RTC 唤醒闹钟")

    def _apply_rtc(
        self, snap: _Snapshot, desired: int | None, *, force_clear: bool
    ) -> tuple[int | None, list[str]]:
        """Apply the desired RTC target, only issuing commands when needed.

        Returns ``(recorded_rtc_target, warnings)``.  A failed set keeps the
        previous recorded target so the next tick retries; a failed clear
        keeps the previous non-None target for the same reason.  Marker and
        invalid-config states always attempt a clear.
        """

        warnings: list[str] = []
        prev = snap.prev_rtc
        prev_known = snap.prev_rtc_known

        if desired is not None:
            if prev_known and prev == desired:
                return desired, warnings
            ok, error = self._rtcwake_set(desired)
            if ok:
                return desired, warnings
            warnings.append(error)
            return (prev if prev_known and prev is not None else None), warnings

        if not force_clear and prev_known and prev is None:
            return None, warnings
        ok, error = self._rtcwake_disable()
        if ok:
            return None, warnings
        warnings.append(error)
        return (prev if prev_known else None), warnings

    def _trigger_poweroff(self) -> tuple[bool, str]:
        path = self._resolve(self.poweroff_candidates)
        if path is None:
            return False, "无法触发关机：未找到 poweroff 可执行文件"
        try:
            # Fire and forget: never wait for poweroff to return.  The unit
            # sets KillMode=process so this child survives the oneshot exit.
            self.spawner(
                [path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except Exception as exc:
            return False, f"无法触发关机：{exc}"
        return True, ""

    def _systemctl(self, args: Sequence[str]) -> tuple[bool, str]:
        path = self._resolve(self.systemctl_candidates)
        if path is None:
            return False, "未找到 systemctl 可执行文件"
        argv = [path, *args]
        try:
            proc = self.runner(
                argv,
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False, f"systemctl {' '.join(args)} 执行超时"
        except Exception as exc:
            return False, f"systemctl {' '.join(args)} 执行失败：{exc}"
        returncode = getattr(proc, "returncode", 1)
        if returncode != 0:
            detail = ""
            try:
                detail = (proc.stderr or proc.stdout or "").strip()
            except Exception:
                detail = ""
            if len(detail) > 500:
                detail = detail[:500] + "…"
            message = f"systemctl {' '.join(args)} 失败（退出码 {returncode}）"
            if detail:
                message += f"：{detail}"
            return False, message
        return True, ""

    @staticmethod
    def _epoch(dt: datetime) -> int:
        return int(time.mktime(dt.timetuple()))

    # -- status ------------------------------------------------------------

    @staticmethod
    def _build_status(
        snap: _Snapshot,
        *,
        last_result: str,
        message: str,
        warnings: Sequence[str],
        next_on: datetime | None,
        next_off: datetime | None,
        rtc_target: int | None,
        last_poweroff_key: str | None,
    ) -> dict:
        return {
            "version": core.EXECUTOR_VERSION,
            "varDir": os.fspath(snap.var_dir),
            "lastTickAt": core.format_local(snap.now),
            "lastResult": last_result,
            "message": message,
            "warnings": list(warnings),
            "configSha256": snap.config_sha256,
            "holidaySha256": snap.holiday_sha256,
            "nextOn": core.format_local(next_on),
            "nextOff": core.format_local(next_off),
            "rtcTarget": rtc_target,
            "lastPoweroffKey": last_poweroff_key,
        }

    def _atomic_write(self, path: Path, data: bytes, mode: int) -> None:
        parent = path.parent
        self._ensure_dir(parent, 0o755)
        tmp_name: str | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=os.fspath(parent)
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, os.fspath(path))
            tmp_name = None
        except OSError as exc:
            raise ExecutorError(f"无法写入 {path}：{exc}") from exc
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def _ensure_dir(self, directory: Path, mode: int = 0o755) -> None:
        text = os.fspath(directory)
        if os.path.islink(text):
            raise ExecutorError(f"目录不允许是符号链接：{text}")
        try:
            os.makedirs(text, mode=mode, exist_ok=True)
        except OSError as exc:
            raise ExecutorError(f"无法创建目录 {text}：{exc}") from exc
        if not os.path.isdir(text):
            raise ExecutorError(f"路径不是目录：{text}")
        try:
            os.chmod(text, mode)
        except OSError:
            pass

    def _prepare_state_dir(self) -> None:
        """Make sure the state directory is usable before acting on a tick.

        Failing here (before any RTC/poweroff action) is safer than acting and
        then being unable to record ``lastPoweroffKey``/``rtcTarget``.
        """

        try:
            state_dir = os.fspath(self.state_dir)
        except TypeError as exc:
            raise ExecutorError("状态目录配置无效") from exc
        if not os.path.isabs(state_dir):
            raise ExecutorError(f"状态目录必须是绝对路径：{state_dir}")
        self._ensure_dir(Path(state_dir), 0o755)

    def _write_state(self, status: dict) -> None:
        try:
            state_dir = os.fspath(self.state_dir)
        except TypeError as exc:
            raise ExecutorError("状态目录配置无效") from exc
        if not os.path.isabs(state_dir):
            raise ExecutorError(f"状态目录必须是绝对路径：{state_dir}")
        text = json.dumps(status, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        self._atomic_write(
            Path(state_dir) / STATUS_FILE_NAME, text.encode("utf-8"), 0o644
        )

    # -- runtime modes -----------------------------------------------------

    def on_boot(self) -> int:
        """Write initial status and arm/clear the RTC; never powers off."""

        self.require_root()
        self._prepare_state_dir()
        snap = self._snapshot()
        warnings = list(snap.warnings)
        last_result = "ok"
        message = ""
        next_on: datetime | None = None
        next_off: datetime | None = None
        desired_rtc: int | None = None

        if snap.marker_present:
            last_result = "error"
            message = "检测到卸载标记，已停止调度"
        elif snap.config_error is not None:
            last_result = "error"
            message = snap.config_error
        elif snap.config is not None:
            events = core.next_events(snap.config, snap.calendar, snap.now)
            next_on = events["next_on"]
            next_off = events["next_off"]
            warnings.extend(events["warnings"])
            if snap.config["enabled"] and next_on is not None:
                desired_rtc = self._epoch(next_on)

        # Always re-arm/clear explicitly on boot: firmware or the kernel may
        # have consumed or cleared the previous alarm, so a cached "same"
        # target in status.json is not proof that the hardware is armed.
        if desired_rtc is not None:
            ok, error = self._rtcwake_set(desired_rtc)
        else:
            ok, error = self._rtcwake_disable()
        if ok:
            new_rtc: int | None = desired_rtc
        else:
            warnings.append(error)
            if desired_rtc is not None:
                # Not confirmed armed: clear the cached target so the next
                # tick retries even if the old state named the same epoch.
                new_rtc = None
            else:
                # Keep a previous target so a failed clear is retried.
                new_rtc = snap.prev_rtc if snap.prev_rtc_known else None

        status = self._build_status(
            snap,
            last_result=last_result,
            message=message,
            warnings=warnings,
            next_on=next_on,
            next_off=next_off,
            rtc_target=new_rtc,
            last_poweroff_key=snap.last_poweroff_key,
        )
        self._write_state(status)
        return 0 if last_result == "ok" else 1

    def tick(self) -> int:
        """One scheduled minute tick: RTC maintenance and exact-minute OFF."""

        self.require_root()
        self._prepare_state_dir()
        snap = self._snapshot()
        warnings = list(snap.warnings)
        last_result = "ok"
        message = ""
        next_on: datetime | None = None
        next_off: datetime | None = None
        desired_rtc: int | None = None
        force_clear = False
        due = False

        if snap.marker_present:
            last_result = "error"
            message = "检测到卸载标记，已停止调度"
            force_clear = True
        elif snap.config_error is not None:
            last_result = "error"
            message = snap.config_error
            force_clear = True
        elif snap.config is not None:
            events = core.next_events(snap.config, snap.calendar, snap.now)
            next_on = events["next_on"]
            next_off = events["next_off"]
            warnings.extend(events["warnings"])
            if snap.config["enabled"]:
                if next_on is not None:
                    desired_rtc = self._epoch(next_on)
                due = core.is_action_due(
                    snap.config, "OFF", snap.calendar, snap.now
                )

        new_rtc, rtc_warnings = self._apply_rtc(
            snap, desired_rtc, force_clear=force_clear
        )
        warnings.extend(rtc_warnings)

        last_key = snap.last_poweroff_key
        if due:
            poweroff_key = snap.now.strftime("%Y-%m-%d %H:%M")
            if poweroff_key != last_key:
                # Record the key even if the launch fails so the same minute
                # never triggers poweroff repeatedly.
                last_key = poweroff_key
                ok, error = self._trigger_poweroff()
                if not ok:
                    last_result = "error"
                    message = error

        status = self._build_status(
            snap,
            last_result=last_result,
            message=message,
            warnings=warnings,
            next_on=next_on,
            next_off=next_off,
            rtc_target=new_rtc,
            last_poweroff_key=last_key,
        )
        self._write_state(status)
        return 0 if last_result == "ok" else 1

    def on_shutdown(self) -> int:
        """Arm the next wake alarm (or clear it) right before shutdown.

        Failures are recorded as warnings/errors but never allowed to block
        the shutdown path; the return value is always 0 except for root
        permission errors raised by the caller or unexpected state-dir
        failures, which are swallowed and reported on stderr.
        """

        self.require_root()
        try:
            snap = self._snapshot()
        except ExecutorError as exc:
            # Without the app data we cannot compute a wake time: make sure a
            # stale alarm cannot wake the machine later, then exit cleanly.
            print(f"警告：读取配置失败（{exc}），关闭时清除 RTC 闹钟", file=sys.stderr)
            ok, error = self._rtcwake_disable()
            if not ok:
                print(f"警告：{error}", file=sys.stderr)
            return 0

        warnings = list(snap.warnings)
        last_result = "ok"
        message = ""
        next_on: datetime | None = None
        next_off: datetime | None = None
        desired_rtc: int | None = None

        if snap.marker_present:
            last_result = "error"
            message = "检测到卸载标记，已停止调度"
        elif snap.config_error is not None:
            last_result = "error"
            message = snap.config_error
        elif snap.config is not None:
            events = core.next_events(snap.config, snap.calendar, snap.now)
            next_on = events["next_on"]
            next_off = events["next_off"]
            warnings.extend(events["warnings"])
            if snap.config["enabled"] and next_on is not None:
                desired_rtc = self._epoch(next_on)

        # On shutdown always issue the RTC command explicitly: the state file
        # is only a cache and the hardware alarm may have been cleared or
        # changed since the last tick.
        if desired_rtc is not None:
            ok, error = self._rtcwake_set(desired_rtc)
        else:
            ok, error = self._rtcwake_disable()

        if ok:
            new_rtc: int | None = desired_rtc
        else:
            warnings.append(error)
            if desired_rtc is not None:
                # Not confirmed armed: clear the cached target so a following
                # tick retries even if the old state named the same epoch.
                new_rtc = None
            else:
                # Keep a previous target so a failed clear is retried.
                new_rtc = snap.prev_rtc if snap.prev_rtc_known else None

        status = self._build_status(
            snap,
            last_result=last_result,
            message=message,
            warnings=warnings,
            next_on=next_on,
            next_off=next_off,
            rtc_target=new_rtc,
            last_poweroff_key=snap.last_poweroff_key,
        )
        try:
            self._write_state(status)
        except ExecutorError as exc:
            # Never fail shutdown because status could not be persisted.
            print(f"警告：无法写入执行器状态：{exc}", file=sys.stderr)
        return 0

    # -- unit rendering ----------------------------------------------------

    def _render_units(self, var_dir: Path, lib_dir: Path) -> dict[str, str]:
        executor_path = os.path.join(os.fspath(lib_dir), "autopower_executor.py")
        base = f"{_systemd_quote(PYTHON_EXECUTABLE)} -I {_systemd_quote(executor_path)}"
        var_arg = _systemd_quote(os.fspath(var_dir))

        on_boot = f"{base} on-boot --var-dir {var_arg}"
        on_shutdown = f"{base} on-shutdown --var-dir {var_arg}"
        tick = f"{base} tick --var-dir {var_arg}"

        def watched(name: str) -> str:
            return _systemd_quote(os.path.join(os.fspath(var_dir), name))

        watched_sync = watched(SYNC_DIR_NAME)

        rtc_service = "\n".join(
            [
                "[Unit]",
                "Description=AutoPower RTC Wakeup Scheduler",
                "DefaultDependencies=no",
                "Conflicts=shutdown.target",
                "After=local-fs.target",
                "Before=shutdown.target reboot.target halt.target",
                "",
                "[Service]",
                "Type=oneshot",
                "RemainAfterExit=yes",
                f"ExecStart={on_boot}",
                f"ExecStop={on_shutdown}",
                "TimeoutStopSec=30",
                "",
                "[Install]",
                "WantedBy=multi-user.target",
                "",
            ]
        )
        tick_service = "\n".join(
            [
                "[Unit]",
                "Description=AutoPower Schedule Tick",
                # Saves/trigger events may legitimately arrive in bursts (quick
                # consecutive rule edits); never rate-limit the tick oneshot.
                # Off-trigger deduplication is handled by lastPoweroffKey.
                "StartLimitIntervalSec=0",
                "",
                "[Service]",
                "Type=oneshot",
                # Allow the fire-and-forget poweroff child to survive after
                # this oneshot process exits; otherwise systemd's default
                # control-group kill mode can terminate it before it has
                # asked PID 1 to power off.
                "KillMode=process",
                f"ExecStart={tick}",
                "",
            ]
        )
        tick_timer = "\n".join(
            [
                "[Unit]",
                "Description=AutoPower Schedule Tick Timer",
                "",
                "[Timer]",
                "OnCalendar=*-*-* *:*:00",
                "AccuracySec=1s",
                "Persistent=false",
                "Unit=autopower-tick.service",
                "",
                "[Install]",
                "WantedBy=timers.target",
                "",
            ]
        )
        tick_path = "\n".join(
            [
                "[Unit]",
                "Description=AutoPower Schedule Change Watcher",
                "",
                "[Path]",
                # Watch only the dedicated trigger directory.  Watching the
                # atomically-replaced config/holiday files alongside it made
                # systemd intermittently lose the trigger event (re-arming a
                # replaced file watch raced with our trigger write); the
                # single directory watch is reliable for create/append/rename.
                # Manual external edits without a trigger are still picked up
                # by the once-per-minute timer.
                f"PathChanged={watched_sync}",
                "Unit=autopower-tick.service",
                "",
                "[Install]",
                "WantedBy=multi-user.target",
                "",
            ]
        )
        return {
            "autopower-rtc.service": rtc_service,
            "autopower-tick.service": tick_service,
            "autopower-tick.timer": tick_timer,
            "autopower-tick.path": tick_path,
        }

    def _ensure_sync_dir(self, var_dir: Path) -> Path:
        """Create the dedicated notification directory + trigger file.

        The Web service writes config/holiday data atomically (temp + rename),
        which systemd's PathChanged/PathModified does not reliably observe.
        After every atomic write it appends to ``.autopower-sync/trigger`` in
        place; systemd watches the dedicated directory and reliably triggers
        on the resulting entry/content changes.  The directory and file are
        owned by the same user as ``var_dir`` so the non-root Web service can
        update them.
        """

        sync_dir = var_dir / SYNC_DIR_NAME
        try:
            st = os.lstat(os.fspath(sync_dir))
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise ExecutorError(f"无法检查同步目录 {sync_dir}：{exc}") from exc
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise ExecutorError(f"同步目录不允许是符号链接：{sync_dir}")
            if not stat.S_ISDIR(st.st_mode):
                raise ExecutorError(f"同步路径必须是目录：{sync_dir}")
        else:
            try:
                dir_st = os.stat(os.fspath(var_dir))
                os.mkdir(os.fspath(sync_dir), 0o750)
                chown = getattr(os, "chown", None)
                if callable(chown):
                    chown(os.fspath(sync_dir), dir_st.st_uid, dir_st.st_gid)
                os.chmod(os.fspath(sync_dir), 0o750)
            except OSError as exc:
                raise ExecutorError(f"无法创建同步目录 {sync_dir}：{exc}") from exc

        path = sync_dir / TRIGGER_FILE_NAME
        try:
            st = os.lstat(os.fspath(path))
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise ExecutorError(f"无法检查触发文件 {path}：{exc}") from exc
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise ExecutorError(f"触发文件不允许是符号链接：{path}")
            if not stat.S_ISREG(st.st_mode):
                raise ExecutorError(f"触发文件必须是普通文件：{path}")
            return path

        try:
            dir_st = os.stat(os.fspath(var_dir))
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            for flag_name in ("O_NOFOLLOW", "O_BINARY"):
                flags |= getattr(os, flag_name, 0)
            fd = os.open(os.fspath(path), flags, 0o644)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ExecutorError(f"触发文件必须是普通文件：{path}")
            finally:
                os.close(fd)
            chown = getattr(os, "chown", None)
            if callable(chown):
                chown(os.fspath(path), dir_st.st_uid, dir_st.st_gid)
            os.chmod(os.fspath(path), 0o644)
        except ExecutorError:
            raise
        except OSError as exc:
            raise ExecutorError(f"无法创建触发文件 {path}：{exc}") from exc
        return path

    # -- install / uninstall -----------------------------------------------

    def _stop_units(self, names: Sequence[str]) -> None:
        for name in names:
            ok, message = self._systemctl(["stop", name])
            if not ok:
                raise ExecutorError(f"停止单元 {name} 失败：{message}")

    def _disable_units(self, names: Sequence[str]) -> None:
        for name in names:
            ok, message = self._systemctl(["disable", name])
            if not ok:
                raise ExecutorError(f"禁用单元 {name} 失败：{message}")

    def _remove_unit_entry(self, path: Path) -> None:
        if not os.path.lexists(os.fspath(path)):
            return
        if os.path.isdir(os.fspath(path)) and not os.path.islink(os.fspath(path)):
            raise ExecutorError(f"无法删除单元文件 {path}：目标是目录")
        try:
            os.unlink(os.fspath(path))
        except OSError as exc:
            raise ExecutorError(f"无法删除单元文件 {path}：{exc}") from exc

    def _remove_wants_links(
        self, systemd_dir: Path, names: Iterable[str]
    ) -> None:
        """Best-effort removal of ``*.wants/<unit>`` enable links.

        ``systemctl disable`` normally removes these already; this is a safety
        net for legacy units whose disable call failed and for stale links.
        Only entries matching our own unit names are touched.
        """

        name_list = list(dict.fromkeys(names))
        if not name_list:
            return
        try:
            wants_dirs = sorted(systemd_dir.glob("*.wants"))
        except OSError:
            return
        for wants_dir in wants_dirs:
            if wants_dir.is_symlink() or not wants_dir.is_dir():
                continue
            for name in name_list:
                link = wants_dir / name
                if not os.path.lexists(os.fspath(link)):
                    continue
                if os.path.isdir(os.fspath(link)) and not os.path.islink(
                    os.fspath(link)
                ):
                    continue
                try:
                    os.unlink(os.fspath(link))
                except OSError:
                    pass

    def install(self) -> None:
        """Install systemd units and VERSION into the root copy.

        The caller is expected to have copied ``autopower_core.py`` and
        ``autopower_executor.py`` into ``lib_dir`` already.  Does *not* run a
        tick/poweroff directly; the enabled rtc unit executes ``on-boot``.
        """

        self.require_root()
        var_dir = self._resolve_var_dir(for_install=True)
        lib_dir = self._resolve_absolute(self.lib_dir, "lib_dir")
        systemd_dir = self._resolve_absolute(self.systemd_dir, "systemd_dir")

        legacy_existing = [
            name
            for name in LEGACY_UNIT_NAMES
            if os.path.lexists(os.fspath(systemd_dir / name))
        ]
        new_existing = [
            name
            for name in UNIT_STOP_ORDER
            if name in NEW_UNIT_NAMES
            and os.path.lexists(os.fspath(systemd_dir / name))
        ]

        # If any unit file already exists on disk, reload systemd first so the
        # following stop/disable acts on loaded units.  This also makes a
        # retry after a previous install that failed between writing files and
        # its final daemon-reload work instead of failing with "Unit not
        # loaded".  Fresh installs skip this call.
        if legacy_existing or new_existing:
            ok, message = self._systemctl(["daemon-reload"])
            if not ok:
                raise ExecutorError(message)

        # 1. Remove legacy 1.x units: stop -> disable -> delete.  Stop/disable
        # are best effort here: a 1.x unit's ExecStop may reference scripts the
        # 2.0 package has already removed, which makes "systemctl stop" fail;
        # the unit file and enable links must still be removed so migration can
        # complete.  Real failures for the new units stay fatal below.
        for name in legacy_existing:
            ok, message = self._systemctl(["stop", name])
            if not ok:
                print(
                    f"警告：停止旧单元 {name} 失败，继续清理：{message}",
                    file=sys.stderr,
                )
        for name in [
            name for name in UNIT_DISABLE_ORDER if name in legacy_existing
        ]:
            ok, message = self._systemctl(["disable", name])
            if not ok:
                print(
                    f"警告：禁用旧单元 {name} 失败，继续清理：{message}",
                    file=sys.stderr,
                )
        for name in legacy_existing:
            self._remove_unit_entry(systemd_dir / name)
        self._remove_wants_links(systemd_dir, LEGACY_UNIT_NAMES)

        # 2. Stop/disable already installed same-name units before replacing.
        self._stop_units(new_existing)
        self._disable_units(
            [name for name in UNIT_DISABLE_ORDER if name in new_existing]
        )

        # 3. Write VERSION and the four unit files (0644, atomic replace).
        self._ensure_dir(lib_dir, 0o755)
        self._atomic_write(
            lib_dir / VERSION_FILE_NAME,
            (core.EXECUTOR_VERSION + "\n").encode("utf-8"),
            0o644,
        )
        self._ensure_sync_dir(var_dir)
        units = self._render_units(var_dir, lib_dir)
        for name in NEW_UNIT_NAMES:
            self._atomic_write(
                systemd_dir / name, units[name].encode("utf-8"), 0o644
            )

        # 4. Reload and enable.  Never invoke a tick/poweroff directly here.
        ok, message = self._systemctl(["daemon-reload"])
        if not ok:
            raise ExecutorError(message)
        ok, message = self._systemctl(["enable", "--now", *ENABLE_UNITS])
        if not ok:
            raise ExecutorError(message)

    def _protected_paths(self) -> list[Path]:
        protected: list[Path] = []
        protected.append(Path(os.path.abspath(os.sep)))
        for value, label in ((self.systemd_dir, "systemd"),):
            try:
                protected.append(
                    Path(os.path.normpath(os.path.abspath(os.fspath(value))))
                )
            except TypeError:
                pass
        if self.var_dir is not None:
            try:
                raw = os.fspath(self.var_dir)
            except TypeError:
                raw = None
            if isinstance(raw, str) and raw:
                protected.append(
                    Path(os.path.normpath(os.path.abspath(raw)))
                )
                protected.append(Path(os.path.realpath(raw)))
        return protected

    def _remove_owned_dir(self, directory: Path, label: str) -> None:
        """Remove an executor-owned directory without touching app data."""

        if not os.path.isabs(os.fspath(directory)):
            raise ExecutorError(f"{label}必须是绝对路径：{directory}")
        candidate = Path(os.path.normpath(os.fspath(directory)))

        for protected in self._protected_paths():
            if _same_path(candidate, protected):
                raise ExecutorError(
                    f"拒绝删除{label} {candidate}：与受保护路径 {protected} 冲突"
                )
            if _is_ancestor(candidate, protected):
                raise ExecutorError(
                    f"拒绝删除{label} {candidate}：包含受保护路径 {protected}"
                )

        if not os.path.lexists(os.fspath(candidate)):
            return
        if os.path.islink(os.fspath(candidate)):
            # Remove the link itself only; never follow it.
            try:
                os.unlink(os.fspath(candidate))
            except OSError as exc:
                raise ExecutorError(f"无法删除{label} {candidate}：{exc}") from exc
            return
        if not os.path.isdir(os.fspath(candidate)):
            try:
                os.unlink(os.fspath(candidate))
            except OSError as exc:
                raise ExecutorError(f"无法删除{label} {candidate}：{exc}") from exc
            return
        try:
            shutil.rmtree(os.fspath(candidate))
        except OSError as exc:
            raise ExecutorError(f"无法删除{label} {candidate}：{exc}") from exc

    def uninstall(self) -> None:
        """Stop/disable units, clear RTC, and remove executor-owned files only.

        App configuration and holiday data under ``var_dir`` are never
        touched.  All cleanup steps are attempted even if an earlier step
        fails; a single clear error is raised at the end.
        """

        self.require_root()
        errors: list[str] = []
        lib_dir = self._resolve_absolute(self.lib_dir, "lib_dir")
        state_dir = self._resolve_absolute(self.state_dir, "state_dir")
        systemd_dir = self._resolve_absolute(self.systemd_dir, "systemd_dir")

        # 1. Stop/disable known units that are actually present.
        present_stop = [
            name
            for name in UNIT_STOP_ORDER
            if os.path.lexists(os.fspath(systemd_dir / name))
        ]
        for name in present_stop:
            ok, message = self._systemctl(["stop", name])
            if not ok:
                errors.append(f"停止单元 {name} 失败：{message}")
        present_disable = [
            name for name in UNIT_DISABLE_ORDER if name in present_stop
        ]
        for name in present_disable:
            ok, message = self._systemctl(["disable", name])
            if not ok:
                errors.append(f"禁用单元 {name} 失败：{message}")

        # 2. Clear the hardware alarm only after the RTC unit was stopped, so
        # its ExecStop=on-shutdown cannot re-arm the alarm afterwards.
        ok, message = self._rtcwake_disable()
        if not ok:
            errors.append(message)

        # 3. Delete own unit files (known names + autopower-* patterns) and
        # legacy units.  Never follow symlinks; never delete directories here.
        unit_paths: dict[str, Path] = {}
        for name in (*NEW_UNIT_NAMES, *LEGACY_UNIT_NAMES):
            unit_paths[name] = systemd_dir / name
        try:
            for pattern in UNIT_GLOB_PATTERNS:
                for entry in sorted(systemd_dir.glob(pattern)):
                    unit_paths.setdefault(entry.name, entry)
        except OSError as exc:
            errors.append(f"无法枚举单元文件：{exc}")
        for path in unit_paths.values():
            try:
                self._remove_unit_entry(path)
            except ExecutorError as exc:
                errors.append(str(exc))
        self._remove_wants_links(systemd_dir, unit_paths.keys())

        # 4. Remove only executor-owned directories (never var_dir).
        for label, directory in (
            ("执行器目录", lib_dir),
            ("状态目录", state_dir),
        ):
            try:
                self._remove_owned_dir(directory, label)
            except ExecutorError as exc:
                errors.append(str(exc))

        # 5. Reload systemd so removed/modified units are forgotten.
        ok, message = self._systemctl(["daemon-reload"])
        if not ok:
            errors.append(message)

        if errors:
            raise ExecutorError("卸载未完全成功：" + "；".join(errors))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autopower_executor.py",
        description="AutoPower 最小权限 root 执行器（只执行固定调度动作）",
    )
    sub = parser.add_subparsers(dest="mode", required=True, metavar="MODE")

    on_boot = sub.add_parser("on-boot", help="开机时设置 RTC 并写入状态（绝不关机）")
    on_boot.add_argument("--var-dir", required=True, metavar="DIR")

    tick = sub.add_parser("tick", help="每分钟调度 tick：更新 RTC、精确分钟触发关机")
    tick.add_argument("--var-dir", required=True, metavar="DIR")

    on_shutdown = sub.add_parser(
        "on-shutdown", help="关机时设置下一次 RTC 唤醒或清除闹钟"
    )
    on_shutdown.add_argument("--var-dir", required=True, metavar="DIR")

    install = sub.add_parser("install", help="安装/更新 systemd 单元与 VERSION")
    install.add_argument("--var-dir", required=True, metavar="DIR")

    sub.add_parser("uninstall", help="停止并卸载执行器系统单元与自身文件")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    euid_fn: Callable[[], int] = _default_euid,
    **executor_options: Any,
) -> int:
    """CLI entry point.  Returns the process exit code.

    Production callers pass no options; tests inject paths and command stubs
    through ``executor_options`` (forwarded to :class:`Executor`).
    """

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    options = dict(executor_options)
    options["euid_fn"] = euid_fn
    if args.mode != "uninstall":
        options["var_dir"] = args.var_dir

    try:
        executor = Executor(**options)
        executor.require_root()
        if args.mode == "on-boot":
            return executor.on_boot()
        if args.mode == "tick":
            return executor.tick()
        if args.mode == "on-shutdown":
            return executor.on_shutdown()
        if args.mode == "install":
            executor.install()
            return 0
        if args.mode == "uninstall":
            executor.uninstall()
            return 0
        raise ExecutorError(f"未知模式：{args.mode}")
    except ExecutorError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
