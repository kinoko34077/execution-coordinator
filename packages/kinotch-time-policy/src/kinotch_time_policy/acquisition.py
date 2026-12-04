"""Default credential-free public source composition; no execution authority."""
from __future__ import annotations

from datetime import datetime, timedelta
import http.client
import json
from pathlib import Path
import re
from typing import Callable
import urllib.request

from .calendar import HolidayCalendar, VerifiedLoader
from .sources import FetchJSON, ReferenceForYear, timor_loader, holiday_cn_loader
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
    *, directory: Path, reference_for: ReferenceForYear,
    government_loader: VerifiedLoader,
    fetch: FetchJSON = fetch_public_json,
    now: Callable[[], datetime] | None = None,
    retry_after: timedelta = timedelta(minutes=5),
) -> HolidayCalendar:
    """Compose one local-first service; external loaders are refresh-only.

    reference_for and government_loader belong to the independent official
    evidence owner. A newly verified official revision must be supplied by
    that owner before third-party data or a local payload can inherit it.
    No unverified API result extends the official evidence expiry.
    """
    files = AnnualNoticeFiles(directory, reference_for)
    return HolidayCalendar(
        (files.load, timor_loader(fetch, reference_for),
         holiday_cn_loader(fetch, reference_for), government_loader),
        now=now, retry_after=retry_after, remember=files.save,
    )
