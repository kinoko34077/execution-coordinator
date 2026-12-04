"""Prepare non-authoritative evidence for review; never publish or install it.

The existing official acquisition and parsers own all observation semantics.
This entry point only removes manual transcription before a reviewed immutable
package update. Output is a report, not a trusted runtime evidence source.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Callable

from .holidays import _utc
from .official import (
    CN_NOTICE_LOCATORS, MAX_HOLIDAY_EVIDENCE_AGE, MAX_PRICING_EVIDENCE_AGE,
    OfficialPage, fetch_official_page, load_official_notice, load_discovered_notice, load_official_pricing,
    scan_holiday_corrections,
)

_BEIJING = timezone(timedelta(hours=8))


def collect_refresh_candidate(
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
    include_corrections: bool = False,
) -> dict:
    """Collect only the current and next Beijing year and supported price clause.

    Each result is independent. An unpublished year or unavailable page does
    not discard other observations. Unpinned years use the shared official
    discovery entry. Separate correction notices and review/publication of
    the report remain distinct responsibilities.
    """
    started = _utc(now())
    year = started.astimezone(_BEIJING).year
    pages: list[OfficialPage] = []
    accepted: OfficialPage | None = None
    last_clock = started
    rolled_back = False

    def clock() -> datetime:
        nonlocal last_clock, rolled_back
        current = _utc(now())
        rolled_back = rolled_back or current < last_clock
        last_clock = current
        return current

    def observe(url: str) -> OfficialPage:
        page = fetch(url)
        if (type(page) is not OfficialPage or page.url != url
                or not page.source_verified
                or re.fullmatch(r"[0-9a-f]{64}", page.sha256) is None):
            raise ValueError("unverified official response")
        pages.append(page)
        return page

    def accept(page: OfficialPage) -> None:
        nonlocal accepted
        if not any(page is observed for observed in pages):
            raise ValueError("accepted page was not observed")
        accepted = page

    def record(evidence) -> dict:
        # Annual mirror URLs may differ from the canonical notice identity.
        if accepted is None:
            raise ValueError("no accepted official observation")
        page = accepted
        if not evidence.source_verified or evidence.observed_at != page.observed_at:
            raise ValueError("observation mismatch")
        return {
            "status": "OBSERVED_CANDIDATE",
            "source_url": evidence.source_url,
            "retrieved_url": page.url,
            "page_sha256": page.sha256,
            "observed_at": evidence.observed_at.isoformat(),
            "expires_at": evidence.expires_at.isoformat(),
        }

    def failure(lifetime: timedelta, default: str = "UNAVAILABLE") -> str:
        if pages and all(not page.observed_at <= last_clock < page.observed_at + lifetime
                         for page in pages):
            return "STALE_OR_FUTURE_OBSERVATION"
        return default

    annual = []
    for target in (year, year + 1):
        pages.clear()
        accepted = None
        locator = CN_NOTICE_LOCATORS.get(target)
        try:
            if locator is None:
                snap = load_discovered_notice(target, lifetime=MAX_HOLIDAY_EVIDENCE_AGE,
                                              fetch=observe, now=clock, on_accepted=accept)
            else:
                snap = load_official_notice(locator, lifetime=MAX_HOLIDAY_EVIDENCE_AGE,
                                            fetch=observe, now=clock, on_accepted=accept)
            if snap is None:
                annual.append({"year": target, "status": failure(
                    MAX_HOLIDAY_EVIDENCE_AGE, "UNPINNED_YEAR" if locator is None else "UNAVAILABLE")})
                continue
            item = record(snap)
            item.update(
                year=target, notice_id=snap.notice_id,
                published_on=snap.published_on.isoformat(), revision=snap.revision,
                holidays=sorted(day.isoformat() for day in snap.holidays),
                makeup_workdays=sorted(day.isoformat() for day in snap.makeup_workdays),
            )
            annual.append(item)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, KeyError):
            annual.append({"year": target, "status": failure(MAX_HOLIDAY_EVIDENCE_AGE)})

    pages.clear()
    accepted = None
    pricing = {"status": "UNAVAILABLE"}
    try:
        price = load_official_pricing(lifetime=MAX_PRICING_EVIDENCE_AGE, fetch=observe, now=clock, on_accepted=accept)
        if price is not None:
            pricing = record(price)
            pricing.update(
                peak_windows_utc=[[start.isoformat(), end.isoformat()]
                                  for start, end in price.peak_windows_utc],
                holiday_terms_matched=price.holiday_terms_matched,
            )
        else:
            pricing = {"status": failure(MAX_PRICING_EVIDENCE_AGE)}
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, KeyError):
        pricing = {"status": failure(MAX_PRICING_EVIDENCE_AGE)}

    corrections = ([scan_holiday_corrections(target, now=clock, fetch=fetch)
                    for target in (year, year + 1)] if include_corrections else [])
    finished = clock()
    if rolled_back or finished < started:
        raise ValueError("collection clock moved backwards")

    def check_fresh(item: dict) -> dict:
        if item["status"] != "OBSERVED_CANDIDATE":
            return item
        if not (datetime.fromisoformat(item["observed_at"]) <= finished
                < datetime.fromisoformat(item["expires_at"])):
            rejected = {"status": "STALE_OR_FUTURE_OBSERVATION"}
            if "year" in item:
                rejected["year"] = item["year"]
            return rejected
        return item

    annual = [check_fresh(item) for item in annual]
    pricing = check_fresh(pricing)
    report = {
        "schema": "kinotch.time-policy.refresh-candidate.v1",
        "can_authorize_execution": False,
        "collected_at": finished.isoformat(),
        "annual": annual,
        "pricing": pricing,
    }
    if include_corrections:
        report["corrections"] = corrections
    return report


def main() -> int:
    report = collect_refresh_candidate(include_corrections=True)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if (all(item["status"] == "OBSERVED_CANDIDATE"
                     for item in [*report["annual"], report["pricing"]])
                 and all(item["status"] == "SCANNED" and not item["candidates"]
                         for item in report.get("corrections", []))) else 1


if __name__ == "__main__":
    raise SystemExit(main())
