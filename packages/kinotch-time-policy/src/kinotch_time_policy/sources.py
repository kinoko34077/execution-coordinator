"""CN annual source adapters; a response cannot invent government dates.

A verified official notice reference contains only metadata + the digest of
its complete normalized exception set. It allows a lost/missing local
payload to be reconstructed from any matching source without fetching every
source or extending evidence freshness. A new/revised notice needs independent
official verification first.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import re
from typing import Callable

from .calendar import VerifiedLoader
from .evidence import _attach, _verified
from .holidays import HolidaySnapshot, _date


@dataclass(frozen=True)
class VerifiedAnnualReference:
    year: int
    source_url: str
    notice_id: str
    published_on: date
    observed_at: datetime
    expires_at: datetime
    revision: str
    retrieved_url: str | None = None
    _proof: object = field(default=None, init=False, compare=False, repr=False)

    def _evidence_key(self) -> tuple:
        return (self.year, self.source_url, self.notice_id, self.published_on,
                self.observed_at, self.expires_at, self.revision, self.retrieved_url)

    @property
    def source_verified(self) -> bool:
        return _verified(self, "annual-reference", self._evidence_key())

    @classmethod
    def from_snapshot(cls, snap: HolidaySnapshot) -> VerifiedAnnualReference:
        if not snap.source_verified:
            raise ValueError("annual reference requires verified acquisition provenance")
        ref = cls(snap.year, snap.source_url, snap.notice_id, snap.published_on,
                  snap.observed_at, snap.expires_at, snap.revision, snap.retrieved_url)
        return _attach(ref, "annual-reference", ref._evidence_key())

    def accept(self, holidays: set[date], makeup: set[date]) -> HolidaySnapshot:
        if not self.source_verified:
            raise ValueError("annual reference has no verified acquisition provenance")
        snap = HolidaySnapshot.from_verified_notice({
            "region": "CN", "year": self.year, "complete": True,
            "source_url": self.source_url, "notice_id": self.notice_id,
            "published_on": self.published_on.isoformat(),
            "holidays": sorted(d.isoformat() for d in holidays),
            "makeup_workdays": sorted(d.isoformat() for d in makeup),
        }, observed_at=self.observed_at, expires_at=self.expires_at,
           retrieved_url=self.retrieved_url)
        if snap.revision != self.revision:
            raise ValueError("annual source differs from verified official notice")
        return _attach(snap, "annual-notice", snap._evidence_key())


_TIMOR_URL = "https://timor.tech/api/holiday/year/{year}/"
_HOLIDAY_CN_URL = "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json"

FetchJSON = Callable[[str], object]
ReferenceForYear = Callable[[int], VerifiedAnnualReference | None]


def _exceptions(rows, year: int, flag: str) -> tuple[set[date], set[date]]:
    holidays: set[date] = set()
    makeup: set[date] = set()
    seen: set[date] = set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get(flag)) is not bool:
            raise ValueError("invalid annual exception row")
        day = _date(row.get("date"))
        if day.year != year or day in seen:
            raise ValueError("wrong year or duplicate date")
        seen.add(day)
        (holidays if row[flag] else makeup).add(day)
    if not holidays:
        raise ValueError("empty/incomplete annual source")
    return holidays, makeup


def parse_timor(payload: object, year: int) -> tuple[set[date], set[date]]:
    if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0:
        raise ValueError("Timor annual response not successful")
    rows = payload.get("holiday")
    if not isinstance(rows, dict):
        raise ValueError("Timor annual mapping missing")
    for key, row in rows.items():
        if not isinstance(row, dict) or key != _date(row.get("date")).strftime("%m-%d"):
            raise ValueError("Timor date/key mismatch")
    return _exceptions(rows.values(), year, "holiday")


def parse_holiday_cn(payload: object, year: int) -> tuple[set[date], set[date]]:
    if (not isinstance(payload, dict) or type(payload.get("year")) is not int
            or payload["year"] != year or not isinstance(payload.get("papers"), list)
            or not payload["papers"] or not isinstance(payload.get("days"), list)):
        raise ValueError("holiday-cn annual notice missing or wrong year")
    return _exceptions(payload["days"], year, "isOffDay")


def timor_loader(fetch: FetchJSON, reference_for: ReferenceForYear) -> VerifiedLoader:
    def load(year: int) -> HolidaySnapshot | None:
        ref = reference_for(year)
        if ref is None or ref.year != year:
            return None
        return ref.accept(*parse_timor(fetch(
            _TIMOR_URL.format(year=year)), year))
    return load


def holiday_cn_loader(fetch: FetchJSON, reference_for: ReferenceForYear) -> VerifiedLoader:
    def load(year: int) -> HolidaySnapshot | None:
        ref = reference_for(year)
        if ref is None or ref.year != year:
            return None
        return ref.accept(*parse_holiday_cn(fetch(
            _HOLIDAY_CN_URL.format(year=year)), year))
    return load


_HEADINGS = ("一、元旦", "二、春节", "三、清明节", "四、劳动节",
             "五、端午节", "六、中秋节", "七、国庆节")
_DATE = r"(\d{1,2})月(\d{1,2})日"
_PERIOD = re.compile(
    _DATE + r"(?:至(?:(\d{1,2})月)?(\d{1,2})日)?放假(?:调休)?，共(\d{1,2})天。"
)
_MAKEUP = re.compile(r"(?:" + _DATE + r")(?:、" + _DATE + r")*上班。")


def describe_partial_notice_clause(text: str, *, title: str, year: int,
                                   published_on: date) -> dict | None:
    """Extract only explicit dates in two documented partial-notice forms.

    This is review metadata, not an annual schedule, completeness claim, or
    evidence token. Extension starts and effects on previous makeup dates
    deliberately remain unresolved. Unsupported clauses return None.
    """
    if type(year) is not int or type(published_on) is not date or not isinstance(text, str):
        return None
    if len(text) > 512 * 1024 or published_on.year not in (year - 1, year):
        return None
    adjustment = f"国务院办公厅关于调整{year}年劳动节假期安排的通知"
    extension = f"国务院办公厅关于延长{year}年春节假期的通知"
    if title not in (adjustment, extension):
        return None
    body = re.sub(r"\s+", "", text)
    # A page's navigation/title alone is not a signed schedule clause.
    # The signature may precede publication (e.g. 2020-01-26 vs 01-27).
    signatures = list(re.finditer(r"国务院办公厅(\d{4})年(\d{1,2})月(\d{1,2})日", body))
    for signature in signatures:
        try:
            signed = date(*(int(v) for v in signature.groups()))
            if not date(year - 1, 1, 1) <= signed <= published_on:
                continue
            start = body.rfind(title, 0, signature.start())
            if start < 0:
                continue
            article = body[start + len(title):signature.start()]
            first = article.find("一、")
            second = article.find("二、", first + 2)
            if first < 0 or second < 0:
                continue
            clause = re.sub(r"（[^（）]*）|\([^()]*\)", "", article[first + 2:second])
            if title == extension:
                match = re.fullmatch(rf"延长{year}年春节假期至" + _DATE
                    + "，" + _DATE + "起正常上班。", clause)
                if match is None:
                    continue
                m, d, rm, rd = (int(v) for v in match.groups())
                last, resume = date(year, m, d), date(year, rm, rd)
                if resume != last + timedelta(days=1):
                    continue
                return {"kind": "EXPLICIT_EXTENSION_CLAUSE", "festival": "春节",
                        "holiday_end": last.isoformat(), "resume_work_on": resume.isoformat(),
                        "signed_on": signed.isoformat(), "scope": "FIRST_CLAUSE_ONLY",
                        "can_authorize_execution": False}
            if not clause.startswith(f"{year}年"):
                continue
            clause = clause[len(f"{year}年"):]
            period = _PERIOD.match(clause)
            if period is None:
                continue
            m, d, em, ed, count = period.groups()
            if ed is None:
                continue
            begin, end = date(year, int(m), int(d)), date(year, int(em or m), int(ed))
            if (end - begin).days + 1 != int(count) or not 1 <= int(count) <= 31:
                continue
            tail = clause[period.end():]
            if _MAKEUP.fullmatch(tail) is None:
                continue
            makeup = [date(year, int(m), int(d)) for m, d in re.findall(_DATE, tail)]
            if len(set(makeup)) != len(makeup) or any(begin <= day <= end for day in makeup):
                continue
            return {"kind": "EXPLICIT_ADJUSTMENT_CLAUSE", "festival": "劳动节",
                    "holiday_start": begin.isoformat(), "holiday_end": end.isoformat(),
                    "makeup_workdays": [day.isoformat() for day in sorted(makeup)],
                    "signed_on": signed.isoformat(), "scope": "FIRST_CLAUSE_ONLY",
                    "can_authorize_execution": False}
        except (ValueError, TypeError, OverflowError):
            continue
    return None


def parse_verified_government_notice(
    text: str, *, year: int, source_url: str, notice_id: str,
    published_on: date, observed_at: datetime, expires_at: datetime,
) -> HolidaySnapshot:
    """Deterministic fallback for complete verified simplified-Chinese notices.

    The caller must establish authenticity, completeness (including any
    superseding notice), notice identity and observation lifetime independently.
    Unsupported formats or cross-year notices fail closed, not guessed.
    """
    if not isinstance(text, str) or len(text) > 100_000:
        raise ValueError("invalid official notice text")
    if str(year) + "年部分节假日安排" not in text or notice_id not in text:
        raise ValueError("official notice identity missing")
    text = re.sub(r"（[^（）]*）", "", text)
    text = re.sub(r"\s+", "", text)
    positions = [text.find(heading + "：") for heading in _HEADINGS]
    if any(p < 0 for p in positions) or positions != sorted(set(positions)):
        raise ValueError("official annual sections missing or unordered")
    holidays: set[date] = set()
    makeup: set[date] = set()
    for i, pos in enumerate(positions):
        section = text[pos + len(_HEADINGS[i]) + 1:
                       positions[i+1] if i+1 < len(positions) else len(text)]
        match = _PERIOD.match(section)
        if match is None:
            raise ValueError("unsupported official holiday period")
        month, day, end_month, end_day, count = match.groups()
        first = date(year, int(month), int(day))
        last = date(year, int(end_month or month), int(end_day or day))
        if (last - first).days + 1 != int(count) or not 1 <= int(count) <= 31:
            raise ValueError("official holiday period count mismatch")
        days = {first + timedelta(days=j) for j in range(int(count))}
        if holidays & days:
            raise ValueError("overlapping official holiday periods")
        holidays.update(days)
        tail = section[match.end():]
        work = _MAKEUP.match(tail)
        if work:
            for m, d in re.findall(_DATE, work.group()):
                item = date(year, int(m), int(d))
                if item in makeup:
                    raise ValueError("duplicate official makeup date")
                makeup.add(item)
            tail = tail[work.end():]
        # Fail on unparsed schedule text. Only the final paragraph's known
        # advisory/signature prose is permitted; it is not a schedule.
        if i < len(positions)-1 and tail:
            raise ValueError("unparsed official schedule section")
        if i == len(positions)-1 and tail and not tail.startswith(
                ("鼓励单位和个人", "节假日期间", "国务院办公厅")):
            raise ValueError("unparsed final official schedule section")
        if "上班" in tail or "放假调休" in tail:
            raise ValueError("additional schedule statement not parsed")
    return HolidaySnapshot.from_verified_notice({
        "region": "CN", "year": year, "complete": True,
        "source_url": source_url, "notice_id": notice_id,
        "published_on": published_on.isoformat(),
        "holidays": sorted(d.isoformat() for d in holidays),
        "makeup_workdays": sorted(d.isoformat() for d in makeup),
    }, observed_at=observed_at, expires_at=expires_at)
