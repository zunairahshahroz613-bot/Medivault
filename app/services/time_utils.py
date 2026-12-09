from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo
from flask import current_app, has_app_context


def get_app_tz_name() -> str:
    if has_app_context():
        return current_app.config.get("APP_TIMEZONE", "Asia/Kolkata")
    return "Asia/Kolkata"


def get_app_tz() -> ZoneInfo:
    return ZoneInfo(get_app_tz_name())


def now_local() -> datetime:
    """Return current timezone-aware datetime in configured app timezone (default Asia/Kolkata).
    Supports TEST_FROZEN_NOW in app.config for deterministic automated testing.
    """
    if has_app_context() and current_app.config.get("TEST_FROZEN_NOW"):
        frozen = current_app.config["TEST_FROZEN_NOW"]
        if isinstance(frozen, datetime):
            if frozen.tzinfo is None:
                return frozen.replace(tzinfo=get_app_tz())
            return frozen.astimezone(get_app_tz())
    return datetime.now(get_app_tz())


def today_local() -> date:
    return now_local().date()


def get_tz_abbr() -> str:
    abbr = now_local().strftime("%Z")
    return abbr if abbr else get_app_tz_name()


def get_tz_label() -> str:
    tz_name = get_app_tz_name()
    abbr = get_tz_abbr()
    return f"{tz_name} ({abbr})" if abbr and abbr != tz_name else tz_name


def parse_hhmm(value: str) -> time:
    parts = (value or "").strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time: {value}")
    return time(int(parts[0]), int(parts[1]))


def format_hhmm_12h(value: str, with_tz: bool = False) -> str:
    try:
        t = parse_hhmm(value)
        formatted = t.strftime("%I:%M %p")
        return f"{formatted} {get_tz_abbr()}" if with_tz else formatted
    except Exception:
        return value or ""


def format_dt_local(dt: datetime | None, include_seconds: bool = False) -> str:
    """Convert a stored UTC datetime (naive or aware) to the configured clinical timezone with abbreviation."""
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        aware_utc = dt.replace(tzinfo=timezone.utc)
    else:
        aware_utc = dt.astimezone(timezone.utc)
    local_dt = aware_utc.astimezone(get_app_tz())
    fmt = "%Y-%m-%d %H:%M:%S" if include_seconds else "%Y-%m-%d %H:%M"
    return f"{local_dt.strftime(fmt)} {get_tz_abbr()}"
