"""Source format/authority tests using fixed government-derived evidence."""
from datetime import date, datetime, timedelta, timezone
from dataclasses import replace
from email.utils import format_datetime
from pathlib import Path
import sys
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/kinotch-time-policy/src"))
from kinotch_time_policy.calendar import HolidayCalendar
from kinotch_time_policy.acquisition import build_china_calendar, fetch_public_json
from kinotch_time_policy.storage import AnnualNoticeFiles
from kinotch_time_policy.official import (
    CN_NOTICE_LOCATORS, OfficialPage, fetch_official_page, load_official_notice, load_official_pricing,
    PricingEvidenceCache, load_discovered_notice, load_replacement_notice, _discover_locator,
)
from kinotch_time_policy.holidays import DayKind, HolidaySnapshot
from kinotch_time_policy.evidence import _attach
from kinotch_time_policy.sources import (
    VerifiedAnnualReference, timor_loader, holiday_cn_loader,
    parse_verified_government_notice,
)
from test_shared_holiday_calendar import DATA, OBSERVED, EXPIRES, snapshot


def response(item, timor):
    rows = [{"date": day, ("holiday" if timor else "isOffDay"): holiday}
            for holiday, dates in ((True, item["holidays"]), (False, item["makeup_workdays"]))
            for day in dates]
    if timor:
        return {"code": 0, "holiday": {row["date"][5:]: row for row in rows}}
    return {"year": item["year"], "papers": [item["source_url"]], "days": rows}


# Fixed schedule facts transcribed from the two State Council notices.
# No response obtained during a test can grant current evidence.
TEXT = {
    2026: """国务院办公厅关于2026年部分节假日安排的通知
国办发明电〔2025〕7号
一、元旦：1月1日（周四）至3日（周六）放假调休，共3天。1月4日（周日）上班。
二、春节：2月15日（周日）至23日（周一）放假调休，共9天。2月14日（周六）、2月28日（周六）上班。
三、清明节：4月4日（周六）至6日（周一）放假，共3天。
四、劳动节：5月1日（周五）至5日（周二）放假调休，共5天。5月9日（周六）上班。
五、端午节：6月19日（周五）至21日（周日）放假，共3天。
六、中秋节：9月25日（周五）至27日（周日）放假，共3天。
七、国庆节：10月1日（周四）至7日（周三）放假调休，共7天。9月20日（周日）、10月10日（周六）上班。
国务院办公厅""",
    2027: """国务院办公厅关于2027年部分节假日安排的通知
国办发明电〔2026〕10号
一、元旦：1月1日（周五）至3日（周日）放假，共3天。
二、春节：2月5日（农历除夕、周五）至13日（农历正月初八、周六）放假调休，共9天。1月31日（周日）、2月14日（周日）上班。
三、清明节：4月3日（周六）至5日（周一）放假，共3天。
四、劳动节：5月1日（周六）至5日（周三）放假调休，共5天。5月8日（周六）上班。
五、端午节：6月9日（周三）放假，共1天。
六、中秋节：9月15日（周三）放假，共1天。
七、国庆节：10月1日（周五）至7日（周四）放假调休，共7天。9月26日（周日）、10月9日（周六）上班。
鼓励单位和个人结合落实带薪年休假等制度，实际形成较长假期，推动错峰出行。
国务院办公厅""",
}


def government(item, text=None):
    result = parse_verified_government_notice(
        TEXT[item["year"]] if text is None else text,
        year=item["year"], source_url=item["source_url"],
        notice_id=item["notice_id"], published_on=date.fromisoformat(item["published_on"]),
        observed_at=OBSERVED, expires_at=EXPIRES)
    return _attach(result, "annual-notice", result._evidence_key())


def test_page(url, text):
    page = OfficialPage(url, text, OBSERVED, "a"*64)
    return _attach(page, "official-page", page._evidence_key())


