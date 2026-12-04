"""Non-authoritative refresh candidate regression; no real network."""
from datetime import datetime, timedelta, timezone
import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
import unittest
from unittest.mock import patch

from test_shared_holiday_sources import TEXT, test_page
from test_shared_holiday_calendar import DATA, OBSERVED
from kinotch_time_policy.official import CN_NOTICE_LOCATORS, OfficialPage
from kinotch_time_policy.evidence import _attach
from kinotch_time_policy.refresh_candidate import collect_refresh_candidate, main

TERMS = (
    "Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, "
    "Monday through Friday, excluding Chinese public holidays. "
    "All other hours are off-peak, including weekends and Chinese public holidays in full."
)


def fixture_page(url, observed=OBSERVED):
    for year, locator in CN_NOTICE_LOCATORS.items():
        if url == locator.url:
            pub = locator.published_on
            text = TEXT[year] + f"{pub.year}年{pub.month}月{pub.day}日"
            break
    else:
        text = TERMS
    page = OfficialPage(url, text, observed, "a"*64)
    return _attach(page, "official-page", page._evidence_key())


class RefreshCandidateTests(unittest.TestCase):
    def test_complete_report_uses_original_observations(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return fixture_page(url)
        report = collect_refresh_candidate(now=lambda: OBSERVED+timedelta(hours=1), fetch=fetch)
        self.assertFalse(report["can_authorize_execution"])
        self.assertEqual(len(calls), 3)
        for entry, expected in zip(report["annual"], DATA):
            self.assertEqual(entry["status"], "OBSERVED_CANDIDATE")
            self.assertEqual(entry["year"], expected["year"])
            self.assertEqual(set(entry["holidays"]), set(expected["holidays"]))
            self.assertEqual(set(entry["makeup_workdays"]), set(expected["makeup_workdays"]))
            self.assertEqual(entry["page_sha256"], "a"*64)
            self.assertEqual(entry["retrieved_url"], entry["source_url"])
            self.assertEqual(entry["observed_at"], OBSERVED.isoformat())
            self.assertEqual(entry["expires_at"], (OBSERVED+timedelta(days=7)).isoformat())
        price = report["pricing"]
        self.assertEqual(price["status"], "OBSERVED_CANDIDATE")
        self.assertEqual(price["observed_at"], OBSERVED.isoformat())
        self.assertEqual(price["expires_at"], (OBSERVED+timedelta(days=1)).isoformat())
        self.assertTrue(price["holiday_terms_matched"])
        self.assertEqual(price["peak_windows_utc"], [["01:00:00","04:00:00"],["06:00:00","10:00:00"]])
        self.assertNotIn("_proof", json.dumps(report))

    def test_partial_outage_and_price_fallback(self):
        def fetch(url):
            if url == CN_NOTICE_LOCATORS[2026].url or url.endswith("/quick_start/pricing/") and "/zh-cn/" not in url:
                raise OSError("offline")
            return fixture_page(url)
        report = collect_refresh_candidate(now=lambda: OBSERVED, fetch=fetch)
        self.assertEqual(report["annual"][0], {"year":2026,"status":"UNAVAILABLE"})
        self.assertEqual(report["annual"][1]["status"], "OBSERVED_CANDIDATE")
        self.assertEqual(report["pricing"]["status"], "OBSERVED_CANDIDATE")
        self.assertIn("/zh-cn/", report["pricing"]["source_url"])

    def test_invalid_provenance_url_and_hash_are_rejected(self):
        for change in (
            lambda p: replace(p),
            lambda p: _attach(replace(p, url="https://example.invalid/"), "official-page",
                              replace(p, url="https://example.invalid/")._evidence_key()),
            lambda p: _attach(replace(p, sha256="bad"), "official-page",
                              replace(p, sha256="bad")._evidence_key()),
        ):
            with self.subTest(change=change):
                report = collect_refresh_candidate(now=lambda: OBSERVED,
                    fetch=lambda url: change(fixture_page(url)))
                self.assertTrue(all(item["status"]=="UNAVAILABLE"
                                    for item in [*report["annual"],report["pricing"]]))

    def test_stale_and_future_are_not_retained(self):
        for at, observed in ((OBSERVED+timedelta(days=7),OBSERVED),
                             (OBSERVED,OBSERVED+timedelta(seconds=1))):
            report = collect_refresh_candidate(now=lambda: at, fetch=lambda url: fixture_page(url, observed))
            self.assertTrue(all(item["status"]=="STALE_OR_FUTURE_OBSERVATION"
                                for item in [*report["annual"],report["pricing"]]))
            self.assertNotIn("holidays", report["annual"][0])

    def test_beijing_year_boundary_and_unknown_year_no_fetch(self):
        at = datetime(2026,12,31,16,tzinfo=timezone.utc)
        calls=[]
        def fetch(url):
            calls.append(url)
            return fixture_page(url, at)
        with patch("kinotch_time_policy.refresh_candidate.load_discovered_notice", return_value=None) as discovery:
            report = collect_refresh_candidate(now=lambda: at, fetch=fetch)
        self.assertEqual(discovery.call_args.args, (2028,))
        self.assertEqual([item["year"] for item in report["annual"]], [2027,2028])
        self.assertEqual(report["annual"][1], {"year":2028,"status":"UNPINNED_YEAR"})
        self.assertEqual(len(calls),2)

    def test_mirror_observation_keeps_canonical_identity_and_actual_hash(self):
        primary = CN_NOTICE_LOCATORS[2027].url
        alternate = "https://www.gov.cn/zhengce/zhengceku/202611/content_7085102.htm"
        def fetch(url):
            if url == primary:
                raise TimeoutError()
            if url == alternate:
                original = fixture_page(primary)
                page = OfficialPage(url, original.text, original.observed_at, "b"*64)
                return _attach(page, "official-page", page._evidence_key())
            return fixture_page(url)
        report = collect_refresh_candidate(now=lambda: OBSERVED, fetch=fetch)
        item = report["annual"][1]
        self.assertEqual(item["status"], "OBSERVED_CANDIDATE")
        self.assertEqual(item["source_url"], primary)
        self.assertEqual(item["retrieved_url"], alternate)
        self.assertEqual(item["page_sha256"], "b"*64)

    def test_candidate_receipt_is_explicit_not_last_observed_page(self):
        from kinotch_time_policy.official import load_official_notice
        extra = "https://www.gov.cn/zhengce/zhengceku/202611/content_7085102.htm"
        def wrapped(locator, **kwargs):
            result = load_official_notice(locator, **kwargs)
            if locator.year == 2027:
                kwargs["fetch"](extra)
            return result
        def fetch(url):
            page = fixture_page(url)
            if url == extra:
                page = _attach(replace(page, sha256="b"*64), "official-page",
                               replace(page, sha256="b"*64)._evidence_key())
            return page
        with patch("kinotch_time_policy.refresh_candidate.load_official_notice", side_effect=wrapped):
            report = collect_refresh_candidate(now=lambda: OBSERVED, fetch=fetch)
        item = report["annual"][1]
        self.assertEqual(item["status"], "OBSERVED_CANDIDATE")
        self.assertEqual(item["retrieved_url"], CN_NOTICE_LOCATORS[2027].url)
        self.assertEqual(item["page_sha256"], "a"*64)

    def test_clock_rollback_and_cli_status(self):
        clock=iter([OBSERVED]+[OBSERVED-timedelta(seconds=1)]*20)
        with self.assertRaises(ValueError):
            collect_refresh_candidate(now=lambda:next(clock), fetch=fixture_page)
        for state, status in (("OBSERVED_CANDIDATE",0),("UNAVAILABLE",1)):
            report={"annual":[{"status":state}],"pricing":{"status":state},"can_authorize_execution":False}
            with patch("kinotch_time_policy.refresh_candidate.collect_refresh_candidate",return_value=report):
                out=io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(main(),status)
                self.assertEqual(json.loads(out.getvalue()),report)
