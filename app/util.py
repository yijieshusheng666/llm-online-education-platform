"""通用小工具。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any


def now() -> datetime:
    return datetime.now(timezone.utc).astimezone().replace(microsecond=0)


def now_iso() -> str:
    return now().isoformat()


def today() -> str:
    return date.today().isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def add_workdays(start: date, days: int) -> date:
    """按工作日（周一至周五）推算截止日。"""
    cur = start
    added = 0
    while added < days:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            added += 1
    return cur


def jloads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def jdumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
