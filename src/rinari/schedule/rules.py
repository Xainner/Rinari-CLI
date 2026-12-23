"""When a scheduled task runs next.

A schedule is a small JSON object in the machine's local time (the tasks run
on this machine, so its clock and daylight-saving rules are the right ones):

    {"kind": "once", "at": "2026-09-25T09:00"}
    {"kind": "interval", "minutes": 30}
    {"kind": "interval", "seconds": 30}
    {"kind": "daily", "time": "08:30"}
    {"kind": "weekly", "days": [0, 2, 4], "time": "08:30"}   # 0 = Monday
    {"kind": "cron", "expr": "*/15 9-18 * * 1-5"}            # minute hour day month weekday

A one-time schedule may also be asked for from now, `{"kind": "once",
"after": {"minutes": 30}}` (`hours` and `days` too): `resolve_after` turns it
into the `at` it means when the task is created, so a model does not need to
know the time and what is stored is always `at`.

Times are epoch seconds everywhere else; only these rules know about local
dates. Pure functions: the scheduler passes its clock in.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

#: How often the scheduler looks for what is due. It is the only floor of an
#: interval: a shorter one could not be kept. There is no other minimum (the
#: owner, 22-oct): how often an agent works is governed by budgets, and a run
#: never overlaps the previous one of its task (it is skipped).
SCHEDULER_TICK_S = 5
MIN_INTERVAL_SECONDS = SCHEDULER_TICK_S
MAX_INTERVAL_SECONDS = 7 * 24 * 3600
# A run that was due while the app was closed still runs when it comes back,
# but not a stale one: after this it is recorded as skipped.
CATCH_UP_WINDOW_S = 12 * 3600
# The furthest a change of zone is looked for in a time worked out before it (`following`).
_ZONE_SHIFT_S = 12 * 3600
_CLOCK_SLACK_S = 48 * 3600
# A clock that reads before 2020 has been reset: it says nothing about what is far ahead.
_EARLIEST_CLOCK = 1_577_836_800

_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
KINDS = ("once", "interval", "daily", "weekly", "cron")
#: Units of a relative one-time schedule, in seconds.
AFTER_UNITS = {"minutes": 60, "hours": 3600, "days": 86400}
MAX_AFTER_S = 366 * 86400
# How far ahead a cron expression is searched for its next match: 29 February
# can be eight years away (2096 to 2104). One with no date there has none.
_CRON_HORIZON_DAYS = 366 * 8


class ScheduleError(ValueError):
    """An invalid schedule; the message is safe to show."""


@dataclass(frozen=True)
class Schedule:
    kind: str
    at: datetime | None = None  # once: naive local datetime
    seconds: int = 0  # interval
    hour: int = 0
    minute: int = 0
    days: tuple[int, ...] = ()  # weekly, 0 = Monday
    expr: str = ""  # cron: the five fields, as written (plan 0.4.0 #50)

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "once":
            assert self.at is not None
            return {"kind": "once", "at": self.at.strftime("%Y-%m-%dT%H:%M")}
        if self.kind == "interval":
            # Whole minutes keep the form every client already reads.
            if self.seconds % 60 == 0:
                return {"kind": "interval", "minutes": self.seconds // 60}
            return {"kind": "interval", "seconds": self.seconds}
        if self.kind == "cron":
            return {"kind": "cron", "expr": self.expr}
        time = f"{self.hour:02d}:{self.minute:02d}"
        if self.kind == "daily":
            return {"kind": "daily", "time": time}
        return {"kind": "weekly", "days": list(self.days), "time": time}


def resolve_after(raw: Any, now: float) -> Any:
    """`{kind: once, after: {...}}` as the local `at` it means from `now`.

    Rounded up to the minute, so it never runs before the time asked for.
    Anything else is returned as it came: `parse_schedule` judges it.
    """
    if not isinstance(raw, dict) or raw.get("kind") != "once" or "after" not in raw:
        return raw
    if raw.get("at") is not None:
        raise ScheduleError("A one-time schedule takes 'at' or 'after', not both.")
    after = raw["after"]
    if not isinstance(after, dict) or not after or set(after) - set(AFTER_UNITS):
        raise ScheduleError("'after' is an object of minutes, hours and days.")
    seconds = 0
    for unit, value in after.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ScheduleError(f"'after.{unit}' must be a whole number.")
        seconds += value * AFTER_UNITS[unit]
    if not 60 <= seconds <= MAX_AFTER_S:
        raise ScheduleError("'after' must be between 1 minute and 366 days.")
    due = math.ceil((now + seconds) / 60) * 60
    local = datetime.fromtimestamp(due).replace(fold=0)
    # `at` is a local time without an offset: in an hour the clock repeats it
    # means the first one, which can be before `due`. The next minute that is
    # not before it (at most an hour later) keeps «never earlier».
    while local.timestamp() < due:
        local += timedelta(minutes=1)
    at = local.strftime("%Y-%m-%dT%H:%M")
    return {key: value for key, value in raw.items() if key != "after"} | {"at": at}


def parse_schedule(raw: Any, *, stored: bool = False) -> Schedule:
    """The schedule `raw` says, or ScheduleError.

    `stored`: a task's own, read as it is even when no date matches it: versions
    before 0.4.6 saved those, and the task still has to be shown and removed.
    """
    if not isinstance(raw, dict):
        raise ScheduleError("The schedule must be an object.")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise ScheduleError(f"Schedule kind must be one of {', '.join(KINDS)}.")
    if kind == "cron":
        expr = " ".join(str(raw.get("expr") or "").split())
        _cron_fields(expr)
        if not stored:
            _refuse_dateless(expr)
        return Schedule("cron", expr=expr)
    if kind == "once":
        at = raw.get("at")
        if not isinstance(at, str):
            raise ScheduleError("A one-time schedule needs 'at' (YYYY-MM-DDTHH:MM).")
        try:
            moment = datetime.fromisoformat(at)
        except ValueError:
            raise ScheduleError("'at' must be a local date and time (YYYY-MM-DDTHH:MM).") from None
        if moment.tzinfo is not None:
            raise ScheduleError("'at' is local time: leave the timezone out.")
        return Schedule("once", at=moment.replace(second=0, microsecond=0))
    if kind == "interval":
        given = [unit for unit in ("minutes", "seconds") if raw.get(unit) is not None]
        if len(given) != 1:
            raise ScheduleError("An interval takes 'minutes' or 'seconds'.")
        value = raw[given[0]]
        if not isinstance(value, int) or isinstance(value, bool):
            raise ScheduleError(f"'{given[0]}' must be a whole number.")
        seconds = value * 60 if given[0] == "minutes" else value
        if not MIN_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS:
            raise ScheduleError(
                f"The interval must be {MIN_INTERVAL_SECONDS} seconds to "
                f"{MAX_INTERVAL_SECONDS // 86400} days."
            )
        return Schedule("interval", seconds=seconds)
    time = raw.get("time")
    match = _TIME.match(time) if isinstance(time, str) else None
    if match is None:
        raise ScheduleError("'time' must be HH:MM (24 h).")
    hour, minute = int(match.group(1)), int(match.group(2))
    if kind == "daily":
        return Schedule("daily", hour=hour, minute=minute)
    days = raw.get("days")
    if (
        not isinstance(days, list)
        or not days
        or any(
            not isinstance(day, int) or isinstance(day, bool) or not 0 <= day <= 6 for day in days
        )
    ):
        raise ScheduleError("A weekly schedule needs 'days': 0 (Monday) to 6 (Sunday).")
    return Schedule("weekly", hour=hour, minute=minute, days=tuple(sorted(set(days))))


def _local(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch)


def _epoch(moment: datetime) -> float:
    # A naive datetime is local time; `timestamp()` applies the machine's
    # offset for that date, daylight saving included.
    return moment.timestamp()


def next_run(schedule: Schedule, after: float, planned: float | None = None) -> float | None:
    """The first run strictly after `after`, or None when there is none left.

    An interval counts from `planned`, the time its last run was for: every run
    is seen some seconds late, and counting from there it would drift. Without
    one it counts from `after`.
    """
    if schedule.kind == "once":
        assert schedule.at is not None
        due = _epoch(schedule.at)
        return due if due > after else None
    if schedule.kind == "interval":
        start = after if planned is None else planned
        return start + ((after - start) // schedule.seconds + 1) * schedule.seconds
    if schedule.kind == "cron":
        return _cron_next(schedule.expr, after)
    base = _local(after)
    for offset in range(0, 8):
        day = (base + timedelta(days=offset)).replace(
            hour=schedule.hour, minute=schedule.minute, second=0, microsecond=0
        )
        if schedule.kind == "weekly" and day.weekday() not in schedule.days:
            continue
        due = _epoch(day)
        if due > after:
            return due
    return None  # unreachable for valid daily/weekly schedules


def following(schedule: Schedule, planned: float, after: float) -> float | None:
    """The time after the one a task was due at (`planned`), seen at `after`.

    A time runs once: a one-time schedule has no other, whatever its date reads as now.
    A daily or cron time worked out before the system's zone moved west reads an hour or
    more early by this clock, with the same time of the rule still ahead: that one was
    this run. A rule that comes round often enough to match either way is left alone.
    """
    if schedule.kind == "once":
        return None
    if schedule.kind != "interval" and next_run(schedule, planned - 1) != planned:
        ahead = next_run(schedule, planned)
        if (
            ahead is not None
            and ahead - planned <= _ZONE_SHIFT_S
            # Unless a time of the rule is just as near behind.
            and next_run(schedule, planned - (ahead - planned)) == ahead
        ):
            after = max(after, ahead)
    return next_run(schedule, after, planned)


def out_of_reach(schedule: Schedule, next_at: float, now: float) -> bool:
    """Whether a task's next time is one the rule could not have given by now: the system's
    clock was far ahead when it was worked out. The one after the first ahead is within
    reach (`following`), and so are a few hours of a clock or a zone set back."""
    if schedule.kind == "once" or next_at - now <= _CLOCK_SLACK_S or now < _EARLIEST_CLOCK:
        return False
    first = next_run(schedule, now)
    second = None if first is None else next_run(schedule, first, first)
    return second is not None and next_at > second


def times_before(schedule: Schedule, first: float, until: float, most: int = 1000) -> int:
    """How many times a schedule came round from `first`, one of them, up to `until`, which
    is not counted. Never says more than `most`: by then the number tells nothing new."""
    if schedule.kind == "interval":
        return min(most, round((until - first) / schedule.seconds))
    count, due = 0, first
    while due is not None and due < until and count < most:
        count, due = count + 1, next_run(schedule, due)
    return count


def upcoming(schedule: Schedule, first: float, now: float, count: int) -> list[float]:
    """A task's next `count` times: `first`, the one it waits for (it may have passed, if
    nothing was open to run it), and the ones after it that are still ahead."""
    times, due = [first], next_run(schedule, max(first, now), first)
    while due is not None and len(times) < count:
        times.append(due)
        due = next_run(schedule, due, due)
    return times


def wall_clock(epoch: float) -> str:
    """A moment as this machine's clock says it, with how far that is from UTC then
    (`2026-12-23T08:30:00-06:00`): a client elsewhere cannot work it out."""
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def time_zone(epoch: float) -> dict[str, str]:
    """This machine's time zone at one moment, named as its system does."""
    here = datetime.fromtimestamp(epoch).astimezone()
    return {"name": here.tzname() or "", "utc_offset": here.isoformat()[-6:]}


