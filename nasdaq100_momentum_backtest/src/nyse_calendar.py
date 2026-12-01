"""NYSE trading calendar for live-signal timing.

Regular full-day holidays only, built from pandas' holiday rules so no extra
dependency is needed. Unscheduled closures (e.g. national days of mourning)
are not included.
"""

from __future__ import annotations

import pandas as pd
from pandas.tseries.holiday import (
    AbstractHolidayCalendar,
    GoodFriday,
    Holiday,
    USLaborDay,
    USMartinLutherKingJr,
    USMemorialDay,
    USPresidentsDay,
    USThanksgivingDay,
    nearest_workday,
    sunday_to_monday,
)
from pandas.tseries.offsets import CustomBusinessDay


class NYSEHolidayCalendar(AbstractHolidayCalendar):
    """NYSE full-day market holidays.

    Saturday holidays close the preceding Friday and Sunday holidays the
    following Monday — except New Year's Day, which is never observed on
    the prior Dec 31.
    """

    rules = [
        Holiday("New Year's Day", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr,
        USPresidentsDay,
        GoodFriday,
        USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01",
                observance=nearest_workday),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay,
        USThanksgivingDay,
        Holiday("Christmas Day", month=12, day=25, observance=nearest_workday),
    ]


NYSE_SESSION = CustomBusinessDay(calendar=NYSEHolidayCalendar())


def first_session_on_or_after(day) -> pd.Timestamp:
    """Return the first NYSE trading day on or after ``day``."""
    return NYSE_SESSION.rollforward(pd.Timestamp(day).normalize())


def last_session_before(day) -> pd.Timestamp:
    """Return the last NYSE trading day strictly before ``day``."""
    return pd.Timestamp(day).normalize() - NYSE_SESSION


def month_end_session(now) -> pd.Timestamp | None:
    """Return the month-end session a run at ``now`` should handle, or None.

    ``now`` is a naive New York wall-clock time. The run belongs to the
    latest session whose 16:00 close has passed. It counts only when that
    session is the last of its month, its close was less than 24 hours ago
    and the next session has not opened yet. GitHub can start a scheduled run
    many hours late, so the date alone is not enough; the next day's cron
    fires more than 24 hours after the close, so it never runs twice.
    """
    now = pd.Timestamp(now)
    session = last_session_before(now.normalize() + pd.Timedelta(days=1))
    if now < session + pd.Timedelta(hours=16):
        session = last_session_before(session)
    next_session = first_session_on_or_after(session + pd.Timedelta(days=1))
    if next_session.month == session.month:
        return None
    deadline = min(session + pd.Timedelta(hours=40),
                   next_session + pd.Timedelta(hours=9, minutes=30))
    return session if now < deadline else None
