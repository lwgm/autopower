"""Holiday data fetch, validation, caching and refresh for AutoPower."""

from __future__ import annotations

import copy
from datetime import date, datetime
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from autopower_core import (
    HolidayCalendar,
    ValidationError,
    empty_calendar,
    format_local,
    parse_holiday_document,
)

DOCUMENT_VERSION = 1
MAX_DATA_BYTES = 2 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT = 15.0
DEFAULT_REFRESH_INTERVAL = 6 * 60 * 60
DEFAULT_RETRY_INTERVAL = 15 * 60
SOURCE_URLS = (
    "https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
    "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json",
)
USER_AGENT = "AutoPower/2.0 (+fnOS)"
SYNC_DIR_NAME = ".autopower-sync"
TRIGGER_FILE_NAME = "trigger"

_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class HolidayFetchError(RuntimeError):
    """Raised when no upstream holiday source can be fetched and validated."""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_days(days: Any, expected_year: int) -> list[dict]:
    if not isinstance(days, list):
        raise ValidationError("days 必须是数组")
    if not days:
        raise ValidationError("节假日数据为空")
    if len(days) > 1000:
        raise ValidationError("节假日数据条目过多")

    normalized: list[dict] = []
    seen: set[date] = set()
    for item in days:
        if not isinstance(item, dict):
            raise ValidationError("节假日条目必须是对象")
        raw_date = item.get("date")
        if not isinstance(raw_date, str) or not _DATE_RE.fullmatch(raw_date):
            raise ValidationError("节假日日期必须是 YYYY-MM-DD")
        try:
            day = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise ValidationError(f"节假日日期无效：{raw_date}") from exc
        if day.year != expected_year:
            raise ValidationError(
                f"{expected_year} 年数据包含其他年份日期：{raw_date}"
            )
        if day in seen:
            raise ValidationError(f"节假日日期重复：{raw_date}")
        seen.add(day)

        is_off = item.get("isOffDay")
        if not isinstance(is_off, bool):
            raise ValidationError(f"{raw_date} 的 isOffDay 必须是布尔值")
        raw_name = item.get("name", "")
        name = "" if raw_name is None else raw_name
        if not isinstance(name, str):
            raise ValidationError(f"{raw_date} 的 name 必须是字符串")
        normalized.append(
            {"date": day.isoformat(), "isOffDay": is_off, "name": name}
        )

    normalized.sort(key=lambda entry: entry["date"])
    return normalized


def validate_year_document(data: Any, expected_year: int) -> dict:
    """Validate a holiday-cn year JSON document and return a normalized entry."""

    if not _is_strict_int(expected_year) or expected_year < 1900:
        raise ValidationError("年份参数无效")
    if not isinstance(data, dict):
        raise ValidationError("节假日数据必须是 JSON 对象")
    year = data.get("year")
    if not _is_strict_int(year) or year != expected_year:
        raise ValidationError("节假日数据年份不匹配")
    days = _normalize_days(data.get("days"), expected_year)
    return {"days": days}


def _default_fetcher(year: int) -> dict:
    return http_fetch_year(year)


def http_fetch_year(
    year: int,
    *,
    timeout: float = HTTP_TIMEOUT,
    opener: Any = None,
) -> dict:
    """Fetch one year from the first working upstream source.

    Returns ``{"days": [...], "source": url}``.  HTTP errors, invalid JSON and
    structurally invalid holiday files are treated as failures so an error page
    can never be cached as holiday data.
    """

    errors: list[str] = []
    active_opener = opener or urllib.request.build_opener()
    for template in SOURCE_URLS:
        url = template.format(year=year)
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            response = active_opener.open(request, timeout=timeout)
            try:
                raw = response.read(MAX_SOURCE_BYTES + 1)
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
            if len(raw) > MAX_SOURCE_BYTES:
                raise ValidationError("响应内容过大")
            text = raw.decode("utf-8-sig")
            data = json.loads(text)
            normalized = validate_year_document(data, year)
            return {"days": normalized["days"], "source": url}
        except urllib.error.HTTPError as exc:
            errors.append(f"{url}: HTTP {exc.code}")
        except urllib.error.URLError as exc:
            errors.append(f"{url}: {exc.reason}")
        except (ValidationError, ValueError, UnicodeDecodeError) as exc:
            errors.append(f"{url}: {exc}")
        except OSError as exc:
            errors.append(f"{url}: {exc}")
        except Exception as exc:  # keep trying the fallback source
            errors.append(f"{url}: {exc}")

    raise HolidayFetchError("；".join(errors) or "节假日数据下载失败")


