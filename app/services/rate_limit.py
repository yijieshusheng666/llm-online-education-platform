"""答疑限流（表 4-2：同一用户短时多次触发注入规则则限制答疑）。"""
from __future__ import annotations

import time

_LOCKED: dict[int, float] = {}
LOCK_SECONDS = 600


def lock_chat(user_id: int, seconds: int = LOCK_SECONDS) -> None:
    _LOCKED[user_id] = time.time() + seconds


def unlock(user_id: int) -> None:
    _LOCKED.pop(user_id, None)


def is_locked(user_id: int) -> tuple[bool, int]:
    until = _LOCKED.get(user_id, 0.0)
    left = int(until - time.time())
    if left > 0:
        return True, left
    if user_id in _LOCKED:
        _LOCKED.pop(user_id, None)
    return False, 0


def clear() -> None:
    _LOCKED.clear()
