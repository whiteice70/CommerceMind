"""Small broker URL helper kept separate for validation/testing."""
from __future__ import annotations

from urllib.parse import urlparse


def broker_db_index(url: str) -> int:
    parsed = urlparse(url)
    raw = parsed.path.strip("/")
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        raise ValueError("Redis broker DB index must be an integer") from None
