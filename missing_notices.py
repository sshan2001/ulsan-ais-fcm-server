"""Pure proposals for opted-in missing-AIS notifications.

Callers provide a successful nonempty AIS snapshot and newly emitted motion
loss checkpoints. Delivery, opt-in policies, storage and durable deduplication
belong to the server integration layer.
"""

from datetime import UTC, datetime, timedelta, timezone
import re

from motion_judgment import MotionPhase
from pilot_alerts_v2 import berthing_destination, is_inbound_origin


_KST = timezone(timedelta(hours=9))
_RECENT = timedelta(hours=1)
_LOST_AFTER = timedelta(hours=24)
_NAME_FIELDS = ("aisVsslNm", "vsslNm", "shipName", "name", "vslNm", "vesselName", "vsl_eng_nm")
_FULL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?")


def _key(value):
    return "".join(char for char in value.upper() if char.isalnum()) if isinstance(value, str) else ""


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    try:
        return value.astimezone(UTC) if value.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _dicts(rows):
    return [row for row in (rows or ()) if isinstance(row, dict)]


def _local_time(value):
    if not isinstance(value, str) or not _FULL_TIME.fullmatch(value.strip()):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=_KST)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _pilot_time(row, now):
    origin, destination = row.get("from"), row.get("to")
    if not is_inbound_origin(origin) or not isinstance(destination, str):
        return None
    # P/S is an outbound destination. Other recognized external zones may be
    # inbound destinations too, such as P/S -> E2 or P/S -> an oil buoy.
    if _key(destination) in {"PS", "도선점", "도선점PS"} or not (
        berthing_destination(destination) is not None or is_inbound_origin(destination)
    ):
        return None
    day, clock = row.get("dayLabel"), row.get("time")
    if not isinstance(day, str) or not isinstance(clock, str) or not re.fullmatch(r"\d{1,2}:\d{2}", clock.strip()):
        return None
    if day in ("오늘", "내일"):
        date = now.astimezone(_KST).date() + timedelta(days=day == "내일")
        day = date.isoformat()
    return _local_time(f"{day} {clock.strip().zfill(5)}")


def _schedule(ship_key, pilot_rows, portmis_rows, now):
    pilot_times = [
        at for row in pilot_rows if _key(row.get("shipName")) == ship_key
        if (at := _pilot_time(row, now)) is not None
    ]
    if pilot_times:
        # A later plan supersedes the earlier time, including a future plan.
        return max(pilot_times), "도선"
    portmis_times = [
        at for row in portmis_rows if _key(row.get("shipName")) == ship_key
        if isinstance(row.get("movementType"), str) and "입항" in row["movementType"]
        if (at := _local_time(row.get("arrivalTime"))) is not None
    ]
    return (max(portmis_times), "Port-MIS") if portmis_times else (None, "")


def _loss_times(losses, now):
    result = {}
    for checkpoint in losses or ():
        state = getattr(checkpoint, "state", None)
        if getattr(state, "phase", None) != MotionPhase.SIGNAL_LOST:
            continue
        since = _utc(getattr(state, "missing_since", None))
        checked = _utc(getattr(state, "signal_lost_at", None))
        last_observed = _utc(getattr(state, "last_observed_at", None))
        if since is None or checked is None or last_observed is None:
            continue
        if not last_observed <= since <= checked <= now or checked - since < _LOST_AFTER:
            continue
        event_time = since + _LOST_AFTER
        for name in getattr(checkpoint, "names", ()):
            key = _key(name)
            if key and (key not in result or event_time > result[key]):
                result[key] = event_time
    return result


def missing_notices(ships, ais_rows, pilot_rows, portmis_rows, losses, now):
    """Return proposals for watched names absent from a usable successful feed.

    Scheduled notices are due within the preceding inclusive hour; a valid
    inbound pilot time takes priority over Port-MIS. Loss checkpoints must be
    newly emitted by MotionTracker, rather than a full list of stored states.
    Event times stay tied to the schedule or 24-hour threshold for deduplication.
    """
    now = _utc(now)
    visible = {
        _key(row.get(field)) for row in _dicts(ais_rows) for field in _NAME_FIELDS
        if _key(row.get(field))
    }
    if now is None or not visible:
        return []
    selected = {}
    for name in ships or ():
        if key := _key(name):
            selected.setdefault(key, name)
    pilots, portmis = _dicts(pilot_rows), _dicts(portmis_rows)
    loss_times = _loss_times(losses, now)
    result = []
    for key, name in selected.items():
        if key in visible:
            continue
        at, source = _schedule(key, pilots, portmis, now)
        if at is not None and timedelta(0) <= now - at <= _RECENT:
            result.append({
                "shipName": name,
                "eventType": "scheduled_missing_ais",
                "eventTime": at.isoformat(),
                "title": "AIS 미감지 예정선박",
                "body": f"{name} · {source} 입항 예정 {at.astimezone(_KST):%m-%d %H:%M}이 지났지만 AIS에서 감지되지 않았습니다.",
            })
        if key in loss_times:
            result.append({
                "shipName": name,
                "eventType": "long_no_signal",
                "eventTime": loss_times[key].isoformat(),
                "title": "AIS 장시간 미수신",
                "body": f"{name} · AIS 신호를 24시간 이상 받지 못했습니다.",
            })
    return result
