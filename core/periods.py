import calendar
from datetime import date


def period_for(day: date) -> tuple[date, date]:
    if day.day <= 15:
        return date(day.year, day.month, 1), date(day.year, day.month, 15)
    return date(day.year, day.month, 16), date(day.year, day.month, calendar.monthrange(day.year, day.month)[1])


def period_bounds(start_iso: str) -> tuple[date, date]:
    selected = date.fromisoformat(start_iso)
    return period_for(selected)


def move_period(selected: date, direction: int) -> date:
    index = (selected.month - 1) * 2 + int(selected.day > 15) + direction
    year_delta, half = divmod(index, 24)
    return date(selected.year + year_delta, half // 2 + 1, 16 if half % 2 else 1)


def previous_period(start: date) -> tuple[date, date]:
    prior_start = move_period(start, -1)
    return period_bounds(prior_start.isoformat())


def remaining_days(start: date, end: date, today: date) -> int:
    if end < today:
        return 0
    first = max(start, today)
    return max(0, (end - first).days + 1)