def last_due(schedule: Schedule, planned: float, now: float) -> float:
    """The last time a task was due, from `planned` (the first it missed) to `now`.

    After a gap of days what is late is judged by this one: the run of this
    morning is an hour late, whatever was missed since Friday.
    """
    if schedule.kind == "interval":
        return planned + (now - planned) // schedule.seconds * schedule.seconds
    # Looked for from now backwards, further each time: a gap may hold thousands.
    last, back = planned, CATCH_UP_WINDOW_S
    while now - back > planned:
        due = next_run(schedule, now - back)
        if due is not None and due <= now:
            last = due
            break
        back *= 2
    while (due := next_run(schedule, last)) is not None and due <= now:
        last = due
    return last


def describe(schedule: Schedule) -> str:
    """A short English description (clients localize their own)."""
    if schedule.kind == "once":
        assert schedule.at is not None
        return f"once at {schedule.at.strftime('%Y-%m-%d %H:%M')}"
    if schedule.kind == "interval":
        if schedule.seconds % 60:
            return f"every {schedule.seconds} s"
        return f"every {schedule.seconds // 60} min"
    if schedule.kind == "cron":
        return f"cron {schedule.expr}"
    time = f"{schedule.hour:02d}:{schedule.minute:02d}"
    if schedule.kind == "daily":
        return f"daily at {time}"
    names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    return f"{', '.join(names[day] for day in schedule.days)} at {time}"


