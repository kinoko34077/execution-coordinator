"""Direct, read-only official evidence acquisition for the supported rules.

No inference, authentication, arbitrary proxy, scheduler or production
admission. The trusted runtime owner supplies the evidence lifetime policy.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
import http.client
import json
import re
from typing import Callable
from types import MappingProxyType
from threading import Lock
import urllib.request
from urllib.parse import urlencode

from .acquisition import _NoRedirect, _http_observed_at
from .deepseek_pricing import DeepSeekPricingCalendar
from .holidays import HolidaySnapshot, _utc
from .evidence import _attach, _verified
from .sources import parse_verified_government_notice, describe_partial_notice_clause
from .storage import _unique_object
from .bundled_data import _NOTICE_LOCATORS

_PRICE_EN = "https://api-docs.deepseek.com/quick_start/pricing/"
_PRICE_CN = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
# Same official pricing resource; actual English alternate for USD balance.
_PRICE_EN_ALT = _PRICE_EN + "?hl=en-GB"
_GOV_URL = re.compile(
    r"https://www\.gov\.cn/zhengce/(?:zhengceku|content)/\d{6}/content_\d+\.htm"
)
_MAX_HTML = 512 * 1024
# Candidate safety ceilings; rollout may choose shorter explicit lifetimes.
MAX_PRICING_EVIDENCE_AGE = timedelta(days=1)
MAX_HOLIDAY_EVIDENCE_AGE = timedelta(days=7)


@dataclass(frozen=True)
class OfficialPage:
    url: str
    text: str
    observed_at: datetime
    sha256: str
    _proof: object = field(default=None, init=False, compare=False, repr=False)

    def _evidence_key(self) -> tuple:
        return (self.url, self.text, self.observed_at, self.sha256)

    @property
    def source_verified(self) -> bool:
        return _verified(self, "official-page", self._evidence_key())


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _visible(html: str) -> str:
    parser = _VisibleText()
    parser.feed(html)
    parser.close()
    return " ".join(parser.parts)


def fetch_official_page(url: str) -> OfficialPage:
    """Fixed official HTTPS GET; no redirects, credentials or unbounded body."""
    if not isinstance(url, str) or (
        url not in {_PRICE_EN, _PRICE_CN, _PRICE_EN_ALT} and _GOV_URL.fullmatch(url) is None
        and not any(url in mirrors for mirrors in _CN_NOTICE_MIRRORS.values())
    ):
        raise ValueError("unsupported official notice/pricing URL")
    request = urllib.request.Request(url, headers={
        "Accept": "text/html", "User-Agent": "kinotch-time-policy/0.1",
        "Cache-Control": "no-cache",
    }, method="GET")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=5) as response:
            raw = response.read(_MAX_HTML + 1)
            response_date = response.headers.get("Date")
            age = response.headers.get("Age", "0")
    except http.client.HTTPException as error:
        raise OSError("official response incomplete") from error
    if len(raw) > _MAX_HTML:
        raise ValueError("official response size invalid")
    observed = _http_observed_at(response_date, age, datetime.now(timezone.utc))
    page = OfficialPage(url, _visible(raw.decode("utf-8")), observed,
                        sha256(raw).hexdigest())
    return _attach(page, "official-page", page._evidence_key())


@dataclass(frozen=True)
class NoticeLocator:
    year: int
    url: str
    notice_id: str
    published_on: date


# The reviewed literal data is the single owner of pinned annual identity.

CN_NOTICE_LOCATORS = MappingProxyType({
    year: NoticeLocator(year, url, notice_id, date.fromisoformat(published))
    for year, url, notice_id, published in _NOTICE_LOCATORS
})

# Fixed government republications of the complete nationwide notices.
# Independently hosted alternatives are checked against the reviewed
# annual revision; they cannot establish a changed national schedule.
_CN_NOTICE_MIRRORS = MappingProxyType({
    2026: ("https://www.beijing.gov.cn/zhengce/zhengcefagui/202511/t20251104_4258873.html",),
    2027: ("https://www.gov.cn/zhengce/zhengceku/202611/content_7085102.htm",
           "https://www.shache.gov.cn/scx/c118335/202611/6dbd74b2ceba40f886c7decc9a81e527.shtml"),
})


def _article(page: OfficialPage, locator: NoticeLocator) -> str:
    if (page.url != locator.url and page.url not in _CN_NOTICE_MIRRORS.get(locator.year, ())) or (
            page.url == locator.url and _GOV_URL.fullmatch(page.url) is None):
        raise ValueError("official notice URL mismatch")
    text = re.sub(r"\s+", "", page.text)
    title = f"国务院办公厅关于{locator.year}年部分节假日安排的通知"
    first = text.find("一、元旦：")
    start = text.rfind(title, 0, first) if first >= 0 else -1
    if start < 0 or locator.notice_id not in text[start:first]:
        raise ValueError("official notice title/identity not established")
    pub = locator.published_on
    signature = f"国务院办公厅{pub.year}年{pub.month}月{pub.day}日"
    end = text.find(signature, first)
    if end < 0:
        raise ValueError("official notice signature/date not established")
    return text[start:end + len(signature)]


class OfficialNoticeUnavailable(ValueError):
    """All official paths failed on availability/freshness, not content conflict."""


def load_official_notice(
    locator: NoticeLocator, *, lifetime: timedelta,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    now: Callable[[], datetime] | None = None,
    on_accepted: Callable[[OfficialPage], None] | None = None,
    latest_revision: str | None = None,
    require_primary: bool = False,
) -> HolidaySnapshot:
    """Parse a first-party notice; freshness policy is explicit, not guessed."""
    if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_HOLIDAY_EVIDENCE_AGE:
        raise ValueError("official notice lifetime outside bounded policy")
    if type(locator) is not NoticeLocator or type(locator.year) is not int:
        raise ValueError("official notice locator is not supported")
    pinned = CN_NOTICE_LOCATORS.get(locator.year)
    if pinned is None or locator != pinned:
        raise ValueError("official notice locator is not independently pinned")
    urls = (pinned.url,) if require_primary else (pinned.url, *_CN_NOTICE_MIRRORS.get(pinned.year, ()))
    return _load_notice(pinned, lifetime=lifetime, fetch=fetch, now=now,
                        urls=urls,
                        on_accepted=on_accepted, latest_revision=latest_revision)


def _load_notice(locator, *, lifetime, fetch, now, urls, on_accepted=None, latest_revision=None):
    last_error = None
    for url in urls:
        identified = False
        try:
            page = fetch(url)
            if page.url != url or not page.source_verified:
                raise ValueError("official notice page has no acquisition provenance")
            observed = _utc(page.observed_at)
            at = _utc(now()) if now is not None else datetime.now(timezone.utc)
            if observed > at:
                raise ValueError("official notice observation future-dated")
            if at >= observed + lifetime:
                raise OSError("official notice observation expired")
            article = _article(page, locator)
            identified = True
            snapshot = parse_verified_government_notice(
                article, year=locator.year, source_url=locator.url,
                notice_id=locator.notice_id, published_on=locator.published_on,
                observed_at=observed, expires_at=observed + lifetime)
            if url != locator.url and latest_revision is not None and snapshot.revision != latest_revision:
                raise ValueError("alternate official notice differs from latest verified revision")
            if _GOV_URL.fullmatch(url) is None:
                # A local government can republish the central document, but
                # cannot amend it. Compare to the reviewed immutable revision
                # (not its expired observation timestamp). Freshness comes only
                # from this actual HTTPS observation, never from the bundle.
                from .bundled_data import _ANNUAL
                if not any(record[0] == locator.year and record[3] == snapshot.revision
                           for record in _ANNUAL):
                    raise ValueError("government republication differs from reviewed notice")
            verified = _attach(snapshot, "annual-notice", snapshot._evidence_key())
            if on_accepted is not None:
                on_accepted(page)
            return verified
        except OSError as error:
            last_error = error
        except (ValueError, TypeError, AttributeError, OverflowError) as error:
            last_error = error
            # Failed transport, malformed HTML or missing identity is a
            # failed source. Only a recognized notice with an unsupported
            # schedule or conflicting revision blocks API corroboration.
            if identified:
                # A recognized unresolved notice must not be masked by an older mirror.
                raise ValueError("recognized official annual notice is unresolved") from error
    raise OfficialNoticeUnavailable("no verified official annual notice available") from last_error


def _search_government_rows(query: str, *, now: Callable[[], datetime]) -> list | None:
    """Bounded official search; an incomplete category is not a negative result."""
    url = "https://sousuo.www.gov.cn/search-gov/data?" + urlencode({
        "q": query, "t": "zhengcelibrary", "p": 1, "n": 20,
        "searchfield": "title", "type": "gwyzcwjk",
    })
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "User-Agent": "kinotch-time-policy/0.1",
        "Referer": "https://sousuo.www.gov.cn/zcwjk/policyDocumentLibrary",
        "Cache-Control": "no-cache",
    }, method="GET")
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=5) as response:
            if response.geturl() != url:
                return None
            raw = response.read(256 * 1024 + 1)
            stamp = response.headers.get("Date")
            age = response.headers.get("Age", "0")
        if len(raw) > 256 * 1024 or not stamp or not age.isascii() or not age.isdecimal():
            return None
        at = _utc(now())
        observed = _http_observed_at(stamp, age, at)
        if not observed <= at < observed + MAX_HOLIDAY_EVIDENCE_AGE:
            return None
        obj = json.loads(raw, object_pairs_hook=_unique_object)
        if type(obj) is not dict or type(obj.get("code")) is not int:
            return None
        # The live government index returns this exact explicit no-match
        # envelope (HTTP 200), rather than a zero-row gongwen category.
        # It completes a bounded query, not proof of no correction or authority.
        if obj["code"] == 1001:
            if (set(obj) == {"code", "msg", "data", "paramsVO", "searchVO"}
                    and obj["msg"] == "抱歉，没有找到相关结果"
                    and type(obj["data"]) is list and not obj["data"]
                    and obj["paramsVO"] is None and obj["searchVO"] is None):
                return []
            return None
        if obj["code"] != 200:
            return None
        search = obj.get("searchVO")
        category = search.get("catMap") if type(search) is dict else None
        govt = category.get("gongwen") if type(category) is dict else None
        if type(govt) is not dict:
            return None
        rows, total = govt.get("listVO"), govt.get("totalCount")
        # Do not infer uniqueness from a truncated result or unsupported schema.
        if type(rows) is not list or type(total) is not int or total != len(rows) or not 0 <= total <= 20:
            return None
        return rows
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError, OverflowError):
        return None


def _validate_notice_locator(year: int, doc_url: str, notice_id: str,
                             published: date, *, at: datetime) -> NoticeLocator:
    """Validate the same complete annual identity for discovery and proposals."""
    if (type(year) is not int or not isinstance(doc_url, str)
            or _GOV_URL.fullmatch(doc_url) is None or not isinstance(notice_id, str)
            or re.fullmatch(rf"国办发明电〔{published.year}〕[1-9]\d*号", notice_id) is None
            or published.year not in (year - 1, year)
            or published > _utc(at).astimezone(timezone(timedelta(hours=8))).date()):
        raise ValueError("unsupported annual notice identity")
    return NoticeLocator(year, doc_url, notice_id, published)


def _discover_locator(year: int, *, now: Callable[[], datetime],
                      published_after: date | None = None) -> NoticeLocator | None:
    """Use the government's public search index as a locator, not holiday data."""
    at = _utc(now())
    china_year = at.astimezone(timezone(timedelta(hours=8))).year
    if type(year) is not int or year not in (china_year, china_year + 1):
        return None
    title = f"国务院办公厅关于{year}年部分节假日安排的通知"
    rows = _search_government_rows(title, now=now)
    if rows is None:
        return None
    try:
        matches = set()
        for row in rows:
            if type(row) is not dict or not isinstance(row.get("title"), str):
                return None
            candidate_title = re.sub(r"\s+", "", re.sub(r"</?em>", "", row["title"]))
            if candidate_title != title:
                continue
            doc_url, notice_id, publication = row.get("url"), row.get("pcode"), row.get("pubtimeStr")
            if (row.get("puborg") != "国务院办公厅" or not isinstance(publication, str)
                    or re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", publication) is None):
                return None
            published = date.fromisoformat(publication.replace(".", "-"))
            locator = _validate_notice_locator(year, doc_url, notice_id, published, at=at)
            if published_after is None or published > published_after:
                matches.add(locator)
        return next(iter(matches)) if len(matches) == 1 else None
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError, OverflowError):
        return None


