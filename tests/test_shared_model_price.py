"""Lower-price restriction: source-shaped fixtures, no live HTTP or paid model."""
from datetime import datetime, timedelta, timezone
import unittest
from decimal import Decimal
from unittest.mock import patch

from scripts import deepseek_issue_gateway as gw
from kinotch_time_policy.deepseek_pricing import DeepSeekPricingCalendar, _flash_lower_priced
from kinotch_time_policy.evidence import _attach
from kinotch_time_policy.official import OfficialPage, PricingEvidenceCache
from kinotch_time_policy.runtime import DeepSeekTimePolicy
from kinotch_time_policy.calendar import HolidayCalendar
from test_shared_consumer_entry import TERMS

# Flattened table fragments transcribed from the official English / Chinese
# pricing pages indexed 2026-12-06. Not an actual HTML fetch receipt.
EN = ("MODEL deepseek-flash (1) deepseek-v4-pro BASE URL (OpenAI Format) "
      "PRICING (2) 1M INPUT TOKENS (CACHE HIT) OFF-PEAK $0.003 $0.022 PEAK $0.006 $0.044 "
      "1M INPUT TOKENS (CACHE MISS) OFF-PEAK $0.15 $0.66 PEAK $0.3 $1.32 "
      "1M OUTPUT TOKENS OFF-PEAK $0.6 $1.98 PEAK $1.2 $3.96 Concurrency Limit (3)")
CN = ("模型 deepseek-flash (1) deepseek-v4-pro BASE URL (OpenAI 格式) "
      "价格 (2) 百万tokens输入（缓存命中） 空闲时段 0.02元 0.15元 高峰时段 0.04元 0.30元 "
      "百万tokens输入（缓存未命中） 空闲时段 1元 4.5元 高峰时段 2元 9.0元 "
      "百万tokens输出 空闲时段 4元 13.5元 高峰时段 8元 27.0元 并发限制 (3)")


