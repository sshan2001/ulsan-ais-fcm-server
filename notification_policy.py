"""Server-side device policy, evaluated at actual push time in Korea."""
from datetime import timedelta, timezone

KST = timezone(timedelta(hours=9))
MISSING_EVENTS = {"scheduled_missing_ais", "long_no_signal"}
AIS_EVENTS = MISSING_EVENTS | {
    "ais_first_detected", "anchorage_completed", "anchorage_move", "berth_completed",
    "departure_detected", "fairway_entered",
}
CHANNELS = {
    (True, True): "ulsan_ais_alerts",
    (True, False): "ulsan_ais_sound",
    (False, True): "ulsan_ais_vibrate",
    (False, False): "ulsan_ais_silent",
}


class InvalidNotificationSettings(ValueError):
    pass


def parse_notification_settings(payload):
    if "notificationSettings" not in payload:
        return None  # An older client must leave existing choices untouched.
    raw = payload["notificationSettings"]
    required = ("enabled", "sound", "vibration", "quietNight")
    if not isinstance(raw, dict) or any(not isinstance(raw.get(k), bool) for k in required):
        raise InvalidNotificationSettings()
    disabled = raw.get("disabledAisEvents")
    version = raw.get("channelVersion", 0)
    if (not isinstance(disabled, list)
            or not all(isinstance(e, str) and e in AIS_EVENTS for e in disabled)
            or type(version) is not int or version not in (0, 1)
            or not isinstance(raw.get("missingAlerts", False), bool)):
        raise InvalidNotificationSettings()
    return {**{k: raw[k] for k in required}, "disabledAisEvents": sorted(set(disabled)),
            "channelVersion": version, "missingAlerts": raw.get("missingAlerts", False)}


def should_deliver(record, event_type, now, *, urgent=False):
    flags = record.get("notificationSettings") or {}
    if not flags.get("enabled", True):
        return False
    kind = event_type.partition(":")[0]
    if kind in MISSING_EVENTS and not flags.get("missingAlerts"):
        return False
    if kind in flags.get("disabledAisEvents", []):
        return False
    if flags.get("quietNight") and not (urgent and kind == "pilot_forecast_changed"):
        return 6 <= now.astimezone(KST).hour < 22
    return True


def android_channel(record):
    flags = record.get("notificationSettings") or {}
    if flags.get("channelVersion") != 1:
        return None
    return CHANNELS[flags.get("sound", True), flags.get("vibration", True)]