def scan_holiday_corrections(
    year: int, *, now: Callable[[], datetime] | None = None,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
) -> dict:
    """Discover review candidates, never modify holiday classification.

    Fixed title queries cover annual holiday adjustments and extensions.
    No search outcome proves the absence of a correction, and no index
    result is execution authority. Query only when collecting updates.
    """
    clock = now or (lambda: datetime.now(timezone.utc))
    at = _utc(clock())
    china_day = at.astimezone(timezone(timedelta(hours=8))).date()
    if type(year) is not int or year not in (china_day.year, china_day.year + 1):
        return {"year": year, "status": "UNSUPPORTED_YEAR", "candidates": [],
                "proves_no_correction": False}
    annual_title = f"国务院办公厅关于{year}年部分节假日安排的通知"
    incomplete = False
    candidates = {}
    for query in (f"{year}年节假日", f"{year}年假期"):
        rows = _search_government_rows(query, now=clock)
        if rows is None:
            incomplete = True
            continue
        for row in rows:
            if type(row) is not dict or not isinstance(row.get("title"), str):
                incomplete = True
                continue
            title = re.sub(r"\s+", "", re.sub(r"</?em>", "", row["title"]))
            if title == annual_title or str(year) not in title:
                continue
            if not any(term in title for term in ("节假日", "假期", "放假", "休假")):
                continue
            if not any(term in title for term in ("调整", "延长", "变更", "补充", "更正", "修改", "取消")):
                continue
            url, pub = row.get("url"), row.get("pubtimeStr")
            if (row.get("puborg") not in ("国务院办公厅", "国务院")
                    or not isinstance(url, str) or _GOV_URL.fullmatch(url) is None
                    or not isinstance(pub, str)):
                incomplete = True
                continue
            try:
                published = date.fromisoformat(pub.replace(".", "-"))
                if published > china_day or published.year not in (year - 1, year):
                    incomplete = True
                    continue
                identity = (title, published, row["puborg"])
                if url in candidates:
                    if candidates[url][0] != identity:
                        incomplete = True
                    continue
                candidates[url] = (identity, None)
            except (TypeError, ValueError):
                incomplete = True
    receipts = []
    for url, ((title, published, issuer), _) in sorted(candidates.items()):
        item = {"title": title, "source_url": url, "published_on": published.isoformat(),
                "issuer": issuer, "status": "INDEX_CANDIDATE"}
        try:
            page = fetch(url)
            observed = _utc(page.observed_at)
            checked_at = _utc(clock())
            body = re.sub(r"\s+", "", page.text)
            if (page.url != url or not page.source_verified
                    or not observed <= checked_at < observed + MAX_HOLIDAY_EVIDENCE_AGE
                    or re.fullmatch(r"[0-9a-f]{64}", page.sha256) is None
                    or title not in body):
                raise ValueError("correction page not verified")
            item.update(status="DOCUMENT_CANDIDATE", page_sha256=page.sha256,
                        observed_at=observed.isoformat())
            clause = describe_partial_notice_clause(page.text, title=title,
                                                   year=year, published_on=published)
            if clause is not None:
                item["partial_schedule"] = clause
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            incomplete = True
        receipts.append(item)
    return {"year": year, "status": "INCOMPLETE" if incomplete else "SCANNED",
            "candidates": receipts, "proves_no_correction": False}


