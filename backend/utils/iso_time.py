"""Parse stored ISO timestamps and order them at microsecond precision."""

from datetime import datetime, timezone

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_iso_or_none(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Older reports stored naive timestamps in the server's local time.
        return timestamp if timestamp.tzinfo is not None else timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def utc_microseconds(timestamp: datetime) -> int:
    delta = timestamp - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def iso_utc_microseconds(value: object) -> int | None:
    timestamp = parse_iso_or_none(value)
    return utc_microseconds(timestamp) if timestamp is not None else None
