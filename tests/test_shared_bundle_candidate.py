"""Review-only bundle generation; no real network or source mutation."""
import ast
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
from contextlib import redirect_stdout, redirect_stderr
import unittest
from unittest.mock import patch

from test_shared_refresh_candidate import fixture_page
from kinotch_time_policy import bundled
from kinotch_time_policy.bundle_candidate import _render, prepare_bundle_candidate, main
from kinotch_time_policy.refresh_candidate import collect_refresh_candidate
from kinotch_time_policy.official import CN_NOTICE_LOCATORS, OfficialPage, _PRICE_EN, _PRICE_CN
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
        self.assertEqual(set(values), {"_ANNUAL", "_PRICE_OBSERVED", "_PRICE_PAGE_SHA256", "_PRICE_SOURCE_URL"})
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
        with patch.multiple(bundled, **data):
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
        with patch.multiple(bundled, **data):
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