def load_discovered_notice(
    year: int, *, lifetime: timedelta,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    now: Callable[[], datetime] | None = None,
    on_accepted: Callable[[OfficialPage], None] | None = None,
) -> HolidaySnapshot | None:
    """Discover an unpinned current/next year's annual notice and verify its body.

    No arbitrary locator is accepted. A government index hit is never an
    annual snapshot; the linked first-party document must independently
    establish title, notice number, date, complete periods and makeup dates.
    Corrections in separately titled notices require a separate policy.
    """
    if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_HOLIDAY_EVIDENCE_AGE:
        raise ValueError("official notice lifetime outside bounded policy")
    if type(year) is not int or year in CN_NOTICE_LOCATORS:
        return None
    clock = now or (lambda: datetime.now(timezone.utc))
    locator = _discover_locator(year, now=clock)
    if locator is None:
        return None
    try:
        return _load_notice(locator, lifetime=lifetime, fetch=fetch, now=clock,
                            urls=(locator.url,), on_accepted=on_accepted)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def load_replacement_notice(
    year: int, *, published_after: date, lifetime: timedelta,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    now: Callable[[], datetime] | None = None,
    on_accepted: Callable[[OfficialPage], None] | None = None,
) -> HolidaySnapshot | None:
    """Accept only a complete, uniquely identified later central annual notice.

    A separate partial correction is not an annual snapshot. Reuse the
    existing exact-title discovery and complete-document parser rather
    than infer the effect of arbitrary correction prose.
    """
    if (type(published_after) is not date or not isinstance(lifetime, timedelta)
            or not timedelta(0) < lifetime <= MAX_HOLIDAY_EVIDENCE_AGE):
        raise ValueError("invalid replacement notice policy")
    clock = now or (lambda: datetime.now(timezone.utc))
    locator = _discover_locator(year, now=clock, published_after=published_after)
    if locator is None:
        return None
    try:
        return _load_notice(locator, lifetime=lifetime, fetch=fetch, now=clock,
                            urls=(locator.url,), on_accepted=on_accepted)
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def load_official_pricing(
    *, lifetime: timedelta,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    now: Callable[[], datetime] | None = None,
    on_accepted: Callable[[OfficialPage], None] | None = None,
    require_lowest_flash: bool = False,
    cost_currency: str | None = None,
) -> DeepSeekPricingCalendar | None:
    """First supported verified pricing observation; known price reversal is not a fallback."""
    if type(require_lowest_flash) is not bool:
        raise ValueError("explicit model comparison requirement expected")
    if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_PRICING_EVIDENCE_AGE:
        raise ValueError("official pricing lifetime outside bounded policy")
    if cost_currency not in (None, "USD", "CNY"):
        raise ValueError("unsupported price currency")
    # The main timing observation already tried its canonical language.
    # Only an actual prepaid-balance mismatch can request a second exact
    # currency, not an idle/status fetch or a repeated identical failure.
    urls = (_PRICE_EN, _PRICE_CN) if cost_currency is None else ((_PRICE_EN_ALT,) if cost_currency=="USD" else (_PRICE_CN,))
    for url in urls:
        try:
            page = fetch(url)
            if page.url != url or not page.source_verified:
                continue
            observed = _utc(page.observed_at)
            at = _utc(now()) if now is not None else datetime.now(timezone.utc)
            if not observed <= at < observed + lifetime:
                continue
            calendar = DeepSeekPricingCalendar.from_verified_terms(
                page.text, source_url=url, observed_at=observed,
                expires_at=observed + lifetime)
            if require_lowest_flash and calendar.flash_lower_priced is None:
                continue
            if cost_currency is not None and (calendar.flash_cost_terms is None
                    or calendar.flash_cost_terms[0] != cost_currency):
                continue
            verified = _attach(calendar, "pricing-terms", calendar._evidence_key())
            if on_accepted is not None:
                on_accepted(page)
            return verified
        except (OSError, ValueError, TypeError, OverflowError):
            continue
    return None


