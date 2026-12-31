"""Representative consumer entry: existing queue + shared policy, no real API."""
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/kinotch-time-policy/src"))
from kinotch_time_policy.acquisition import build_china_calendar
from kinotch_time_policy.calendar import HolidayCalendar
from kinotch_time_policy.evidence import _attach
from kinotch_time_policy.official import OfficialPage, PricingEvidenceCache
from kinotch_time_policy.runtime import DeepSeekTimePolicy
from kinotch_time_policy.deepseek_pricing import _daily_windows
from test_shared_time_policy import at, fixture
from test_deepseek_queue import origin, queued
from scripts import deepseek_queue as q

TERMS = ("Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, "
         "Monday through Friday, excluding Chinese public holidays. "
         "All other hours are off-peak, including weekends and Chinese public holidays in full.")


PRICE_TABLE = ("MODEL deepseek-flash (1) deepseek-v4-pro BASE URL (OpenAI Format) "
               "CONTEXT LENGTH 1M MAX OUTPUT MAXIMUM: 384K "
               "PRICING (2) 1M INPUT TOKENS (CACHE HIT) OFF-PEAK $0.003 $0.022 PEAK $0.006 $0.044 "
               "1M INPUT TOKENS (CACHE MISS) OFF-PEAK $0.15 $0.66 PEAK $0.3 $1.32 "
               "1M OUTPUT TOKENS OFF-PEAK $0.6 $1.98 PEAK $1.2 $3.96 Concurrency Limit (3)")


