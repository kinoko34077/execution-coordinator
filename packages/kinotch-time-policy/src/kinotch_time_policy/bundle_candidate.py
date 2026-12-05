"""Prepare a data-only source replacement for review, never install or publish.

The installed reviewed package remains the authority. This command neither
attaches provenance nor accepts a caller-selected report or destination.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import pprint
import re
import sys
from typing import Callable

from .bundled_data import _ANNUAL, _PRICE_OBSERVED, _PRICE_PAGE_SHA256, _PRICE_SOURCE_URL
from .bundled import _reviewed_correction_fences
from .deepseek_pricing import _PEAK_WINDOWS_UTC
from .holidays import HolidaySnapshot, _utc
from .official import (
    CN_NOTICE_LOCATORS, MAX_HOLIDAY_EVIDENCE_AGE, MAX_PRICING_EVIDENCE_AGE,
    _CN_NOTICE_MIRRORS, _PRICE_EN, _PRICE_CN, OfficialPage, fetch_official_page,
    _validate_notice_locator,
)
from .refresh_candidate import collect_refresh_candidate, _BEIJING, _review_correction_floor, _review_correction_records


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _timestamp(value: str) -> datetime:
    _require(type(value) is str, "invalid observation timestamp")
    stamp = _utc(datetime.fromisoformat(value))
    _require(stamp.isoformat() == value, "noncanonical UTC timestamp")
    return stamp


def _observation(item: dict, collected: datetime, now: datetime, lifetime):
    _require(type(item) is dict and item.get("status") == "OBSERVED_CANDIDATE",
             "observation unavailable")
    observed = _timestamp(item["observed_at"])
    expires = _timestamp(item["expires_at"])
    _require(expires == observed + lifetime and observed <= collected <= now < expires,
             "observation stale, future or inconsistent")
    digest = item["page_sha256"]
    _require(type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
             "invalid page digest")
    return observed, expires, digest


def _report_scope(report: dict, now: datetime):
    now = _utc(now)
    _require(type(report) is dict and report.get("schema") ==
             "kinotch.time-policy.refresh-candidate.v1"
             and report.get("can_authorize_execution") is False,
             "invalid candidate envelope")
    collected = _timestamp(report["collected_at"])
    _require(collected <= now, "collection clock moved backwards")
    year = collected.astimezone(_BEIJING).year
    _require(now.astimezone(_BEIJING).year == year, "collection crossed Beijing year")
    years = [year, year + 1]
    annual, corrections = report["annual"], report["corrections"]
    for rows in (annual, corrections):
        _require(type(rows) is list and len(rows) == 2 and
                 all(type(row) is dict and type(row.get("year")) is int for row in rows)
                 and [row["year"] for row in rows] == years, "invalid year coverage")
    return collected, annual, corrections


def _merged_fences(corrections, *, now, require_complete):
    result = _reviewed_correction_fences()
    for scan in corrections:
        # Independent incomplete scans may still include a verified direct
        # correction receipt. Only negative-only proposals can use it.
        try:
            records = _review_correction_records(scan, scan["year"], now,
                                                 require_complete=require_complete)
        except (ValueError, TypeError, AttributeError, OverflowError):
            if require_complete:
                raise
            continue
        for record in sorted(records, key=lambda row: (row[1], row[2], row[3], row[4])):
            year, published = record[:2]
            locator = CN_NOTICE_LOCATORS.get(year)
            if locator is not None and date.fromisoformat(published) < locator.published_on:
                continue  # already superseded in the reviewed bundle
            previous = result.get(year)
            if previous is None or published > previous[1]:
                result[year] = record
    return result


def _literal_proposal(*, collected, locators, records, fences, price, receipts, negative_only=False):
    observed, digest, source = price
    mode = ("# NEGATIVE-ONLY: existing positive observations and expiry unchanged.\n"
            if negative_only else "")
    return (
        '"""Reviewed immutable observation literals; not an external cache."""\n\n'
        "# REVIEW CANDIDATE ONLY — independently verify the observations before adoption.\n"
        f"# Collected at {collected.isoformat()} (not an observation time).\n"
        "# Bounded correction scan does not prove absence of corrections.\n"
        + mode + "\n".join(receipts) + "\n"
        + "_NOTICE_LOCATORS = " + pprint.pformat(tuple(
            (loc.year, loc.url, loc.notice_id, loc.published_on.isoformat())
            for _, loc in sorted(locators.items())), width=88) + "\n\n"
        + "_CORRECTION_FENCES = " + pprint.pformat(tuple(
            record for _, record in sorted(fences.items())), width=88) + "\n\n"
        + "_ANNUAL = " + pprint.pformat(tuple(records), width=88) + "\n\n"
        + f"_PRICE_OBSERVED = {observed!r}\n"
        + f"_PRICE_PAGE_SHA256 = {digest!r}\n"
        + f"_PRICE_SOURCE_URL = {source!r}\n"
    )


def _render_negative_only(report: dict, *, now: datetime) -> str:
    """Preserve all positive data unchanged; only add reviewed restrictions."""
    collected, _, corrections = _report_scope(report, now)
    previous = _reviewed_correction_fences()
    fences = _merged_fences(corrections, now=now, require_complete=False)
    _require(fences != previous, "no new verified correction restriction")
    return _literal_proposal(collected=collected, locators=CN_NOTICE_LOCATORS,
        records=_ANNUAL, fences=fences,
        price=(_PRICE_OBSERVED, _PRICE_PAGE_SHA256, _PRICE_SOURCE_URL),
        receipts=["# Existing positive data retained without re-observation."],
        negative_only=True)


def _render(report: dict, *, now: datetime) -> str:
    """Structural validation only; a rendered proposal is not a verified bundle."""
    now = _utc(now)
    collected, annual, corrections = _report_scope(report, now)
    floors = {scan["year"]: _review_correction_floor(scan, scan["year"], now)
              for scan in corrections}
    fences = _merged_fences(corrections, now=now, require_complete=True)
    previous = {record[0]: record for record in _ANNUAL}
    records, receipts = [], []
    locators = dict(CN_NOTICE_LOCATORS)
    for item in annual:
        target = item["year"]
        locator = locators.get(target)
        observed, expires, digest = _observation(
            item, collected, now, MAX_HOLIDAY_EVIDENCE_AGE)
        published = date.fromisoformat(item["published_on"])
        floor = floors[target]
        _require(floor is None or published > floor,
                 "correction candidate requires a later complete official notice")
        if (locator is None or (item["source_url"], item["notice_id"], published) !=
                (locator.url, locator.notice_id, locator.published_on)):
            # A later complete document may replace the pinned identity;
            # never infer ordering from same-day identities or a newer HTTP receipt.
            _require(locator is None or published > locator.published_on,
                     "annual locator publication regressed or conflicts")
            _require(item["retrieved_url"] == item["source_url"],
                     "new locator requires direct first-party observation")
            locator = _validate_notice_locator(target, item["source_url"],
                item["notice_id"], published, at=observed)
            locators[target] = locator
        _require(item["source_url"] == locator.url and
                 item["retrieved_url"] in (locator.url, *_CN_NOTICE_MIRRORS.get(target, ()))
                 and item["notice_id"] == locator.notice_id and
                 item["published_on"] == locator.published_on.isoformat(),
                 "notice identity or retrieved URL mismatch")
        snap = HolidaySnapshot.from_verified_notice({
            "region": "CN", "year": target, "complete": True,
            "source_url": locator.url, "notice_id": locator.notice_id,
            "published_on": locator.published_on.isoformat(),
            "holidays": item["holidays"], "makeup_workdays": item["makeup_workdays"],
        }, observed_at=observed, expires_at=expires)
        _require(snap.revision == item["revision"], "annual revision mismatch")
        record = (target, observed.isoformat(), digest, snap.revision,
                  tuple(d.isoformat()[5:] for d in sorted(snap.holidays)),
                  tuple(d.isoformat()[5:] for d in sorted(snap.makeup_workdays)))
        old = previous.get(target)
        if old is not None:
            old_at = _timestamp(old[1])
            _require(observed > old_at or (observed == old_at and record == old),
                     "annual observation regressed or conflicts")
        records.append(record)
        receipts.append(f"# {target} retrieved from {item['retrieved_url']}")
    price = report["pricing"]
    observed, _, digest = _observation(price, collected, now, MAX_PRICING_EVIDENCE_AGE)
    source = price["source_url"]
    _require(source in (_PRICE_EN, _PRICE_CN) and price["retrieved_url"] == source
             and price["holiday_terms_matched"] is True and
             price["peak_windows_utc"] == [[s.isoformat(), e.isoformat()]
                                           for s, e in _PEAK_WINDOWS_UTC],
             "price clause or source differs from supported immutable bundle")
    old_at = _timestamp(_PRICE_OBSERVED)
    _require(observed > old_at or (observed == old_at and digest == _PRICE_PAGE_SHA256
                  and source == _PRICE_SOURCE_URL),
             "price observation regressed or conflicts")
    return _literal_proposal(collected=collected, locators=locators,
        records=records, fences=fences, price=(observed.isoformat(), digest, source),
        receipts=receipts)


def prepare_bundle_candidate(
    *, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
) -> str:
    """Collect directly and return a review proposal without mutating any file."""
    report = collect_refresh_candidate(now=now, fetch=fetch, include_corrections=True)
    finished = now()
    try:
        return _render(report, now=finished)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        # A failure to renew positive data need not discard independent
        # verified negative evidence. Never renew positive timestamps here.
        return _render_negative_only(report, now=finished)


def main() -> int:
    try:
        candidate = prepare_bundle_candidate()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        print("Bundle proposal unavailable; retain existing reviewed data.", file=sys.stderr)
        return 1
    print(candidate, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