class PricingEvidenceCache:
    """Reuse one verified pricing observation; acquisition is refresh-only.

    Owned by the existing trusted host lifecycle, not by individual
    requests. The guard samples the real clock again immediately before
    dispatch and checks the full interval. No final permission is cached.
    """

    def __init__(
        self, *, lifetime: timedelta = MAX_PRICING_EVIDENCE_AGE,
        retry_after: timedelta = timedelta(minutes=5),
        now: Callable[[], datetime] | None = None,
        fetch: Callable[[str], OfficialPage] = fetch_official_page,
        require_lowest_flash: bool = False,
    ) -> None:
        if type(require_lowest_flash) is not bool:
            raise ValueError("explicit model comparison requirement expected")
        self._require_lowest_flash = require_lowest_flash
        if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_PRICING_EVIDENCE_AGE:
            raise ValueError("official pricing lifetime outside bounded policy")
        if not isinstance(retry_after, timedelta) or retry_after <= timedelta(0):
            raise ValueError("positive retry interval required")
        self._lifetime = lifetime
        self._retry_after = retry_after
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._fetch = fetch
        self._evidence: DeepSeekPricingCalendar | None = None
        self._cost_evidence: dict[str, DeepSeekPricingCalendar] = {}
        self._retry_at: datetime | None = None
        self._refreshing = False
        self._lock = Lock()

    def _current_locked(self, at: datetime) -> DeepSeekPricingCalendar | None:
        item = self._evidence
        if item is not None and item.source_verified and item.is_current(at):
            return item
        return None

    def current(self) -> DeepSeekPricingCalendar | None:
        """Return current evidence or None; never perform public I/O."""
        try:
            at = _utc(self._now())
        except (ValueError, TypeError, OverflowError):
            return None
        with self._lock:
            return self._current_locked(at)

    def current_cost_terms(self, currency: str | None = None, *, acquire: bool = False):
        """Reuse current primary/targeted exact-currency terms, with no idle I/O."""
        primary = self.current()
        if primary is None or not primary.flash_lower_priced:
            return None
        terms = primary.flash_cost_terms
        if terms is not None and currency in (None, terms[0]):
            return terms
        if currency not in ("USD", "CNY"):
            return None
        with self._lock:
            price = self._cost_evidence.get(currency)
            if price is not None and price.source_verified and price.is_current(_utc(self._now())):
                return price.flash_cost_terms if price.flash_lower_priced else None
        if not acquire or (currency == "CNY" and primary.source_url == _PRICE_CN):
            return None
        # Called only for a genuine serialized paid-start currency mismatch.
        price = load_official_pricing(lifetime=self._lifetime, fetch=self._fetch, now=self._now,
                                      require_lowest_flash=True, cost_currency=currency)
        if price is None or not price.source_verified or not price.is_current(_utc(self._now())):
            return None
        with self._lock:
            self._cost_evidence[currency] = price
        return price.flash_cost_terms if price.flash_lower_priced else None

    def refresh(self) -> bool:
        """Refresh missing/expired evidence, without parallel duplicate I/O."""
        try:
            at = _utc(self._now())
        except (ValueError, TypeError, OverflowError):
            return False
        with self._lock:
            if self._current_locked(at) is not None:
                return True
            if self._refreshing or (self._retry_at is not None and at < self._retry_at):
                return False
            self._refreshing = True
        try:
            from .bundled import bundled_pricing
            candidate = bundled_pricing(at=at, lifetime=self._lifetime)
            if candidate is None or (self._require_lowest_flash and not candidate.flash_lower_priced):
                candidate = load_official_pricing(lifetime=self._lifetime, fetch=self._fetch, now=self._now,
                                                  require_lowest_flash=self._require_lowest_flash)
            at = _utc(self._now())
            if (type(candidate) is not DeepSeekPricingCalendar
                    or not candidate.source_verified or not candidate.is_current(at)):
                return False
            with self._lock:
                previous = self._evidence
                if previous is not None and (candidate.observed_at < previous.observed_at
                        or (candidate.observed_at == previous.observed_at and candidate != previous)):
                    return False
                self._evidence = candidate
                self._retry_at = None
                return True
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            return False
        finally:
            with self._lock:
                self._refreshing = False
                try:
                    finished = _utc(self._now())
                    if self._current_locked(finished) is None:
                        self._retry_at = finished + self._retry_after
                except (ValueError, TypeError, OverflowError):
                    pass