class ModelPriceTests(unittest.TestCase):
    def test_known_two_model_tables(self):
        for text in (EN, CN):
            self.assertTrue(_flash_lower_priced(text))

    def test_cost_terms_bound_to_same_official_table_and_context(self):
        now=datetime(2026,12,6,4,tzinfo=timezone.utc)
        en=EN.replace("PRICING (2)","CONTEXT LENGTH 1M MAX OUTPUT MAXIMUM: 384K PRICING (2)")
        cn=CN.replace("价格 (2)","上下文长度 1M 输出长度 最大 384K 价格 (2)")
        for table, url, expect in (
                (en,"https://api-docs.deepseek.com/quick_start/pricing/",("USD",Decimal("0.3"),Decimal("1.2"),1048576)),
                (cn,"https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",("CNY",Decimal("2"),Decimal("8"),1048576)),
                (EN,"https://api-docs.deepseek.com/quick_start/pricing/",None)):
            with self.subTest(table=table[:70]):
                cal=DeepSeekPricingCalendar.from_verified_terms(table+" "+TERMS,source_url=url,observed_at=now,expires_at=now+timedelta(hours=1))
                self.assertEqual(cal.flash_cost_terms,expect)
                _attach(cal,"pricing-terms",cal._evidence_key())
                cache=PricingEvidenceCache(now=lambda:now,require_lowest_flash=True)
                cache._evidence=cal
                policy=DeepSeekTimePolicy(now=lambda:now,pricing=cache,holidays=HolidayCalendar(now=lambda:now))
                result=policy.current_flash_cost_bound(8192)
                if expect:
                    self.assertEqual(result,(expect[0],(expect[1]*expect[3]+expect[2]*8192)/Decimal(1_000_000)))
                    object.__setattr__(cal,"flash_cost_terms",None)
                    self.assertIsNone(policy.current_flash_cost_bound(8192))
                else:self.assertIsNone(result)

    def test_actual_currency_mismatch_uses_fixed_alternate_once_not_idle(self):
        now=datetime(2026,12,6,4,tzinfo=timezone.utc)
        cn=CN.replace("价格 (2)","上下文长度 1M 输出长度 最大 384K 价格 (2)")
        en=EN.replace("PRICING (2)","CONTEXT LENGTH 1M MAX OUTPUT MAXIMUM: 384K PRICING (2)")
        from kinotch_time_policy.official import _PRICE_CN,_PRICE_EN_ALT
        cal=DeepSeekPricingCalendar.from_verified_terms(cn+" "+TERMS,source_url=_PRICE_CN,observed_at=now,expires_at=now+timedelta(hours=1))
        _attach(cal,"pricing-terms",cal._evidence_key())
        calls=[]
        def fetch(url):
            calls.append(url)
            page=OfficialPage(url,en+" "+TERMS,now,"f"*64)
            return _attach(page,"official-page",page._evidence_key())
        cache=PricingEvidenceCache(now=lambda:now,require_lowest_flash=True,fetch=fetch)
        cache._evidence=cal
        policy=DeepSeekTimePolicy(now=lambda:now,pricing=cache,holidays=HolidayCalendar(now=lambda:now))
        self.assertIsNone(policy.current_flash_cost_bound(8192,"USD"))
        self.assertEqual(calls,[])
        self.assertEqual(policy.current_flash_cost_bound(8192,"USD",acquire_currency=True),("USD",Decimal("0.3244032")))
        self.assertEqual(policy.current_flash_cost_bound(8192,"USD"),("USD",Decimal("0.3244032")))
        self.assertEqual(calls,[_PRICE_EN_ALT])
        self.assertEqual(policy.current_flash_cost_bound(8192)[0],"CNY")

    def test_known_non_cheaper_primary_never_acquires_alternate(self):
        now=datetime(2026,12,6,4,tzinfo=timezone.utc)
        cn=CN.replace("价格 (2)","上下文长度 1M 输出长度 最大 384K 价格 (2)").replace("4元 13.5元","14元 13.5元")
        cal=DeepSeekPricingCalendar.from_verified_terms(cn+" "+TERMS,source_url="https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",observed_at=now,expires_at=now+timedelta(hours=1))
        _attach(cal,"pricing-terms",cal._evidence_key())
        calls=[]
        cache=PricingEvidenceCache(now=lambda:now,require_lowest_flash=True,fetch=lambda url:calls.append(url))
        cache._evidence=cal
        self.assertIsNone(cache.current_cost_terms("USD",acquire=True))
        self.assertEqual(calls,[])

    def test_unknown_reversed_or_ambiguous_table_denied(self):
        for text in (EN.replace("$0.003", "$0.04"), EN.replace("$0.003", "$0.022"),
                     EN.replace("$0.6 $1.98", "$1.98 $0.6"),
                     EN.replace("deepseek-v4-pro BASE", "deepseek-v4-pro deepseek-next BASE"),
                     EN.replace("1M OUTPUT", "1K OUTPUT"),
                     EN.replace("$0.15 $0.66", "$0.15"),
                     EN + EN, TERMS, CN.replace("4元 13.5元", "14元 13.5元")):
            with self.subTest(text=text[:100]):
                self.assertFalse(_flash_lower_priced(text))

    def test_single_observation_used_for_model_and_timing(self):
        now = datetime(2026,12,6,4,tzinfo=timezone.utc)
        for table, allowed in ((EN, True), (EN.replace("$0.003","$0.03"), False), ("", False)):
            calls = []
            def fetch(url):
                calls.append(url)
                page = OfficialPage(url, table + " " + TERMS, now, "a"*64)
                return _attach(page, "official-page", page._evidence_key())
            pricing = PricingEvidenceCache(now=lambda: now, fetch=fetch, require_lowest_flash=True)
            policy = DeepSeekTimePolicy(now=lambda: now, pricing=pricing,
                holidays=HolidayCalendar(now=lambda: now), require_lowest_flash=True)
            with patch("kinotch_time_policy.bundled.bundled_pricing", return_value=None):
                for _ in range(3):
                    result = policy.evaluate_start()
                    self.assertEqual(result.allowed, allowed)
                    if not allowed:
                        self.assertEqual(result.reason_code, "deepseek_lower_price_model_unverified")
            self.assertEqual(len(calls), 2 if not table else 1)

    def test_bundled_timing_only_does_not_authorize_model(self):
        now = datetime(2026,12,6,4,tzinfo=timezone.utc)
        old = DeepSeekPricingCalendar("https://api-docs.deepseek.com/quick_start/pricing/",
            now-timedelta(hours=1), now+timedelta(hours=1), holiday_terms_matched=True)
        _attach(old, "pricing-terms", old._evidence_key())
        def fetch(url):
            page = OfficialPage(url, EN + " " + TERMS, now, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        cache = PricingEvidenceCache(now=lambda: now, fetch=fetch, require_lowest_flash=True)
        with patch("kinotch_time_policy.bundled.bundled_pricing", return_value=old):
            self.assertTrue(cache.refresh())
        self.assertTrue(cache.current().flash_lower_priced)

    def test_actual_gateway_denies_unknown_model_price_before_transport(self):
        now = datetime(2026,12,6,4,tzinfo=timezone.utc)
        def fetch(url):
            page = OfficialPage(url, TERMS, now, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        policy = DeepSeekTimePolicy(now=lambda: now,
            pricing=PricingEvidenceCache(now=lambda: now, fetch=fetch, require_lowest_flash=True),
            holidays=HolidayCalendar(now=lambda: now), require_lowest_flash=True)
        with patch("kinotch_time_policy.bundled.bundled_pricing", return_value=None), \
             patch.object(gw, "_TIME_POLICY", policy), patch.object(gw, "request_json") as remote:
            with self.assertRaises(gw.Refused):
                gw.deepseek_complete("fixture", "fixture-key", review=False)
            remote.assert_not_called()

    def test_official_fallback_distinguishes_unknown_from_known_negative(self):
        now = datetime(2026,12,6,4,tzinfo=timezone.utc)
        for first, expected, count in (("", True, 2),
                (EN.replace("$0.003", "$0.022"), False, 1),
                (EN.replace("$0.003", "$0.04"), False, 1)):
            calls = []
            def fetch(url):
                calls.append(url)
                table = first if len(calls) == 1 else CN
                page = OfficialPage(url, table + " " + TERMS, now, "a"*64)
                return _attach(page, "official-page", page._evidence_key())
            cache = PricingEvidenceCache(now=lambda: now, fetch=fetch, require_lowest_flash=True)
            with patch("kinotch_time_policy.bundled.bundled_pricing", return_value=None):
                self.assertTrue(cache.refresh())
                self.assertIs(cache.current().flash_lower_priced, expected)
                self.assertTrue(cache.refresh())
            self.assertEqual(len(calls), count)

    def test_default_gateway_and_cache_require_comparison(self):
        self.assertTrue(gw._TIME_POLICY._require_lowest_flash)
        self.assertTrue(gw._TIME_POLICY._pricing._require_lowest_flash)

    def test_comparison_is_bound_to_proof(self):
        now = datetime(2026,12,6,4,tzinfo=timezone.utc)
        cal = DeepSeekPricingCalendar.from_verified_terms(
            EN + " " + TERMS, source_url="https://api-docs.deepseek.com/quick_start/pricing/",
            observed_at=now, expires_at=now+timedelta(hours=1))
        _attach(cal, "pricing-terms", cal._evidence_key())
        self.assertTrue(cal.source_verified)
        object.__setattr__(cal, "flash_lower_priced", False)
        self.assertFalse(cal.source_verified)

    def test_only_offpeak_columns_determine_eligibility(self):
        self.assertTrue(_flash_lower_priced(EN.replace("$0.006 $0.044", "$0.05 $0.044")))