class AnnualSourceTests(unittest.TestCase):
    def setUp(self):
        # These tests exercise synthetic observations independent of the
        # date-dependent immutable-source bootstrap, tested separately below.
        for target in ("bundled_notice", "bundled_pricing"):
            mock = patch("kinotch_time_policy.bundled." + target, return_value=None)
            mock.start()
            self.addCleanup(mock.stop)

    def test_three_routes_produce_same_verified_snapshot(self):
        for item in DATA:
            snap = snapshot(item)
            ref = VerifiedAnnualReference.from_snapshot(snap)
            self.assertEqual(timor_loader(lambda url: response(item, True), lambda year: ref)(item["year"]), snap)
            self.assertEqual(holiday_cn_loader(lambda url: response(item, False), lambda year: ref)(item["year"]), snap)
            self.assertEqual(government(item), snap)

    def test_mismatched_partial_and_empty_payloads_cannot_extend_authority(self):
        item = DATA[0]
        ref = VerifiedAnnualReference.from_snapshot(snapshot(item))
        payload = response(item, True)
        payload["holiday"].pop("01-01")
        with self.assertRaises(ValueError):
            timor_loader(lambda url: payload, lambda year: ref)(2026)
        payload = response(item, False)
        payload["days"].append({"date": "2026-12-04", "isOffDay": True})
        with self.assertRaises(ValueError):
            holiday_cn_loader(lambda url: payload, lambda year: ref)(2026)
        payload = response(item, False)
        payload["days"] = []
        with self.assertRaises(ValueError):
            holiday_cn_loader(lambda url: payload, lambda year: ref)(2026)
        payload = response(item, False)
        payload["papers"] = []
        with self.assertRaises(ValueError):
            holiday_cn_loader(lambda url: payload, lambda year: ref)(2026)
        # No verified reference means no network and no authority.
        def prohibited(url):
            self.fail("source queried without a verified reference")
        self.assertIsNone(timor_loader(prohibited, lambda year: None)(2026))

    def test_fallback_to_government_and_stop_after_success(self):
        item = DATA[0]
        ref = VerifiedAnnualReference.from_snapshot(snapshot(item))
        calls = []
        def fetch(url):
            calls.append(url)
            if "timor.tech" in url:
                raise TimeoutError()
            return {"year": 2026, "papers": [], "days": []}
        def official(year):
            calls.append("government")
            return government(item)
        cal = HolidayCalendar([timor_loader(fetch, lambda year: ref),
                               holiday_cn_loader(fetch, lambda year: ref),
                               official], now=lambda: OBSERVED)
        self.assertTrue(cal.refresh(2026))
        self.assertEqual(calls, [
            "https://timor.tech/api/holiday/year/2026/",
            "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/2026.json",
            "government"])
        self.assertIs(cal.classify(date(2026, 10, 1), at=OBSERVED), DayKind.HOLIDAY)
        self.assertTrue(cal.refresh(2026))
        self.assertEqual(len(calls), 3)

    def test_unsupported_government_text_does_not_guess(self):
        text = TEXT[2027]
        for bad in (text.replace("共9天", "共8天"),
                    text.replace("三、清明节", "三、其他"),
                    text.replace("9月26日", "9月31日"),
                    text.replace("10月9日（周六）上班。", "10月9日（周六）上班。10月16日上班。"),
                    text.replace("国办发明电〔2026〕10号", "不同通知")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                government(DATA[1], bad)

    def test_atomic_local_first_store_reuse_and_corrupt_recovery(self):
        item = DATA[0]
        reference = VerifiedAnnualReference.from_snapshot(snapshot(item))
        calls = []
        def fetch(url):
            calls.append(url)
            return response(item, True)
        def official(year):
            self.fail("government fallback not needed")
        with TemporaryDirectory() as root:
            root = Path(root)
            def new_calendar():
                return build_china_calendar(directory=root, reference_for=lambda year: reference,
                                            government_loader=official, fetch=fetch,
                                            now=lambda: OBSERVED)
            first = new_calendar()
            self.assertTrue(first.refresh(2026))
            self.assertEqual(len(calls), 1)
            saved = root / "CN-2026.json"
            self.assertTrue(saved.is_file())
            original = saved.read_bytes()
            stamp = saved.stat().st_mtime_ns
            second = new_calendar()
            self.assertTrue(second.refresh(2026))
            self.assertEqual(len(calls), 1)
            self.assertEqual(saved.stat().st_mtime_ns, stamp)
            self.assertIs(second.classify(date(2026, 10, 1), at=OBSERVED), DayKind.HOLIDAY)
            saved.write_text('{"holidays":["2026-12-04"],"makeup_workdays":[]}', encoding="utf-8")
            third = new_calendar()
            self.assertTrue(third.refresh(2026))
            self.assertEqual(len(calls), 2)
            self.assertEqual(saved.read_bytes(), original)
            self.assertEqual([p.name for p in root.iterdir()], ["CN-2026.json"])
            with self.assertRaises(ValueError):
                AnnualNoticeFiles(root, lambda year: None).save(snapshot(item))

    def test_fixed_public_transport_and_response_bound(self):
        url = "https://timor.tech/api/holiday/year/2026/"
        with self.assertRaises(ValueError):
            fetch_public_json("https://example.org/2026.json")
        with self.assertRaises(ValueError):
            fetch_public_json(url + "?token=not-allowed")
        with patch("kinotch_time_policy.acquisition.urllib.request.build_opener") as build:
            opener = build.return_value
            reply = MagicMock()
            opener.open.return_value.__enter__.return_value = reply
            reply.read.return_value = b'{"code":0,"holiday":{}}'
            self.assertEqual(fetch_public_json(url)["code"], 0)
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, url)
            self.assertEqual(request.get_method(), "GET")
            self.assertFalse(request.has_header("Authorization"))
            self.assertEqual(opener.open.call_args.kwargs["timeout"], 5)
            reply.read.return_value = b"x" * (128 * 1024 + 1)
            with self.assertRaises(ValueError):
                fetch_public_json(url)
            reply.read.return_value = b'{"code":0,"code":1}'
            with self.assertRaises(ValueError):
                fetch_public_json(url)

    def test_official_article_identity_signature_and_lifetime(self):
        for item in DATA:
            loc = CN_NOTICE_LOCATORS[item["year"]]
            pub = loc.published_on
            full = TEXT[item["year"]] + f"{pub.year}年{pub.month}月{pub.day}日 unrelated footer"
            result = load_official_notice(loc, lifetime=timedelta(days=1), now=lambda: OBSERVED,
                fetch=lambda url: test_page(url, full))
            self.assertEqual(result.holidays, snapshot(item).holidays)
            self.assertEqual(result.makeup_workdays, snapshot(item).makeup_workdays)
            self.assertEqual(result.expires_at, EXPIRES)
            with self.assertRaises(ValueError):
                load_official_notice(loc, lifetime=timedelta(days=1), now=lambda: OBSERVED,
                    fetch=lambda url: test_page(url, TEXT[item["year"]]))

    def test_pricing_official_language_fallback(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if "/zh-cn/" not in url:
                raise TimeoutError()
            text = ("北京时间周一至周五（不含中国法定节假日）9:00 - 12:00、14:00 - 18:00 为高峰时段；"
                    "其余时段，包括周末及中国法定节假日全天均为空闲时段。")
            return test_page(url, text)
        result = load_official_pricing(lifetime=timedelta(days=1), now=lambda: OBSERVED, fetch=fetch)
        self.assertTrue(result.holiday_exemptions_verified)
        self.assertEqual(result.expires_at, EXPIRES)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(load_official_pricing(lifetime=timedelta(days=1), now=lambda: OBSERVED,
            fetch=lambda url: test_page(url, "unsupported terms")))

    def test_raw_snapshot_reference_and_page_cannot_mint_provenance(self):
        item = DATA[0]
        raw = HolidaySnapshot.from_verified_notice(item, observed_at=OBSERVED, expires_at=EXPIRES)
        self.assertFalse(raw.source_verified)
        self.assertFalse(HolidayCalendar().install_verified(raw, at=OBSERVED))
        with self.assertRaises(ValueError):
            VerifiedAnnualReference.from_snapshot(raw)
        verified = VerifiedAnnualReference.from_snapshot(snapshot(item))
        fake = replace(verified, revision=raw.revision)
        self.assertFalse(fake.source_verified)
        with self.assertRaises(ValueError):
            fake.accept(set(raw.holidays), set(raw.makeup_workdays))
        loc = CN_NOTICE_LOCATORS[2026]
        full = TEXT[2026] + "2025年11月4日"
        with self.assertRaises(ValueError):
            load_official_notice(loc, lifetime=timedelta(days=1), now=lambda: OBSERVED,
                fetch=lambda url: OfficialPage(url, full, OBSERVED, "a"*64))
        terms = ("Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, "
                 "Monday through Friday, excluding Chinese public holidays. "
                 "All other hours are off-peak, including weekends and Chinese public holidays in full.")
        self.assertIsNone(load_official_pricing(lifetime=timedelta(days=1), now=lambda: OBSERVED,
            fetch=lambda url: OfficialPage(url, terms, OBSERVED, "a"*64)))

    def test_official_fetch_path_attaches_provenance_and_accounts_for_age(self):
        loc = CN_NOTICE_LOCATORS[2026]
        full = "<html><body>" + TEXT[2026] + "2025年11月4日</body></html>"
        with patch("kinotch_time_policy.official.urllib.request.build_opener") as build:
            opener = build.return_value
            reply = MagicMock()
            opener.open.return_value.__enter__.return_value = reply
            reply.read.return_value = full.encode("utf-8")
            reply.headers = {"Date": format_datetime(OBSERVED, usegmt=True), "Age": "60"}
            page = fetch_official_page(loc.url)
            self.assertTrue(page.source_verified)
            self.assertEqual(page.observed_at, OBSERVED-timedelta(seconds=60))
            actual = load_official_notice(loc, lifetime=timedelta(days=1), now=lambda: OBSERVED,
                                          fetch=lambda url: page)
            self.assertTrue(actual.source_verified)
            self.assertEqual(actual.holidays, snapshot(DATA[0]).holidays)
            self.assertFalse(replace(page, text=page.text+" changed").source_verified)
            with self.assertRaises(ValueError):
                fetch_official_page("https://example.org/notice")

    def test_official_evidence_lifetime_ceiling(self):
        with self.assertRaises(ValueError):
            load_official_notice(CN_NOTICE_LOCATORS[2026], lifetime=timedelta(days=8))
        with self.assertRaises(ValueError):
            load_official_pricing(lifetime=timedelta(days=2))

    def test_untrusted_notice_locator_rejected_before_acquisition(self):
        loc = CN_NOTICE_LOCATORS[2026]
        def prohibited(url):
            self.fail("unpinned locator reached network")
        for fake in (replace(loc, url="https://www.gov.cn/zhengce/content/202511/content_123.htm"),
                     replace(loc, notice_id="different notice"),
                     replace(loc, published_on=date(2025, 11, 5)),
                     replace(loc, year=2028)):
            with self.subTest(locator=fake), self.assertRaises(ValueError):
                load_official_notice(fake, lifetime=timedelta(days=1), fetch=prohibited)
        with self.assertRaises(TypeError):
            CN_NOTICE_LOCATORS[2028] = replace(loc, year=2028)

    def test_default_composition_owns_official_acquisition_and_reuses_year(self):
        calls = []
        def read_notice(locator, *, lifetime, now):
            calls.append((locator.year, lifetime))
            return snapshot(DATA[locator.year - 2026])
        def unexpected(url):
            self.fail("third-party I/O without current verified reference")
        with TemporaryDirectory() as root, patch(
                "kinotch_time_policy.official.load_official_notice", side_effect=read_notice), patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                return_value={"candidates": []}) as scan:
            root = Path(root)
            cal = build_china_calendar(directory=root, fetch=unexpected,
                                        now=lambda: OBSERVED, notice_lifetime=timedelta(days=1))
            day = date(2026, 10, 1)
            self.assertTrue(cal.prepare(day, next_year=True))
            for _ in range(12):
                self.assertTrue(cal.prepare(day, next_year=True))
                result = cal.lookup(day, at=OBSERVED)
                self.assertIs(result.kind, DayKind.HOLIDAY)
                self.assertEqual(result.region, "CN")
                self.assertEqual(result.coverage_year, 2026)
                self.assertEqual(result.revision, snapshot(DATA[0]).revision)
                self.assertEqual(result.observed_at, OBSERVED)
                self.assertEqual(result.expires_at, EXPIRES)
            self.assertEqual(calls, [(2026, timedelta(days=1)), (2027, timedelta(days=1))])
            self.assertEqual(scan.call_count, 2)
            self.assertTrue((root / "CN-2026.json").is_file())
            self.assertTrue((root / "CN-2027.json").is_file())
            self.assertFalse(cal.prepare(day, region="JP"))
            self.assertIs(cal.lookup(day, region="JP", at=OBSERVED).kind, DayKind.UNKNOWN)
            expired = cal.lookup(day, at=EXPIRES)
            self.assertIs(expired.kind, DayKind.UNKNOWN)
            self.assertIsNone(expired.source_url)
            self.assertEqual(len(calls), 2)

    def test_expired_reference_does_not_trigger_third_party_calls(self):
        old = VerifiedAnnualReference.from_snapshot(snapshot(DATA[0]))
        calls = []
        def missing(year):
            calls.append(year)
            return None
        def unexpected(url):
            self.fail("expired official reference caused external API acquisition")
        with TemporaryDirectory() as root:
            cal = build_china_calendar(directory=Path(root), reference_for=lambda year: old,
                                        government_loader=missing, fetch=unexpected,
                                        now=lambda: EXPIRES)
            for _ in range(4):
                self.assertFalse(cal.prepare(date(2026, 10, 1)))
            self.assertEqual(calls, [2026])
            self.assertIs(cal.lookup(date(2026, 10, 1), at=EXPIRES).kind, DayKind.UNKNOWN)

    def test_cold_start_older_official_cannot_override_newer_reference(self):
        item = DATA[0]
        newer = snapshot(item, observed_at=OBSERVED+timedelta(minutes=1))
        ref = VerifiedAnnualReference.from_snapshot(newer)
        def unavailable(url):
            raise OSError("external outage")
        with TemporaryDirectory() as root:
            cal = build_china_calendar(directory=Path(root), reference_for=lambda year: ref,
                                        government_loader=lambda year: snapshot(item),
                                        fetch=unavailable, now=lambda: OBSERVED+timedelta(minutes=1))
            self.assertFalse(cal.prepare(date(2026, 10, 1)))
            self.assertIs(cal.lookup(date(2026, 10, 1), at=OBSERVED+timedelta(minutes=1)).kind,
                          DayKind.UNKNOWN)

    def test_pricing_cache_reuses_observation_and_recovers_after_expiry(self):
        current = [OBSERVED]
        calls = []
        terms = ("Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, "
                 "Monday through Friday, excluding Chinese public holidays. "
                 "All other hours are off-peak, including weekends and Chinese public holidays in full.")
        outage = [False]
        def fetch(url):
            calls.append(url)
            if outage[0]:
                raise TimeoutError()
            page = OfficialPage(url, terms, current[0], "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        price = PricingEvidenceCache(now=lambda: current[0], fetch=fetch,
                                     lifetime=timedelta(hours=12),
                                     retry_after=timedelta(minutes=1))
        self.assertIsNone(price.current())
        self.assertTrue(price.refresh())
        initial = price.current()
        self.assertTrue(initial.source_verified)
        for _ in range(20):
            self.assertTrue(price.refresh())
            self.assertIs(price.current(), initial)
        self.assertEqual(len(calls), 1)
        current[0] += timedelta(hours=12)
        outage[0] = True
        self.assertIsNone(price.current())
        self.assertFalse(price.refresh())
        self.assertEqual(len(calls), 3)
        for _ in range(5):
            self.assertFalse(price.refresh())
        self.assertEqual(len(calls), 3)
        current[0] += timedelta(minutes=1)
        outage[0] = False
        self.assertTrue(price.refresh())
        self.assertEqual(len(calls), 4)
        self.assertTrue(price.current().source_verified)
        self.assertGreater(price.current().observed_at, initial.observed_at)


