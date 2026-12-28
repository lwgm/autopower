"""Pure scheduling core for AutoPower.

This module contains no system-specific side effects.  Both the package-user
web service and the root executor import it, so every scheduling decision is
made by the same code path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import re
from typing import Any, Mapping

LOOKAHEAD_DAYS = 32
EXECUTOR_VERSION = "2.0.0"
MAX_RULES = 32

ALLOWED_ACTIONS = ("ON", "OFF")
ALLOWED_DAYS = tuple(str(i) for i in range(1, 8))
_TIME_RE = re.compile(r"^[0-9]{1,2}$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class ValidationError(ValueError):
    """Raised when a configuration or holiday document is invalid."""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_clock_value(value: Any, *, field_name: str, maximum: int) -> str:
    if _is_strict_int(value):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not _TIME_RE.fullmatch(text):
            raise ValidationError(f"{field_name} 必须是数字时间值")
        number = int(text, 10)
    else:
        raise ValidationError(f"{field_name} 必须是 0-{maximum} 的数字")

    if number < 0 or number > maximum:
        raise ValidationError(f"{field_name} 必须在 0-{maximum} 之间")
    return f"{number:02d}"


def _normalize_day_types(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, list):
        raw_items = value
    else:
        raise ValidationError("dayType 必须是星期字符串或字符串数组")

    days: set[str] = set()
    for item in raw_items:
        if _is_strict_int(item):
            token = str(item)
        elif isinstance(item, str):
            token = item.strip()
        else:
            raise ValidationError("dayType 只能包含 1-7 的星期值")

        if token == "workday":
            days.update(("1", "2", "3", "4", "5"))
        elif token == "holiday":
            days.update(("6", "7"))
        elif token in ALLOWED_DAYS:
            days.add(token)
        else:
            raise ValidationError("dayType 只能包含 1-7 的星期值")

    if not days:
        raise ValidationError("dayType 不能为空")
    return sorted(days, key=int)


def _normalize_action(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("powerAction 必须是 ON 或 OFF")
    action = value.strip().upper()
    if action not in ALLOWED_ACTIONS:
        raise ValidationError("powerAction 必须是 ON 或 OFF")
    return action


def _normalize_rule(raw_rule: Any) -> dict:
    if not isinstance(raw_rule, dict):
        raise ValidationError("每条规则必须是对象")

    if "dayType" in raw_rule:
        raw_days = raw_rule["dayType"]
    elif "dayTypes" in raw_rule:
        raw_days = raw_rule["dayTypes"]
    else:
        raise ValidationError("规则缺少 dayType")

    if "powerAction" not in raw_rule:
        raise ValidationError("规则缺少 powerAction")
    if "hour" not in raw_rule or "minute" not in raw_rule:
        raise ValidationError("规则缺少 hour 或 minute")

    skip_holidays = raw_rule.get("skipHolidays", False)
    if not isinstance(skip_holidays, bool):
        raise ValidationError("skipHolidays 必须是布尔值")

    return {
        "dayType": _normalize_day_types(raw_days),
        "powerAction": _normalize_action(raw_rule["powerAction"]),
        "hour": _normalize_clock_value(
            raw_rule["hour"], field_name="hour", maximum=23
        ),
        "minute": _normalize_clock_value(
            raw_rule["minute"], field_name="minute", maximum=59
        ),
        "skipHolidays": skip_holidays,
    }


def normalize_config(raw: Any, *, require_enabled: bool = False) -> dict:
    """Validate and canonicalize a scheduler configuration.

    ``require_enabled=False`` is used when loading existing files and permits
    missing ``enabled``/``rules`` (treated as disabled/empty).  API writes use
    ``require_enabled=True`` so incomplete payloads cannot silently disable a
    feature.
    """

    if not isinstance(raw, dict):
        raise ValidationError("配置必须是 JSON 对象")

    if "enabled" in raw:
        enabled = raw["enabled"]
        if not isinstance(enabled, bool):
            raise ValidationError("enabled 必须是布尔值")
    else:
        if require_enabled:
            raise ValidationError("缺少 enabled 字段")
        enabled = False

    if "rules" in raw:
        raw_rules = raw["rules"]
        if not isinstance(raw_rules, list):
            raise ValidationError("rules 必须是数组")
    else:
        if require_enabled:
            raise ValidationError("缺少 rules 字段")
        raw_rules = []

    if len(raw_rules) > MAX_RULES:
        raise ValidationError(f"规则数量不能超过 {MAX_RULES} 条")

    rules: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    for index, raw_rule in enumerate(raw_rules, start=1):
        try:
            rule = _normalize_rule(raw_rule)
        except ValidationError as exc:
            raise ValidationError(f"第 {index} 条规则：{exc}") from exc
        for day in rule["dayType"]:
            pair = (day, rule["powerAction"])
            if pair in seen_pairs:
                raise ValidationError("同一日期类型与动作只能配置一条规则")
            seen_pairs.add(pair)
        rules.append(rule)

    return {"enabled": enabled, "rules": rules}


def canonical_json_bytes(config: dict) -> bytes:
    """Serialize a normalized configuration deterministically (without newline)."""

    normalized = normalize_config(config, require_enabled=False)
    return json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


@dataclass(frozen=True)
class HolidayCalendar:
    """Lookup table for official holiday rest days and make-up workdays."""

    off_days: frozenset[date] = field(default_factory=frozenset)
    work_days: frozenset[date] = field(default_factory=frozenset)
    names: Mapping[date, str] = field(default_factory=dict)
    years: frozenset[int] = field(default_factory=frozenset)
    updated_at: str = ""

    def is_off(self, day: date) -> bool:
        return day in self.off_days

    def covers(self, day: date) -> bool:
        return day.year in self.years

    def name_for(self, day: date) -> str:
        return self.names.get(day, "")


def empty_calendar() -> HolidayCalendar:
    return HolidayCalendar()


def _parse_iso_date(value: Any, *, context: str) -> date:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValidationError(f"{context} 的 date 必须是 YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"{context} 的 date 无效：{value}") from exc


def parse_holiday_document(doc: Any) -> HolidayCalendar:
    """Validate ``holiday-data.json`` content and build a HolidayCalendar."""

    if not isinstance(doc, dict):
        raise ValidationError("节假日数据必须是 JSON 对象")
    if doc.get("schemaVersion") != 1:
        raise ValidationError("节假日数据 schemaVersion 必须为 1")

    updated_at = doc.get("updatedAt", "")
    if not isinstance(updated_at, str):
        raise ValidationError("节假日数据 updatedAt 必须是字符串")

    years_obj = doc.get("years")
    if not isinstance(years_obj, dict):
        raise ValidationError("节假日数据 years 必须是对象")
    if not years_obj:
        raise ValidationError("节假日数据 years 不能为空")

    off_days: set[date] = set()
    work_days: set[date] = set()
    names: dict[date, str] = {}
    years: set[int] = set()
    total_days = 0

    for year_key, year_entry in years_obj.items():
        if not isinstance(year_key, str) or not year_key.isdigit() or len(year_key) != 4:
            raise ValidationError("节假日数据年份键必须是四位年份")
        year = int(year_key, 10)
        if not isinstance(year_entry, dict):
            raise ValidationError(f"{year} 年节假日条目必须是对象")
        days = year_entry.get("days")
        if not isinstance(days, list):
            raise ValidationError(f"{year} 年 days 必须是数组")
        if len(days) > 1000:
            raise ValidationError(f"{year} 年节假日条目过多")
        total_days += len(days)
        if total_days > 5000:
            raise ValidationError("节假日数据总条目过多")

        seen_in_year: set[date] = set()
        for item in days:
            if not isinstance(item, dict):
                raise ValidationError(f"{year} 年节假日条目必须是对象")
            day = _parse_iso_date(item.get("date"), context=f"{year} 年")
            if day.year != year:
                raise ValidationError(f"{year} 年数据包含其他年份日期：{day.isoformat()}")
            if day in seen_in_year:
                raise ValidationError(f"{year} 年节假日日期重复：{day.isoformat()}")
            seen_in_year.add(day)

            is_off = item.get("isOffDay")
            if not isinstance(is_off, bool):
                raise ValidationError(f"{day.isoformat()} 的 isOffDay 必须是布尔值")
            name = item.get("name", "")
            if name is None:
                name = ""
            if not isinstance(name, str):
                raise ValidationError(f"{day.isoformat()} 的 name 必须是字符串")

            if is_off:
                off_days.add(day)
            else:
                work_days.add(day)
            if name:
                names[day] = name
        years.add(year)

    return HolidayCalendar(
        off_days=frozenset(off_days),
        work_days=frozenset(work_days),
        names=names,
        years=frozenset(years),
        updated_at=updated_at,
    )


def _local_now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _normalize_action_for_lookup(action: str) -> str:
    if not isinstance(action, str):
        raise ValidationError("action 必须是 ON 或 OFF")
    normalized = action.strip().upper()
    if normalized not in ALLOWED_ACTIONS:
        raise ValidationError("action 必须是 ON 或 OFF")
    return normalized


def _rule_matches_day(rule: Mapping[str, Any], day: date) -> bool:
    return str(day.isoweekday()) in rule["dayType"]


def _rule_is_skipped(rule: Mapping[str, Any], day: date, calendar: HolidayCalendar) -> bool:
    return bool(rule["skipHolidays"]) and calendar.is_off(day)


def next_occurrence(
    config: dict,
    action: str,
    calendar: HolidayCalendar,
    now: datetime | None = None,
    *,
    horizon_days: int = LOOKAHEAD_DAYS,
) -> datetime | None:
    """Return the first enabled, eligible occurrence strictly after ``now``."""

    normalized_action = _normalize_action_for_lookup(action)
    normalized = normalize_config(config, require_enabled=False)
    if not normalized["enabled"]:
        return None
    if not _is_strict_int(horizon_days) or horizon_days < 1:
        raise ValueError("horizon_days 必须是正整数")

    current = now if now is not None else _local_now()
    if current.tzinfo is not None:
        raise ValueError("now 必须是本地 naive datetime")
    start_day = current.date()
    candidates: list[datetime] = []

    for offset in range(horizon_days):
        day = start_day + timedelta(days=offset)
        for rule in normalized["rules"]:
            if rule["powerAction"] != normalized_action:
                continue
            if not _rule_matches_day(rule, day):
                continue
            if _rule_is_skipped(rule, day, calendar):
                continue
            hour = int(rule["hour"], 10)
            minute = int(rule["minute"], 10)
            candidate = datetime.combine(day, time(hour=hour, minute=minute))
            if candidate > current:
                candidates.append(candidate)
        if candidates:
            return min(candidates)
    return None


def _missing_holiday_years(
    calendar: HolidayCalendar,
    start_day: date,
    horizon_days: int,
) -> list[int]:
    needed = {
        start_day.year,
        (start_day + timedelta(days=max(0, horizon_days - 1))).year,
    }
    return sorted(year for year in needed if year not in calendar.years)


def next_events(
    config: dict,
    calendar: HolidayCalendar,
    now: datetime | None = None,
    *,
    horizon_days: int = LOOKAHEAD_DAYS,
) -> dict:
    """Return next ON/OFF datetimes plus schedule/data warnings."""

    normalized = normalize_config(config, require_enabled=False)
    current = now if now is not None else _local_now()

    next_on = next_occurrence(
        normalized, "ON", calendar, current, horizon_days=horizon_days
    )
    next_off = next_occurrence(
        normalized, "OFF", calendar, current, horizon_days=horizon_days
    )

    warnings: list[str] = []
    if normalized["enabled"]:
        has_skip_rules = any(rule["skipHolidays"] for rule in normalized["rules"])
        if has_skip_rules:
            missing_years = _missing_holiday_years(
                calendar, current.date(), horizon_days
            )
            if missing_years:
                years_text = "、".join(str(year) for year in missing_years)
                warnings.append(
                    f"节假日数据缺少 {years_text} 年，法定节假日跳过可能不生效"
                )
        if any(rule["powerAction"] == "OFF" for rule in normalized["rules"]):
            if next_off is None:
                warnings.append(
                    f"未来 {horizon_days} 天内没有符合条件的关机时间"
                )
        if any(rule["powerAction"] == "ON" for rule in normalized["rules"]):
            if next_on is None:
                warnings.append(
                    f"未来 {horizon_days} 天内没有符合条件的开机时间"
                )

    return {"next_on": next_on, "next_off": next_off, "warnings": warnings}


def is_action_due(
    config: dict,
    action: str,
    calendar: HolidayCalendar,
    now: datetime | None = None,
) -> bool:
    """Whether an action rule matches the current local minute."""

    normalized_action = _normalize_action_for_lookup(action)
    normalized = normalize_config(config, require_enabled=False)
    if not normalized["enabled"]:
        return False

    current = now if now is not None else _local_now()
    if current.tzinfo is not None:
        raise ValueError("now 必须是本地 naive datetime")
    today = current.date()
    now_hm = (current.hour, current.minute)

    for rule in normalized["rules"]:
        if rule["powerAction"] != normalized_action:
            continue
        if not _rule_matches_day(rule, today):
            continue
        if _rule_is_skipped(rule, today, calendar):
            continue
        if (int(rule["hour"], 10), int(rule["minute"], 10)) == now_hm:
            return True
    return False


def format_local(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if not isinstance(dt, datetime):
        raise TypeError("dt 必须是 datetime 或 None")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def get_last_boot_time() -> datetime | None:
    """Read the kernel boot timestamp when available (Linux only)."""

    try:
        raw = Path("/proc/stat").read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        if not line.startswith("btime "):
            continue
        parts = line.split()
        if len(parts) != 2 or not parts[1].isdigit():
            return None
        try:
            return datetime.fromtimestamp(int(parts[1], 10)).replace(microsecond=0)
        except (OverflowError, OSError, ValueError):
            return None
    return None
