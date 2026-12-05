"""Reviewed, immutable-source observations for cold-start recovery.

Trust is the installed, reviewed package revision, not a cache file or caller
provided JSON. These observations do not extend their original freshness.
A newer official observation wins; expired or unsupported data is not used.
This is a bootstrap/fallback, not an automatically refreshed publication.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re

from .evidence import _attach
from .holidays import HolidaySnapshot, _utc
from .deepseek_pricing import DeepSeekPricingCalendar

from .bundled_data import _ANNUAL, _CORRECTION_FENCES, _PRICE_OBSERVED, _PRICE_PAGE_SHA256, _PRICE_SOURCE_URL


def _validate_correction_fence(record: tuple) -> tuple[date, datetime]:
    """Reviewed receipt restricts older evidence; it cannot mint a holiday."""
    from .official import _GOV_URL

    if type(record) is not tuple or len(record) != 5:
        raise ValueError("invalid correction fence record")
    year, publication, url, stamp, digest = record
    if (type(year) is not int or not 1 <= year <= 9999
            or any(type(value) is not str for value in (publication, url, stamp, digest))
            or _GOV_URL.fullmatch(url) is None
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
        raise ValueError("invalid correction fence identity")
    published = date.fromisoformat(publication)
    observed = _utc(datetime.fromisoformat(stamp))
    china_day = observed.astimezone(timezone(timedelta(hours=8))).date()
    if (published.isoformat() != publication or observed.isoformat() != stamp
            or published.year not in (year - 1, year) or published > china_day):
        raise ValueError("invalid correction fence observation")
    return published, observed


def _reviewed_correction_fences() -> dict[int, tuple]:
    """One monotonic receipt per year from the same reviewed source bundle."""
    if type(_CORRECTION_FENCES) is not tuple:
        raise ValueError("invalid correction fence table")
    result = {}
    for record in _CORRECTION_FENCES:
        _validate_correction_fence(record)
        if record[0] in result:
            raise ValueError("duplicate correction fence year")
        result[record[0]] = record
    return result


def _bundled_baseline(year: int, *, lifetime: timedelta) -> HolidaySnapshot | None:
    """Original reviewed dates and timestamps, not current execution evidence."""
    from .official import CN_NOTICE_LOCATORS, MAX_HOLIDAY_EVIDENCE_AGE

    if type(year) is not int or not isinstance(lifetime, timedelta):
        return None
    if not timedelta(0) < lifetime <= MAX_HOLIDAY_EVIDENCE_AGE:
        return None
    try:
        loc = CN_NOTICE_LOCATORS.get(year)
        if loc is None:
            return None
        fence = _reviewed_correction_fences().get(year)
        if fence is not None and loc.published_on <= date.fromisoformat(fence[1]):
            return None
        for record_year, stamp, _page_hash, revision, holidays, makeup in _ANNUAL:
            if record_year != year:
                continue
            observed = _utc(datetime.fromisoformat(stamp))
            expires = observed + lifetime
            snap = HolidaySnapshot.from_verified_notice({
                "region": "CN", "year": year, "complete": True,
                "source_url": loc.url, "notice_id": loc.notice_id,
                "published_on": loc.published_on.isoformat(),
                "holidays": [f"{year:04d}-{d}" for d in holidays],
                "makeup_workdays": [f"{year:04d}-{d}" for d in makeup],
            }, observed_at=observed, expires_at=expires)
            if snap.revision != revision:
                return None
            return snap
    except (ValueError, TypeError, OverflowError):
        return None
    return None


def bundled_notice(year: int, *, at: datetime, lifetime: timedelta) -> HolidaySnapshot | None:
    try:
        now = _utc(at)
        snap = _bundled_baseline(year, lifetime=lifetime)
        if snap is not None and snap.observed_at <= now < snap.expires_at:
            return _attach(snap, "annual-notice", snap._evidence_key())
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def bundled_pricing(*, at: datetime, lifetime: timedelta) -> DeepSeekPricingCalendar | None:
    from .official import MAX_PRICING_EVIDENCE_AGE, _PRICE_EN, _PRICE_CN

    if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= MAX_PRICING_EVIDENCE_AGE:
        return None
    try:
        now = _utc(at)
        observed = _utc(datetime.fromisoformat(_PRICE_OBSERVED))
        expires = observed + lifetime
        if not observed <= now < expires:
            return None
        # The reviewed package is the evidence owner of this fixed observation.
        # No caller-supplied terms, windows, URL, or timestamp are accepted.
        if _PRICE_SOURCE_URL not in (_PRICE_EN, _PRICE_CN):
            return None
        price = DeepSeekPricingCalendar(_PRICE_SOURCE_URL, observed, expires,
                                        holiday_terms_matched=True)
        return _attach(price, "pricing-terms", price._evidence_key())
    except (ValueError, TypeError, OverflowError):
        return None
