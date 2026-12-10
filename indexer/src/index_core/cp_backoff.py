"""How long to pause Counterparty API requests after a throttling response.

The public Counterparty API answers overload with HTTP 503 and a JSON body
such as ``{"error": "counterparty_temporarily_unavailable",
"retry_after_seconds": 10}``, and rate limiting with HTTP 429 and a
``Retry-After`` header. Both ask the client to wait. A 503 without either
hint (for example a local node still catching up to a block) is not a
request to wait, so it gets no pause here.
"""

from __future__ import annotations

import datetime
import json
from email.utils import parsedate_to_datetime
from typing import Any, Mapping, Optional

DEFAULT_RETRY_AFTER_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 300.0


def parse_retry_after(value: Any) -> float:
    """Parse a Retry-After header value into seconds.

    Accepts integer seconds or an HTTP-date; returns 60s on anything else.
    """
    if not value:
        return DEFAULT_RETRY_AFTER_SECONDS
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        target = parsedate_to_datetime(value)
        now = datetime.datetime.now(target.tzinfo) if target.tzinfo else datetime.datetime.utcnow()
        return max(1.0, (target - now).total_seconds())
    except Exception:
        return DEFAULT_RETRY_AFTER_SECONDS


def _retry_after_from_body(body: Optional[str]) -> Optional[float]:
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("retry_after_seconds")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def backoff_seconds_for(status: int, headers: Optional[Mapping[str, Any]], body: Optional[str]) -> Optional[float]:
    """Seconds to pause all Counterparty requests, or None for no pause.

    - 429: the ``Retry-After`` header, or 60s when it is missing.
    - 503: only when the server says how long to wait, through the
      ``Retry-After`` header or a ``retry_after_seconds`` body field.
    - anything else: None.

    The result is capped at MAX_BACKOFF_SECONDS.
    """
    header = headers.get("Retry-After") if headers else None
    if status == 429:
        seconds = parse_retry_after(header)
    elif status == 503:
        if header:
            seconds = parse_retry_after(header)
        else:
            from_body = _retry_after_from_body(body)
            if from_body is None:
                return None
            seconds = from_body
    else:
        return None
    return min(max(seconds, 0.0), MAX_BACKOFF_SECONDS)
