"""Immutable local annual holiday evidence; no network or execution authority.

Only complete dates verified against a government notice can be supplied here.
Structural validation is not proof of source authenticity or freshness.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from hashlib import sha256
import json
from urllib.parse import urlsplit

from .evidence import _verified


class DayKind(str, Enum):
    HOLIDAY = "HOLIDAY"
    MAKEUP_WORKDAY = "MAKEUP_WORKDAY"
    WEEKEND = "WEEKEND"
    WORKDAY = "WORKDAY"
    UNKNOWN = "UNKNOWN"


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("aware observation timestamp required")
    return value.astimezone(timezone.utc)


def _date(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError("ISO calendar date required")
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("canonical ISO calendar date required")
    return day


def _days(values: object, year: int) -> frozenset[date]:
    if not isinstance(values, list):
        raise ValueError("exception dates must be a list")
    days = [_date(value) for value in values]
    if any(day.year != year for day in days) or len(set(days)) != len(days):
        raise ValueError("out-of-year or duplicate exception date")
    return frozenset(days)


@dataclass(frozen=True)
class HolidaySnapshot:
    """A complete CN annual notice supplied by a trusted verification owner."""

    year: int
    source_url: str
    notice_id: str
    published_on: date
    observed_at: datetime
    expires_at: datetime
    holidays: frozenset[date]
    makeup_workdays: frozenset[date]
    revision: str
    # Canonical source_url remains the official annual notice identity.
    # An independently acquired matching API observation records its actual URL.
    retrieved_url: str | None = None
    _proof: object = field(default=None, init=False, compare=False, repr=False)

    def _evidence_key(self) -> tuple:
        return (self.year, self.source_url, self.notice_id, self.published_on,
                self.observed_at, self.expires_at, self.holidays,
                self.makeup_workdays, self.revision, self.retrieved_url)

    @property
    def source_verified(self) -> bool:
        return _verified(self, "annual-notice", self._evidence_key())

    @classmethod
    def from_verified_notice(
        cls, data: dict, *, observed_at: datetime, expires_at: datetime,
        retrieved_url: str | None = None,
    ) -> HolidaySnapshot:
        """Normalize notice data; this public parser never confers provenance.

        Observation/expiry must be established independently by the caller.
        Fixtures and cached JSON do not establish a current observation.
        """
        keys = {
            "region", "year", "complete", "source_url", "notice_id",
            "published_on", "holidays", "makeup_workdays",
        }
        if not isinstance(data, dict) or set(data) != keys:
            raise ValueError("unexpected annual notice fields")
        year = data["year"]
        if data["region"] != "CN" or type(year) is not int or not 1 <= year <= 9999:
            raise ValueError("unsupported region/year")
        if data["complete"] is not True:
            raise ValueError("incomplete annual notice")
        url = data["source_url"]
        if not isinstance(url, str):
            raise ValueError("official source URL required")
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https" or not (host == "gov.cn" or host.endswith(".gov.cn"))
            or parsed.username is not None or parsed.password is not None
            or parsed.port is not None or not parsed.path or parsed.fragment
        ):
            raise ValueError("official source URL required")
        if retrieved_url is not None:
            if not isinstance(retrieved_url, str):
                raise ValueError("invalid observation URL")
            retrieved = urlsplit(retrieved_url)
            if (retrieved.scheme != "https" or not retrieved.hostname
                    or retrieved.username is not None or retrieved.password is not None
                    or retrieved.port is not None or not retrieved.path
                    or retrieved.query or retrieved.fragment):
                raise ValueError("invalid observation URL")
        notice_id = data["notice_id"]
        if not isinstance(notice_id, str) or not notice_id.strip():
            raise ValueError("notice identifier required")
        published = _date(data["published_on"])
        observed, expires = _utc(observed_at), _utc(expires_at)
        if published > observed.date() or expires <= observed:
            raise ValueError("invalid evidence lifetime")
        holidays = _days(data["holidays"], year)
        makeup = _days(data["makeup_workdays"], year)
        if not holidays or holidays & makeup:
            raise ValueError("missing holidays or contradictory exception dates")
        canonical = dict(data, holidays=sorted(d.isoformat() for d in holidays),
                         makeup_workdays=sorted(d.isoformat() for d in makeup))
        revision = sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()
        return cls(year, url, notice_id, published, observed, expires,
                   holidays, makeup, revision, retrieved_url)

    def classify(self, day: date, *, at: datetime) -> DayKind:
        """Classify only when current complete evidence covers the date."""
        if type(day) is not date:
            return DayKind.UNKNOWN
        try:
            now = _utc(at)
        except (ValueError, TypeError, OverflowError):
            return DayKind.UNKNOWN
        if day.year != self.year or not self.observed_at <= now < self.expires_at:
            return DayKind.UNKNOWN
        if day in self.holidays:
            return DayKind.HOLIDAY
        if day in self.makeup_workdays:
            return DayKind.MAKEUP_WORKDAY
        return DayKind.WEEKEND if day.weekday() >= 5 else DayKind.WORKDAY
