from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime  # Exclusive; today ends at the captured run time.

    def days(self):
        current = self.start
        while current < self.end:
            following = datetime.combine(
                current.date() + timedelta(days=1), time.min, current.tzinfo
            )
            yield Period(current, min(following, self.end))
            current = following

    def metadata(self):
        return {"start": self.start.isoformat(), "end_exclusive": self.end.isoformat()}


def resolve_period(now, timezone, since=None, until=None, last=None, overlap=3):
    tz = ZoneInfo(timezone)
    now = now.astimezone(tz)
    if overlap < 0:
        raise ValueError("overlap_days должен быть >= 0")
    if until and not since:
        raise ValueError("--to требует --from")
    if since:
        first = date.fromisoformat(since)
    elif last:
        first = datetime.fromisoformat(last).astimezone(tz).date() - timedelta(days=overlap)
    else:
        first = now.date() - timedelta(days=7)
    final = date.fromisoformat(until) if until else now.date()
    if first > final or final > now.date():
        raise ValueError("Период перевёрнут или находится в будущем")
    if first < date(2014, 1, 1):
        raise ValueError("Начало периода должно быть не раньше 2014-01-01")
    start = datetime.combine(first, time.min, tz)
    end = min(now, datetime.combine(final + timedelta(days=1), time.min, tz))
    if start >= end:
        raise ValueError("Пустой период")
    return Period(start, end)
