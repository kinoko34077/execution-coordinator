"""Offline representative tests for the shared annual snapshot candidate."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages/kinotch-time-policy/src"))
from kinotch_time_policy.holidays import DayKind, HolidaySnapshot
from kinotch_time_policy.evidence import _attach

DATA = json.loads((ROOT / "tests/fixtures/shared_holiday_notices.json").read_text(encoding="utf-8"))
OBSERVED = datetime(2026, 12, 4, tzinfo=timezone.utc)
EXPIRES = OBSERVED + timedelta(days=1)
# Independently transcribed ranges from government notices, inclusive.
RANGES = {
    2026: [(1, 1, 3), (2, 15, 23), (4, 4, 6), (5, 1, 5),
           (6, 19, 21), (9, 25, 27), (10, 1, 7)],
    2027: [(1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5),
           (6, 9, 9), (9, 15, 15), (10, 1, 7)],
}
MAKEUP = {
    2026: [(1, 4), (2, 14), (2, 28), (5, 9), (9, 20), (10, 10)],
    2027: [(1, 31), (2, 14), (5, 8), (9, 26), (10, 9)],
}


def snapshot(data=DATA[0], **kwargs):
    snap = HolidaySnapshot.from_verified_notice(
        data, observed_at=kwargs.get("observed_at", OBSERVED),
        expires_at=kwargs.get("expires_at", EXPIRES),
    )
    # Unit-test seam only; real acquisition provenance is separately tested.
    return _attach(snap, "annual-notice", snap._evidence_key())


class HolidaySnapshotTests(unittest.TestCase):
    def test_every_date_of_both_notice_years(self):
        self.assertEqual([item["year"] for item in DATA], [2026, 2027])
        for item in DATA:
            year = item["year"]
            holidays = {date(year, m, d) for m, a, b in RANGES[year] for d in range(a, b+1)}
            makeup = {date(year, m, d) for m, d in MAKEUP[year]}
            snap = snapshot(item)
            self.assertEqual(snap.holidays, holidays)
            self.assertEqual(snap.makeup_workdays, makeup)
            self.assertEqual(len(holidays), 33 if year == 2026 else 29)
            day = date(year, 1, 1)
            while day.year == year:
                expected = (DayKind.HOLIDAY if day in holidays else
                            DayKind.MAKEUP_WORKDAY if day in makeup else
                            DayKind.WEEKEND if day.weekday() >= 5 else DayKind.WORKDAY)
                with self.subTest(day=day):
                    self.assertIs(snap.classify(day, at=OBSERVED), expected)
                day += timedelta(days=1)

    def test_missing_year_and_expiry_fail_unknown(self):
        snap = snapshot()
        day = date(2026, 10, 1)
        self.assertIs(snap.classify(day, at=OBSERVED), DayKind.HOLIDAY)
        self.assertIs(snap.classify(day, at=EXPIRES - timedelta(microseconds=1)), DayKind.HOLIDAY)
        self.assertIs(snap.classify(day, at=EXPIRES), DayKind.UNKNOWN)
        self.assertIs(snap.classify(day, at=OBSERVED - timedelta(seconds=1)), DayKind.UNKNOWN)
        self.assertIs(snap.classify(date(2027, 1, 1), at=OBSERVED), DayKind.UNKNOWN)
        self.assertIs(snap.classify(day, at=OBSERVED.replace(tzinfo=None)), DayKind.UNKNOWN)
        self.assertIs(snap.classify(OBSERVED, at=OBSERVED), DayKind.UNKNOWN)

    def test_reject_malformed_incomplete_or_conflicting_evidence(self):
        for patch in (
            {"complete": False}, {"complete": 1}, {"year": True},
            {"region": "JP"}, {"holidays": []}, {"holidays": ["2026-02-30"]},
            {"holidays": ["2027-01-01"]},
            {"holidays": ["2026-01-01", "2026-01-01"]},
            {"holidays": ["20260101"]}, {"makeup_workdays": ["2026-01-01"]},
            {"source_url": "https://gov.cn.example.org/notice"},
            {"source_url": "https://user@www.gov.cn/notice"},
            {"notice_id": ""}, {"published_on": "2027-01-01"},
            {"unexpected": 1},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                snapshot(dict(DATA[0], **patch))
        with self.assertRaises(ValueError):
            snapshot(expires_at=OBSERVED)
        with self.assertRaises(ValueError):
            snapshot(observed_at=OBSERVED.replace(tzinfo=None))

    def test_revision_is_content_based_and_order_independent(self):
        data = deepcopy(DATA[0])
        data["holidays"].reverse()
        data["makeup_workdays"].reverse()
        self.assertEqual(snapshot(data).revision, snapshot().revision)
        data["holidays"].pop()
        self.assertNotEqual(snapshot(data).revision, snapshot().revision)

    def test_weekend_makeup_is_not_a_holiday_classification(self):
        snap = snapshot(DATA[1])
        self.assertIs(snap.classify(date(2027, 1, 31), at=OBSERVED), DayKind.MAKEUP_WORKDAY)
        self.assertIs(snap.classify(date(2027, 1, 1), at=OBSERVED), DayKind.HOLIDAY)
        self.assertIs(snap.classify(date(2027, 1, 9), at=OBSERVED), DayKind.WEEKEND)
        self.assertIs(snap.classify(date(2027, 1, 4), at=OBSERVED), DayKind.WORKDAY)
