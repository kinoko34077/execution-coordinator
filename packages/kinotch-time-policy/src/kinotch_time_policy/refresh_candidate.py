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
    OfficialPage, fetch_official_page, load_official_notice, load_official_pricing,
)

_BEIJING = timezone(timedelta(hours=8))


def collect_refresh_candidate(
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    fetch: Callable[[str], OfficialPage] = fetch_official_page,
) -> dict:
    """Collect only the current and next Beijing year and supported price clause.

    Each result is independent. An unpublished year or unavailable page does
    not discard other observations. A search for new or corrected notices and
    review/publication of the report are separate responsibilities.
    """
    started = _utc(now())
    year = started.astimezone(_BEIJING).year
    pages: dict[str, OfficialPage] = {}

    def observe(url: str) -> OfficialPage:
        page = fetch(url)
        if (type(page) is not OfficialPage or page.url != url
                or not page.source_verified
                or re.fullmatch(r"[0-9a-f]{64}", page.sha256) is None):
            raise ValueError("unverified official response")
        pages[url] = page
        return page

    def record(evidence) -> dict:
        page = pages[evidence.source_url]
        if not evidence.source_verified or evidence.observed_at != page.observed_at:
            raise ValueError("observation mismatch")
        return {
            "status": "OBSERVED_CANDIDATE",
            "source_url": evidence.source_url,
            "page_sha256": page.sha256,
            "observed_at": evidence.observed_at.isoformat(),
            "expires_at": evidence.expires_at.isoformat(),
        }

    annual = []
    for target in (year, year + 1):
        locator = CN_NOTICE_LOCATORS.get(target)
        if locator is None:
            annual.append({"year": target, "status": "UNPINNED_YEAR"})
            continue
        try:
            snap = load_official_notice(
                locator, lifetime=MAX_HOLIDAY_EVIDENCE_AGE, fetch=observe)
            item = record(snap)
            item.update(
                year=target, notice_id=snap.notice_id,
                published_on=snap.published_on.isoformat(), revision=snap.revision,
                holidays=sorted(day.isoformat() for day in snap.holidays),
                makeup_workdays=sorted(day.isoformat() for day in snap.makeup_workdays),
            )
            annual.append(item)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, KeyError):
            annual.append({"year": target, "status": "UNAVAILABLE"})

    pricing = {"status": "UNAVAILABLE"}
    try:
        price = load_official_pricing(lifetime=MAX_PRICING_EVIDENCE_AGE, fetch=observe)
        if price is not None:
            pricing = record(price)
            pricing.update(
                peak_windows_utc=[[start.isoformat(), end.isoformat()]
                                  for start, end in price.peak_windows_utc],
                holiday_terms_matched=price.holiday_terms_matched,
            )
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, KeyError):
        pass

    finished = _utc(now())
    if finished < started:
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
    return {
        "schema": "kinotch.time-policy.refresh-candidate.v1",
        "can_authorize_execution": False,
        "collected_at": finished.isoformat(),
        "annual": annual,
        "pricing": pricing,
    }


def main() -> int:
    report = collect_refresh_candidate()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if all(item["status"] == "OBSERVED_CANDIDATE"
                    for item in [*report["annual"], report["pricing"]]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
