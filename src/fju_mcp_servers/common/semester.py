"""Academic year (學年度) and term (學期) helpers.

FJU numbers academic years in the ROC calendar (Gregorian year - 1911).
Term 1 runs August to January, term 2 runs February to July.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")


def current_term(now: datetime | None = None) -> tuple[int, int]:
    """Return (academic_year, term) for the given moment, in Taiwan time."""
    now = now.astimezone(TAIPEI) if now and now.tzinfo else (now or datetime.now(TAIPEI))
    if now.month >= 8:
        return now.year - 1911, 1
    if now.month == 1:
        return now.year - 1912, 1
    return now.year - 1912, 2


def resolve_term(year: int | None, term: int | None) -> tuple[int, int]:
    """Fill in whichever of year / term is missing from the current term."""
    cur_year, cur_term = current_term()
    return (year if year is not None else cur_year, term if term is not None else cur_term)
