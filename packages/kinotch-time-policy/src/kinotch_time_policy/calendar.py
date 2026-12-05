"""Local annual evidence cache and bounded, ordered refresh.

The loader boundary is intentionally *verified* evidence, not arbitrary JSON.
Production loaders must verify complete dates against the government notice.
No network, scheduler, secret, pricing rule, or execution authority lives here.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from typing import Callable, Iterable

from .holidays import DayKind, HolidaySnapshot, _utc
from .evidence import _attach

VerifiedLoader = Callable[[int], HolidaySnapshot | None]


@dataclass(frozen=True)
class HolidayDecision:
    region: str
    day: date | None
    kind: DayKind
    reason: str
    source_url: str | None = None
    revision: str | None = None
    observed_at: datetime | None = None
    expires_at: datetime | None = None
    coverage_year: int | None = None
    retrieved_url: str | None = None


class HolidayCalendar:
    """One shared in-process calendar, with explicit bounded refresh.

    A loader must implement a bounded I/O deadline. The first valid result
    wins; readers never wait on a loader's I/O. Failed refreshes cannot
    replace a last-good snapshot. The existing caller lifecycle invokes
    refresh for missing/expired years, rather than spawning a scheduler.
    """

    def __init__(
        self,
        loaders: Iterable[VerifiedLoader] = (),
        *,
        now: Callable[[], datetime] | None = None,
        retry_after: timedelta = timedelta(minutes=5),
        remember: Callable[[HolidaySnapshot], None] | None = None,
    ) -> None:
        if not isinstance(retry_after, timedelta) or retry_after <= timedelta(0):
            raise ValueError("positive refresh retry interval required")
        self._loaders = tuple(loaders)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._retry_after = retry_after
        self._remember = remember
        self._snapshots: dict[int, HolidaySnapshot] = {}
        self._days: OrderedDict[tuple[date, str], DayKind] = OrderedDict()
        self._retry_at: dict[int, datetime] = {}
        self._refreshing: set[int] = set()
        self._lock = Lock()

    @staticmethod
    def _valid_year(year: int) -> bool:
        return type(year) is int and 1 <= year <= 9999

    @staticmethod
    def _current(snap: HolidaySnapshot | None, at: datetime) -> bool:
        try:
            return isinstance(snap, HolidaySnapshot) and snap.observed_at <= at < snap.expires_at
        except (TypeError, ValueError, OverflowError):
            return False

    def install_verified(self, snap: HolidaySnapshot, *, at: datetime) -> bool:
        """Install independently verified current data; never infer authority."""
        try:
            now = _utc(at)
        except (ValueError, TypeError, OverflowError):
            return False
        if not self._current(snap, now) or not snap.source_verified:
            return False
        # Revalidate the typed value too: direct dataclass construction must
        # not bypass structural validation (source authenticity is external).
        try:
            checked = HolidaySnapshot.from_verified_notice({
                "region": "CN", "year": snap.year, "complete": True,
                "source_url": snap.source_url, "notice_id": snap.notice_id,
                "published_on": snap.published_on.isoformat(),
                "holidays": sorted(d.isoformat() for d in snap.holidays),
                "makeup_workdays": sorted(d.isoformat() for d in snap.makeup_workdays),
            }, observed_at=snap.observed_at, expires_at=snap.expires_at,
               retrieved_url=snap.retrieved_url)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False
        if checked != snap:
            return False
        # Store only the reconstructed immutable object; a directly constructed
        # dataclass may have mutable sets that compare equal to frozensets.
        snap = _attach(checked, "annual-notice", checked._evidence_key())
        with self._lock:
            previous = self._snapshots.get(snap.year)
            if previous is not None:
                if snap.observed_at < previous.observed_at:
                    return False
                if snap.observed_at == previous.observed_at and snap != previous:
                    return False
                if snap == previous:
                    return True
            self._snapshots[snap.year] = snap
            self._retry_at.pop(snap.year, None)
            if previous is None or previous.revision != snap.revision:
                for key in tuple(self._days):
                    if key[0].year == snap.year:
                        del self._days[key]
            return True

    def refresh(self, year: int) -> bool:
        """Try each verified loader at most once for a missing/expired year."""
        if not self._valid_year(year):
            return False
        try:
            now = _utc(self._now())
        except (ValueError, TypeError, OverflowError):
            return False
        with self._lock:
            if self._current(self._snapshots.get(year), now):
                return True
            if year in self._refreshing or now < self._retry_at.get(year, now):
                return False
            self._refreshing.add(year)
        try:
            for loader in self._loaders:
                try:
                    candidate = loader(year)
                    if candidate is None or candidate.year != year:
                        continue
                    if self.install_verified(candidate, at=_utc(self._now())):
                        if self._remember is not None:
                            try:
                                self._remember(candidate)
                            except (OSError, ValueError, TypeError, OverflowError):
                                # Persistence failure does not invalidate already
                                # verified in-memory evidence.
                                pass
                        return True
                except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                    # Adapters normalize remote/schema/verification failures
                    # into these errors, or return None; never catch BaseException.
                    continue
            return False
        finally:
            with self._lock:
                self._refreshing.discard(year)
                try:
                    finished = _utc(self._now())
                    if not self._current(self._snapshots.get(year), finished):
                        self._retry_at[year] = finished + self._retry_after
                except (ValueError, TypeError, OverflowError):
                    pass

    def _lookup_locked(
        self, day: date, now: datetime, end: datetime,
    ) -> tuple[DayKind, HolidaySnapshot | None]:
        snap = self._snapshots.get(day.year)
        if not self._current(snap, now) or end > snap.expires_at:
            return DayKind.UNKNOWN, None
        key = (day, snap.revision)
        if key not in self._days:
            self._days[key] = snap.classify(day, at=now)
            # Bounded adjacent-day memoization; no second annual calendar.
            if len(self._days) > 8:
                self._days.popitem(last=False)
        self._days.move_to_end(key)
        return self._days[key], snap

    def classify(
        self, day: date, *, at: datetime, through: datetime | None = None,
    ) -> DayKind:
        """No I/O; reuse the result while its evidence covers the interval."""
        if type(day) is not date:
            return DayKind.UNKNOWN
        try:
            now = _utc(at)
            end = _utc(through) if through is not None else now
        except (ValueError, TypeError, OverflowError):
            return DayKind.UNKNOWN
        if end < now:
            return DayKind.UNKNOWN
        with self._lock:
            return self._lookup_locked(day, now, end)[0]

    def lookup(
        self, day: date, *, region: str = "CN", at: datetime,
        through: datetime | None = None,
    ) -> HolidayDecision:
        """Public holiday classification with same-snapshot audit metadata.

        No I/O; unsupported regions, unknown dates and invalid evidence never
        infer a holiday. Metadata and classification are read under one lock.
        """
        if region != "CN" or type(day) is not date:
            return HolidayDecision(region, day if type(day) is date else None,
                                   DayKind.UNKNOWN, "unsupported_region_or_date")
        try:
            now = _utc(at)
            end = _utc(through) if through is not None else now
        except (ValueError, TypeError, OverflowError):
            return HolidayDecision(region, day, DayKind.UNKNOWN, "invalid_interval")
        if end < now:
            return HolidayDecision(region, day, DayKind.UNKNOWN, "invalid_interval")
        with self._lock:
            kind, snap = self._lookup_locked(day, now, end)
            if snap is None:
                return HolidayDecision(region, day, DayKind.UNKNOWN,
                                       "annual_evidence_unavailable_or_expired")
            reason = "verified_api_corroboration" if snap.retrieved_url else "verified_annual_notice"
            return HolidayDecision(region, day, kind, reason,
                                   snap.source_url, snap.revision, snap.observed_at,
                                   snap.expires_at, snap.year, snap.retrieved_url)

    def prepare(self, day: date, *, region: str = "CN", next_year: bool = False) -> bool:
        """Refresh the needed year once; optionally prefetch next year.

        Called from the existing lifecycle, before final time sampling.
        Next-year failure never blocks a valid current-year classification.
        """
        if region != "CN" or type(day) is not date:
            return False
        current = self.refresh(day.year)
        if next_year and day.year < 9999:
            self.refresh(day.year + 1)
        return current