class BundledEvidenceTests(unittest.TestCase):
    AT = datetime(2026, 12, 4, 11, tzinfo=timezone.utc)

    def test_fresh_immutable_source_cold_start_without_network_or_cache_write(self):
        from kinotch_time_policy.bundled import bundled_notice, bundled_pricing
        from kinotch_time_policy.deepseek_pricing import DeepSeekPricingGuard

        def prohibited(*args, **kwargs):
            self.fail("valid bundled evidence caused network access")
        for _ in range(2):
            with TemporaryDirectory() as root:
                cal = build_china_calendar(directory=Path(root), now=lambda: self.AT,
                    fetch=prohibited, government_loader=prohibited)
                self.assertTrue(cal.prepare(date(2026, 12, 4), next_year=True))
                for item in DATA:
                    year = item["year"]
                    snap = bundled_notice(year, at=self.AT, lifetime=timedelta(days=7))
                    self.assertTrue(snap.source_verified)
                    self.assertEqual(snap.holidays, snapshot(item).holidays)
                    self.assertEqual(snap.makeup_workdays, snapshot(item).makeup_workdays)
                    for day in snap.holidays:
                        self.assertIs(cal.lookup(day, at=self.AT).kind, DayKind.HOLIDAY)
                self.assertEqual(list(Path(root).iterdir()), [])
                prices = PricingEvidenceCache(now=lambda: self.AT, fetch=prohibited)
                self.assertTrue(prices.refresh())
                p = prices.current()
                self.assertEqual(p, bundled_pricing(at=self.AT, lifetime=timedelta(days=1)))
                self.assertTrue(DeepSeekPricingGuard(p, now=lambda: self.AT, holidays=cal)
                    .evaluate(duration_seconds=1).allowed)

    def test_bundle_freshness_not_reset_by_restart_or_shorter_policy(self):
        from kinotch_time_policy.bundled import bundled_notice, bundled_pricing
        ttl = timedelta(days=7)
        snap = bundled_notice(2026, at=self.AT, lifetime=ttl)
        self.assertIsNone(bundled_notice(2026, at=snap.observed_at-timedelta(microseconds=1), lifetime=ttl))
        self.assertIsNone(bundled_notice(2026, at=snap.expires_at, lifetime=ttl))
        self.assertIsNone(bundled_notice(2026, at=self.AT, lifetime=timedelta(days=8)))
        self.assertIsNone(bundled_notice(2026, at=self.AT, lifetime=timedelta(minutes=1)))
        self.assertIsNone(bundled_notice(2028, at=self.AT, lifetime=ttl))
        price = bundled_pricing(at=self.AT, lifetime=timedelta(days=1))
        self.assertIsNone(bundled_pricing(at=price.expires_at, lifetime=timedelta(days=1)))
        self.assertIsNone(bundled_pricing(at=self.AT, lifetime=timedelta(days=2)))
        def down(*args, **kwargs):
            raise OSError("simulated all sources unavailable")
        with TemporaryDirectory() as root:
            expired = build_china_calendar(directory=Path(root), now=lambda: snap.expires_at,
                                            fetch=down, government_loader=down)
            self.assertFalse(expired.prepare(date(2026, 10, 1)))
            self.assertIs(expired.lookup(date(2026, 10, 1), at=snap.expires_at).kind, DayKind.UNKNOWN)
            prices = PricingEvidenceCache(now=lambda: price.expires_at, fetch=down)
            self.assertFalse(prices.refresh())
            self.assertIsNone(prices.current())

    def test_newer_verified_reference_rejects_older_bundle_and_uses_api_fallback(self):
        from kinotch_time_policy.bundled import bundled_notice
        original = bundled_notice(2026, at=self.AT, lifetime=timedelta(days=7))
        changed = dict(DATA[0], holidays=[d for d in DATA[0]["holidays"] if d != "2026-10-01"])
        newer = snapshot(changed, observed_at=self.AT-timedelta(minutes=1),
                         expires_at=self.AT+timedelta(days=1))
        self.assertGreater(newer.observed_at, original.observed_at)
        ref = VerifiedAnnualReference.from_snapshot(newer)
        calls = []
        def fetch(url):
            calls.append(url)
            if "timor" in url:
                raise TimeoutError()
            return response(changed, False)
        with TemporaryDirectory() as root:
            root = Path(root)
            cal = build_china_calendar(directory=root, reference_for=lambda year: ref,
                now=lambda: self.AT, fetch=fetch,
                government_loader=lambda year: self.fail("unneeded official fallback"))
            self.assertTrue(cal.prepare(date(2026, 10, 1)))
            self.assertEqual(len(calls), 2)
            self.assertIs(cal.lookup(date(2026, 10, 1), at=self.AT).kind, DayKind.WORKDAY)
            # Restart with the same trusted reference, no external I/O.
            cal2 = build_china_calendar(directory=root, reference_for=lambda year: ref,
                now=lambda: self.AT, fetch=lambda url: self.fail("unneeded I/O"))
            self.assertTrue(cal2.prepare(date(2026, 10, 1)))
            self.assertIs(cal2.lookup(date(2026, 10, 1), at=self.AT).kind, DayKind.WORKDAY)

    def test_raw_cache_cannot_override_bundle_and_corrupt_bundle_revision_is_rejected(self):
        from kinotch_time_policy import bundled
        with TemporaryDirectory() as root:
            root = Path(root)
            (root/"CN-2026.json").write_text('{"holidays":["2026-12-04"],"makeup_workdays":[]}')
            cal = build_china_calendar(directory=root, now=lambda: self.AT,
                fetch=lambda url: self.fail("unexpected public I/O"))
            self.assertTrue(cal.prepare(date(2026, 12, 4)))
            self.assertIs(cal.lookup(date(2026, 12, 4), at=self.AT).kind, DayKind.WORKDAY)
        record = bundled._ANNUAL[0]
        with patch.object(bundled, "_ANNUAL", ((record[0], record[1], record[2],
                record[3], record[4]+("12-04",), record[5]),)):
            self.assertIsNone(bundled.bundled_notice(2026, at=self.AT, lifetime=timedelta(days=7)))


