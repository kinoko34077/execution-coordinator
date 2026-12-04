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

# Exact official GET/parser observations on 2026-12-04, EC #235.
# Each record: year, observation UTC, official page SHA-256, normalized
# annual revision, holiday dates and makeup dates (MM-DD within that year).
# Notice identity and URLs remain solely in official.CN_NOTICE_LOCATORS.
_ANNUAL = (
    (2026, "2026-12-04T10:16:22+00:00",
     "0b9d4b2b07360bc0915ff929709a738f1297abf3d11d3a606861faee7e9be535",
     "d19d80203062835c915c141f53d699681c79795af71d8569a721bda3ef7af297",
     ("01-01", "01-02", "01-03", "02-15", "02-16", "02-17", "02-18",
      "02-19", "02-20", "02-21", "02-22", "02-23", "04-04", "04-05",
      "04-06", "05-01", "05-02", "05-03", "05-04", "05-05", "06-19",
      "06-20", "06-21", "09-25", "09-26", "09-27", "10-01", "10-02",
      "10-03", "10-04", "10-05", "10-06", "10-07"),
     ("01-04", "02-14", "02-28", "05-09", "09-20", "10-10")),
    (2027, "2026-12-04T10:16:22+00:00",
     "ab3c398d86bb5215ee49bb03b5f0d8bc14810d54b752e8a806608388564ec9dc",
     "acbeec5103c353165aa928280eb82e2dc7a019a399bd3a152e50040da1f9e6b7",
     ("01-01", "01-02", "01-03", "02-05", "02-06", "02-07", "02-08",
      "02-09", "02-10", "02-11", "02-12", "02-13", "04-03", "04-04",
      "04-05", "05-01", "05-02", "05-03", "05-04", "05-05", "06-09",
      "09-15", "10-01", "10-02", "10-03", "10-04", "10-05", "10-06",
      "10-07"),
     ("01-31", "02-14", "05-08", "09-26", "10-09")),
)

# The exact English supported pricing clause was verified by the existing
# official parser, against this response hash and CDN-adjusted observation.
_PRICE_OBSERVED = "2026-12-04T09:28:15+00:00"
_PRICE_PAGE_SHA256 = "92048d20fbc5dd6be1f045cb3d09c706a8a60262f638cfe5f2688be0053ed157"


def bundled_notice(year: int, *, at: datetime, lifetime: timedelta) -> HolidaySnapshot | None:
    from .official import CN_NOTICE_LOCATORS, MAX_HOLIDAY_EVIDENCE_AGE

    if type(year) is not int or not isinstance(lifetime, timedelta):
        return None
    if not timedelta(0) < lifetime <= MAX_HOLIDAY_EVIDENCE_AGE:
        return None
    try:
        now = _utc(at)
        loc = CN_NOTICE_LOCATORS.get(year)
        if loc is None:
            return None
        for record_year, stamp, _page_hash, revision, holidays, makeup in _ANNUAL:
            if record_year != year:
                continue
            observed = _utc(datetime.fromisoformat(stamp))
            expires = observed + lifetime
            if not observed <= now < expires:
                return None
            snap = HolidaySnapshot.from_verified_notice({
                "region": "CN", "year": year, "complete": True,
                "source_url": loc.url, "notice_id": loc.notice_id,
                "published_on": loc.published_on.isoformat(),
                "holidays": [f"{year:04d}-{d}" for d in holidays],
                "makeup_workdays": [f"{year:04d}-{d}" for d in makeup],
            }, observed_at=observed, expires_at=expires)
            if snap.revision != revision:
                return None
            return _attach(snap, "annual-notice", snap._evidence_key())
    except (ValueError, TypeError, OverflowError):
        return None
    return None


def bundled_pricing(*, at: datetime, lifetime: timedelta) -> DeepSeekPricingCalendar | None:
    from .official import MAX_PRICING_EVIDENCE_AGE, _PRICE_EN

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
        price = DeepSeekPricingCalendar(_PRICE_EN, observed, expires,
                                        holiday_terms_matched=True)
        return _attach(price, "pricing-terms", price._evidence_key())
    except (ValueError, TypeError, OverflowError):
        return None