class ConsumerEntryTests(unittest.TestCase):
    def setUp(self):
        for name in ("bundled_notice", "bundled_pricing"):
            p = patch("kinotch_time_policy.bundled." + name, return_value=None)
            p.start()
            self.addCleanup(p.stop)
        _daily_windows.cache_clear()

    def policy(self, now, *, holidays_available=True, pricing_available=True):
        clock = [now]
        calls = []
        def fetch(url):
            calls.append(("price", url))
            if not pricing_available:
                raise TimeoutError()
            page = OfficialPage(url, PRICE_TABLE+" "+TERMS, clock[0], "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        def load(year):
            calls.append(("holiday", year))
            return fixture(year, clock[0]) if holidays_available else None
        price = PricingEvidenceCache(now=lambda: clock[0], fetch=fetch)
        calendar = HolidayCalendar([load], now=lambda: clock[0])
        policy = DeepSeekTimePolicy(now=lambda: clock[0], pricing=price,
            holidays=calendar, pre_peak_start_buffer_seconds=120)
        return policy, calls, clock

    def test_no_public_io_for_unknown_duration_or_clock(self):
        policy, calls, clock = self.policy(at(2026, 10, 1, 2))
        for duration in (None, False, 0, -1, float("inf"), 301):
            result = policy.evaluate(duration_seconds=duration)
            self.assertFalse(result.allowed)
            self.assertEqual(result.reason_code, "deepseek_request_window_unknown")
        clock[0] = clock[0].replace(tzinfo=None)
        self.assertFalse(policy.evaluate(duration_seconds=1).allowed)
        self.assertEqual(calls, [])

    def test_same_day_reuse_weekends_and_holiday_first(self):
        policy, calls, _ = self.policy(at(2026, 10, 1, 2))
        for _ in range(20):
            self.assertTrue(policy.evaluate(duration_seconds=60).allowed)
        self.assertEqual([kind for kind, _ in calls], ["price", "holiday"])
        self.assertEqual(_daily_windows.cache_info().misses, 0)
        for instant in (at(2026, 10, 10, 2), at(2027, 1, 31, 7)):
            policy, calls, _ = self.policy(instant, holidays_available=False)
            self.assertTrue(policy.evaluate(duration_seconds=60).allowed)
            self.assertEqual([kind for kind, _ in calls], ["price"])
        self.assertEqual(_daily_windows.cache_info().misses, 0)

    def test_unavailable_sources_do_not_invent_permission(self):
        policy, calls, clock = self.policy(at(2026, 12, 4, 2), holidays_available=False)
        self.assertFalse(policy.evaluate(duration_seconds=60).allowed)
        self.assertFalse(policy.evaluate(duration_seconds=60).allowed)
        self.assertEqual([kind for kind, _ in calls], ["price", "holiday"])
        clock[0] = at(2026, 12, 4, 4)
        self.assertTrue(policy.evaluate(duration_seconds=60).allowed)
        policy, calls, _ = self.policy(at(2026, 10, 10, 2), pricing_available=False)
        self.assertFalse(policy.evaluate(duration_seconds=60).allowed)
        self.assertEqual([kind for kind, _ in calls], ["price", "price"])

    def test_year_boundary_refreshes_only_required_years(self):
        policy, calls, _ = self.policy(at(2026, 12, 31, 15, 59, 59))
        self.assertTrue(policy.evaluate(duration_seconds=2).allowed)
        self.assertEqual([v for k, v in calls if k == "holiday"], [2026, 2027])
        self.assertTrue(policy.evaluate(duration_seconds=2).allowed)
        self.assertEqual([v for k, v in calls if k == "holiday"], [2026, 2027])

    def test_ephemeral_calendar_avoids_unneeded_file_store(self):
        now = at(2026, 10, 1, 2)
        with patch("kinotch_time_policy.acquisition.AnnualNoticeFiles") as files:
            cal = build_china_calendar(now=lambda: now, government_loader=lambda year: fixture(year, now))
            self.assertTrue(cal.prepare(date(2026, 10, 1)))
            self.assertTrue(cal.prepare(date(2026, 10, 1)))
            files.assert_not_called()

    def test_real_queue_entry_with_shared_predicate_and_mock_transport(self):
        # Actual Gateway entry and queue; only evidence/HTTP are test fixtures.
        for instant, permitted, holiday_ok in (
            (at(2026, 10, 1, 2), True, True),
            (at(2026, 10, 10, 2), True, False),
            (at(2026, 12, 4, 2), False, True),
            (at(2026, 12, 4, 4), True, False),
            (at(2026, 12, 4, 0, 44, 59), True, True),
            (at(2026, 12, 4, 0, 45), False, True),
            (at(2026, 12, 4, 5, 45), False, True),
            (at(2026, 10, 1, 2), False, False),
        ):
            with self.subTest(instant=instant, allowed=permitted, holiday_ok=holiday_ok):
                policy, calls, _ = self.policy(instant, holidays_available=holiday_ok)
                row = origin()
                model_calls = []
                balance_calls = []
                def request(url, **kwargs):
                    if url == q.gw.DEEPSEEK_BALANCE:
                        balance_calls.append(url)
                        return {"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"1.98"}]}
                    if url == q.gw.DEEPSEEK:
                        model_calls.append(kwargs["data"])
                        return {"choices": [{"finish_reason": "stop", "message": {"content": "mock result"}}]}
                    if url.startswith(q.gw.HUB):
                        return []
                    self.fail("unexpected transport URL")
                with patch.dict(os.environ, {"DEEPSEEK_ENABLED": "true", "DEEPSEEK_DAILY_LIMIT": "20"}), \
                     patch.object(q.gw, "_TIME_POLICY", policy), \
                     patch.object(q.gw, "request_json", side_effect=request), \
                     patch.object(q.gw, "publish") as reservation:
                    reply = q.scheduled_once("fake-github", "fake-key", [row, queued(row)])
                self.assertEqual(bool(model_calls), permitted)
                self.assertEqual(len(balance_calls), int(permitted))
                self.assertEqual(reservation.call_count, int(permitted))
                self.assertEqual(reply is not None, permitted)
                self.assertEqual(sum(k == "price" for k, _ in calls), 1)

    def test_provisional_cutoff_boundary_and_strict_entry_remain_distinct(self):
        for hour, end in ((1, 4), (6, 10)):
            cutoff = at(2026, 12, 4, hour) - timedelta(minutes=15)
            policy, calls, clock = self.policy(cutoff-timedelta(microseconds=1))
            first = policy.evaluate_start()
            self.assertTrue(first.allowed)
            self.assertEqual(first.reason_code, "off_peak_provisional_start")
            self.assertFalse(policy.evaluate(duration_seconds=None).allowed)
            for moment in (cutoff, cutoff+timedelta(microseconds=1),
                           at(2026, 12, 4, hour), at(2026, 12, 4, end)-timedelta(microseconds=1)):
                clock[0] = moment
                decision = policy.evaluate_start()
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.next_safe_at, at(2026, 12, 4, end))
            clock[0] = at(2026, 12, 4, end)
            self.assertTrue(policy.evaluate_start().allowed)
            self.assertEqual([k for k, _ in calls], ["price", "holiday"])

    def test_provisional_holiday_weekend_unknown_and_price_freshness(self):
        for instant, holiday_ok, permitted in (
            (at(2026, 10, 1, 0, 45), True, True),
            (at(2026, 10, 1, 2), False, False),
            (at(2026, 10, 10, 2), False, True),
            (at(2027, 1, 31, 7), False, True),
            (at(2026, 12, 4, 4), False, True),
        ):
            with self.subTest(instant=instant, holiday_ok=holiday_ok):
                policy, calls, _ = self.policy(instant, holidays_available=holiday_ok)
                self.assertEqual(policy.evaluate_start().allowed, permitted)
                if instant.date().weekday() >= 5:
                    self.assertEqual([k for k, _ in calls], ["price"])
        policy, calls, _ = self.policy(at(2026, 10, 10, 2), pricing_available=False)
        self.assertFalse(policy.evaluate_start().allowed)
        self.assertEqual([k for k, _ in calls], ["price", "price"])

    def test_provisional_rechecks_clock_after_refresh(self):
        cutoff = at(2026, 12, 4, 0, 45)
        clock = [cutoff - timedelta(seconds=1)]
        def fetch(url):
            page = OfficialPage(url, TERMS, clock[0], "a"*64)
            clock[0] = cutoff
            return _attach(page, "official-page", page._evidence_key())
        policy = DeepSeekTimePolicy(now=lambda: clock[0],
            pricing=PricingEvidenceCache(now=lambda: clock[0], fetch=fetch),
            holidays=HolidayCalendar(now=lambda: clock[0]))
        self.assertFalse(policy.evaluate_start().allowed)

    def test_gateway_final_recheck_after_reservation_crosses_cutoff(self):
        cutoff = at(2026, 12, 4, 0, 45)
        policy, _, clock = self.policy(cutoff-timedelta(seconds=1))
        row = origin()
        def reserve(*args, **kwargs):
            clock[0] = cutoff
        def request(url, **kwargs):
            if url.startswith(q.gw.HUB):
                return []
            self.fail("paid model called after cutoff")
        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":"true", "DEEPSEEK_DAILY_LIMIT":"20"}), \
             patch.object(q.gw, "_TIME_POLICY", policy), \
             patch.object(q.gw, "request_json", side_effect=request), \
             patch.object(q.gw, "publish", side_effect=reserve) as reservation:
            reply = q.scheduled_once("fake-github", "fake-key", [row, queued(row)])
        reservation.assert_called_once()
        self.assertIn("DeepSeek実行失敗", reply)
        self.assertIn("timing blocked", reply)
