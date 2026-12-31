"""Minimal in-process consumer entry; refresh then evaluate, no permission.

Instantiate once per existing process/operation lifecycle. No publisher,
scheduler, new service, or persisted authority is needed to use direct
official acquisition. Cross-process outage resilience remains separate.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

from .acquisition import build_china_calendar
from .calendar import HolidayCalendar
from .deepseek_pricing import (
    DeepSeekPricingDecision, DeepSeekPricingGuard, _BEIJING,
    _is_weekend, _request_end,
)
from .official import PricingEvidenceCache


class DeepSeekTimePolicy:
    """One shared entry for both consumer hosts; caller owns execution bounds."""

    def __init__(
        self, *, now: Callable[[], datetime] | None = None,
        pricing: PricingEvidenceCache | None = None,
        holidays: HolidayCalendar | None = None,
        max_request_seconds: float = 300.0,
        pre_peak_start_buffer_seconds: int = 0,
        require_lowest_flash: bool = False,
    ) -> None:
        if type(require_lowest_flash) is not bool:
            raise ValueError("explicit model comparison requirement expected")
        self._require_lowest_flash = require_lowest_flash
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._pricing = pricing if pricing is not None else PricingEvidenceCache(now=self._now, require_lowest_flash=require_lowest_flash)
        self._holidays = holidays if holidays is not None else build_china_calendar(now=self._now)
        # Reuse constructor validation for host bounds and start margin.
        self._guard_options = dict(now=self._now, max_request_seconds=max_request_seconds,
                                   holidays=self._holidays,
                                   pre_peak_start_buffer_seconds=pre_peak_start_buffer_seconds)
        DeepSeekPricingGuard(None, **self._guard_options)

    def evaluate(self, *, duration_seconds: float | int | None) -> DeepSeekPricingDecision:
        return self._evaluate(duration_seconds=duration_seconds, provisional_start=False)

    def evaluate_start(self) -> DeepSeekPricingDecision:
        """Explicit provisional 15-minute start cutoff; not a completion guarantee."""
        return self._evaluate(duration_seconds=None, provisional_start=True)

    def current_flash_cost_bound(self, max_output_tokens: int, currency: str | None = None,
                                 *, acquire_currency: bool = False) -> tuple[str, Decimal] | None:
        """Same verified evidence; targeted alternate only for actual balance currency.

        The exact input tokenizer/framing is not an established upper bound.
        Use the provider context limit instead, not an artificial input cap.
        """
        if type(max_output_tokens) is not int or max_output_tokens <= 0:
            return None
        terms = self._pricing.current_cost_terms(currency, acquire=acquire_currency)
        if terms is None:
            return None
        currency, input_rate, output_rate, context = terms
        return currency, (input_rate * context + output_rate * max_output_tokens) / Decimal(1_000_000)

    def _evaluate(self, *, duration_seconds: float | int | None,
                  provisional_start: bool) -> DeepSeekPricingDecision:
        """Refresh only required evidence; sample guard clock after all I/O.

        A caller-supplied duration is a required upstream contract, not a
        timeout estimate. Unknown duration must not cause acquisition or allow.
        A day change during refresh is conservatively handled by the final
        guard, which independently checks the actual full interval.
        """
        guard = DeepSeekPricingGuard(None, **self._guard_options)
        try:
            started = guard.current_time()
        except (ValueError, TypeError, OverflowError):
            return guard._blocked("deepseek_clock_unknown")
        if not provisional_start:
            try:
                _request_end(started, duration_seconds, guard.max_request_seconds)
            except (ValueError, TypeError, OverflowError):
                return guard._blocked("deepseek_request_window_unknown")
        self._pricing.refresh()
        price = self._pricing.current()
        if self._require_lowest_flash and (price is None or not price.source_verified or not price.flash_lower_priced):
            return guard._blocked("deepseek_lower_price_model_unverified", calendar=price)
        if price is not None and price.holiday_exemptions_verified:
            try:
                started = guard.current_time()
                day = started.astimezone(_BEIJING).date()
                if provisional_start:
                    last = day
                else:
                    end = _request_end(started, duration_seconds, guard.max_request_seconds)
                    last = (end - timedelta(microseconds=1)).astimezone(_BEIJING).date()
                needed = set()
                while True:
                    if not _is_weekend(day):
                        needed.add(day.year)
                    if day == last:
                        break
                    day += timedelta(days=1)
                for year in sorted(needed):
                    self._holidays.refresh(year)
            except (ValueError, TypeError, OverflowError):
                return guard._blocked("deepseek_request_window_unknown", calendar=price)
        # Use latest evidence after refresh, with no cached allow decision.
        price = self._pricing.current()
        if self._require_lowest_flash and (price is None or not price.source_verified or not price.flash_lower_priced):
            return guard._blocked("deepseek_lower_price_model_unverified", calendar=price)
        final = DeepSeekPricingGuard(price, **self._guard_options)
        if provisional_start:
            return final.evaluate_start()
        return final.evaluate(duration_seconds=duration_seconds)
