"""Unit tests for the pure AutoPower scheduling core."""

from datetime import date, datetime
import json
from pathlib import Path
import sys
import unittest

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

from autopower_core import (  # noqa: E402
    LOOKAHEAD_DAYS,
    ValidationError,
    canonical_json_bytes,
    empty_calendar,
    format_local,
    get_last_boot_time,
    is_action_due,
    next_events,
    next_occurrence,
    normalize_config,
    parse_holiday_document,
)


def make_calendar(year=2027):
    days = [
        {"date": "2027-01-01", "isOffDay": True, "name": "元旦"},
        {"date": "2027-01-02", "isOffDay": True, "name": "元旦"},
        {"date": "2027-01-03", "isOffDay": True, "name": "元旦"},
        {"date": "2027-01-31", "isOffDay": False, "name": "春节"},
        {"date": "2027-02-05", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-06", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-07", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-08", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-09", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-10", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-11", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-12", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-13", "isOffDay": True, "name": "春节"},
        {"date": "2027-02-14", "isOffDay": False, "name": "春节"},
    ]
    doc = {
        "schemaVersion": 1,
        "updatedAt": "2026-12-27 22:00:00",
        "years": {
            str(year): {"fetchedAt": "2026-12-27 22:00:00", "days": days}
        },
    }
    return parse_holiday_document(doc)


