"""Default credential-free public source composition; no execution authority."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import re
from typing import Callable
import urllib.request

from .calendar import HolidayCalendar, VerifiedLoader
from .sources import FetchJSON, ReferenceForYear, VerifiedAnnualReference, timor_loader, holiday_cn_loader
from .holidays import HolidaySnapshot, _utc
from .storage import AnnualNoticeFiles, _unique_object

_MAX_RESPONSE = 128 * 1024
_ENDPOINTS = re.compile(
    r"(?:https://timor\.tech/api/holiday/year/\d{4}/|"
    r"https://raw\.githubusercontent\.com/NateScarlet/holiday-cn/master/\d{4}\.json)"
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_public_json(url: str) -> object:
    """Fixed public GET, no credentials/redirects, bounded body/socket timeout.

    The timeout is a socket-operation bound, not a hard end-to-end DNS
    deadline. Runtime owners with stricter deadlines may inject a verified
    bounded fetch transport. This function is never called by classify().
    """
    if not isinstance(url, str) or _ENDPOINTS.fullmatch(url) is None:
        raise ValueError("unsupported public annual source")
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "kinotch-time-policy/0.1",
    }, method="GET")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=5) as response:
            raw = response.read(_MAX_RESPONSE + 1)
    except http.client.HTTPException as error:
        raise OSError("public annual response incomplete") from error
    if len(raw) > _MAX_RESPONSE:
        raise ValueError("public annual response too large")
    return json.loads(raw, object_pairs_hook=_unique_object)


def build_china_calendar(
    *, directory: Path | None = None,
    reference_for: ReferenceForYear | None = None,
    government_loader: VerifiedLoader | None = None,
    fetch: FetchJSON = fetch_public_json,
    now: Callable[[], datetime] | None = None,
    retry_after: timedelta = timedelta(minutes=5),
    notice_lifetime: timedelta = timedelta(days=7),
) -> HolidayCalendar:
    """Self-contained CN annual acquisition, no consumer-specific source code.

    A trusted owner may supply an already verified current reference, e.g.
    when reconstructing a lost payload. Without one, go directly to the
    official notice: fetching third-party data first cannot prove freshness.
    The first independently verified result wins. Official acquisition seeds
    the in-process reference automatically; the local file contains only
    the annual exception payload, never authority or invented freshness.

    The reviewed immutable package supplies bounded bootstrap observations.
    No new scheduler, credentials or execution rights; a raw cache file
    still cannot confer cross-process authority.
    The existing lifecycle invokes refresh for required years. Omit directory
    for ephemeral consumers: a raw payload file would not survive the run or
    establish independent authority.
    """
    # Delayed import avoids a cycle with official's shared HTTP handler.
    from .official import (CN_NOTICE_LOCATORS, MAX_HOLIDAY_EVIDENCE_AGE,
                           load_official_notice, load_discovered_notice,
                           load_replacement_notice, scan_holiday_corrections)
    from .bundled import bundled_notice

    if (not isinstance(notice_lifetime, timedelta)
            or not timedelta(0) < notice_lifetime <= MAX_HOLIDAY_EVIDENCE_AGE):
        raise ValueError("notice lifetime outside bounded policy")
    clock = now or (lambda: datetime.now(timezone.utc))
    acquired: dict[int, VerifiedAnnualReference] = {}
    bundled: dict[int, HolidaySnapshot] = {}
    # Only populated when a later possible correction has been observed.
    # A search outage must not make the old annual notice valid again.
    correction_floor: dict[int, date] = {}

    def local_bundle(year: int) -> HolidaySnapshot | None:
        at = _utc(clock())
        saved = bundled.get(year)
        if saved is not None:
            return saved if saved.observed_at <= at < saved.expires_at else None
        snap = bundled_notice(year, at=at, lifetime=notice_lifetime)
        if snap is not None:
            bundled[year] = snap
        return snap

    def bundle_reference(year: int) -> VerifiedAnnualReference | None:
        snap = local_bundle(year)
        return VerifiedAnnualReference.from_snapshot(snap) if snap is not None else None

    def current_reference(year: int) -> VerifiedAnnualReference | None:
        at = _utc(clock())
        own = acquired.get(year)
        # Use the latest verified observation if a trusted host already
        # owns one. An expired reference cannot trigger unnecessary I/O.
        supplied = reference_for(year) if reference_for is not None else None
        candidates = [
            ref for ref in (own, supplied, bundle_reference(year))
            if type(ref) is VerifiedAnnualReference and ref.year == year
            and ref.source_verified and ref.observed_at <= at < ref.expires_at
            and (year not in correction_floor or ref.published_on > correction_floor[year])
        ]
        if not candidates:
            return None
        best = max(candidates, key=lambda ref: (ref.published_on, ref.observed_at))
        if any((ref.published_on, ref.observed_at) == (best.published_on, best.observed_at)
               and ref != best for ref in candidates):
            return None
        return best

    def bundled_loader(year: int) -> HolidaySnapshot | None:
        snap = local_bundle(year)
        ref = current_reference(year)
        if snap is None or ref is None:
            return None
        # The package's older data cannot mask a newer trusted observation.
        return snap if VerifiedAnnualReference.from_snapshot(snap) == ref else None

    def official(year: int) -> HolidaySnapshot | None:
        if government_loader is not None:
            snap = government_loader(year)
        else:
            loc = CN_NOTICE_LOCATORS.get(year)
            if loc is None:
                snap = load_discovered_notice(year, lifetime=notice_lifetime, now=clock)
            else:
                snap = load_official_notice(loc, lifetime=notice_lifetime, now=clock)
        if (type(snap) is not HolidaySnapshot or snap.year != year
                or not snap.source_verified
                or not snap.observed_at <= _utc(clock()) < snap.expires_at):
            return None
        if government_loader is None:
            # Only the refresh path scans. Repeated daily lookups and valid
            # annual snapshots require no extra search or parsing.
            scan = scan_holiday_corrections(year, now=clock)
            for item in scan["candidates"]:
                published = date.fromisoformat(item["published_on"])
                if published >= snap.published_on:
                    correction_floor[year] = max(published, correction_floor.get(year, published))
            if year in correction_floor and snap.published_on <= correction_floor[year]:
                snap = load_replacement_notice(year, published_after=correction_floor[year],
                                               lifetime=notice_lifetime, now=clock)
                if (type(snap) is not HolidaySnapshot or snap.year != year
                        or not snap.source_verified
                        or snap.published_on <= correction_floor[year]
                        or not snap.observed_at <= _utc(clock()) < snap.expires_at):
                    return None
        ref = VerifiedAnnualReference.from_snapshot(snap)
        supplied = reference_for(year) if reference_for is not None else None
        for previous in (acquired.get(year), supplied, bundle_reference(year)):
            if (type(previous) is VerifiedAnnualReference and previous.year == year
                    and previous.source_verified
                    and (ref.published_on < previous.published_on
                         or ref.observed_at < previous.observed_at
                         or (ref.observed_at == previous.observed_at and ref != previous))):
                return None
        acquired[year] = ref
        return snap

    files = AnnualNoticeFiles(directory, current_reference) if directory is not None else None
    def remember(snap: HolidaySnapshot) -> None:
        # The immutable installed package already contains this annual data.
        # Do not write a redundant copy merely to survive a restart.
        if files is not None and local_bundle(snap.year) != snap:
            files.save(snap)

    loaders = (bundled_loader,) + ((files.load,) if files is not None else ()) + (
        timor_loader(fetch, current_reference), holiday_cn_loader(fetch, current_reference), official)
    return HolidayCalendar(loaders, now=clock, retry_after=retry_after,
                           remember=remember if files is not None else None)
