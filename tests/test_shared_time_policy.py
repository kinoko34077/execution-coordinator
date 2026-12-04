"""Representative offline M2/M3 regression; no provider or network calls."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import sys
from pathlib import Path
from threading import Event, Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/kinotch-time-policy/src"))
from kinotch_time_policy.calendar import HolidayCalendar
from kinotch_time_policy.holidays import DayKind, HolidaySnapshot
from kinotch_time_policy.evidence import _attach
from kinotch_time_policy.deepseek_pricing import (
    DeepSeekPricingCalendar, DeepSeekPricingGuard, _daily_windows, _is_weekend,
)
from test_shared_holiday_calendar import DATA, OBSERVED, EXPIRES, snapshot

UTC = timezone.utc


def at(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def fixture(year, now, expiry=None):
    return snapshot(DATA[year - 2026], observed_at=now - timedelta(days=1),
                    expires_at=expiry or now + timedelta(days=10))


class CalendarReuseTests(unittest.TestCase):
    def test_fallback_first_success_and_same_day_reuse(self):
        calls = []
        def down(year):
            calls.append("down")
            raise TimeoutError()
        def success(year):
            calls.append("success")
            return snapshot()
        def unused(year):
            calls.append("unused")
            return None
        cal = HolidayCalendar([down, success, unused], now=lambda: OBSERVED)
        day = date(2026, 10, 1)
        self.assertTrue(cal.refresh(2026))
        self.assertTrue(cal.refresh(2026))
        with patch.object(HolidaySnapshot, "classify", autospec=True,
                          side_effect=HolidaySnapshot.classify) as classify:
            for _ in range(10):
                self.assertIs(cal.classify(day, at=OBSERVED), DayKind.HOLIDAY)
            self.assertEqual(classify.call_count, 1)
            self.assertIs(cal.classify(day + timedelta(days=1), at=OBSERVED), DayKind.HOLIDAY)
            self.assertEqual(classify.call_count, 2)
        self.assertEqual(calls, ["down", "success"])

    def test_all_failed_backoff_recovery_and_expiry(self):
        clock = [OBSERVED]
        calls = []
        def load(year):
            calls.append(year)
            if len(calls) == 1:
                return None
            return snapshot(expires_at=clock[0] + timedelta(days=1))
        cal = HolidayCalendar([load], now=lambda: clock[0], retry_after=timedelta(minutes=1))
        day = date(2026, 10, 1)
        self.assertFalse(cal.refresh(2026))
        self.assertFalse(cal.refresh(2026))
        self.assertEqual(calls, [2026])
        self.assertIs(cal.classify(day, at=clock[0]), DayKind.UNKNOWN)
        clock[0] += timedelta(minutes=1)
        self.assertTrue(cal.refresh(2026))
        self.assertIs(cal.classify(day, at=clock[0]), DayKind.HOLIDAY)
        self.assertIs(cal.classify(day, at=clock[0], through=clock[0]+timedelta(days=2)), DayKind.UNKNOWN)

    def test_invalidation_and_bad_replacement(self):
        cal = HolidayCalendar()
        original = snapshot()
        self.assertTrue(cal.install_verified(original, at=OBSERVED))
        day = date(2026, 10, 1)
        self.assertIs(cal.classify(day, at=OBSERVED), DayKind.HOLIDAY)
        self.assertFalse(cal.install_verified(replace(original, revision="fake"), at=OBSERVED))
        self.assertIs(cal.classify(day, at=OBSERVED), DayKind.HOLIDAY)
        new_time = OBSERVED + timedelta(minutes=1)
        corrected = dict(DATA[0], holidays=[d for d in DATA[0]["holidays"] if d != day.isoformat()])
        newer = snapshot(corrected, observed_at=new_time)
        self.assertTrue(cal.install_verified(newer, at=new_time))
        self.assertIs(cal.classify(day, at=new_time), DayKind.WORKDAY)
        self.assertFalse(cal.install_verified(original, at=new_time))
        self.assertIs(cal.classify(day, at=EXPIRES), DayKind.UNKNOWN)

    def test_mutable_input_is_normalized_and_unchanged_revision_is_reused(self):
        cal = HolidayCalendar()
        original = snapshot()
        mutable = set(original.holidays)
        direct = replace(original, holidays=mutable)
        self.assertFalse(cal.install_verified(direct, at=OBSERVED))
        self.assertTrue(cal.install_verified(original, at=OBSERVED))
        mutable.clear()
        day = date(2026, 10, 1)
        with patch.object(HolidaySnapshot, "classify", autospec=True,
                          side_effect=HolidaySnapshot.classify) as classify:
            self.assertIs(cal.classify(day, at=OBSERVED), DayKind.HOLIDAY)
            new_time = OBSERVED + timedelta(minutes=1)
            refreshed = snapshot(observed_at=new_time, expires_at=EXPIRES+timedelta(days=1))
            self.assertTrue(cal.install_verified(refreshed, at=new_time))
            self.assertIs(cal.classify(day, at=new_time), DayKind.HOLIDAY)
            self.assertEqual(classify.call_count, 1)
        self.assertFalse(cal.install_verified(replace(original, observed_at=OBSERVED.replace(tzinfo=None)), at=OBSERVED))

    def test_concurrent_refresh_does_not_block_reader(self):
        started, release = Event(), Event()
        calls = []
        def slow(year):
            calls.append(year)
            started.set()
            if not release.wait(2):
                raise TimeoutError()
            return snapshot()
        cal = HolidayCalendar([slow], now=lambda: OBSERVED)
        t = Thread(target=cal.refresh, args=(2026,))
        t.start()
        try:
            self.assertTrue(started.wait(1))
            self.assertFalse(cal.refresh(2026))
            self.assertIs(cal.classify(date(2026, 10, 1), at=OBSERVED), DayKind.UNKNOWN)
        finally:
            release.set()
            t.join(3)
        self.assertFalse(t.is_alive())
        self.assertEqual(calls, [2026])
        self.assertIs(cal.classify(date(2026, 10, 1), at=OBSERVED), DayKind.HOLIDAY)


class SharedPricingTests(unittest.TestCase):
    def setUp(self):
        _daily_windows.cache_clear()
        _is_weekend.cache_clear()

    def decision(self, now, duration=1, holidays=None, expires=None, buffer=0):
        evidence = DeepSeekPricingCalendar(
            "https://api-docs.deepseek.com/quick_start/pricing/",
            now - timedelta(days=1), expires or now + timedelta(days=2),
            holiday_terms_matched=True)
        _attach(evidence, "pricing-terms", evidence._evidence_key())
        return DeepSeekPricingGuard(evidence, now=lambda: now, holidays=holidays,
                                    pre_peak_start_buffer_seconds=buffer).evaluate(
            duration_seconds=duration)

    def test_weekends_and_holiday_skip_window_calculation(self):
        for now in (at(2026, 10, 1, 2), at(2026, 10, 10, 2), at(2027, 1, 31, 7)):
            cal = HolidayCalendar()
            self.assertTrue(cal.install_verified(fixture(now.year, now), at=now))
            self.assertTrue(self.decision(now, holidays=cal).allowed)
        self.assertEqual(_daily_windows.cache_info().misses, 0)
        self.assertTrue(self.decision(at(2027, 1, 31, 2)).allowed)

    def test_unknown_weekday_and_daily_windows_reused(self):
        now = at(2026, 12, 4, 2)
        cal = HolidayCalendar()
        for _ in range(10):
            self.assertFalse(self.decision(now, holidays=cal).allowed)
        self.assertEqual(_daily_windows.cache_info().misses, 1)
        self.assertTrue(self.decision(at(2026, 12, 4, 4), holidays=cal).allowed)
        self.assertEqual(_daily_windows.cache_info().misses, 1)

    def test_all_half_open_boundaries_and_crossing(self):
        for hour, start in ((1, True), (4, False), (6, True), (10, False)):
            boundary = at(2026, 12, 4, hour)
            for seconds, expected in ((-1, start), (0, not start), (1, not start)):
                with self.subTest(hour=hour, seconds=seconds):
                    self.assertEqual(self.decision(boundary + timedelta(seconds=seconds)).allowed, expected)
        self.assertFalse(self.decision(at(2026, 12, 4, 0, 59, 59), duration=2).allowed)

    def test_beijing_day_and_year_boundary(self):
        now = at(2026, 12, 31, 15, 59, 59)
        cal = HolidayCalendar()
        for year in (2026, 2027):
            self.assertTrue(cal.install_verified(fixture(year, now), at=now))
        self.assertTrue(self.decision(now, duration=2, holidays=cal).allowed)
        self.assertTrue(self.decision(at(2027, 1, 1, 2), holidays=cal).allowed)

    def test_holiday_evidence_must_cover_interval_and_price_expiry(self):
        now = at(2026, 10, 1, 2)
        cal = HolidayCalendar()
        self.assertTrue(cal.install_verified(fixture(2026, now, now+timedelta(seconds=1)), at=now))
        self.assertTrue(self.decision(now, duration=1, holidays=cal).allowed)
        self.assertFalse(self.decision(now, duration=2, holidays=cal).allowed)
        self.assertFalse(self.decision(now, duration=2, holidays=cal,
                                       expires=now+timedelta(seconds=1)).allowed)

    def test_invalid_request_and_unknown_price_fail_closed(self):
        now = at(2026, 10, 10, 2)
        self.assertFalse(DeepSeekPricingGuard(None, now=lambda: now).evaluate(duration_seconds=1).allowed)
        for duration in (None, 0, -1, True, float("inf"), float("nan"), 301):
            with self.subTest(duration=duration):
                self.assertFalse(self.decision(now, duration=duration).allowed)

    def test_old_guard_clock_fraction_and_duration_protection(self):
        now = at(2026, 12, 4, 1)
        evidence = DeepSeekPricingCalendar("https://api-docs.deepseek.com/quick_start/pricing/",
                                           now-timedelta(days=1), now+timedelta(days=1))
        _attach(evidence, "pricing-terms", evidence._evidence_key())
        calls = []
        def clock():
            calls.append(1)
            return now
        guard = DeepSeekPricingGuard(evidence, now=clock)
        self.assertFalse(guard.evaluate(started_at=now-timedelta(hours=1), duration_seconds=1).allowed)
        self.assertEqual(len(calls), 1)
        self.assertFalse(guard.evaluate(duration_seconds=0.00000001).allowed)
        self.assertEqual(len(calls), 2)
        self.assertFalse(guard.evaluate(duration_seconds=10**1000).allowed)
        self.assertFalse(DeepSeekPricingGuard(evidence, now=lambda: now.replace(tzinfo=None)).evaluate(duration_seconds=1).allowed)

    def test_legacy_price_evidence_does_not_grant_holiday_exemption(self):
        now = at(2026, 10, 1, 2)
        cal = HolidayCalendar()
        self.assertTrue(cal.install_verified(fixture(2026, now), at=now))
        url = "https://api-docs.deepseek.com/quick_start/pricing/"
        old = DeepSeekPricingCalendar(url, now-timedelta(days=1), now+timedelta(days=1))
        self.assertFalse(DeepSeekPricingGuard(old, now=lambda: now, holidays=cal).evaluate(duration_seconds=1).allowed)
        terms = ("Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, "
                 "Monday through Friday, excluding Chinese public holidays. "
                 "All other hours are off-peak, including weekends and Chinese public holidays in full.")
        verified = DeepSeekPricingCalendar.from_verified_terms(terms, source_url=url,
            observed_at=now-timedelta(days=1), expires_at=now+timedelta(days=1))
        self.assertFalse(verified.source_verified)
        self.assertFalse(verified.holiday_exemptions_verified)
        denied = DeepSeekPricingGuard(verified, now=lambda: now, holidays=cal).evaluate(duration_seconds=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason_code, "deepseek_pricing_evidence_unverified")
        _attach(verified, "pricing-terms", verified._evidence_key())
        self.assertTrue(DeepSeekPricingGuard(verified, now=lambda: now, holidays=cal).evaluate(duration_seconds=1).allowed)
        forged = replace(verified, expires_at=now+timedelta(days=100))
        self.assertFalse(forged.source_verified)
        self.assertFalse(DeepSeekPricingGuard(forged, now=lambda: now, holidays=cal).evaluate(duration_seconds=1).allowed)
        for bad in (terms.replace("excluding", "including"), terms.replace("01:00", "02:00"),
                    terms.split("All other")[0]):
            with self.assertRaises(ValueError):
                DeepSeekPricingCalendar.from_verified_terms(bad, source_url=url,
                    observed_at=now-timedelta(days=1), expires_at=now+timedelta(days=1))

    def test_gateway_start_margin_is_separate_from_billing_interval(self):
        for hour in (1, 6):
            peak = at(2026, 12, 4, hour)
            boundary = peak - timedelta(minutes=2)
            self.assertTrue(self.decision(boundary-timedelta(microseconds=1), buffer=120).allowed)
            denied = self.decision(boundary, buffer=120)
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.next_safe_at, at(2026, 12, 4, 4 if hour == 1 else 10))
            self.assertTrue(self.decision(boundary).allowed)
            # A request started before the safety margin can end within it;
            # the start-only margin does not invent an expensive billing period.
            self.assertTrue(self.decision(boundary-timedelta(seconds=30), duration=60, buffer=120).allowed)
            self.assertFalse(self.decision(boundary-timedelta(seconds=30), duration=151, buffer=120).allowed)
        for now in (at(2026, 10, 1, 0, 58), at(2026, 10, 10, 0, 58)):
            cal = HolidayCalendar()
            self.assertTrue(cal.install_verified(fixture(now.year, now), at=now))
            self.assertTrue(self.decision(now, holidays=cal, buffer=120).allowed)
        self.assertFalse(self.decision(at(2026, 12, 4, 0, 58), buffer=120).allowed)
        self.assertTrue(self.decision(at(2026, 10, 10, 0, 58), buffer=120).allowed)
        self.assertFalse(self.decision(at(2026, 10, 10, 0, 58), duration=None, buffer=120).allowed)
        for bad in (-1, True, 1.5, 28801):
            with self.assertRaises(ValueError):
                DeepSeekPricingGuard(None, pre_peak_start_buffer_seconds=bad)