def rule(
    days,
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


def config(*rules, enabled=True):
    return {"enabled": enabled, "rules": list(rules)}


class NormalizeConfigTests(unittest.TestCase):
    def test_valid_config_is_canonicalized(self):
        raw = {
            "enabled": True,
            "rules": [
                {
                    "dayType": ["7", "1", "2", "1"],
                    "powerAction": "off",
                    "hour": 1,
                    "minute": "4",
                    "skipHolidays": True,
                    "priority": 1,
                }
            ],
        }
        result = normalize_config(raw, require_enabled=True)
        self.assertEqual(
            result,
            {
                "enabled": True,
                "rules": [
                    {
                        "dayType": ["1", "2", "7"],
                        "powerAction": "OFF",
                        "hour": "01",
                        "minute": "04",
                        "skipHolidays": True,
                    }
                ],
            },
        )

    def test_missing_optional_fields_default_false(self):
        result = normalize_config(
            {
                "enabled": True,
                "rules": [
                    {
                        "dayType": ["1"],
                        "powerAction": "ON",
                        "hour": "08",
                        "minute": "00",
                    }
                ],
            },
            require_enabled=True,
        )
        self.assertFalse(result["rules"][0]["skipHolidays"])

    def test_legacy_day_types_and_aliases(self):
        wd = normalize_config(
            {
                "rules": [
                    {
                        "dayTypes": "workday",
                        "powerAction": "ON",
                        "hour": "8",
                        "minute": "0",
                    }
                ]
            }
        )
        self.assertEqual(wd["rules"][0]["dayType"], ["1", "2", "3", "4", "5"])
        hd = normalize_config(
            {
                "smartSkip": True,
                "rules": [
                    {
                        "dayType": "holiday",
                        "powerAction": "OFF",
                        "hour": 23,
                        "minute": 59,
                    }
                ],
            }
        )
        self.assertEqual(hd["rules"][0]["dayType"], ["6", "7"])
        self.assertNotIn("smartSkip", hd)
        self.assertEqual(hd["rules"][0]["hour"], "23")

    def test_missing_enabled_and_rules_for_legacy_load(self):
        self.assertEqual(
            normalize_config({"rules": []}), {"enabled": False, "rules": []}
        )
        self.assertEqual(normalize_config({}), {"enabled": False, "rules": []})
        with self.assertRaises(ValidationError):
            normalize_config({}, require_enabled=True)
        with self.assertRaises(ValidationError):
            normalize_config({"enabled": True}, require_enabled=True)

    def test_invalid_enabled_and_rules(self):
        with self.assertRaises(ValidationError):
            normalize_config({"enabled": "true", "rules": []})
        with self.assertRaises(ValidationError):
            normalize_config({"enabled": True, "rules": {}})
        with self.assertRaises(ValidationError):
            normalize_config({"enabled": True, "rules": ["bad"]})
        with self.assertRaises(ValidationError):
            normalize_config(None)

    def test_invalid_action_and_days(self):
        for action in ("REBOOT", "", None, 1, ["ON"]):
            with self.assertRaises(ValidationError):
                normalize_config(
                    config(rule(["1"], action=action))
                )
        for days in ([], ["0"], ["8"], ["Mon"], [1, 2, 8], "random", [None]):
            with self.assertRaises(ValidationError):
                with_rule = rule(["1"])
                with_rule["dayType"] = days
                normalize_config(config(with_rule))

    def test_invalid_times_and_injection_strings_are_rejected(self):
        for bad_hour in ("24", "08a", "$(id)", "1+1", " ", None, False, 1.5, -1):
            with self.assertRaises(ValidationError):
                normalize_config(config(rule(["1"], hour=bad_hour)))
        for bad_minute in ("60", "00; id", "`id`", None, True, 60, -1):
            with self.assertRaises(ValidationError):
                normalize_config(config(rule(["1"], minute=bad_minute)))

    def test_skip_holidays_must_be_bool(self):
        for bad_value in (1, 0, "true", "false", None, []):
            with self.assertRaises(ValidationError):
                normalize_config(
                    config(rule(["1"], skip=bad_value))
                )

    def test_duplicate_day_action_pair_is_rejected(self):
        with self.assertRaises(ValidationError):
            normalize_config(
                config(
                    rule(["1", "2"], action="OFF"),
                    rule(["2", "3"], action="OFF"),
                )
            )
        # Same weekdays with different actions are allowed.
        ok = normalize_config(
            config(
                rule(["1", "2"], action="OFF"),
                rule(["1", "2"], action="ON"),
            )
        )
        self.assertEqual(len(ok["rules"]), 2)

    def test_rule_order_is_preserved(self):
        result = normalize_config(
            config(rule(["3"], action="ON"), rule(["1"], action="OFF"))
        )
        self.assertEqual(
            [entry["dayType"] for entry in result["rules"]], [["3"], ["1"]]
        )

    def test_canonical_json_is_deterministic(self):
        a = config(rule(["2", "1"], hour="8", minute="5"))
        b = config(rule(["1", "2"], hour="08", minute="05"))
        self.assertEqual(canonical_json_bytes(a), canonical_json_bytes(b))
        self.assertNotIn(b"\n", canonical_json_bytes(a))
        self.assertEqual(
            json.loads(canonical_json_bytes(a).decode("utf-8"))["rules"][0]["hour"],
            "08",
        )


class HolidayParsingTests(unittest.TestCase):
    def test_calendar_parses_and_exposes_names(self):
        calendar = make_calendar()
        self.assertEqual(calendar.years, {2027})
        self.assertTrue(calendar.is_off(date(2027, 1, 1)))
        self.assertTrue(calendar.covers(date(2027, 10, 1)))
        self.assertFalse(calendar.is_off(date(2027, 1, 9)))
        self.assertTrue(calendar.is_off(date(2027, 1, 2)))
        self.assertEqual(calendar.name_for(date(2027, 1, 1)), "元旦")
        self.assertEqual(calendar.name_for(date(2027, 1, 9)), "")
        self.assertIn(date(2027, 2, 14), calendar.work_days)

    def test_invalid_holiday_documents(self):
        base = {
            "schemaVersion": 1,
            "updatedAt": "x",
            "years": {
                "2027": {
                    "days": [
                        {"date": "2027-01-01", "isOffDay": True, "name": "元旦"}
                    ]
                }
            },
        }
        parse_holiday_document(base)

        cases = []
        bad = json.loads(json.dumps(base))
        bad["schemaVersion"] = 2
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["years"] = {}
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["years"]["2027"]["days"].append(
            {"date": "2027-01-01", "isOffDay": False, "name": ""}
        )
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["years"]["2027"]["days"][0]["isOffDay"] = 1
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["years"]["2027"]["days"][0]["date"] = "2026-01-01"
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["years"]["2027"]["days"][0]["date"] = "2027-13-01"
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["years"]["2027"]["days"] = "not-a-list"
        cases.append(bad)
        for case in cases:
            with self.assertRaises(ValidationError):
                parse_holiday_document(case)


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.cal = make_calendar()

    def test_holiday_skip_moves_daily_rule_to_next_workday(self):
        cfg = config(rule(["1", "2", "3", "4", "5", "6", "7"], "OFF", "18", "00", True))
        result = next_occurrence(cfg, "OFF", self.cal, datetime(2027, 1, 1, 0, 30))
        self.assertEqual(result, datetime(2027, 1, 4, 18, 0))

    def test_ordinary_weekend_is_not_treated_as_statutory_holiday(self):
        cfg = config(rule(["6"], "ON", "09", "00", True))
        result = next_occurrence(cfg, "ON", self.cal, datetime(2027, 1, 8, 12, 0))
        self.assertEqual(result, datetime(2027, 1, 9, 9, 0))

    def test_make_up_workday_is_executed_despite_skip(self):
        cfg = config(rule(["7"], "OFF", "20", "00", True))
        result = next_occurrence(cfg, "OFF", self.cal, datetime(2027, 2, 13, 23, 0))
        self.assertEqual(result, datetime(2027, 2, 14, 20, 0))

    def test_nine_day_spring_festival_requires_long_lookahead(self):
        cfg = config(rule(["1", "2", "3", "4", "5", "6", "7"], "OFF", "01", "40", True))
        now = datetime(2027, 2, 5, 0, 0)
        self.assertIsNone(
            next_occurrence(cfg, "OFF", self.cal, now, horizon_days=8)
        )
        result = next_occurrence(cfg, "OFF", self.cal, now)
        self.assertEqual(result, datetime(2027, 2, 14, 1, 40))

    def test_strictly_future_rule_time(self):
        cfg = config(rule(["1"], "ON", "18", "00"))
        self.assertEqual(
            next_occurrence(cfg, "ON", self.cal, datetime(2027, 3, 1, 17, 59, 59)),
            datetime(2027, 3, 1, 18, 0),
        )
        self.assertEqual(
            next_occurrence(cfg, "ON", self.cal, datetime(2027, 3, 1, 18, 0)),
            datetime(2027, 3, 8, 18, 0),
        )

    def test_disabled_feature_has_no_occurrence(self):
        cfg = config(rule(["1"], "ON", "08", "00"), enabled=False)
        self.assertIsNone(
            next_occurrence(cfg, "ON", self.cal, datetime(2027, 1, 4, 0, 0))
        )
        self.assertEqual(
            next_events(cfg, self.cal, datetime(2027, 1, 4, 0, 0)),
            {"next_on": None, "next_off": None, "warnings": []},
        )

    def test_action_filter_and_no_match(self):
        cfg = config(rule(["1"], "ON", "08", "00"))
        self.assertIsNone(
            next_occurrence(cfg, "OFF", self.cal, datetime(2027, 3, 1, 0, 0))
        )
        events = next_events(cfg, self.cal, datetime(2027, 3, 1, 0, 0))
        self.assertEqual(events["next_on"], datetime(2027, 3, 1, 8, 0))
        self.assertIsNone(events["next_off"])
        self.assertFalse(any("关机" in warning for warning in events["warnings"]))

    def test_lookahead_constant(self):
        self.assertEqual(LOOKAHEAD_DAYS, 32)

    def test_warning_when_holiday_year_data_missing(self):
        cfg = config(rule(["1"], "OFF", "01", "40", True))
        only_2026 = parse_holiday_document(
            {
                "schemaVersion": 1,
                "updatedAt": "x",
                "years": {
                    "2026": {
                        "days": [
                            {"date": "2026-01-01", "isOffDay": True, "name": "元旦"}
                        ]
                    }
                },
            }
        )
        events = next_events(
            cfg, only_2026, datetime(2026, 12, 27, 12, 0)
        )
        self.assertTrue(
            any("2027" in warning for warning in events["warnings"])
        )

    def test_no_eligible_warning_when_window_is_empty(self):
        cfg = config(rule(["1"], "ON", "08", "00"))
        events = next_events(
            cfg, empty_calendar(), datetime(2027, 3, 1, 9, 0), horizon_days=1
        )
        self.assertIsNone(events["next_on"])
        self.assertTrue(any("开机" in warning for warning in events["warnings"]))


class ActionDueTests(unittest.TestCase):
    def setUp(self):
        self.cal = make_calendar()

    def test_exact_minute_and_holiday_skip(self):
        cfg = config(rule(["1", "2", "3", "4", "5", "6", "7"], "OFF", "01", "40", True))
        self.assertFalse(
            is_action_due(cfg, "OFF", self.cal, datetime(2027, 1, 1, 1, 40, 0))
        )
        self.assertTrue(
            is_action_due(cfg, "OFF", self.cal, datetime(2027, 1, 4, 1, 40, 59))
        )
        self.assertFalse(
            is_action_due(cfg, "OFF", self.cal, datetime(2027, 1, 4, 1, 41, 0))
        )
        self.assertFalse(
            is_action_due(cfg, "ON", self.cal, datetime(2027, 1, 4, 1, 40, 0))
        )
        self.assertFalse(
            is_action_due(config(rule(["1"], "OFF", "01", "40"), enabled=False),
                          "OFF", self.cal, datetime(2027, 1, 4, 1, 40, 0))
        )

    def test_action_due_respects_weekday(self):
        cfg = config(rule(["7"], "ON", "18", "00", True))
        # 2027-03-07 is a Sunday; 2027-03-08 is Monday.
        self.assertTrue(
            is_action_due(cfg, "ON", self.cal, datetime(2027, 3, 7, 18, 0, 0))
        )
        self.assertFalse(
            is_action_due(cfg, "ON", self.cal, datetime(2027, 3, 8, 18, 0, 0))
        )


class MiscCoreTests(unittest.TestCase):
    def test_format_local(self):
        self.assertIsNone(format_local(None))
        self.assertEqual(
            format_local(datetime(2027, 1, 4, 18, 0, 5)), "2027-01-04 18:00:05"
        )
        with self.assertRaises(TypeError):
            format_local(date(2027, 1, 4))  # type: ignore[arg-type]

    def test_boot_time_never_raises(self):
        value = get_last_boot_time()
        self.assertTrue(value is None or isinstance(value, datetime))


if __name__ == "__main__":
    unittest.main()
