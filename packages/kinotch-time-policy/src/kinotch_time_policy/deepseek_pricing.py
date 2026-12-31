"""Shared candidate, extracted from dev_agent main 3391799523691fa39ed4dacd5e658885e93866c4.

Fail-closed timing guard for direct DeepSeek API billing windows.

The guard is deliberately independent from model discovery and from the
normal billing/quota authorities.  A current, verified pricing calendar is
required before a direct DeepSeek generation can be considered for dispatch;
missing or stale timing evidence blocks the route rather than guessing that a
request is free or off-peak.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
import math
import re
from typing import Callable
from urllib.parse import urlparse

from .calendar import HolidayCalendar
from .holidays import DayKind
from .evidence import _verified

# Beijing civil date; mainland China uses UTC+08:00 year-round.
_BEIJING = timezone(timedelta(hours=8))


@lru_cache(maxsize=16)
def _is_weekend(day: date) -> bool:
    return day.weekday() >= 5


@lru_cache(maxsize=16)
def _daily_windows(day: date, windows: tuple[tuple[time, time], ...]):
    # The supported UTC windows are entirely within the same Beijing date.
    return tuple((datetime.combine(day, start, tzinfo=timezone.utc),
                  datetime.combine(day, end, tzinfo=timezone.utc))
                 for start, end in windows)


PROVISIONAL_START_BUFFER_SECONDS = 15 * 60

_OFFICIAL_SOURCE_HOST = "api-docs.deepseek.com"
_PEAK_WINDOWS_UTC: tuple[tuple[time, time], ...] = (
    (time(1, 0), time(4, 0)),
    (time(6, 0), time(10, 0)),
)


# Only the currently supported two-model table is authoritative. A new
# model, missing column/unit, rearranged row, or ambiguous table fails closed.
LOW_PRICE_MODEL = "deepseek-flash"


def _flash_price_table(text: str) -> tuple[str, tuple[Decimal, ...], int | None] | None:
    """One exact existing comparison table, with optional provider context bound."""
    normalized = re.sub(r"\s+", " ", text)
    foot = r"(?:\s*\(\s*\d+\s*\))?"
    number = r"([0-9]{1,8}(?:\.[0-9]{1,8})?)"
    for candidate, header, pricing, rows, off, peak, money, end, currency, context in (
        (normalized,
         rf"(?<![\w-])MODEL\s+{LOW_PRICE_MODEL}{foot}\s+deepseek-v4-pro{foot}\s+BASE URL",
         rf"(?<!\w)PRICING{foot}\s+",
         (r"1M INPUT TOKENS\s+\(\s*CACHE HIT\s*\)", r"1M INPUT TOKENS\s+\(\s*CACHE MISS\s*\)", r"1M OUTPUT TOKENS"),
         r"OFF-PEAK", r"PEAK", rf"\$\s*{number}", r"Concurrency Limit", "USD",
         r"CONTEXT LENGTH\s+([1-9][0-9]{0,2})([KM])\s+MAX OUTPUT"),
        (re.sub(r"\s+", "", text),
         rf"模型{LOW_PRICE_MODEL}{foot}deepseek-v4-pro{foot}BASEURL",
         rf"价格{foot}",
         (r"百万tokens输入（缓存命中）", r"百万tokens输入（缓存未命中）", r"百万tokens输出"),
         r"空闲时段", r"高峰时段", rf"{number}元", r"并发限制", "CNY",
         r"上下文长度([1-9][0-9]{0,2})([KM])输出长度"),
    ):
        if len(re.findall(header, candidate, flags=re.IGNORECASE)) != 1:
            continue
        # Both currencies use the same price unit, one million tokens.
        # Parse the entire six-row section, not arbitrary adjacent numbers.
        sep = r"\s*" if off == r"OFF-PEAK" else ""
        pattern = pricing + sep.join(
            row + sep + off + sep + money + sep + money + sep
            + peak + sep + money + sep + money
            for row in rows
        ) + sep + end
        tables = re.findall(pattern, candidate, flags=re.IGNORECASE)
        if len(tables) != 1:
            continue
        values = tuple(Decimal(value) for value in tables[0])
        if len(values) == 12 and all(value > 0 for value in values):
            # The one-row provider context appears inside this exact model
            # table before pricing. K/M are conservatively interpreted
            # with binary multipliers (no smaller than decimal units).
            start = re.search(header, candidate, flags=re.IGNORECASE).end()
            price_start = re.search(pricing, candidate[start:], flags=re.IGNORECASE)
            limits = re.findall(context, candidate[start:start + price_start.start()], flags=re.IGNORECASE) if price_start else []
            bound = int(limits[0][0]) * (1024 if limits[0][1].upper()=="K" else 1024**2) if len(limits)==1 else None
            return currency, values, bound
    return None


def _flash_lower_priced(text: str) -> bool | None:
    """True: strictly cheaper; False: known non-cheaper; None: unsupported table."""
    table = _flash_price_table(text)
    if table is None:
        return None
    _, values, _ = table
    return all(values[index] < values[index + 1] for index in (0, 4, 8))


def _finite_positive(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def _request_end(started: datetime, duration_seconds: float | int | None,
                 maximum: float) -> datetime:
    if not _finite_positive(duration_seconds) or duration_seconds > maximum:
        raise ValueError("unknown request window")
    # Round upward so the interval never shrinks below the supplied bound.
    numerator, denominator = duration_seconds.as_integer_ratio()
    micros = (numerator * 1_000_000 + denominator - 1) // denominator
    end = started + timedelta(microseconds=micros)
    if end <= started:
        raise ValueError("unknown request window")
    return end


def _utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class DeepSeekPricingCalendar:
    """Authoritative pricing-calendar observation for one bounded interval."""

    source_url: str
    observed_at: datetime
    expires_at: datetime
    peak_windows_utc: tuple[tuple[time, time], ...] = _PEAK_WINDOWS_UTC
    holiday_terms_matched: bool = False
    flash_lower_priced: bool | None = None
    # Current source currency, worst input/output prices per 1M, context bound.
    flash_cost_terms: tuple[str, Decimal, Decimal, int] | None = None
    _proof: object = field(default=None, init=False, compare=False, repr=False)

    def _evidence_key(self) -> tuple:
        return (self.source_url, self.observed_at, self.expires_at,
                self.peak_windows_utc, self.holiday_terms_matched, self.flash_lower_priced, self.flash_cost_terms)

    @property
    def source_verified(self) -> bool:
        return _verified(self, "pricing-terms", self._evidence_key())

    @property
    def holiday_exemptions_verified(self) -> bool:
        return self.source_verified and self.holiday_terms_matched

    def __post_init__(self) -> None:
        if not isinstance(self.source_url, str) or not self.source_url.strip():
            raise ValueError("source_url must be non-empty")
        parsed = urlparse(self.source_url)
        if (parsed.scheme != "https" or parsed.hostname != _OFFICIAL_SOURCE_HOST
                or parsed.username is not None or parsed.password is not None
                or parsed.port is not None):
            raise ValueError("source_url must use the official DeepSeek documentation host")
        observed = _utc(self.observed_at, "observed_at")
        expires = _utc(self.expires_at, "expires_at")
        if expires <= observed:
            raise ValueError("expires_at must be after observed_at")
        if self.flash_lower_priced is not None and type(self.flash_lower_priced) is not bool:
            raise ValueError("model price comparison must be explicit")
        if type(self.holiday_terms_matched) is not bool:
            raise ValueError("holiday exemption evidence must be explicit")
        if self.flash_cost_terms is not None:
            terms = self.flash_cost_terms
            if (type(terms) is not tuple or len(terms) != 4 or terms[0] not in ("USD", "CNY")
                    or not all(type(v) is Decimal and v.is_finite() and v > 0 for v in terms[1:3])
                    or type(terms[3]) is not int or terms[3] <= 0):
                raise ValueError("invalid model cost terms")
        if not isinstance(self.peak_windows_utc, tuple) or not self.peak_windows_utc:
            raise ValueError("peak_windows_utc must be a non-empty tuple")
        previous_end = None
        for window in self.peak_windows_utc:
            if not isinstance(window, tuple) or len(window) != 2:
                raise ValueError("peak windows must contain start/end pairs")
            start, end = window
            if (not isinstance(start, time) or not isinstance(end, time)
                    or start.tzinfo is not None or end.tzinfo is not None
                    or start >= end or end > time(16)
                    or (previous_end is not None and start < previous_end)):
                raise ValueError("peak windows must be ordered within one Beijing date")
            previous_end = end
        object.__setattr__(self, "source_url", self.source_url.strip())
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "expires_at", expires)

    @classmethod
    def from_verified_terms(
        cls, text: str, *, source_url: str, observed_at: datetime,
        expires_at: datetime,
    ) -> DeepSeekPricingCalendar:
        """Recognize the supported official English/Chinese clause, not its authority.

        The evidence owner must retrieve current official terms independently,
        verify the relevant model/scope, and set the observation lifetime.
        Matching text alone never sets source_verified or grants admission.
        Unknown or changed wording is rejected rather than silently reusing
        a prior exemption. This parser does not fetch or grant billing access.
        """
        if not isinstance(text, str) or len(text) > 500_000:
            raise ValueError("invalid pricing terms")
        normalized = re.sub(r"\s+", " ", text.replace("–", "-").replace("—", "-"))
        pattern = (
            r"Peak hours are 01:00\s*-\s*04:00 and 06:00\s*-\s*10:00 UTC, "
            r"Monday through Friday, excluding Chinese public holidays\. "
            r"All other hours are off-peak, including weekends and Chinese public holidays in full\."
        )
        chinese = re.sub(r"\s+", "", normalized)
        chinese_pattern = (
            r"北京时间周一至周五（不含中国法定节假日）"
            r"9:00-12:00、14:00-18:00为高峰时段；"
            r"其余时段，包括周末及中国法定节假日全天均为空闲时段。"
        )
        if (re.search(pattern, normalized, flags=re.IGNORECASE) is None
                and re.search(chinese_pattern, chinese) is None):
            raise ValueError("unsupported or incomplete official pricing clause")
        table = _flash_price_table(text)
        lower = None
        terms = None
        if table is not None:
            currency, values, context = table
            lower = all(values[index] < values[index + 1] for index in (0, 4, 8))
            if context is not None:
                # A start-only off-peak policy cannot prove the whole
                # inference completed off-peak. Assume no cache discount,
                # and use the highest published input/output rate.
                terms = (currency, max(values[0], values[2], values[4], values[6]),
                         max(values[8], values[10]), context)
        return cls(source_url, observed_at, expires_at, _PEAK_WINDOWS_UTC, True, lower, terms)

    def is_current(self, at: datetime) -> bool:
        current = _utc(at, "at")
        return self.observed_at <= current < self.expires_at


@dataclass(frozen=True)
class DeepSeekPricingDecision:
    """Non-secret, auditable result of one timing evaluation."""

    allowed: bool
    reason_code: str
    next_safe_at: datetime | None
    source_url: str | None
    observed_at: datetime | None
    expires_at: datetime | None

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "next_safe_at": self.next_safe_at.isoformat() if self.next_safe_at is not None else None,
            "source_url": self.source_url,
            "observed_at": self.observed_at.isoformat() if self.observed_at is not None else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
        }


class DeepSeekPricingGuard:
    """Evaluate the complete possible direct-API billing interval.

    Weekends (including makeup workdays) and verified Chinese holidays are
    exempt before time-window construction. Unknown weekdays retain ordinary
    peak windows. Callers must pass a
    finite positive request window; an unknown or over-large window fails
    closed. The complete interval must be covered by current pricing evidence.
    A consumer may retain its existing start-only pre-peak safety margin;
    this is not a billing interval or a substitute for the duration bound.
    """

    def __init__(
        self,
        calendar: DeepSeekPricingCalendar | None,
        *,
        now: Callable[[], datetime] | None = None,
        max_request_seconds: float = 300.0,
        holidays: HolidayCalendar | None = None,
        pre_peak_start_buffer_seconds: int = 0,
    ) -> None:
        if not _finite_positive(max_request_seconds):
            raise ValueError("max_request_seconds must be finite and positive")
        # All supported peak windows begin at or after 08:00 Beijing time.
        # A same-day start margin cannot extend to the preceding civil day.
        if (type(pre_peak_start_buffer_seconds) is not int
                or not 0 <= pre_peak_start_buffer_seconds <= 8 * 3600):
            raise ValueError("pre-peak start buffer must stay within the Beijing date")
        self._start_buffer = timedelta(seconds=pre_peak_start_buffer_seconds)
        self.calendar = calendar
        self.holidays = holidays
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.max_request_seconds = float(max_request_seconds)

    def current_time(self) -> datetime:
        """Return the guard's trustworthy UTC clock for a dispatch start."""

        return _utc(self._now(), "clock")

    def evaluate(
        self,
        *,
        started_at: datetime | None = None,
        duration_seconds: float | int | None,
    ) -> DeepSeekPricingDecision:
        return self._evaluate(started_at=started_at, duration_seconds=duration_seconds,
                              provisional_start=False)

    def evaluate_start(self, *, started_at: datetime | None = None) -> DeepSeekPricingDecision:
        """User-approved provisional start cutoff, not a billed-completion guarantee."""
        return self._evaluate(started_at=started_at, duration_seconds=None,
                              provisional_start=True)

    def _evaluate(self, *, started_at: datetime | None,
                  duration_seconds: float | int | None,
                  provisional_start: bool) -> DeepSeekPricingDecision:
        try:
            current = self.current_time()
            # Dispatch evaluates the guard's clock once. Explicit timestamps
            # are accepted only when they describe that same instant, never
            # as a caller-controlled way to move a billing window.
            if started_at is not None and _utc(started_at, "started_at") != current:
                return self._blocked("deepseek_clock_unknown")
            started = current
        except (ValueError, OverflowError, TypeError):
            return self._blocked("deepseek_clock_unknown")
        calendar = self.calendar
        if calendar is None:
            return self._blocked("deepseek_pricing_calendar_unavailable")
        if not calendar.source_verified:
            return self._blocked("deepseek_pricing_evidence_unverified", calendar=calendar)
        if not calendar.is_current(current):
            return self._blocked(
                "deepseek_pricing_calendar_stale",
                calendar=calendar,
            )
        if provisional_start:
            end = started  # Only the start instant is assessed, not a fake duration.
            buffer = max(self._start_buffer, timedelta(seconds=PROVISIONAL_START_BUFFER_SECONDS))
        else:
            buffer = self._start_buffer
            try:
                end = _request_end(started, duration_seconds, self.max_request_seconds)
            except (OverflowError, ValueError):
                return self._blocked("deepseek_request_window_unknown", calendar=calendar)
        # Half-open billing interval [started, end). Evidence must cover it
        # all; a successful preflight at start alone is not sufficient.
        if end > calendar.expires_at:
            return self._blocked("deepseek_pricing_calendar_stale", calendar=calendar)
        next_safe: datetime | None = None
        try:
            cursor = started.astimezone(_BEIJING).date()
            last_day = cursor if provisional_start else (end - timedelta(microseconds=1)).astimezone(_BEIJING).date()
            while cursor <= last_day:
                # Resolve the whole-day exemption first. Weekend pricing is
                # independent of workday classification and holiday evidence.
                if not _is_weekend(cursor):
                    through = end if cursor == last_day else datetime.combine(
                        cursor + timedelta(days=1), time.min, tzinfo=_BEIJING
                    ).astimezone(timezone.utc)
                    kind = (self.holidays.classify(cursor, at=current, through=through)
                            if self.holidays is not None and calendar.holiday_exemptions_verified
                            else DayKind.UNKNOWN)
                    if kind is not DayKind.HOLIDAY:
                        for peak_start, peak_end in _daily_windows(cursor, calendar.peak_windows_utc):
                            if ((peak_start <= started < peak_end if provisional_start
                                     else started < peak_end and end > peak_start)
                                    or peak_start - buffer <= started < peak_start):
                                next_safe = peak_end
                                break
                if next_safe is not None or cursor == last_day:
                    break
                cursor += timedelta(days=1)
        except (ValueError, OverflowError, TypeError):
            return self._blocked("deepseek_request_window_unknown", calendar=calendar)
        if next_safe is not None:
            return self._blocked(
                "deepseek_peak_pricing_blocked",
                calendar=calendar,
                next_safe_at=next_safe,
            )
        return DeepSeekPricingDecision(
            True,
            "off_peak_provisional_start" if provisional_start else "off_peak",
            None,
            calendar.source_url,
            calendar.observed_at,
            calendar.expires_at,
        )

    @staticmethod
    def _blocked(
        reason_code: str,
        *,
        calendar: DeepSeekPricingCalendar | None = None,
        next_safe_at: datetime | None = None,
    ) -> DeepSeekPricingDecision:
        return DeepSeekPricingDecision(
            False,
            reason_code,
            next_safe_at,
            calendar.source_url if calendar is not None else None,
            calendar.observed_at if calendar is not None else None,
            calendar.expires_at if calendar is not None else None,
        )


__all__ = [
    "PROVISIONAL_START_BUFFER_SECONDS",
    "DeepSeekPricingCalendar",
    "DeepSeekPricingDecision",
    "DeepSeekPricingGuard",
]
