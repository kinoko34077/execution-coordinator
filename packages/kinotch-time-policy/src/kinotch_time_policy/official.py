"""Direct, read-only official evidence acquisition for the supported rules.

No inference, authentication, arbitrary proxy, scheduler or production
admission. The trusted runtime owner supplies the evidence lifetime policy.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
import http.client
import re
from typing import Callable
from types import MappingProxyType
from threading import Lock
import urllib.request

from .acquisition import _NoRedirect
from .deepseek_pricing import DeepSeekPricingCalendar
from .holidays import HolidaySnapshot, _utc
from .evidence import _attach, _verified
from .sources import parse_verified_government_notice

_PRICE_EN = "https://api-docs.deepseek.com/quick_start/pricing/"
_PRICE_CN = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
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
        url not in {_PRICE_EN, _PRICE_CN} and _GOV_URL.fullmatch(url) is None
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
    if len(raw) > _MAX_HTML or not response_date or not age.isascii() or not age.isdecimal():
        raise ValueError("official response metadata or size invalid")
    # Account for CDN cache age instead of treating a cached response as a
    # brand-new observation. The host's trusted UTC clock is the upper bound.
    observed = min(datetime.now(timezone.utc), _utc(parsedate_to_datetime(response_date)))
    observed -= timedelta(seconds=int(age))
    page = OfficialPage(url, _visible(raw.decode("utf-8")), observed,
                        sha256(raw).hexdigest())
    return _attach(page, "official-page", page._evidence_key())


@dataclass(frozen=True)
class NoticeLocator:
    year: int
    url: str
    notice_id: str
    published_on: date


# Known first-party locators; future year discovery must yield an independently
# verified official locator, not infer a notice or publish an unknown year.
CN_NOTICE_LOCATORS = MappingProxyType({
    2026: NoticeLocator(2026, "https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm",
                        "国办发明电〔2025〕7号", date(2025, 11, 4)),
    2027: NoticeLocator(2027, "https://www.gov.cn/zhengce/content/202611/content_7085101.htm",
                        "国办发明电〔2026〕10号", date(2026, 11, 5)),
})


_CN_NOTICE_MIRRORS = MappingProxyType({
    2027: ("https://www.gov.cn/zhengce/zhengceku/202611/content_7085102.htm",),
})


def _article(page: OfficialPage, locator: NoticeLocator) -> str:
    if (page.url not in (locator.url, *_CN_NOTICE_MIRRORS.get(locator.year, ()))
            or _GOV_URL.fullmatch(page.url) is None):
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


def load_official_notice(
    locator: NoticeLocator, *, lifetime: timedelta,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    now: Callable[[], datetime] | None = None,
) -> HolidaySnapshot:
    """Parse a first-party notice; freshness policy is explicit, not guessed."""
    if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_HOLIDAY_EVIDENCE_AGE:
        raise ValueError("official notice lifetime outside bounded policy")
    if type(locator) is not NoticeLocator or type(locator.year) is not int:
        raise ValueError("official notice locator is not supported")
    pinned = CN_NOTICE_LOCATORS.get(locator.year)
    if pinned is None or locator != pinned:
        raise ValueError("official notice locator is not independently pinned")
    locator = pinned
    last_error = None
    for url in (locator.url, *_CN_NOTICE_MIRRORS.get(locator.year, ())):
        try:
            page = fetch(url)
            if page.url != url or not page.source_verified:
                raise ValueError("official notice page has no acquisition provenance")
            observed = _utc(page.observed_at)
            at = _utc(now()) if now is not None else datetime.now(timezone.utc)
            if not observed <= at < observed + lifetime:
                raise ValueError("official notice observation expired or future-dated")
            snapshot = parse_verified_government_notice(
                _article(page, locator), year=locator.year, source_url=locator.url,
                notice_id=locator.notice_id, published_on=locator.published_on,
                observed_at=observed, expires_at=observed + lifetime)
            return _attach(snapshot, "annual-notice", snapshot._evidence_key())
        except (OSError, ValueError, TypeError, AttributeError, OverflowError) as error:
            last_error = error
    raise ValueError("no verified official annual notice available") from last_error


def load_official_pricing(
    *, lifetime: timedelta,
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    now: Callable[[], datetime] | None = None,
) -> DeepSeekPricingCalendar | None:
    """First supported verified official pricing clause; no paid API call."""
    if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_PRICING_EVIDENCE_AGE:
        raise ValueError("official pricing lifetime outside bounded policy")
    for url in (_PRICE_EN, _PRICE_CN):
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
            return _attach(calendar, "pricing-terms", calendar._evidence_key())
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
    ) -> None:
        if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_PRICING_EVIDENCE_AGE:
            raise ValueError("official pricing lifetime outside bounded policy")
        if not isinstance(retry_after, timedelta) or retry_after <= timedelta(0):
            raise ValueError("positive retry interval required")
        self._lifetime = lifetime
        self._retry_after = retry_after
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._fetch = fetch
        self._evidence: DeepSeekPricingCalendar | None = None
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
            if candidate is None:
                candidate = load_official_pricing(lifetime=self._lifetime, fetch=self._fetch, now=self._now)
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
