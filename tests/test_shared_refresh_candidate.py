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
from kinotch_time_policy.official import CN_NOTICE_LOCATORS, OfficialPage, scan_holiday_corrections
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


class CorrectionScanTests(unittest.TestCase):
    AT = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    URL = "https://www.gov.cn/zhengce/zhengceku/202611/content_7999999.htm"
    TITLE = "国务院办公厅关于调整2026年节假日安排的通知"

    def row(self):
        return {"title": self.TITLE, "url": self.URL, "puborg": "国务院办公厅",
                "pubtimeStr": "2026.11.05"}

    def page(self, url, *, text=None, at=None):
        page = OfficialPage(url, text or self.TITLE, at or self.AT, "a"*64)
        return _attach(page, "official-page", page._evidence_key())

    def test_deduplicates_and_verifies_candidate_without_authority(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return self.page(url)
        with patch("kinotch_time_policy.official._search_government_rows",
                   return_value=[self.row()]) as search:
            report = scan_holiday_corrections(2026, now=lambda: self.AT, fetch=fetch)
        self.assertEqual(report["status"], "SCANNED")
        self.assertFalse(report["proves_no_correction"])
        self.assertEqual(search.call_count, 2)
        self.assertEqual(calls, [self.URL])
        self.assertEqual(report["candidates"][0]["status"], "DOCUMENT_CANDIDATE")
        self.assertNotIn("holidays", report["candidates"][0])

    def test_no_match_does_not_prove_absence_and_partial_search_remains_incomplete(self):
        for results, expected in (([[], []], "SCANNED"), ([None, []], "INCOMPLETE")):
            with patch("kinotch_time_policy.official._search_government_rows",
                       side_effect=results):
                r = scan_holiday_corrections(2026, now=lambda: self.AT,
                                             fetch=lambda url: self.fail("unneeded fetch"))
            self.assertEqual(r["status"], expected)
            self.assertFalse(r["proves_no_correction"])
            self.assertEqual(r["candidates"], [])

    def test_untrusted_index_and_document_never_become_verified_candidates(self):
        for row in (dict(self.row(), url="https://example.invalid/notice"),
                    dict(self.row(), puborg="其他"), dict(self.row(), pubtimeStr="2027.11.05")):
            with patch("kinotch_time_policy.official._search_government_rows", return_value=[row]):
                r = scan_holiday_corrections(2026, now=lambda: self.AT,
                                             fetch=lambda url: self.fail("untrusted URL"))
            self.assertEqual(r["status"], "INCOMPLETE")
            self.assertEqual(r["candidates"], [])
        for page in (OfficialPage(self.URL, self.TITLE, self.AT, "a"*64),
                     self.page(self.URL, text="unrelated"),
                     self.page(self.URL, at=self.AT-timedelta(days=8))):
            with patch("kinotch_time_policy.official._search_government_rows",
                       return_value=[self.row()]):
                r = scan_holiday_corrections(2026, now=lambda: self.AT, fetch=lambda url: page)
            self.assertEqual(r["status"], "INCOMPLETE")
            self.assertEqual(r["candidates"][0]["status"], "INDEX_CANDIDATE")

    def test_historical_partial_clauses_only_describe_explicit_dates(self):
        # Historical central notices (links in EC #235). The URL and fresh
        # observation in this test are synthetic, not historical live evidence.
        fixtures = (
            (2019, "2019.03.22", "国务院办公厅关于调整2019年劳动节假期安排的通知",
             "一、2019年5月1日至4日放假调休，共4天。4月28日（星期日）、5月5日（星期日）上班。",
             "国务院办公厅2019年3月22日",
             {"kind": "EXPLICIT_ADJUSTMENT_CLAUSE", "festival": "劳动节",
              "holiday_start": "2019-05-01", "holiday_end": "2019-05-04",
              "makeup_workdays": ["2019-04-28", "2019-05-05"], "signed_on": "2019-03-22"}),
            (2020, "2020.01.27", "国务院办公厅关于延长2020年春节假期的通知",
             "一、延长2020年春节假期至2月2日（农历正月初九，星期日），2月3日（星期一）起正常上班。",
             "国务院办公厅2020年1月26日",
             {"kind": "EXPLICIT_EXTENSION_CLAUSE", "festival": "春节",
              "holiday_end": "2020-02-02", "resume_work_on": "2020-02-03", "signed_on": "2020-01-26"}),
        )
        for year, publication, title, clause, signature, expected in fixtures:
            with self.subTest(year=year):
                at = datetime(year, 6, 1, tzinfo=timezone.utc)
                row = dict(self.row(), title=title, pubtimeStr=publication)
                text = title + clause + "二、其他事项另行通知。" + signature
                with patch("kinotch_time_policy.official._search_government_rows", return_value=[row]):
                    report = scan_holiday_corrections(year, now=lambda: at,
                        fetch=lambda url: self.page(url, text=text, at=at))
                entry = report["candidates"][0]
                self.assertEqual(entry["status"], "DOCUMENT_CANDIDATE")
                self.assertEqual(entry["partial_schedule"], dict(expected,
                    scope="FIRST_CLAUSE_ONLY", can_authorize_execution=False))
                self.assertNotIn("holidays", entry)
                self.assertNotIn("revision", entry)

    def test_partial_clause_rejects_unsupported_or_unsigned_text(self):
        from kinotch_time_policy.sources import describe_partial_notice_clause
        from datetime import date
        title = "国务院办公厅关于调整2019年劳动节假期安排的通知"
        clause = "一、2019年5月1日至4日放假调休，共4天。4月28日、5月5日上班。"
        signature = "国务院办公厅2019年3月22日"
        for text in (title, title+clause+signature, title+clause+"二、其他。"+
                     "国务院办公厅2019年3月23日", title+clause.replace("4天","5天")+
                     "二、其他。"+signature, title+clause.replace("4月28日","5月1日")+
                     "二、其他。"+signature):
            with self.subTest(text=text):
                self.assertIsNone(describe_partial_notice_clause(text, title=title,
                    year=2019, published_on=date(2019,3,22)))
        extension = "国务院办公厅关于延长2020年春节假期的通知"
        self.assertIsNone(describe_partial_notice_clause(
            extension+"一、延长2020年春节假期至2月2日，2月4日起正常上班。二、其他。国务院办公厅2020年1月26日",
            title=extension, year=2020, published_on=date(2020,1,27)))

    def test_report_and_cli_reuse_scan_without_replacing_annual_evidence(self):
        scan = {"year": 2026, "status": "SCANNED", "candidates": [self.row()],
                "proves_no_correction": False}
        with patch("kinotch_time_policy.refresh_candidate.scan_holiday_corrections",
                   return_value=scan) as scanner:
            report = collect_refresh_candidate(now=lambda: OBSERVED, fetch=fixture_page,
                                               include_corrections=True)
        self.assertEqual(scanner.call_count, 2)
        self.assertFalse(report["can_authorize_execution"])
        self.assertEqual(report["annual"][0]["status"], "OBSERVED_CANDIDATE")
        with patch("kinotch_time_policy.refresh_candidate.collect_refresh_candidate",
                   return_value=report) as collector, redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 1)
            self.assertTrue(collector.call_args.kwargs["include_corrections"])