def _atomic_write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    ).encode("utf-8")
    fd, temp_name = tempfile.mkstemp(
        prefix=".holiday-data-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _notify_executor(var_dir: Path, log: logging.Logger) -> None:
    """Append to the in-place trigger file watched by the systemd path unit.

    Atomic replacement of holiday-data.json is not reliably observed by
    systemd PathChanged/PathModified, so the Web service nudges the path unit
    via a small in-place write after the atomic write completes.
    """

    sync_dir = Path(var_dir) / SYNC_DIR_NAME
    path = sync_dir / TRIGGER_FILE_NAME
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
        log.warning("无法通知执行器立即同步（%s）；将在下一分钟同步", exc)


def _read_limited_json(path: Path, max_bytes: int) -> dict:
    try:
        stat = path.stat()
    except OSError as exc:
        raise ValidationError(f"无法读取文件：{exc}") from exc
    if stat.st_size > max_bytes:
        raise ValidationError("文件大小超过限制")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValidationError(f"无法读取文件：{exc}") from exc
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(f"不是合法 JSON：{exc}") from exc


def legacy_edf_to_document(path: Path, *, now: datetime | None = None) -> dict:
    """Convert the old one-year ``edf.json`` format to the new aggregate document."""

    data = _read_limited_json(path, MAX_DATA_BYTES)
    if not isinstance(data, dict):
        raise ValidationError("旧节假日文件格式无效")
    year = data.get("year")
    if not _is_strict_int(year):
        raise ValidationError("旧节假日文件缺少年份")
    days = _normalize_days(data.get("days"), year)
    current = (now or datetime.now()).replace(microsecond=0)
    stamp = format_local(current)
    return {
        "schemaVersion": DOCUMENT_VERSION,
        "updatedAt": stamp,
        "years": {
            str(year): {
                "fetchedAt": stamp,
                "source": "legacy edf.json",
                "days": days,
            }
        },
    }


class HolidayStore:
    """Owns the app's holiday cache and its background refresh thread."""

    def __init__(
        self,
        var_dir: str | os.PathLike[str],
        *,
        fetcher: Callable[[int], dict | None] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        log: logging.Logger | None = None,
        refresh_interval: float = DEFAULT_REFRESH_INTERVAL,
        retry_interval: float = DEFAULT_RETRY_INTERVAL,
    ) -> None:
        self.var_dir = Path(var_dir)
        self.data_path = self.var_dir / "holiday-data.json"
        self.legacy_path = self.var_dir / "edf.json"
        self._fetcher = fetcher or _default_fetcher
        self._now_fn = now_fn or (lambda: datetime.now().replace(microsecond=0))
        self._log = log or logging.getLogger("autopower.holidays")
        self._refresh_interval = max(1.0, float(refresh_interval))
        self._retry_interval = max(1.0, float(retry_interval))

        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._loaded = False
        self._document: dict | None = None
        self._calendar: HolidayCalendar = empty_calendar()
        self._last_attempt_at: str | None = None
        self._last_error: str | None = None

    def _now(self) -> datetime:
        value = self._now_fn()
        if not isinstance(value, datetime):
            raise TypeError("now_fn 必须返回 datetime")
        return value.replace(microsecond=0)

    def _set_calendar_from_document_locked(self, document: dict | None) -> None:
        if document is None:
            self._document = None
            self._calendar = empty_calendar()
            return
        calendar = parse_holiday_document(document)
        self._document = document
        self._calendar = calendar

    def _load_from_disk_locked(self) -> None:
        if self.data_path.exists():
            try:
                document = _read_limited_json(self.data_path, MAX_DATA_BYTES)
                calendar = parse_holiday_document(document)
            except (ValidationError, OSError) as exc:
                self._document = None
                self._calendar = empty_calendar()
                self._last_error = f"节假日缓存无效：{exc}"
                self._log.warning("节假日缓存无效：%s", exc)
                return
            self._document = document
            self._calendar = calendar
            return

        if self.legacy_path.exists():
            try:
                now = self._now()
                document = legacy_edf_to_document(self.legacy_path, now=now)
                _atomic_write_json(self.data_path, document)
                _notify_executor(self.var_dir, self._log)
                self._document = document
                self._calendar = parse_holiday_document(document)
                self._last_error = None
                self._log.info("已从旧 edf.json 迁移节假日数据")
            except (ValidationError, OSError) as exc:
                self._document = None
                self._calendar = empty_calendar()
                self._last_error = f"旧节假日数据迁移失败：{exc}"
                self._log.warning("旧节假日数据迁移失败：%s", exc)
            return

        self._document = None
        self._calendar = empty_calendar()

    def load_calendar(self) -> HolidayCalendar:
        with self._lock:
            if not self._loaded:
                self._load_from_disk_locked()
                self._loaded = True
            return self._calendar

    def _normalize_fetched_entry(self, raw_entry: Any, year: int) -> dict:
        if raw_entry is None:
            raise ValidationError("数据未发布或下载失败")
        if not isinstance(raw_entry, dict):
            raise ValidationError("下载结果格式无效")
        if "days" in raw_entry:
            days = _normalize_days(raw_entry.get("days"), year)
            source = raw_entry.get("source", "")
        else:
            validated = validate_year_document(raw_entry, year)
            days = validated["days"]
            source = raw_entry.get("source", "")
        if not isinstance(source, str):
            source = ""
        return {"days": days, "source": source}

    def _build_status_locked(self) -> dict:
        now = self._now()
        calendar = self._calendar
        target_years = (now.year, now.year + 1)
        return {
            "years": sorted(calendar.years),
            "updated_at": calendar.updated_at or None,
            "last_attempt_at": self._last_attempt_at,
            "last_error": self._last_error,
            "next_year": target_years[1],
            "missing_years": [
                year for year in target_years if year not in calendar.years
            ],
        }

    def status(self) -> dict:
        with self._lock:
            if not self._loaded:
                self._load_from_disk_locked()
                self._loaded = True
            return self._build_status_locked()

    def refresh_sync(self) -> dict:
        self.load_calendar()
        now = self._now()
        target_years = (now.year, now.year + 1)
        stamp = format_local(now)

        with self._refresh_lock:
            with self._lock:
                existing = copy.deepcopy(self._document) if self._document else None
            merged_years: dict[str, dict] = (
                copy.deepcopy(existing["years"]) if existing else {}
            )
            errors: list[str] = []
            fetched: list[int] = []

            for year in target_years:
                try:
                    raw_entry = self._fetcher(year)
                    entry = self._normalize_fetched_entry(raw_entry, year)
                except Exception as exc:
                    message = f"{year} 年：{exc}"
                    errors.append(message)
                    self._log.warning("节假日数据获取失败：%s", message)
                    continue
                merged_years[str(year)] = {
                    "fetchedAt": stamp,
                    "source": entry["source"],
                    "days": entry["days"],
                }
                fetched.append(year)

            for year_key in list(merged_years):
                if year_key.isdigit() and int(year_key, 10) < now.year:
                    merged_years.pop(year_key, None)

            written = False
            if fetched:
                document = {
                    "schemaVersion": DOCUMENT_VERSION,
                    "updatedAt": stamp,
                    "years": merged_years,
                }
                try:
                    _atomic_write_json(self.data_path, document)
                    calendar = parse_holiday_document(document)
                except (ValidationError, OSError) as exc:
                    message = f"写入节假日缓存失败：{exc}"
                    errors.append(message)
                    self._log.error("%s", message)
                else:
                    _notify_executor(self.var_dir, self._log)
                    with self._lock:
                        self._document = document
                        self._calendar = calendar
                    written = True

            error_text = "；".join(errors) if errors else None
            if error_text and len(error_text) > 500:
                error_text = error_text[:497] + "..."
            with self._lock:
                self._last_attempt_at = stamp
                self._last_error = error_text
                return {
                    **self._build_status_locked(),
                    "fetched": fetched,
                    "written": written,
                }

    def _background_loop(self) -> None:
        delay = 0.0
        while not self._stop_event.wait(delay):
            status: dict = {}
            try:
                status = self.refresh_sync()
            except Exception as exc:
                with self._lock:
                    self._last_attempt_at = format_local(self._now())
                    self._last_error = f"后台刷新异常：{exc}"
                self._log.exception("节假日后台刷新异常：%s", exc)
            needs_retry = bool(
                not status.get("years")
                or status.get("missing_years")
                or status.get("last_error")
            )
            delay = self._retry_interval if needs_retry else self._refresh_interval

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._background_loop,
                name="AutoPower-HolidayRefresh",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
