"""Reviewed, immutable-source observations for cold-start recovery.

Trust is the installed, reviewed package revision, not a cache file or caller
provided JSON. These observations do not extend their original freshness.
A newer official observation wins; expired or unsupported data is not used.
This is a bootstrap/fallback, not an automatically refreshed publication.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .evidence import _attach
from .holidays import HolidaySnapshot, _utc
from .deepseek_pricing import DeepSeekPricingCalendar

from .bundled_data import _ANNUAL, _PRICE_OBSERVED, _PRICE_PAGE_SHA256, _PRICE_SOURCE_URL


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
