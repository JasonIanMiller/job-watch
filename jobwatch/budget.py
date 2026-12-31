"""Quota cycle, budget check, and header reconciliation."""

from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass

from . import schedule
from .config import Sources


# How far the vendor's count may trail ours, beyond failed calls, before vendor
# calls stop. RapidAPI's header sometimes omits the call it answers: 1 for that, 1 for
# a call the vendor never bills.
LAG_ALLOWANCE = 2


@dataclass(frozen=True)
class Cycle:
    start: dt.date        # the reset day that opened the cycle
    end: dt.date          # last day in the cycle (the next reset day if it resets after 00:00)
    reset: str
    start_at: dt.datetime | None = None   # the reset instant that opened the cycle
    end_at: dt.datetime | None = None     # the next reset instant (exclusive)
    reset_time: str = "00:00"


@dataclass(frozen=True)
class Budget:
    ok: bool
    used: int
    projected: int        # remaining scheduled runs in the cycle
    reserve: int
    quota: int
    cycle: Cycle | None
    reason: str = ""

    @property
    def left(self) -> int:
        return self.quota - self.used

    @property
    def projected_at_cycle_end(self) -> int:
        return self.used + self.projected


def _clamped(year: int, month: int, day: int) -> dt.date:
    return dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def quota_cycle(today: dt.date, reset: str, reset_day: int | None = None) -> Cycle | None:
    """The cycle containing `today`, or None when it cannot be known."""
    if reset == "calendar_month":
        start = today.replace(day=1)
        end = _clamped(today.year, today.month, 31)
        return Cycle(start, end, reset)
    if reset == "subscription_month" and reset_day:
        start = _clamped(today.year, today.month, reset_day)
        if start > today:
            start = _clamped(*_shift_month(today.year, today.month, -1), reset_day)
        following = _clamped(*_shift_month(start.year, start.month, 1), reset_day)
        return Cycle(start, following - dt.timedelta(days=1), reset)
    return None


def cycle_at(now: dt.datetime, sources: Sources, reset_time: str = "00:00") -> Cycle | None:
    """The cycle containing the moment `now`. The quota resets at `reset_time`
    (HH:MM in the window's timezone) on the reset day, not at 00:00: a vendor
    can reset partway through a day, so a run earlier on the reset day is still in
    the old cycle."""
    plan, window = sources.plan, sources.window
    here = schedule.local(now, window)
    found = quota_cycle(here.date(), plan.quota_reset, plan.quota_reset_day)
    if found is None:
        return None
    if here < schedule.at(found.start, reset_time, window):
        found = quota_cycle(found.start - dt.timedelta(days=1), plan.quota_reset,
                            plan.quota_reset_day)
    end_day = found.end + dt.timedelta(days=1)          # the next reset day
    return Cycle(start=found.start,
                 end=found.end if reset_time == "00:00" else end_day,
                 reset=found.reset,
                 start_at=schedule.at(found.start, reset_time, window),
                 end_at=schedule.at(end_day, reset_time, window),
                 reset_time=reset_time)


def remaining_slots(now: dt.datetime, cycle: Cycle, sources: Sources,
                    last_attempts: dict[str, dt.datetime] | None = None) -> int:
    """Scheduled query runs from now to the end of the cycle. Today's run that
    is already past but not yet made (a pending catch-up) counts once."""
    window = sources.window
    here = schedule.local(now, window)
    attempts = last_attempts or {}
    total = 0
    day = max(here.date(), cycle.start)
    while day <= cycle.end:
        if schedule.is_window_day(day, window):
            for query in sources.queries:
                for hhmm in query.runs:
                    slot = schedule.at(day, hhmm, window)
                    if slot > here and (cycle.end_at is None or slot < cycle.end_at):
                        total += 1
        day += dt.timedelta(days=1)
    for query in sources.queries:
        slot = schedule.due_slot(now, query.runs, window, attempts.get(query.id))
        if slot is not None and slot.date() == here.date():
            total += 1
    return total


def check(now: dt.datetime, sources: Sources, used: int,
          last_attempts: dict[str, dt.datetime] | None = None,
          reset_time: str = "00:00") -> Budget:
    """credits used + projected + test_reserve <= monthly_quota, else refuse."""
    plan = sources.plan
    cycle = cycle_at(now, sources, reset_time)
    base = dict(used=used, reserve=plan.test_reserve, quota=plan.monthly_quota, cycle=cycle)
    if plan.quota_reset == "unconfirmed":
        return Budget(ok=False, projected=0,
                      reason="quota_reset is \"unconfirmed\": set it in the sources file", **base)
    if cycle is None:
        return Budget(ok=False, projected=0,
                      reason="subscription_month needs [plan] quota_reset_day "
                             "(the day of the month the quota resets)", **base)
    projected = remaining_slots(now, cycle, sources, last_attempts) * plan.page_cap
    total = used + projected + plan.test_reserve
    if total > plan.monthly_quota:
        return Budget(ok=False, projected=projected,
                      reason=f"over budget: {used} used + {projected} projected + "
                             f"{plan.test_reserve} test reserve = {total} > "
                             f"{plan.monthly_quota}", **base)
    return Budget(ok=True, projected=projected, **base)


def reconcile(local_used: int, failed_calls: int, vendor_limit: int | None,
              vendor_remaining: int | None, quota: int) -> str:
    """Compare the local count with the vendor's rate-limit headers. Returns the
    mismatch that must stop vendor calls, or ''. The vendor may never count more
    than we do. It may count fewer by the failed calls (which it may not bill)
    plus LAG_ALLOWANCE; the budget uses the local count, the higher one."""
    if vendor_limit is None or vendor_remaining is None:
        return ""
    if vendor_limit != quota:
        return f"vendor quota is {vendor_limit}, config says {quota}"
    vendor_used = vendor_limit - vendor_remaining
    if vendor_used > local_used:
        return f"vendor counts {vendor_used} credits used, local count is {local_used}"
    if local_used - vendor_used > failed_calls + LAG_ALLOWANCE:
        return (f"local count is {local_used}, vendor counts only {vendor_used} "
                f"({failed_calls} failed calls)")
    return ""


def vendor_behind(local_used: int, vendor_limit: int | None,
                  vendor_remaining: int | None) -> int:
    """Credits the vendor's header is short of the local count (0 when it isn't)."""
    if vendor_limit is None or vendor_remaining is None:
        return 0
    return max(0, local_used - (vendor_limit - vendor_remaining))
