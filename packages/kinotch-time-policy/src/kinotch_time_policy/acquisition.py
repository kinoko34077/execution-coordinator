"""Default credential-free public source composition; no execution authority."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
from pathlib import Path
import re
from typing import Callable
import urllib.request

from .calendar import HolidayCalendar, VerifiedLoader
from .sources import (
    FetchJSON, ReferenceForYear, VerifiedAnnualReference, timor_loader, holiday_cn_loader,
    parse_timor, parse_holiday_cn, _TIMOR_URL, _HOLIDAY_CN_URL,
)
from .evidence import _attach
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


def _read_public_json(url: str, *, now: Callable[[], datetime] | None = None):
    """Existing bounded transport; metadata is required for a new observation."""
    if not isinstance(url, str) or _ENDPOINTS.fullmatch(url) is None:
        raise ValueError("unsupported public annual source")
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "kinotch-time-policy/0.1",
        "Cache-Control": "no-cache",
    }, method="GET")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=5) as response:
            raw = response.read(_MAX_RESPONSE + 1)
            if now is not None:
                if response.geturl() != url:
                    raise ValueError("unexpected annual source URL")
                stamp = response.headers.get("Date")
                age = response.headers.get("Age", "0")
    except http.client.HTTPException as error:
        raise OSError("public annual response incomplete") from error
    if len(raw) > _MAX_RESPONSE:
        raise ValueError("public annual response too large")
    payload = json.loads(raw, object_pairs_hook=_unique_object)
    if now is None:
        return payload
    if not stamp or not isinstance(age, str) or not age.isascii() or not age.isdecimal():
        raise ValueError("annual API observation metadata invalid")
    at = _utc(now())
    observed = min(at, _utc(parsedate_to_datetime(stamp))) - timedelta(seconds=int(age))
    return payload, observed


def fetch_public_json(url: str) -> object:
    """Fixed public GET, bounded body/socket timeout; payload alone grants no freshness."""
    return _read_public_json(url)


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

    A current verified reference permits payload reconstruction without
    renewed freshness. Otherwise prefer official acquisition. Only when
    official paths are unavailable (not conflicting) may a fresh public API
    corroborate the complete reviewed government calendar. No guessed dates,
    arbitrary payload authority or expiry extension without a new observation.

    The reviewed immutable package supplies bounded bootstrap observations.
    No new scheduler, credentials or execution rights; a raw cache file
    still cannot confer cross-process authority.
    The existing lifecycle invokes refresh for required years. Omit directory
    for ephemeral consumers: a raw payload file would not survive the run or
    establish independent authority.
    """
    # Delayed import avoids a cycle with official's shared HTTP handler.
    from .official import (CN_NOTICE_LOCATORS, MAX_HOLIDAY_EVIDENCE_AGE,
                           OfficialNoticeUnavailable, load_official_notice, load_discovered_notice,
                           _CN_NOTICE_MIRRORS)
    from .bundled import bundled_notice, _bundled_baseline

    if (not isinstance(notice_lifetime, timedelta)
            or not timedelta(0) < notice_lifetime <= MAX_HOLIDAY_EVIDENCE_AGE):
        raise ValueError("notice lifetime outside bounded policy")
    clock = now or (lambda: datetime.now(timezone.utc))
    acquired: dict[int, VerifiedAnnualReference] = {}
    bundled: dict[int, HolidaySnapshot] = {}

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
        ]
        if not candidates:
            return None
        best = max(candidates, key=lambda ref: ref.observed_at)
        if any(ref.observed_at == best.observed_at and ref != best for ref in candidates):
            return None
        return best

    def bundled_loader(year: int) -> HolidaySnapshot | None:
        snap = local_bundle(year)
        ref = current_reference(year)
        if snap is None or ref is None:
            return None
        # The package's older data cannot mask a newer trusted observation.
        return snap if VerifiedAnnualReference.from_snapshot(snap) == ref else None

    def prior_references(year: int) -> tuple:
        supplied = reference_for(year) if reference_for is not None else None
        return tuple(ref for ref in (acquired.get(year), supplied, bundle_reference(year))
                     if type(ref) is VerifiedAnnualReference and ref.year == year
                     and ref.source_verified)

    def corroborate(year: int) -> HolidaySnapshot | None:
        # Only existing government dates may be recovered from third parties.
        # A stale government observation is not renewed: require a new API
        # observation, and keep its actual provenance and shorter lifetime.
        baseline = _bundled_baseline(year, lifetime=notice_lifetime)
        if baseline is None:
            return None
        prior = prior_references(year)
        if any(ref.revision != baseline.revision for ref in prior):
            return None
        for template, parse in ((_TIMOR_URL, parse_timor), (_HOLIDAY_CN_URL, parse_holiday_cn)):
            url = template.format(year=year)
            try:
                payload, observed = _read_public_json(url, now=clock)
                expires = observed + min(notice_lifetime, timedelta(days=1))
                if not baseline.observed_at <= observed <= _utc(clock()) < expires:
                    continue
                holidays, makeup = parse(payload, year)
            except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                continue
            # A valid but different schedule may be a correction, not an
            # outage. Do not pick a second source merely because it agrees.
            if holidays != baseline.holidays or makeup != baseline.makeup_workdays:
                return None
            if parse is parse_holiday_cn:
                # A new document referenced by this source may be an
                # amendment. Do not silently treat it as the old notice.
                known = (baseline.source_url, *_CN_NOTICE_MIRRORS.get(year, ()))
                if any(paper not in known for paper in payload["papers"]):
                    return None
            snap = HolidaySnapshot.from_verified_notice({
                "region": "CN", "year": year, "complete": True,
                "source_url": baseline.source_url, "notice_id": baseline.notice_id,
                "published_on": baseline.published_on.isoformat(),
                "holidays": sorted(d.isoformat() for d in holidays),
                "makeup_workdays": sorted(d.isoformat() for d in makeup),
            }, observed_at=observed, expires_at=expires, retrieved_url=url)
            if snap.revision != baseline.revision:
                return None
            return _attach(snap, "annual-notice", snap._evidence_key())
        return None

    def official(year: int) -> HolidaySnapshot | None:
        if government_loader is not None:
            snap = government_loader(year)
        else:
            loc = CN_NOTICE_LOCATORS.get(year)
            if loc is None:
                snap = load_discovered_notice(year, lifetime=notice_lifetime, now=clock)
            else:
                prior = prior_references(year)
                revisions = {ref.revision for ref in prior}
                if len(revisions) > 1:
                    # An older bundled revision is not a competing current
                    # official reference; use the most recent trusted one.
                    latest = max(prior, key=lambda ref: ref.observed_at)
                    if any(ref.observed_at == latest.observed_at and ref.revision != latest.revision
                           for ref in prior):
                        return None
                    revisions = {latest.revision}
                options = {"latest_revision": next(iter(revisions))} if revisions else {}
                try:
                    snap = load_official_notice(loc, lifetime=notice_lifetime, now=clock, **options)
                except OfficialNoticeUnavailable:
                    # A real public fetch is required. Injected payload-only
                    # transports cannot supply a fresh observation.
                    snap = corroborate(year) if fetch is fetch_public_json else None
        if (type(snap) is not HolidaySnapshot or snap.year != year
                or not snap.source_verified
                or not snap.observed_at <= _utc(clock()) < snap.expires_at):
            return None
        ref = VerifiedAnnualReference.from_snapshot(snap)
        for previous in prior_references(year):
            if (ref.observed_at < previous.observed_at
                    or (ref.observed_at == previous.observed_at and ref != previous)):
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