# -- cron (plan 0.4.0 #50) -----------------------------------------------------------

_CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_CRON_NAMES = ("minute", "hour", "day of month", "month", "day of week")
#: The most days each month has.
_MONTH_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _cron_field(text: str, low: int, high: int, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, raw_step = part.split("/", 1)
            if not raw_step.isdigit() or int(raw_step) < 1:
                raise ScheduleError(f"Invalid step in the {name} field of the cron expression.")
            step = int(raw_step)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            first, last = part.split("-", 1)
            if not (first.isdigit() and last.isdigit()):
                raise ScheduleError(f"Invalid range in the {name} field of the cron expression.")
            start, end = int(first), int(last)
        elif part.isdigit():
            start = end = int(part)
            if "/" in text and step > 1:
                end = high
        else:
            raise ScheduleError(f"Invalid {name} field in the cron expression: {part!r}.")
        if not (low <= start <= high and low <= end <= high and start <= end):
            raise ScheduleError(f"The {name} field must be within {low}-{high}.")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@lru_cache(maxsize=256)
def _cron_fields(expr: str) -> tuple[frozenset[int], ...]:
    parts = expr.split()
    if len(parts) != 5:
        raise ScheduleError(
            "A cron expression has five fields: minute hour day month weekday "
            "(for example */15 9-18 * * 1-5)."
        )
    fields = tuple(
        _cron_field(part, low, high, name)
        for part, (low, high), name in zip(parts, _CRON_RANGES, _CRON_NAMES, strict=True)
    )
    # 7 is Sunday too.
    weekdays = frozenset(0 if day == 7 else day for day in fields[4])
    return (*fields[:4], weekdays)


def _refuse_dateless(expr: str) -> None:
    """31 February has the right shape and never comes: such a task looked on forever."""
    _, _, days, months, _ = _cron_fields(expr)
    parts = expr.split()
    if parts[2] != "*" and parts[4] != "*":
        return  # either one is enough (`_cron_next`), and every week has the weekday
    if any(min(days) <= _MONTH_DAYS[month - 1] for month in months):
        return
    where = ", ".join(str(month) for month in sorted(months))
    raise ScheduleError(
        f"This cron expression would never run: day {min(days)} does not exist in month {where}."
    )


def _cron_next(expr: str, after: float) -> float | None:
    minutes, hours, days, months, weekdays = _cron_fields(expr)
    restricted_day = expr.split()[2] != "*"
    restricted_weekday = expr.split()[4] != "*"
    start = _local(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.replace(hour=0, minute=0)
    for _ in range(_CRON_HORIZON_DAYS):
        if day.month in months:
            in_month = day.day in days
            in_week = (day.weekday() + 1) % 7 in weekdays
            # Classic cron: with both restricted, either one matches.
            if restricted_day and restricted_weekday:
                matches = in_month or in_week
            else:
                matches = in_month and in_week
            if matches:
                for hour in sorted(hours):
                    if day.replace(hour=hour, minute=59) < start:
                        continue
                    for minute in sorted(minutes):
                        moment = day.replace(hour=hour, minute=minute)
                        # In an hour the clock repeats, a time still ahead by the
                        # clock may have passed already.
                        if moment >= start and (due := _epoch(moment)) > after:
                            return due
        day = day + timedelta(days=1)
    return None
