"""Small atomic local payload store; trust stays in the verified reference."""
from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .holidays import HolidaySnapshot, _date
from .sources import ReferenceForYear

_MAX_BYTES = 64 * 1024


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _exception_set(values: object) -> set[date]:
    if not isinstance(values, list):
        raise ValueError("exception list required")
    days = {_date(value) for value in values}
    if len(days) != len(values):
        raise ValueError("duplicate exception date")
    return days


class AnnualNoticeFiles:
    """One canonical exception payload per year, no derived daily files.

    The supplied reference is independently trusted, not read from the
    untrusted payload file. A missing/corrupt file cannot invent authority.
    """

    def __init__(self, directory: Path, reference_for: ReferenceForYear):
        self._directory = Path(directory)
        self._reference_for = reference_for

    def _path(self, year: int) -> Path:
        if type(year) is not int or not 1 <= year <= 9999:
            raise ValueError("invalid notice year")
        return self._directory / f"CN-{year:04d}.json"

    def load(self, year: int) -> HolidaySnapshot | None:
        ref = self._reference_for(year)
        if ref is None or ref.year != year:
            return None
        try:
            with self._path(year).open("rb") as stream:
                raw = stream.read(_MAX_BYTES + 1)
        except FileNotFoundError:
            return None
        if len(raw) > _MAX_BYTES:
            raise ValueError("oversized annual payload")
        obj = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(obj, dict) or set(obj) != {"holidays", "makeup_workdays"}:
            raise ValueError("invalid local annual payload")
        return ref.accept(_exception_set(obj["holidays"]), _exception_set(obj["makeup_workdays"]))

    def save(self, snap: HolidaySnapshot) -> None:
        ref = self._reference_for(snap.year)
        if ref is None or ref.accept(set(snap.holidays), set(snap.makeup_workdays)) != snap:
            raise ValueError("snapshot has no matching trusted reference")
        path = self._path(snap.year)
        data = (json.dumps({
            "holidays": sorted(day.isoformat() for day in snap.holidays),
            "makeup_workdays": sorted(day.isoformat() for day in snap.makeup_workdays),
        }, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        try:
            with path.open("rb") as stream:
                if stream.read(_MAX_BYTES + 1) == data:
                    return
        except FileNotFoundError:
            pass
        self._directory.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(dir=self._directory, prefix=".CN-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
