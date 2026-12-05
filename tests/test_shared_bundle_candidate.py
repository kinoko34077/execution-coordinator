"""Review-only bundle generation; no real network or source mutation."""
import ast
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import io
from contextlib import redirect_stdout, redirect_stderr
import unittest
from unittest.mock import patch

from test_shared_refresh_candidate import fixture_page
from test_shared_holiday_sources import TEXT
from kinotch_time_policy import bundled
from kinotch_time_policy.bundle_candidate import _render, _render_negative_only, prepare_bundle_candidate, main
from kinotch_time_policy.refresh_candidate import collect_refresh_candidate
from kinotch_time_policy.official import CN_NOTICE_LOCATORS, NoticeLocator, OfficialPage, _PRICE_EN, _PRICE_CN
from kinotch_time_policy.evidence import _attach


class BundleCandidateTests(unittest.TestCase):
    AT = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)

    def report(self, *, mirror=False):
        def fetch(url):
            if mirror and url == CN_NOTICE_LOCATORS[2027].url:
                raise OSError("fixture primary unavailable")
            if mirror and url.endswith("content_7085102.htm"):
                page = OfficialPage(url, fixture_page(CN_NOTICE_LOCATORS[2027].url,
                    self.AT).text, self.AT, "b"*64)
                return _attach(page, "official-page", page._evidence_key())
            return fixture_page(url, self.AT)
        with patch("kinotch_time_policy.official._search_government_rows", return_value=[]):
            return collect_refresh_candidate(now=lambda: self.AT, fetch=fetch,
                                             include_corrections=True)

    def literals(self, text):
        tree = ast.parse(text)
        self.assertIsInstance(tree.body[0], ast.Expr)
        self.assertIsInstance(tree.body[0].value, ast.Constant)
        values = {}
        for node in tree.body[1:]:
            self.assertIsInstance(node, ast.Assign)
            self.assertEqual(len(node.targets), 1)
            self.assertIsInstance(node.targets[0], ast.Name)
            values[node.targets[0].id] = ast.literal_eval(node.value)
        self.assertEqual(set(values), {"_NOTICE_LOCATORS", "_CORRECTION_FENCES", "_ANNUAL", "_PRICE_OBSERVED", "_PRICE_PAGE_SHA256", "_PRICE_SOURCE_URL"})
        return values

    def test_deterministic_data_only_proposal_retains_observation_and_mirror(self):
        report = self.report(mirror=True)
        text = _render(report, now=self.AT+timedelta(minutes=1))
        self.assertEqual(text, _render(report, now=self.AT+timedelta(minutes=2)))
        self.assertIn("REVIEW CANDIDATE ONLY", text)
        self.assertIn("content_7085102.htm", text)
        data = self.literals(text)
        self.assertEqual(data["_ANNUAL"][1][2], "b"*64)
        self.assertEqual(data["_PRICE_OBSERVED"], self.AT.isoformat())
        # Explicit test-only injection represents a reviewed immutable update;
        # rendering alone must not change the installed bundle.
        self.assertNotEqual(bundled._ANNUAL, data["_ANNUAL"])
        with patch.multiple(bundled, **{k: v for k, v in data.items() if k != "_NOTICE_LOCATORS"}):
            for item in report["annual"]:
                snap = bundled.bundled_notice(item["year"], at=self.AT,
                                              lifetime=timedelta(days=7))
                self.assertEqual(snap.revision, item["revision"])
                self.assertEqual(snap.observed_at, self.AT)
                self.assertIsNone(bundled.bundled_notice(item["year"],
                    at=snap.expires_at, lifetime=timedelta(days=7)))
            price = bundled.bundled_pricing(at=self.AT, lifetime=timedelta(days=1))
            self.assertEqual(price.observed_at, self.AT)
            self.assertIsNone(bundled.bundled_pricing(at=price.expires_at,
                                                    lifetime=timedelta(days=1)))

    def test_reject_partial_correction_stale_tamper_and_rollback(self):
        original = self.report()
        def change(path, value):
            candidate = deepcopy(original)
            target = candidate
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return candidate
        for path, value in (
            (["can_authorize_execution"], True),
            (["annual", 0, "status"], "UNAVAILABLE"),
            (["annual", 0, "year"], 2028),
            (["annual", 0, "retrieved_url"], "https://example.invalid/"),
            (["annual", 0, "revision"], "0"*64),
            (["annual", 0, "holidays"], ["2026-12-04"]),
            (["annual", 0, "page_sha256"], "bad"),
            (["annual", 0, "expires_at"], (self.AT+timedelta(days=8)).isoformat()),
            (["corrections", 0, "status"], "INCOMPLETE"),
            (["corrections", 1, "candidates"], [{}]),
            (["corrections", 1, "proves_no_correction"], True),
            (["pricing", "holiday_terms_matched"], False),
            (["pricing", "peak_windows_utc"], []),
            (["pricing", "retrieved_url"], "https://example.invalid/"),
            (["pricing", "source_url"], "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"),
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _render(change(path, value), now=self.AT)
        for now in (self.AT-timedelta(seconds=1), self.AT+timedelta(days=1)):
            with self.assertRaises(ValueError):
                _render(original, now=now)
        older = deepcopy(original)
        old = datetime(2026,12,4,9,tzinfo=timezone.utc)
        older["annual"][0]["observed_at"] = old.isoformat()
        older["annual"][0]["expires_at"] = (old+timedelta(days=7)).isoformat()
        with self.assertRaisesRegex(ValueError, "regressed"):
            _render(older, now=self.AT)

    def test_public_preparation_and_cli_failure_never_emit_partial_proposal(self):
        with patch("kinotch_time_policy.official._search_government_rows", return_value=[]):
            text = prepare_bundle_candidate(now=lambda: self.AT,
                                            fetch=lambda url: fixture_page(url,self.AT))
        self.literals(text)
        with patch("kinotch_time_policy.bundle_candidate.prepare_bundle_candidate",
                   side_effect=ValueError("fixture")), redirect_stdout(io.StringIO()) as out, \
                   redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("retain existing", err.getvalue())


    def test_chinese_official_price_fallback_survives_reviewed_bundle_roundtrip(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if url == _PRICE_EN:
                raise OSError("fixture English source unavailable")
            if url == _PRICE_CN:
                page = OfficialPage(url,
                    "北京时间周一至周五（不含中国法定节假日）"
                    "9:00-12:00、14:00-18:00为高峰时段；"
                    "其余时段，包括周末及中国法定节假日全天均为空闲时段。",
                    self.AT, "c"*64)
                return _attach(page, "official-page", page._evidence_key())
            return fixture_page(url, self.AT)
        with patch("kinotch_time_policy.official._search_government_rows", return_value=[]):
            report = collect_refresh_candidate(now=lambda: self.AT, fetch=fetch,
                                                 include_corrections=True)
        self.assertEqual(calls[-2:], [_PRICE_EN, _PRICE_CN])
        data = self.literals(_render(report, now=self.AT))
        self.assertEqual(data["_PRICE_SOURCE_URL"], _PRICE_CN)
        self.assertEqual(data["_PRICE_PAGE_SHA256"], "c"*64)
        with patch.multiple(bundled, **{k: v for k, v in data.items() if k != "_NOTICE_LOCATORS"}):
            price = bundled.bundled_pricing(at=self.AT, lifetime=timedelta(days=1))
            self.assertTrue(price.source_verified)
            self.assertEqual(price.source_url, _PRICE_CN)
            self.assertEqual(price.observed_at, self.AT)
            self.assertIsNone(bundled.bundled_pricing(at=price.expires_at,
                                                    lifetime=timedelta(days=1)))
        with patch.object(bundled, "_PRICE_SOURCE_URL", "https://example.invalid/"):
            self.assertIsNone(bundled.bundled_pricing(at=self.AT,
                                                    lifetime=timedelta(days=1)))
        # A conflicting source for the same observation time is not an update.
        with patch("kinotch_time_policy.bundle_candidate._PRICE_OBSERVED",
                   self.AT.isoformat()), patch(
                   "kinotch_time_policy.bundle_candidate._PRICE_PAGE_SHA256", "c"*64):
            with self.assertRaisesRegex(ValueError, "regressed or conflicts"):
                _render(report, now=self.AT)


    def test_negative_only_review_proposal_survives_restart_and_recovers(self):
        from kinotch_time_policy.acquisition import build_china_calendar
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        from kinotch_time_policy.holidays import DayKind
        from kinotch_time_policy.sources import VerifiedAnnualReference
        from test_shared_holiday_calendar import snapshot, DATA

        report = self.report()
        receipt = {"status": "DOCUMENT_CANDIDATE", "issuer": "国务院办公厅",
                   "source_url": "https://www.gov.cn/zhengce/zhengceku/202611/content_7999999.htm",
                   "published_on": "2026-11-06", "observed_at": self.AT.isoformat(),
                   "page_sha256": "c"*64}
        report["corrections"][0].update(status="INCOMPLETE", candidates=[receipt,
            {"status": "INDEX_CANDIDATE", "published_on": "2026-12-01"}])
        report["pricing"] = {"status": "UNAVAILABLE"}
        with self.assertRaises(ValueError):
            _render(report, now=self.AT)
        with patch("kinotch_time_policy.bundle_candidate.collect_refresh_candidate", return_value=report):
            proposal = prepare_bundle_candidate(now=lambda: self.AT)
        self.assertIn("NEGATIVE-ONLY", proposal)
        values = self.literals(proposal)
        from kinotch_time_policy import bundled_data
        for key, value in values.items():
            if key != "_CORRECTION_FENCES":
                self.assertEqual(value, getattr(bundled_data, key))
        self.assertEqual(values["_CORRECTION_FENCES"], ((2026, receipt["published_on"],
            receipt["source_url"], receipt["observed_at"], receipt["page_sha256"]),))
        # Simulate a reviewed install; the report alone is not trusted.
        old = bundled.bundled_notice(2026, at=self.AT, lifetime=timedelta(days=7))
        self.assertTrue(old.source_verified)
        ref = VerifiedAnnualReference.from_snapshot(old)
        day = date(2026, 10, 1)
        with patch.object(bundled, "_CORRECTION_FENCES", values["_CORRECTION_FENCES"]), patch(
                "kinotch_time_policy.official.load_official_notice",
                side_effect=OfficialNoticeUnavailable("outage")), patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                return_value={"status": "INCOMPLETE", "candidates": []}), patch(
                "kinotch_time_policy.official.load_replacement_notice", return_value=None) as replacement, patch(
                "kinotch_time_policy.acquisition._read_public_json") as api:
            for _ in range(2):
                cal = build_china_calendar(now=lambda: self.AT, reference_for=lambda year: ref)
                self.assertFalse(cal.refresh(2026))
                self.assertIs(cal.lookup(day, at=self.AT).kind, DayKind.UNKNOWN)
                self.assertIsNone(bundled.bundled_notice(2026, at=self.AT, lifetime=timedelta(days=7)))
                self.assertIsNotNone(bundled.bundled_notice(2027, at=self.AT, lifetime=timedelta(days=7)))
            api.assert_not_called()
            replacement.return_value = snapshot(dict(DATA[0], published_on="2026-11-07",
                notice_id="国办发明电〔2026〕11号",
                source_url="https://www.gov.cn/zhengce/zhengceku/202611/content_7999998.htm",
                holidays=[d for d in DATA[0]["holidays"] if d != day.isoformat()]),
                observed_at=self.AT, expires_at=self.AT+timedelta(days=7))
            cal = build_china_calendar(now=lambda: self.AT, reference_for=lambda year: ref)
            self.assertTrue(cal.refresh(2026))
            self.assertIs(cal.lookup(day, at=self.AT).kind, DayKind.WORKDAY)
            self.assertEqual(replacement.call_args.kwargs["published_after"], date(2026, 11, 6))
            # Incomplete search cannot remove an already reviewed restriction.
            no_new = self.report()
            with self.assertRaises(ValueError):
                _render(no_new, now=self.AT)
            with self.assertRaises(ValueError):
                _render_negative_only(no_new, now=self.AT)
        for invalid in (dict(receipt, status="INDEX_CANDIDATE"),
                        dict(receipt, page_sha256="fake"),
                        dict(receipt, source_url="https://example.invalid/"),
                        dict(receipt, observed_at=(self.AT-timedelta(days=8)).isoformat())):
            bad = deepcopy(report)
            bad["corrections"][0]["candidates"] = [invalid]
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _render_negative_only(bad, now=self.AT)

    def test_known_correction_later_complete_notice_roundtrip(self):
        old = CN_NOTICE_LOCATORS[2026]
        url = "https://www.gov.cn/zhengce/zhengceku/202611/content_7999998.htm"
        correction_url = url.replace("7999998", "7999999")
        title = "国务院办公厅关于调整2026年节假日安排的通知"
        correction = {"title": title, "url": correction_url, "puborg": "国务院办公厅",
                      "pubtimeStr": "2026.11.06"}
        revised = {"title": "国务院办公厅关于2026年部分节假日安排的通知",
                   "url": url, "puborg": "国务院办公厅",
                   "pcode": "国办发明电〔2026〕11号", "pubtimeStr": "2026.11.07"}
        body = (TEXT[2026].replace(old.notice_id, revised["pcode"])
                .replace("至7日（周三）放假调休，共7天", "至8日（周四）放假调休，共8天")
                + "2026年11月7日")
        def fetch(target):
            if target in (url, correction_url):
                page = OfficialPage(target, body if target == url else title, self.AT, "b"*64)
                return _attach(page, "official-page", page._evidence_key())
            return fixture_page(target, self.AT)
        def search(query, *, now):
            if query == revised["title"]:
                return [{"title": revised["title"], "url": old.url,
                         "puborg": "国务院办公厅", "pcode": old.notice_id,
                         "pubtimeStr": "2025.11.04"}, revised]
            return [correction] if "2026" in query else []
        with patch("kinotch_time_policy.official._search_government_rows", side_effect=search):
            report = collect_refresh_candidate(now=lambda: self.AT, fetch=fetch, include_corrections=True)
            data = self.literals(prepare_bundle_candidate(now=lambda: self.AT, fetch=fetch))
        self.assertEqual(report["annual"][0]["source_url"], url)
        self.assertEqual(report["annual"][0]["page_sha256"], "b"*64)
        self.assertIn("2026-10-08", report["annual"][0]["holidays"])
        self.assertEqual(data["_NOTICE_LOCATORS"][0], (2026, url, revised["pcode"], "2026-11-07"))
        installed = {y: NoticeLocator(y, u, n, date.fromisoformat(p))
                     for y, u, n, p in data["_NOTICE_LOCATORS"]}
        with patch("kinotch_time_policy.official.CN_NOTICE_LOCATORS", installed), patch.multiple(
                bundled, **{k: v for k, v in data.items() if k != "_NOTICE_LOCATORS"}):
            snap = bundled.bundled_notice(2026, at=self.AT, lifetime=timedelta(days=7))
            self.assertTrue(snap.source_verified)
            self.assertEqual(snap.revision, report["annual"][0]["revision"])
            self.assertIn(date(2026, 10, 8), snap.holidays)
            self.assertIsNone(bundled.bundled_notice(2026, at=snap.expires_at,
                                                     lifetime=timedelta(days=7)))
        # The CLI cannot publish the old identity over an unresolved correction,
        # accept same-day ordering, or substitute an old mirror for the new original.
        for section, key, value in (
            ("annual", "retrieved_url", old.url),
            ("annual", "published_on", "2026-11-06"),
            ("corrections", "status", "INCOMPLETE"),
        ):
            changed = deepcopy(report)
            changed[section][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                _render(changed, now=self.AT)
        def no_replacement(query, *, now):
            return [] if query == revised["title"] else search(query, now=now)
        with patch("kinotch_time_policy.official._search_government_rows", side_effect=no_replacement):
            unresolved = collect_refresh_candidate(now=lambda: self.AT, fetch=fetch, include_corrections=True)
        self.assertEqual(unresolved["annual"][0]["source_url"], old.url)
        with self.assertRaises(ValueError):
            _render(unresolved, now=self.AT)

    def test_discovered_future_year_roundtrip_without_hand_editing_locator(self):
        # Synthetic publication for an as-yet unpublished year, not live evidence.
        at = datetime(2027, 12, 4, 12, tzinfo=timezone.utc)
        url = "https://www.gov.cn/zhengce/zhengceku/202711/content_7999999.htm"
        row = {"title": "国务院办公厅关于2028年部分节假日安排的通知",
               "url": url, "puborg": "国务院办公厅",
               "pcode": "国办发明电〔2027〕11号", "pubtimeStr": "2027.11.05"}
        body = (TEXT[2027].replace("2027年部分", "2028年部分")
                .replace("〔2026〕10号", "〔2027〕11号") + "2027年11月5日")
        def fetch(target):
            if target == url:
                page = OfficialPage(url, body, at, "b"*64)
                return _attach(page, "official-page", page._evidence_key())
            return fixture_page(target, at)
        def search(query, *, now):
            return [row] if query == row["title"] else []
        with patch("kinotch_time_policy.official._search_government_rows", side_effect=search):
            report = collect_refresh_candidate(now=lambda: at, fetch=fetch,
                                                include_corrections=True)
            data = self.literals(prepare_bundle_candidate(now=lambda: at, fetch=fetch))
        self.assertEqual([r[0] for r in data["_ANNUAL"]], [2027, 2028])
        self.assertEqual([r[0] for r in data["_NOTICE_LOCATORS"]], [2026, 2027, 2028])
        self.assertNotIn(2028, CN_NOTICE_LOCATORS)
        # Simulate installing the reviewed data, without changing the source tree.
        installed = {y: NoticeLocator(y, u, n, date.fromisoformat(p))
                     for y, u, n, p in data["_NOTICE_LOCATORS"]}
        with patch("kinotch_time_policy.official.CN_NOTICE_LOCATORS", installed), patch.multiple(
                bundled, **{k: v for k, v in data.items() if k != "_NOTICE_LOCATORS"}):
            snap = bundled.bundled_notice(2028, at=at, lifetime=timedelta(days=7))
            self.assertTrue(snap.source_verified)
            self.assertEqual(snap.revision, report["annual"][1]["revision"])
            self.assertEqual(snap.source_url, url)
            self.assertIsNone(bundled.bundled_notice(2028, at=snap.expires_at,
                                                    lifetime=timedelta(days=7)))
        for key, value in (("source_url", "https://example.invalid/"),
                           ("retrieved_url", CN_NOTICE_LOCATORS[2027].url),
                           ("notice_id", "国办发明电〔2026〕11号"),
                           ("published_on", "2028-11-05")):
            changed = deepcopy(report)
            changed["annual"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                _render(changed, now=at)
