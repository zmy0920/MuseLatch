"""Timezone-explicit timestamp utilities (default: Asia/Shanghai)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import MuseLatchError

DEFAULT_TZ_NAME = "Asia/Shanghai"


def get_tz(tz_name: str = DEFAULT_TZ_NAME) -> timezone | ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError):
        if tz_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        raise MuseLatchError(
            "AMBIGUOUS_TIME",
            f"无法识别时区：{tz_name}",
            "请使用标准 IANA 时区名称（默认 Asia/Shanghai）或明确偏移量（如 +08:00）。",
        )


def now_dt(tz_name: str = DEFAULT_TZ_NAME) -> datetime:
    return datetime.now(get_tz(tz_name))


def dt_to_iso(dt: datetime, tz_name: str = DEFAULT_TZ_NAME) -> str:
    if dt.tzinfo is None:
        raise MuseLatchError("AMBIGUOUS_TIME")
    return dt.astimezone(get_tz(tz_name)).isoformat(timespec="seconds")


def dt_to_ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise MuseLatchError("AMBIGUOUS_TIME")
    return int(dt.timestamp() * 1000)


def ms_to_iso(ms: int, tz_name: str = DEFAULT_TZ_NAME) -> str:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(get_tz(tz_name))
    return dt.isoformat(timespec="seconds")


def parse_explicit_time(
    value: str | int | float | None,
    tz_name: str = DEFAULT_TZ_NAME,
) -> tuple[str, int] | tuple[None, None]:
    """Parses an ISO-8601 string with explicit offset (or epoch ms) into (iso, ms).

    Naive strings without timezone offset are strictly rejected to avoid guessing.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ms = int(value)
        if ms <= 0 or ms >= 8640000000000000:
            raise MuseLatchError("BAD_EXPIRY", "毫秒时间戳超出合理范围。")
        return ms_to_iso(ms, tz_name), ms
    if not isinstance(value, str):
        raise MuseLatchError("AMBIGUOUS_TIME", "时间参数类型无效。")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise MuseLatchError(
            "AMBIGUOUS_TIME",
            f"无法解析时间字符串：{value}",
        ) from exc
    if dt.tzinfo is None:
        raise MuseLatchError(
            "AMBIGUOUS_TIME",
            f"时间「{value}」缺少明确时区偏移，禁止猜测。",
        )
    return dt_to_iso(dt, tz_name), dt_to_ms(dt)
