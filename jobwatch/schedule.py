"""The window, due slots, catch-up, and business days.

Task Scheduler only ticks; everything about when work is due is decided here.
Business days are the window's weekdays; there is no holiday calendar.
"""

from __future__ import annotations

import datetime as dt

from .config import Window, WEEKDAYS

LOOKBACK_DAYS = 8


def local(moment: dt.datetime, window: Window) -> dt.datetime:
    return moment.astimezone(window.tz)


def is_window_day(day: dt.date, window: Window) -> bool:
    return WEEKDAYS[day.weekday()] in window.days


def in_window(moment: dt.datetime, window: Window) -> bool:
    here = local(moment, window)
    if not is_window_day(here.date(), window):
        return False
    return window.start <= here.strftime("%H:%M") < window.end


def at(day: dt.date, hhmm: str, window: Window) -> dt.datetime:
    hour, minute = (int(part) for part in hhmm.split(":"))
    return dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=window.tz)


def latest_slot(moment: dt.datetime, times: tuple[str, ...],
                window: Window) -> dt.datetime | None:
    """The most recent scheduled time at or before `moment`, on a window day."""
    here = local(moment, window)
    for back in range(LOOKBACK_DAYS):
        day = here.date() - dt.timedelta(days=back)
        if not is_window_day(day, window):
            continue
        past = [slot for slot in (at(day, t, window) for t in times) if slot <= here]
        if past:
            return max(past)
    return None


def due_slot(moment: dt.datetime, times: tuple[str, ...], window: Window,
             last_attempt: dt.datetime | None) -> dt.datetime | None:
    """A slot to run now, or None. Only the latest missed slot counts, so any
    number of missed slots produce exactly one run, and never a replay."""
    slot = latest_slot(moment, times, window)
    if slot is None:
        return None
    if last_attempt is not None and last_attempt >= slot:
        return None
    return slot


def next_window_start(moment: dt.datetime, window: Window) -> dt.datetime:
    """The first window opening strictly after `moment`."""
    here = local(moment, window)
    for ahead in range(0, 15):
        day = here.date() + dt.timedelta(days=ahead)
        if not is_window_day(day, window):
            continue
        opening = at(day, window.start, window)
        if opening > here:
            return opening
    raise ValueError("no window day in the next two weeks")


def business_days_between(start: dt.date, end: dt.date, window: Window) -> int:
    """Window days after `start`, up to and including `end`."""
    count = 0
    day = start
    while day < end:
        day += dt.timedelta(days=1)
        if is_window_day(day, window):
            count += 1
    return count
