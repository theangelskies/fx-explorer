"""Counts OpenRouter requests per UTC day, so a run can be checked against the free-tier limit.

The free tier allows about 50 requests per day (more if you have bought credit). OpenRouter does not
tell us how many are left, so we count our own: one line of JSON in logs/openrouter_usage.json
(gitignored). It is an ESTIMATE (other programs or a browser could use the same key), and it never
breaks a model call: any file problem is ignored."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

USAGE_FILE = Path("logs/openrouter_usage.json")


def _today() -> str:
    return dt.datetime.now(dt.UTC).date().isoformat()


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def record_request(path: Path = USAGE_FILE, today: str | None = None) -> None:
    """Add one request to today's count."""
    try:
        data = _read(path)
        day = today or _today()
        data[day] = int(data.get(day, 0)) + 1
        # keep the file small: only the last 14 days
        data = {k: v for k, v in sorted(data.items())[-14:]}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1) + "\n")
    except OSError:  # pragma: no cover
        pass


def requests_today(path: Path = USAGE_FILE, today: str | None = None) -> int:
    return int(_read(path).get(today or _today(), 0))


def remaining_today(limit: int, path: Path = USAGE_FILE, today: str | None = None) -> int:
    return max(limit - requests_today(path, today), 0)