class OfficialRefreshFallbackTests(unittest.TestCase):
    def test_2027_pinned_mirror_same_revision_after_stale_or_failed_primary(self):
        loc = CN_NOTICE_LOCATORS[2027]
        now = OBSERVED + timedelta(minutes=1)
        full = TEXT[2027] + "2026年11月5日"
        mirror = "https://www.gov.cn/zhengce/zhengceku/202611/content_7085102.htm"
        for mode in ("timeout", "stale", "future", "malformed"):
            calls = []
            def fetch(url):
                calls.append(url)
                if url == loc.url:
                    if mode == "timeout":
                        raise TimeoutError()
                    at = (now-timedelta(days=8) if mode == "stale" else
                          now+timedelta(seconds=1) if mode == "future" else now)
                    page = OfficialPage(url, "not notice" if mode == "malformed" else full, at, "a"*64)
                    return _attach(page, "official-page", page._evidence_key())
                self.assertEqual(url, mirror)
                return test_page(url, full)
            snap = load_official_notice(loc, lifetime=timedelta(days=7), fetch=fetch, now=lambda: now)
            self.assertTrue(snap.source_verified)
            self.assertEqual(snap.source_url, loc.url)
            self.assertEqual(snap.revision, snapshot(dict(DATA[1], source_url=loc.url)).revision)
            self.assertEqual(calls, [loc.url, mirror])

    def test_independent_government_republication_recovers_after_central_outage(self):
        from kinotch_time_policy.official import _CN_NOTICE_MIRRORS
        # Force acquisition after the immutable package's original observation
        # has expired. The alternate source must supply its own fresh receipt.
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        for year, item in zip((2026, 2027), DATA):
            with self.subTest(year=year):
                loc = CN_NOTICE_LOCATORS[year]
                mirror = _CN_NOTICE_MIRRORS[year][-1]
                self.assertNotIn("www.gov.cn/", mirror)
                full = TEXT[year] + f"{year-1}年11月{4 if year == 2026 else 5}日"
                calls, accepted = [], []
                def fetch(url):
                    calls.append(url)
                    if url != mirror:
                        raise TimeoutError("central source unavailable")
                    page = OfficialPage(url, full, now, "b"*64)
                    return _attach(page, "official-page", page._evidence_key())
                result = load_official_notice(loc, lifetime=timedelta(days=7),
                    fetch=fetch, now=lambda: now, on_accepted=accepted.append)
                self.assertTrue(result.source_verified)
                self.assertEqual(result.revision, snapshot(dict(item, source_url=loc.url)).revision)
                self.assertEqual(result.observed_at, now)
                self.assertEqual(result.expires_at, now+timedelta(days=7))
                self.assertEqual(result.source_url, loc.url)
                self.assertEqual(calls, [loc.url, *_CN_NOTICE_MIRRORS[year]])
                self.assertEqual([page.url for page in accepted], [mirror])

    def test_regional_republication_cannot_change_schedule_or_reset_stale_receipt(self):
        from kinotch_time_policy.official import _CN_NOTICE_MIRRORS
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        loc = CN_NOTICE_LOCATORS[2026]
        mirror = _CN_NOTICE_MIRRORS[2026][-1]
        full = TEXT[2026] + "2025年11月4日"
        changed = full.replace("1月4日（周日）上班", "1月5日（周一）上班")
        self.assertNotEqual(changed, full)
        for text, observed in ((changed, now), (full, now-timedelta(days=8))):
            def fetch(url):
                if url != mirror:
                    raise TimeoutError()
                page = OfficialPage(url, text, observed, "c"*64)
                return _attach(page, "official-page", page._evidence_key())
            with self.assertRaises(ValueError):
                load_official_notice(loc, lifetime=timedelta(days=7), fetch=fetch, now=lambda: now)

    def test_independent_republication_transport_only_accepts_exact_pinned_url(self):
        from kinotch_time_policy.official import _CN_NOTICE_MIRRORS
        mirror = _CN_NOTICE_MIRRORS[2026][-1]
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {"Date": format_datetime(OBSERVED), "Age": "0"}
        response.read.return_value = b"<html>test</html>"
        with patch("kinotch_time_policy.official.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = response
            page = fetch_official_page(mirror)
            self.assertTrue(page.source_verified)
            self.assertEqual(page.url, mirror)
            with self.assertRaises(ValueError):
                fetch_official_page(mirror+"?other=1")
            self.assertEqual(opener.return_value.open.call_count, 1)

    def test_pricing_stale_primary_uses_current_official_alternate(self):
        now = OBSERVED + timedelta(minutes=1)
        calls = []
        terms = ("Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, "
                 "Monday through Friday, excluding Chinese public holidays. "
                 "All other hours are off-peak, including weekends and Chinese public holidays in full.")
        def fetch(url):
            calls.append(url)
            observed = now-timedelta(days=2) if "/zh-cn/" not in url else OBSERVED
            page = OfficialPage(url, terms, observed, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        price = load_official_pricing(lifetime=timedelta(days=1), now=lambda: now, fetch=fetch)
        self.assertTrue(price.holiday_exemptions_verified)
        self.assertEqual(price.observed_at, OBSERVED)
        self.assertEqual(len(calls), 2)
        self.assertIn("/zh-cn/", price.source_url)


class OfficialNoticeDiscoveryTests(unittest.TestCase):
    # Synthetic future notice for an as-yet unpublished year; not live evidence.
    AT = datetime(2027, 12, 4, 12, tzinfo=timezone.utc)
    URL = "https://www.gov.cn/zhengce/zhengceku/202711/content_7999999.htm"

    def row(self):
        return {"title": "国务院办公厅关于<em>2028</em>年部分节假日安排的通知",
                "url": self.URL, "puborg": "国务院办公厅",
                "pcode": "国办发明电〔2027〕11号", "pubtimeStr": "2027.11.05"}

    def search_reply(self, rows, *, total=None, age="0"):
        obj = {"code": 200, "searchVO": {"catMap": {"gongwen": {
            "totalCount": len(rows) if total is None else total, "listVO": rows}}}}
        def open_request(request, **kwargs):
            from urllib.parse import urlsplit, parse_qs
            parsed = urlsplit(request.full_url)
            self.assertEqual(parsed.hostname, "sousuo.www.gov.cn")
            self.assertEqual(parsed.path, "/search-gov/data")
            self.assertEqual(parse_qs(parsed.query)["q"], ["国务院办公厅关于2028年部分节假日安排的通知"])
            reply = MagicMock()
            reply.__enter__.return_value = reply
            reply.geturl.return_value = request.full_url
            reply.headers = {"Date": format_datetime(self.AT, usegmt=True), "Age": age}
            reply.read.return_value = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            return reply
        opener = MagicMock()
        opener.open.side_effect = open_request
        return opener

    def test_discovery_requires_direct_complete_official_notice(self):
        body = (TEXT[2027].replace("2027年部分", "2028年部分")
                .replace("〔2026〕10号", "〔2027〕11号") + "2027年11月5日")
        calls = []
        def fetch(url):
            calls.append(url)
            page = OfficialPage(url, body, self.AT, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        with patch("kinotch_time_policy.official.urllib.request.build_opener",
                   return_value=self.search_reply([self.row()])):
            snap = load_discovered_notice(2028, lifetime=timedelta(days=7),
                                          fetch=fetch, now=lambda: self.AT)
        self.assertTrue(snap.source_verified)
        self.assertEqual(snap.year, 2028)
        self.assertEqual(len(snap.holidays), 29)
        self.assertEqual(len(snap.makeup_workdays), 5)
        self.assertEqual(calls, [self.URL])
        with patch("kinotch_time_policy.official.urllib.request.build_opener",
                   return_value=self.search_reply([self.row()])):
            self.assertIsNone(load_discovered_notice(2028, lifetime=timedelta(days=7),
                fetch=lambda url: OfficialPage(url, body, self.AT, "a"*64),
                now=lambda: self.AT))

    def test_missing_ambiguous_incomplete_or_untrusted_index_cannot_reach_document(self):
        for rows, total, age in (
            ([], None, "0"),
            ([self.row()], 21, "0"),
            ([self.row()], None, str(8*86400)),
            ([dict(self.row(), url="https://evil.example/notice")], None, "0"),
            ([dict(self.row(), puborg="其他")], None, "0"),
            ([dict(self.row(), pcode="国办发明电〔2025〕11号")], None, "0"),
            ([dict(self.row(), pubtimeStr="2028.11.05")], None, "0"),
            ([self.row(), dict(self.row(), url=self.URL.replace("7999999", "7999998"))], None, "0"),
        ):
            with self.subTest(rows=rows, total=total, age=age), patch(
                    "kinotch_time_policy.official.urllib.request.build_opener",
                    return_value=self.search_reply(rows, total=total, age=age)):
                self.assertIsNone(load_discovered_notice(2028, lifetime=timedelta(days=7),
                    fetch=lambda url: self.fail("unverified index reached document"),
                    now=lambda: self.AT))
        with patch("kinotch_time_policy.official.urllib.request.build_opener") as opener:
            self.assertIsNone(load_discovered_notice(2029, lifetime=timedelta(days=7),
                                                     now=lambda: self.AT))
            opener.assert_not_called()

    def test_default_calendar_invokes_discovery_only_for_needed_unpinned_year(self):
        body = (TEXT[2027].replace("2027年部分", "2028年部分")
                .replace("〔2026〕10号", "〔2027〕11号") + "2027年11月5日")
        def fetch(url):
            page = OfficialPage(url, body, self.AT, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        with patch("kinotch_time_policy.official.urllib.request.build_opener",
                   return_value=self.search_reply([self.row()])) as index:
            snap = load_discovered_notice(2028, lifetime=timedelta(days=7),
                                          fetch=fetch, now=lambda: self.AT)
            self.assertTrue(snap.source_verified)
            self.assertEqual(index.call_count, 1)
        with TemporaryDirectory() as root, patch(
                "kinotch_time_policy.official.load_discovered_notice",
                return_value=snap) as discover, patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                return_value={"candidates": []}) as scan:
            cal = build_china_calendar(directory=Path(root), now=lambda: self.AT,
                fetch=lambda url: self.fail("third-party I/O without reference"))
            for _ in range(10):
                self.assertTrue(cal.prepare(date(2028, 1, 1)))
                self.assertIs(cal.lookup(date(2028, 1, 1), at=self.AT).kind, DayKind.HOLIDAY)
            self.assertEqual(discover.call_count, 1)
            self.assertEqual(scan.call_count, 1)


class IndependentAPIFallbackTests(unittest.TestCase):
    def setUp(self):
        scanner = patch("kinotch_time_policy.official.scan_holiday_corrections",
                        return_value={"status": "INCOMPLETE", "candidates": []})
        scanner.start()
        self.addCleanup(scanner.stop)
        replacement = patch("kinotch_time_policy.official.load_replacement_notice", return_value=None)
        replacement.start()
        self.addCleanup(replacement.stop)

    # Use the reviewed date sets, but synthetic observation/transport only.
    AT = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    TIMOR = "https://timor.tech/api/holiday/year/2026/"
    OTHER = "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/2026.json"

    def exercise(self, *, mode, clock=None):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        clock = clock or [self.AT]
        calls = []
        def read(url, *, now):
            calls.append(url)
            if mode in ("all_down", "second", "unknown_paper") and url == self.TIMOR:
                raise OSError("first source unavailable")
            if mode == "all_down":
                raise OSError("second source unavailable")
            payload = response(dict(DATA[0], source_url=CN_NOTICE_LOCATORS[2026].url), url == self.TIMOR)
            if mode == "conflict" and url == self.TIMOR:
                del payload["holiday"]["10-01"]
            if mode == "unknown_paper" and url == self.OTHER:
                payload["papers"].append("https://www.gov.cn/zhengce/content/202612/content_9999999.htm")
            stamp = clock[0]-timedelta(days=2) if mode == "stale" else clock[0]
            return payload, stamp
        with patch("kinotch_time_policy.official.load_official_notice",
                   side_effect=OfficialNoticeUnavailable("official outage")), patch(
                   "kinotch_time_policy.acquisition._read_public_json", side_effect=read):
            cal = build_china_calendar(now=lambda: clock[0])
            ok = cal.prepare(date(2026, 10, 1))
            if ok:
                for _ in range(10):
                    self.assertTrue(cal.prepare(date(2026, 10, 1)))
            result = cal.lookup(date(2026, 10, 1), at=clock[0])
        return ok, result, calls, cal

    def test_one_available_source_is_enough_with_fresh_complete_match(self):
        for mode, expected in (("first", [self.TIMOR]), ("second", [self.TIMOR, self.OTHER])):
            with self.subTest(mode=mode):
                ok, result, calls, cal = self.exercise(mode=mode)
                self.assertTrue(ok)
                self.assertIs(result.kind, DayKind.HOLIDAY)
                self.assertEqual(result.reason, "verified_api_corroboration")
                self.assertEqual(result.source_url, CN_NOTICE_LOCATORS[2026].url)
                self.assertEqual(result.retrieved_url, expected[-1])
                self.assertEqual(result.observed_at, self.AT)
                self.assertEqual(result.expires_at, self.AT+timedelta(days=1))
                self.assertEqual(calls, expected)
                self.assertIs(cal.lookup(date(2026, 10, 10), at=self.AT).kind, DayKind.MAKEUP_WORKDAY)
                self.assertIs(cal.lookup(date(2026, 10, 1), at=result.expires_at).kind, DayKind.UNKNOWN)

    def test_outage_stale_or_conflicting_valid_data_is_not_permission(self):
        for mode, expected in (("all_down", [self.TIMOR, self.OTHER]),
                               ("stale", [self.TIMOR, self.OTHER]),
                               ("conflict", [self.TIMOR]), ("unknown_paper", [self.TIMOR, self.OTHER])):
            with self.subTest(mode=mode):
                ok, result, calls, _ = self.exercise(mode=mode)
                self.assertFalse(ok)
                self.assertIs(result.kind, DayKind.UNKNOWN)
                self.assertEqual(calls, expected)

    def test_conflicting_external_content_remains_unresolved_until_central_recovery(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        day = date(2026, 10, 1)
        for mode in ("conflict", "unknown_paper"):
            with self.subTest(mode=mode):
                clock = [self.AT]
                calls = []
                def read(url, *, now):
                    calls.append(url)
                    if mode == "unknown_paper" and url == self.TIMOR:
                        raise OSError("first unavailable")
                    payload = response(dict(DATA[0], source_url=CN_NOTICE_LOCATORS[2026].url),
                                       url == self.TIMOR)
                    if mode == "conflict":
                        del payload["holiday"]["10-01"]
                    else:
                        payload["papers"].append("https://www.gov.cn/zhengce/content/202612/content_9999999.htm")
                    return payload, clock[0]
                with patch("kinotch_time_policy.official.load_official_notice",
                           side_effect=OfficialNoticeUnavailable("outage")) as official, patch(
                           "kinotch_time_policy.acquisition._read_public_json", side_effect=read) as api:
                    cal = build_china_calendar(now=lambda: clock[0])
                    self.assertFalse(cal.refresh(2026))
                    self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.UNKNOWN)
                    initial_calls = len(calls)
                    clock[0] += timedelta(minutes=5)
                    api.side_effect = None
                    api.return_value = (response(DATA[0], True), clock[0])
                    # A matching old response on a later attempt cannot erase
                    # a previously observed schedule or document contradiction.
                    self.assertFalse(cal.refresh(2026))
                    self.assertTrue(official.call_args.kwargs["require_primary"])
                    self.assertEqual(api.call_count, initial_calls)
                    self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.UNKNOWN)
                    clock[0] += timedelta(minutes=5)
                    official.side_effect = None
                    official.return_value = snapshot(DATA[0], observed_at=clock[0],
                                                     expires_at=clock[0]+timedelta(days=1))
                    self.assertTrue(cal.refresh(2026))
                    self.assertTrue(official.call_args.kwargs["require_primary"])
                    self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.HOLIDAY)
                    self.assertEqual(api.call_count, initial_calls)

    def test_official_ambiguity_and_known_changed_revision_do_not_fall_back_to_old_dates(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        day = date(2026, 10, 1)
        changed = dict(DATA[0], holidays=[d for d in DATA[0]["holidays"] if d != day.isoformat()])
        reference = VerifiedAnnualReference.from_snapshot(snapshot(changed,
            observed_at=self.AT-timedelta(days=2), expires_at=self.AT-timedelta(days=1)))
        for error, ref in ((ValueError("ambiguous official text"), None),
                           (OfficialNoticeUnavailable("outage"), reference)):
            with patch("kinotch_time_policy.official.load_official_notice", side_effect=error), patch(
                    "kinotch_time_policy.acquisition._read_public_json") as read:
                cal = build_china_calendar(now=lambda: self.AT, reference_for=lambda year: ref)
                self.assertFalse(cal.prepare(day))
                self.assertIs(cal.lookup(day, at=self.AT).kind, DayKind.UNKNOWN)
                read.assert_not_called()

    def test_api_metadata_requires_exact_url_and_http_date_accounts_for_age(self):
        from kinotch_time_policy.acquisition import _read_public_json
        with patch("kinotch_time_policy.acquisition.urllib.request.build_opener") as build:
            reply = MagicMock()
            build.return_value.open.return_value.__enter__.return_value = reply
            reply.geturl.return_value = self.TIMOR
            reply.read.return_value = json.dumps(response(DATA[0], True)).encode()
            reply.headers = {"Date": format_datetime(self.AT, usegmt=True), "Age":"60"}
            _, observed = _read_public_json(self.TIMOR, now=lambda: self.AT)
            self.assertEqual(observed, self.AT-timedelta(seconds=60))
            reply.headers = {"Date": format_datetime(self.AT+timedelta(days=1), usegmt=True), "Age": "0"}
            with self.assertRaises(ValueError):
                _read_public_json(self.TIMOR, now=lambda: self.AT)
            reply.headers = {}
            with self.assertRaises(ValueError):
                _read_public_json(self.TIMOR, now=lambda: self.AT)
            reply.headers = {"Date": format_datetime(self.AT, usegmt=True)}
            reply.geturl.return_value = "https://example.invalid/"
            with self.assertRaises(ValueError):
                _read_public_json(self.TIMOR, now=lambda: self.AT)

    def test_official_transport_failure_distinct_from_fresh_invalid_document(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        loc = CN_NOTICE_LOCATORS[2026]
        def down(url):
            raise TimeoutError()
        with self.assertRaises(OfficialNoticeUnavailable):
            load_official_notice(loc, lifetime=timedelta(days=7), fetch=down, now=lambda: self.AT)
        def broken(url):
            if url != loc.url:
                raise TimeoutError()
            page = OfficialPage(url, "invalid official document", self.AT, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        with self.assertRaises(OfficialNoticeUnavailable):
            load_official_notice(loc, lifetime=timedelta(days=7), fetch=broken, now=lambda: self.AT)
        def unclear(url):
            if url != loc.url:
                raise TimeoutError()
            body = TEXT[2026].replace("共3天。", "共4天。", 1) + "2025年11月4日"
            page = OfficialPage(url, body, self.AT, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        with self.assertRaises(ValueError) as failure:
            load_official_notice(loc, lifetime=timedelta(days=7), fetch=unclear, now=lambda: self.AT)
        self.assertNotIsInstance(failure.exception, OfficialNoticeUnavailable)


    def test_known_correction_blocks_fresh_matching_api_on_outage(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        clock = [self.AT]
        day = date(2026, 10, 1)
        candidate = {"candidates": [{"published_on": "2026-12-19",
                                     "status": "DOCUMENT_CANDIDATE"}]}
        incomplete = {"status": "INCOMPLETE", "candidates": []}
        with patch("kinotch_time_policy.official.load_official_notice",
                   return_value=snapshot(DATA[0], observed_at=self.AT,
                                         expires_at=self.AT+timedelta(days=1))) as source, patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                side_effect=[candidate, incomplete]), patch(
                "kinotch_time_policy.official.load_replacement_notice", return_value=None), patch(
                "kinotch_time_policy.acquisition._read_public_json",
                return_value=(response(DATA[0], True), self.AT)) as api:
            cal = build_china_calendar(now=lambda: clock[0])
            self.assertFalse(cal.refresh(2026))
            clock[0] += timedelta(minutes=5)
            source.side_effect = OfficialNoticeUnavailable("government outage")
            self.assertFalse(cal.refresh(2026))
            self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.UNKNOWN)
            api.assert_not_called()

    def test_recognized_invalid_official_stays_blocked_across_later_outage(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        clock = [self.AT]
        day = date(2026, 10, 1)
        with patch("kinotch_time_policy.official.load_official_notice",
                   side_effect=ValueError("recognized unresolved official content")) as source, patch(
                "kinotch_time_policy.acquisition._read_public_json") as api:
            cal = build_china_calendar(now=lambda: clock[0])
            self.assertFalse(cal.refresh(2026))
            clock[0] += timedelta(minutes=5)
            source.side_effect = OfficialNoticeUnavailable("government outage")
            self.assertFalse(cal.refresh(2026))
            self.assertTrue(source.call_args.kwargs["require_primary"])
            self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.UNKNOWN)
            api.assert_not_called()
            clock[0] += timedelta(minutes=5)
            source.side_effect = None
            source.return_value = snapshot(DATA[0], observed_at=clock[0],
                                           expires_at=clock[0]+timedelta(days=1))
            self.assertTrue(cal.refresh(2026))
            self.assertTrue(source.call_args.kwargs["require_primary"])
            self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.HOLIDAY)
            api.assert_not_called()

    def test_conflicting_primary_can_recover_through_later_complete_notice(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        clock = [self.AT]
        day = date(2026, 10, 1)
        updated = dict(DATA[0], source_url="https://www.gov.cn/zhengce/zhengceku/202612/content_7999999.htm",
                       notice_id="国办发明电〔2026〕11号", published_on="2026-12-19",
                       holidays=[d for d in DATA[0]["holidays"] if d != day.isoformat()])
        def revised(*args, **kwargs):
            self.assertEqual(kwargs["published_after"], CN_NOTICE_LOCATORS[2026].published_on)
            return snapshot(updated, observed_at=clock[0],
                            expires_at=clock[0]+timedelta(days=1))
        for recover_immediately in (True, False):
            with self.subTest(recover_immediately=recover_immediately):
                clock[0] = self.AT
                with patch("kinotch_time_policy.official.load_official_notice",
                           side_effect=ValueError("recognized unresolved official content")) as source, patch(
                        "kinotch_time_policy.official.load_replacement_notice",
                        side_effect=revised if recover_immediately else None,
                        return_value=None) as replacement, patch(
                        "kinotch_time_policy.acquisition._read_public_json") as api:
                    cal = build_china_calendar(now=lambda: clock[0])
                    if not recover_immediately:
                        self.assertFalse(cal.refresh(2026))
                        self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.UNKNOWN)
                        replacement.side_effect = revised
                        clock[0] += timedelta(minutes=5)
                        source.side_effect = OfficialNoticeUnavailable("outage")
                    self.assertTrue(cal.refresh(2026))
                    self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.WORKDAY)
                    api.assert_not_called()
                    # Later expiry cannot revive the original notice.
                    clock[0] += timedelta(days=1)
                    source.side_effect = None
                    source.return_value = snapshot(DATA[0], observed_at=clock[0],
                                                   expires_at=clock[0]+timedelta(days=1))
                    self.assertTrue(cal.refresh(2026))
                    self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.WORKDAY)
                    api.assert_not_called()

    def test_recognized_invalid_primary_not_masked_by_valid_old_mirror(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        loc = CN_NOTICE_LOCATORS[2026]
        calls = []
        def fetch(url):
            calls.append(url)
            body = TEXT[2026] + "2025年11月4日"
            if url == loc.url:
                body = body.replace("共3天。", "共4天。", 1)
            page = OfficialPage(url, body, self.AT, "a"*64)
            return _attach(page, "official-page", page._evidence_key())
        with self.assertRaises(ValueError) as failure:
            load_official_notice(loc, lifetime=timedelta(days=7), fetch=fetch, now=lambda: self.AT)
        self.assertNotIsInstance(failure.exception, OfficialNoticeUnavailable)
        self.assertEqual(calls, [loc.url])

    def test_actual_start_policy_on_holiday_with_independent_api_or_all_outage(self):
        from kinotch_time_policy.official import OfficialNoticeUnavailable
        from kinotch_time_policy.runtime import DeepSeekTimePolicy
        from test_shared_refresh_candidate import TERMS
        at = datetime(2027, 1, 1, 2, tzinfo=timezone.utc)
        for available in (True, False):
            calls = []
            def read(url, *, now):
                calls.append(url)
                if not available:
                    raise OSError("all public sources down")
                return response(DATA[1], True), at
            def price_page(url):
                page = OfficialPage(url, TERMS, at, "b"*64)
                return _attach(page, "official-page", page._evidence_key())
            with patch("kinotch_time_policy.official.load_official_notice",
                       side_effect=OfficialNoticeUnavailable("official outage")), patch(
                       "kinotch_time_policy.acquisition._read_public_json", side_effect=read):
                policy = DeepSeekTimePolicy(now=lambda: at,
                    pricing=PricingEvidenceCache(now=lambda: at, fetch=price_page),
                    holidays=build_china_calendar(now=lambda: at))
                self.assertEqual(policy.evaluate_start().allowed, available)
                self.assertEqual(len(calls), 1 if available else 2)


class AnnualCorrectionRefreshTests(unittest.TestCase):
    # Synthetic later full notice; not a claim about actual 2026 holidays.
    AT = OBSERVED + timedelta(hours=2)
    REPLACEMENT_URL = "https://www.gov.cn/zhengce/zhengceku/202611/content_7999999.htm"
    CORRECTION_DATE = date(2026, 11, 6)

    def setUp(self):
        p = patch("kinotch_time_policy.bundled.bundled_notice", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def test_later_complete_replacement_uses_existing_parser(self):
        old = CN_NOTICE_LOCATORS[2026]
        rows = [
            {"title": "国务院办公厅关于2026年部分节假日安排的通知",
             "url": old.url, "puborg": "国务院办公厅",
             "pcode": old.notice_id, "pubtimeStr": "2025.11.04"},
            {"title": "国务院办公厅关于2026年部分节假日安排的通知",
             "url": self.REPLACEMENT_URL, "puborg": "国务院办公厅",
             "pcode": "国办发明电〔2026〕11号", "pubtimeStr": "2026.11.07"},
        ]
        body = TEXT[2026].replace(old.notice_id, "国办发明电〔2026〕11号")
        body = body.replace("至7日（周三）放假调休，共7天", "至8日（周四）放假调休，共8天")
        body += "2026年11月7日"
        def fetch(url):
            self.assertEqual(url, self.REPLACEMENT_URL)
            return test_page(url, body)
        with patch("kinotch_time_policy.official._search_government_rows", return_value=rows):
            revised = load_replacement_notice(2026, published_after=self.CORRECTION_DATE,
                lifetime=timedelta(days=7), fetch=fetch, now=lambda: self.AT)
        self.assertTrue(revised.source_verified)
        self.assertEqual(revised.source_url, self.REPLACEMENT_URL)
        self.assertEqual(revised.published_on, date(2026, 11, 7))
        self.assertIn(date(2026, 10, 8), revised.holidays)
        with patch("kinotch_time_policy.official._search_government_rows", return_value=rows+[dict(
                rows[-1], url=self.REPLACEMENT_URL.replace("7999999","7999998"))]):
            self.assertIsNone(load_replacement_notice(2026, published_after=self.CORRECTION_DATE,
                lifetime=timedelta(days=7), fetch=lambda url: self.fail("ambiguous replacement fetched"),
                now=lambda: self.AT))

    def test_known_correction_blocks_old_annual_until_verified_replacement(self):
        clock = [self.AT]
        correction = {"candidates": [{"published_on": self.CORRECTION_DATE.isoformat(),
                                       "status": "DOCUMENT_CANDIDATE"}]}
        no_match = {"status": "INCOMPLETE", "candidates": []}
        day = date(2026, 10, 1)
        updated = dict(DATA[0], source_url=self.REPLACEMENT_URL,
                       notice_id="国办发明电〔2026〕11号", published_on="2026-11-07",
                       holidays=[d for d in DATA[0]["holidays"] if d != day.isoformat()])
        def original(locator, **kwargs):
            return snapshot(DATA[0], observed_at=clock[0],
                            expires_at=clock[0]+timedelta(days=1))
        def replacement(*args, **kwargs):
            self.assertEqual(kwargs["published_after"], self.CORRECTION_DATE)
            return snapshot(updated, observed_at=clock[0],
                            expires_at=clock[0]+timedelta(days=1))
        with patch("kinotch_time_policy.official.load_official_notice", side_effect=original), patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                side_effect=[correction, no_match, no_match]) as scan, patch(
                "kinotch_time_policy.official.load_replacement_notice",
                side_effect=[None, None]) as replace_notice:
            cal = build_china_calendar(now=lambda: clock[0], fetch=lambda url: self.fail("unneeded third-party"))
            self.assertFalse(cal.refresh(2026))
            self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.UNKNOWN)
            self.assertFalse(cal.refresh(2026))
            self.assertEqual(scan.call_count, 1)
            clock[0] += timedelta(minutes=5)
            self.assertFalse(cal.refresh(2026))
            self.assertEqual(replace_notice.call_count, 2)
            replace_notice.side_effect = replacement
            clock[0] += timedelta(minutes=5)
            self.assertTrue(cal.refresh(2026))
            self.assertIs(cal.lookup(day, at=clock[0]).kind, DayKind.WORKDAY)
            for _ in range(10):
                self.assertTrue(cal.refresh(2026))
            self.assertEqual(scan.call_count, 3)

    def test_same_day_correction_does_not_infer_publication_order(self):
        with patch("kinotch_time_policy.official.load_official_notice", return_value=snapshot()), patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                return_value={"candidates": [{"published_on": snapshot().published_on.isoformat()}]}), patch(
                "kinotch_time_policy.official.load_replacement_notice", return_value=snapshot()) as replacement:
            cal = build_china_calendar(now=lambda: self.AT)
            self.assertFalse(cal.refresh(2026))
            replacement.assert_called_once()
            self.assertIs(cal.lookup(date(2026, 10, 1), at=self.AT).kind, DayKind.UNKNOWN)

    def test_incomplete_search_without_known_correction_keeps_verified_notice(self):
        with patch("kinotch_time_policy.official.load_official_notice", return_value=snapshot()), patch(
                "kinotch_time_policy.official.scan_holiday_corrections",
                return_value={"status":"INCOMPLETE", "candidates":[]}), patch(
                "kinotch_time_policy.official.load_replacement_notice") as replacement:
            cal = build_china_calendar(now=lambda: self.AT)
            self.assertTrue(cal.refresh(2026))
            self.assertIs(cal.lookup(date(2026, 10, 1), at=self.AT).kind, DayKind.HOLIDAY)
            replacement.assert_not_called()