class GovernmentNoMatchEnvelopeTests(unittest.TestCase):
    AT = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    EMPTY = {"code": 1001, "msg": "抱歉，没有找到相关结果", "data": [],
             "paramsVO": None, "searchVO": None}

    def read(self, obj, *, age="0", redirected=False):
        from email.utils import format_datetime
        from unittest.mock import MagicMock
        from kinotch_time_policy.official import _search_government_rows
        def open_request(request, **kwargs):
            response = MagicMock()
            response.__enter__.return_value = response
            response.geturl.return_value = ("https://example.invalid/" if redirected
                                              else request.full_url)
            response.headers = {"Date": format_datetime(self.AT, usegmt=True), "Age": age}
            response.read.return_value = json.dumps(obj, ensure_ascii=False).encode()
            return response
        opener = MagicMock()
        opener.open.side_effect = open_request
        with patch("kinotch_time_policy.official.urllib.request.build_opener", return_value=opener):
            return _search_government_rows("2026年假期", now=lambda: self.AT)

    def test_explicit_no_match_is_empty_query_result_not_authority(self):
        self.assertEqual(self.read(self.EMPTY), [])
        with patch("kinotch_time_policy.official._search_government_rows",
                   side_effect=[[], self.read(self.EMPTY)]):
            result = scan_holiday_corrections(2026, now=lambda: self.AT,
                fetch=lambda url: self.fail("no match reached document"))
        self.assertEqual(result["status"], "SCANNED")
        self.assertEqual(result["candidates"], [])
        self.assertFalse(result["proves_no_correction"])

    def test_no_match_requires_exact_envelope_and_current_direct_response(self):
        for value in (
            dict(self.EMPTY, code=1001.0),
            dict(self.EMPTY, code=500),
            dict(self.EMPTY, code=200),
            dict(self.EMPTY, msg="error"),
            dict(self.EMPTY, data=None),
            dict(self.EMPTY, data={}),
            dict(self.EMPTY, data=[{}]),
            dict(self.EMPTY, paramsVO={}),
            dict(self.EMPTY, searchVO={}),
            dict(self.EMPTY, extra=True),
            {key: value for key, value in self.EMPTY.items() if key != "data"},
        ):
            with self.subTest(value=value):
                self.assertIsNone(self.read(value))
        self.assertIsNone(self.read(self.EMPTY, age=str(7*86400)))
        self.assertIsNone(self.read(self.EMPTY, redirected=True))
