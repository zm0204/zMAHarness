"""Human-readable local times. Machine timestamps are never rewritten."""
from datetime import datetime, timedelta, timezone


def local_offset(stamp):
    return int(datetime.fromisoformat(stamp).astimezone().utcoffset().total_seconds() // 60)


def display_time(stamp, minutes=None):
    if minutes is None:
        minutes = local_offset(stamp)
    instant = datetime.fromisoformat(stamp).astimezone(timezone(timedelta(minutes=minutes)))
    hours, rest = divmod(abs(minutes), 60)
    offset = ("-" if minutes < 0 else "+") + str(hours) + (f":{rest:02}" if rest else "")
    return f"{instant:%Y-%m-%d %H:%M:%S}（UTC{offset}）"
