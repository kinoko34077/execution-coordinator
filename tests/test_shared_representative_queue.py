"""M4 representative composition, not a production adapter or duration guarantee.

Use the real queue, budget, reservation and transport entry points, with only
the timing seam and HTTP replaced. The fixture duration is NOT an estimate
of a real Provider's maximum billable interval.
"""
import os
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_shared_time_policy import at, fixture
from test_deepseek_queue import origin, bot, queued, webhook
from scripts import deepseek_queue as q
from kinotch_time_policy.calendar import HolidayCalendar
from kinotch_time_policy.deepseek_pricing import DeepSeekPricingCalendar, DeepSeekPricingGuard
from kinotch_time_policy.evidence import _attach


class RepresentativeQueueTests(unittest.TestCase):
    def exercise(self, instant, *, duration=10, holiday=False, expired=False,
                 enabled="true", cancelled=False, balance_insufficient=False, historical_starts=0,
                 advance_after_reservation=None, fail_model=False, event=False):
        clock = [instant]
        price = DeepSeekPricingCalendar(
            "https://api-docs.deepseek.com/quick_start/pricing/",
            instant-timedelta(days=1),
            instant if expired else instant+timedelta(days=1),
            holiday_terms_matched=True)
        _attach(price, "pricing-terms", price._evidence_key())
        calendar = HolidayCalendar()
        if holiday:
            self.assertTrue(calendar.install_verified(fixture(instant.year, instant), at=instant))
        guard = DeepSeekPricingGuard(price, now=lambda: clock[0], holidays=calendar,
                                     pre_peak_start_buffer_seconds=120)
        decisions, effects = [], []
        row = origin()
        rows = [row, queued(row)]
        rows.extend(bot("### DeepSeek実行受付\n\nGitHub comment #"+str(900+i),source=900+i) for i in range(historical_starts))
        if cancelled:            rows.append(bot("<!-- dsc:v1 id=101 -->"))
        if event:
            rows = [row]

        def timing():
            decision = guard.evaluate(duration_seconds=duration)
            decisions.append(decision.reason_code)
            return decision.allowed

        def http(url, *, token="", data=None):
            if url == q.gw.DEEPSEEK_BALANCE:
                effects.append("balance")
                return {"is_available":True,"balance_infos":[{"currency":"USD","total_balance":"0.01" if balance_insufficient else "1.98"}]}
            if url == q.gw.DEEPSEEK:
                effects.append("model")
                if fail_model:
                    raise q.gw.Refused("fixture transport outcome unknown")
                return {"choices":[{"finish_reason":"stop","message":{"content":"fixture answer"}}],
                        "usage":{"total_tokens":4}}
            self.assertTrue(url.startswith(q.gw.COMMENTS_URL))
            if data is not None:
                self.assertTrue(data["body"].startswith("### DeepSeek実行受付"))
                effects.append("reserve")
                rows.append(bot(data["body"]))
                if advance_after_reservation is not None:
                    clock[0] = advance_after_reservation
                return {}
            query = parse_qs(urlsplit(url).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            # The existing queue history is reused; no separate daily
            # count request is permitted.
            self.assertFalse(query.get("since", [""])[0].endswith("T00:00:00Z"))
            return rows[(page-1)*size:page*size]

        with patch.dict(os.environ, {"DEEPSEEK_ENABLED":enabled, "DEEPSEEK_DAILY_LIMIT":"20"}), \
             patch.object(q.gw, "offpeak_allowed", side_effect=timing), \
             patch.object(q.gw._TIME_POLICY, "current_flash_cost_bound", return_value=("USD",Decimal("0.3244032"))), \
             patch.object(q.gw, "request_json", side_effect=http):
            # Actual public queue entry points, no real external effects.
            reply = (q.issue_event(webhook(row), "kinoko34077", "fixture-gh", "fixture-key")
                     if event else q.scheduled_once("fixture-gh", "fixture-key", rows))
            if "reserve" in effects:
                # Reservation must suppress every subsequent attempt, including
                # an ambiguous failure or a timing change before dispatch.
                self.assertIsNone(q.scheduled_once("fixture-gh", "fixture-key", rows))
                self.assertEqual(effects.count("reserve"), 1)
                self.assertLessEqual(effects.count("model"), 1)
        return reply, decisions, effects

    def test_weekday_peak_queues_and_offpeak_drains(self):
        reply, decisions, effects = self.exercise(at(2026,12,4,2), event=True)
        self.assertIn("dsq:v1 id=101", reply)
        self.assertEqual(effects, [])
        self.assertEqual(decisions, ["deepseek_peak_pricing_blocked"])
        reply, decisions, effects = self.exercise(at(2026,12,4,4))
        self.assertIn("fixture answer", reply)
        self.assertEqual(effects, ["reserve","balance","model"])

    def test_holiday_and_weekend_makeup_at_normal_peak(self):
        for instant, holiday in [(at(2026,10,1,2), True), (at(2026,10,10,2), True)]:
            with self.subTest(instant=instant):
                reply, _, effects = self.exercise(instant, holiday=holiday)
                self.assertIn("fixture answer", reply)
                self.assertEqual(effects, ["reserve","balance","model"])

    def test_missing_duration_stale_pricing_and_crossing_block_before_reservation(self):
        for instant, options in [(at(2026,12,4,4), {"duration":None}),
                                 (at(2026,12,4,4), {"expired":True}),
                                 (at(2026,12,4,0,57), {"duration":240})]:
            with self.subTest(instant=instant, options=options):
                reply, _, effects = self.exercise(instant, **options)
                self.assertIsNone(reply)
                self.assertEqual(effects, [])

    def test_recheck_after_reservation_and_unknown_effect_never_replay(self):
        reply, decisions, effects = self.exercise(at(2026,12,4,0,57),
            advance_after_reservation=at(2026,12,4,0,58))
        self.assertIn("実行失敗", reply)
        self.assertIn("deepseek_peak_pricing_blocked", decisions)
        self.assertEqual(effects, ["reserve"])
        reply, _, effects = self.exercise(at(2026,12,4,4), fail_model=True)
        self.assertIn("自動再試行はしません", reply)
        self.assertEqual(effects, ["reserve","balance","model"])

    def test_off_cancel_prepaid_balance_keep_existing_authority(self):
        for options in ({"enabled":"false"}, {"cancelled":True}):
            with self.subTest(options=options):
                reply, _, effects = self.exercise(at(2026,12,4,4), **options)
                self.assertIsNone(reply)
                self.assertEqual(effects, [])
        reply, _, effects = self.exercise(at(2026,12,4,4), balance_insufficient=True)
        self.assertIn("prepaid balance below conservative request cost",reply)
        self.assertEqual(effects,["reserve","balance"])
        reply, _, effects = self.exercise(at(2026,12,4,4), historical_starts=25)
        self.assertIn("fixture answer",reply)
        self.assertEqual(effects,["reserve","balance","model"])
