"""Unit tests for holiday fetching, validation and cache refresh."""

from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error

SERVER_DIR = Path(__file__).resolve().parents[1] / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

from autopower_core import ValidationError, parse_holiday_document  # noqa: E402
from autopower_holidays import (  # noqa: E402
    HolidayFetchError,
    HolidayStore,
    http_fetch_year,
    validate_year_document,
)


RAW_2026 = {
    "year": 2026,
    "days": [
        {"name": "元旦", "date": "2026-01-01", "isOffDay": True},
        {"name": "春节补班", "date": "2026-02-14", "isOffDay": False},
        {"name": "国庆节", "date": "2026-10-01", "isOffDay": True},
    ],
}
RAW_2027 = {
    "year": 2027,
    "days": [
        {"name": "元旦", "date": "2027-01-01", "isOffDay": True},
        {"name": "元旦", "date": "2027-01-03", "isOffDay": True},
        {"name": "春节补班", "date": "2027-02-14", "isOffDay": False},
        {"name": "春节", "date": "2027-02-13", "isOffDay": True},
    ],
}


class FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, limit: int = -1) -> bytes:
        return self._payload

    def close(self) -> None:
        return None


class FakeOpener:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request.full_url, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(outcome)


class ValidateYearTests(unittest.TestCase):
    def test_valid_document(self):
        normalized = validate_year_document(RAW_2027, 2027)
        self.assertEqual(len(normalized["days"]), 4)
        self.assertEqual(normalized["days"][0]["date"], "2027-01-01")
        self.assertTrue(normalized["days"][0]["isOffDay"])

    def test_invalid_documents(self):
        bad_cases = [
            b"<html>not json</html>",
            {"year": 2026, "days": RAW_2027["days"]},
            {"year": "2027", "days": RAW_2027["days"]},
            {"year": 2027, "days": []},
            {"year": 2027, "days": "not-a-list"},
            {
                "year": 2027,
                "days": [
                    {"date": "2027-01-01", "isOffDay": True},
                    {"date": "2027-01-01", "isOffDay": False},
                ],
            },
            {"year": 2027, "days": [{"date": "2026-01-01", "isOffDay": True}]},
            {"year": 2027, "days": [{"date": "2027-13-01", "isOffDay": True}]},
            {"year": 2027, "days": [{"date": "2027-01-01", "isOffDay": 1}]},
            {"year": 2027, "days": [{"date": "2027-01-01", "isOffDay": True, "name": 3}]},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises((ValidationError, ValueError, TypeError)):
                    validate_year_document(case, 2027)

    def test_http_fetch_uses_primary_source(self):
        opener = FakeOpener([json.dumps(RAW_2026).encode("utf-8")])
        result = http_fetch_year(2026, opener=opener, timeout=3.0)
        self.assertEqual(result["source"], "https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/2026.json")
        self.assertEqual(len(result["days"]), 3)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(opener.calls[0][1], 3.0)

    def test_http_fetch_falls_back_after_404(self):
        error_404 = urllib.error.HTTPError(
            "https://fastly.jsdelivr.net/x", 404, "Not Found", {}, None
        )
        opener = FakeOpener([error_404, json.dumps(RAW_2027).encode("utf-8")])
        result = http_fetch_year(2027, opener=opener)
        self.assertTrue(result["source"].startswith("https://raw.githubusercontent.com/"))
        self.assertEqual(len(opener.calls), 2)

    def test_http_fetch_never_returns_error_page(self):
        opener = FakeOpener([b"<html>404</html>", b"<html>404</html>"])
        with self.assertRaises(HolidayFetchError):
            http_fetch_year(2028, opener=opener)
        opener = FakeOpener(
            [
                json.dumps({"year": 2028, "days": []}).encode("utf-8"),
                json.dumps({"year": 2028, "days": []}).encode("utf-8"),
            ]
        )
        with self.assertRaises(HolidayFetchError):
            http_fetch_year(2028, opener=opener)


class HolidayStoreTests(unittest.TestCase):
    def test_legacy_edf_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)
            legacy = {"year": 2026, "days": RAW_2026["days"]}
            (var / "edf.json").write_text(
                json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
            )
            store = HolidayStore(
                var,
                fetcher=lambda year: (_ for _ in ()).throw(RuntimeError("offline")),
                now_fn=lambda: datetime(2026, 12, 27, 22, 0, 0),
            )
            calendar = store.load_calendar()
            self.assertEqual(calendar.years, {2026})
            self.assertTrue(calendar.is_off(datetime(2026, 1, 1).date()))
            self.assertTrue((var / "holiday-data.json").exists())
            document = json.loads((var / "holiday-data.json").read_text(encoding="utf-8"))
            self.assertEqual(document["schemaVersion"], 1)
            self.assertIn("2026", document["years"])
            self.assertEqual(store.status()["years"], [2026])
            self.assertEqual(store.status()["missing_years"], [2027])
            self.assertEqual(list(var.glob(".holiday-data-*")), [])

    def test_refresh_caches_current_and_next_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)

            def fetcher(year):
                if year == 2026:
                    return {"days": RAW_2026["days"], "source": "test-2026"}
                if year == 2027:
                    return {"days": RAW_2027["days"], "source": "test-2027"}
                raise HolidayFetchError(f"unexpected year {year}")

            store = HolidayStore(
                var,
                fetcher=fetcher,
                now_fn=lambda: datetime(2026, 12, 27, 22, 0, 0),
            )
            result = store.refresh_sync()
            self.assertEqual(result["years"], [2026, 2027])
            self.assertEqual(result["fetched"], [2026, 2027])
            self.assertEqual(result["missing_years"], [])
            self.assertIsNone(result["last_error"])
            calendar = store.load_calendar()
            self.assertTrue(calendar.is_off(datetime(2027, 1, 1).date()))
            self.assertEqual(calendar.years, {2026, 2027})
            document = json.loads((var / "holiday-data.json").read_text(encoding="utf-8"))
            self.assertEqual(set(document["years"]), {"2026", "2027"})
            self.assertEqual(document["years"]["2027"]["source"], "test-2027")
            parse_holiday_document(document)
            self.assertEqual(list(var.glob(".holiday-data-*")), [])
            trigger = var / ".autopower-sync" / "trigger"
            self.assertTrue(trigger.is_file())
            self.assertTrue(trigger.read_text(encoding="utf-8").strip())

    def test_year_rollover_prunes_old_year_and_tolerates_unpublished_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)
            clock = [datetime(2026, 12, 27, 22, 0, 0)]
            failing = {2028}

            def fetcher(year):
                if year in failing:
                    raise HolidayFetchError("HTTP 404")
                return {"days": RAW_2026["days"] if year == 2026 else RAW_2027["days"], "source": "test"}

            store = HolidayStore(var, fetcher=fetcher, now_fn=lambda: clock[0])
            store.refresh_sync()
            clock[0] = datetime(2027, 1, 1, 18, 0, 0)
            result = store.refresh_sync()
            self.assertEqual(result["years"], [2027])
            self.assertEqual(result["missing_years"], [2028])
            self.assertIn("2028", result["last_error"])
            document = json.loads((var / "holiday-data.json").read_text(encoding="utf-8"))
            self.assertEqual(set(document["years"]), {"2027"})
            calendar = store.load_calendar()
            self.assertTrue(calendar.covers(datetime(2027, 1, 1).date()))
            self.assertFalse(calendar.covers(datetime(2028, 1, 1).date()))

    def test_failed_refresh_preserves_existing_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)

            def initial(year):
                if year == 2026:
                    return {"days": RAW_2026["days"], "source": "test"}
                return {"days": RAW_2027["days"], "source": "test"}

            store = HolidayStore(
                var,
                fetcher=initial,
                now_fn=lambda: datetime(2026, 12, 27, 22, 0, 0),
            )
            store.refresh_sync()
            before = (var / "holiday-data.json").read_bytes()

            def broken(year):
                if year == 2026:
                    return {"days": RAW_2026["days"], "source": "test"}
                return {"days": "an error page", "source": "test"}

            store._fetcher = broken
            result = store.refresh_sync()
            self.assertEqual(result["years"], [2026, 2027])
            self.assertIn("2027", result["last_error"])
            self.assertEqual((var / "holiday-data.json").read_bytes(), before)
            calendar = store.load_calendar()
            self.assertTrue(calendar.is_off(datetime(2027, 2, 13).date()))

            def all_broken(year):
                raise HolidayFetchError("network down")

            store._fetcher = all_broken
            result = store.refresh_sync()
            self.assertEqual(result["fetched"], [])
            self.assertIn("network down", result["last_error"])
            self.assertEqual((var / "holiday-data.json").read_bytes(), before)
            self.assertEqual(store.status()["years"], [2026, 2027])

    def test_corrupt_cache_is_reported_and_repaired_by_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)
            (var / "holiday-data.json").write_text("{broken", encoding="utf-8")
            store = HolidayStore(
                var,
                fetcher=lambda year: {
                    "days": RAW_2026["days"] if year == 2026 else RAW_2027["days"],
                    "source": "test",
                },
                now_fn=lambda: datetime(2026, 12, 27, 22, 0, 0),
            )
            calendar = store.load_calendar()
            self.assertEqual(calendar.years, frozenset())
            self.assertIn("节假日缓存无效", store.status()["last_error"] or "")
            result = store.refresh_sync()
            self.assertEqual(result["years"], [2026, 2027])
            self.assertEqual(store.load_calendar().years, {2026, 2027})

    def test_missing_cache_fails_open_without_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)
            store = HolidayStore(
                var,
                fetcher=lambda year: (_ for _ in ()).throw(HolidayFetchError("offline")),
                now_fn=lambda: datetime(2026, 12, 27, 22, 0, 0),
            )
            self.assertEqual(store.load_calendar().years, frozenset())
            result = store.refresh_sync()
            self.assertEqual(result["fetched"], [])
            self.assertIn("offline", result["last_error"])
            self.assertFalse((var / "holiday-data.json").exists())
            self.assertEqual(list(var.glob(".holiday-data-*")), [])

    def test_background_thread_refreshes_and_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp)
            started = threading.Event()

            def fetcher(year):
                started.set()
                return {
                    "days": RAW_2026["days"] if year == 2026 else RAW_2027["days"],
                    "source": "test",
                }

            store = HolidayStore(
                var,
                fetcher=fetcher,
                now_fn=lambda: datetime(2026, 12, 27, 22, 0, 0),
                refresh_interval=60,
                retry_interval=60,
            )
            store.start()
            self.assertTrue(started.wait(3.0), "background refresh did not start")
            store.stop()
            self.assertEqual(store.load_calendar().years, {2026, 2027})
            self.assertIsNotNone(store.status()["last_attempt_at"])


if __name__ == "__main__":
    unittest.main()
