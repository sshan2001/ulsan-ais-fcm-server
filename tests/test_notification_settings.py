"""No real Firebase credentials, devices or network calls in these tests."""
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
import pytest

from test_registration_api import HEADERS, POLICY, registry, post, server
from pilot_alerts_v2 import PilotAlertTracker


SETTINGS = {"enabled": True, "sound": True, "vibration": False, "quietNight": False,
            "disabledAisEvents": ["departure_detected"], "channelVersion": 1, "missingAlerts": True}
KST = timezone(timedelta(hours=9))


def test_settings_roundtrip_old_client_preserves_values_and_invalid_does_not_overwrite(registry):
    client, store = registry
    for route in ("/register-watch", "/my-watch", "/unregister-watch"):
        assert post(client, route, ships=["STAR"], notificationSettings=SETTINGS).status_code == 200
        assert store.load_watch()["device1"]["notificationSettings"] == SETTINGS
        post(client, route, ships=["STAR"])
        assert store.load_watch()["device1"]["notificationSettings"] == SETTINGS
    for invalid in (None, {**SETTINGS, "enabled": "false"}, {**SETTINGS, "disabledAisEvents": ["other"]}):
        result = post(client, "/register-watch", ships=["UNKNOWN"], notificationSettings=invalid)
        assert result.status_code == 400
        assert store.load_watch()["device1"]["ships"] == ["STAR"]
    assert post(client, "/v2/pilot-alert-settings", **POLICY,
                notificationSettings={**SETTINGS, "enabled": False}).status_code == 200
    assert store.load_watch()["device1"]["notificationSettings"]["enabled"] is False
    post(client, "/set-ship-notification", shipName="STAR", enabled=False)
    assert server.tokens_for_ship("STAR") == []


@pytest.mark.parametrize("clock,permit", [("21:59",True),("22:00",False),("05:59",False),("06:00",True)])
def test_night_period_in_korea_and_per_event_settings(clock, permit):
    from notification_policy import should_deliver
    at = datetime.fromisoformat("2026-12-21T" + clock + ":00+09:00").astimezone(timezone.utc)
    watch = {"notificationSettings": {**SETTINGS, "quietNight": True}}
    assert should_deliver(watch, "anchorage_completed:E2", at) is permit
    assert not should_deliver(watch, "departure_detected:M1", at)
    assert should_deliver(watch, "pilot_forecast_changed", at) is permit
    assert should_deliver(watch, "pilot_forecast_changed", at, urgent=True)
    watch["notificationSettings"]["enabled"] = False
    assert not should_deliver(watch, "pilot_forecast_changed", at, urgent=True)
    assert should_deliver({}, "departure_detected:M1", at)
    assert not should_deliver({}, "long_no_signal", at)
    assert not should_deliver({}, "scheduled_missing_ais", at)


@pytest.mark.parametrize("sound,vibrate,channel", [
    (True,True,"ulsan_ais_alerts"), (False,False,"ulsan_ais_silent"),
    (True,False,"ulsan_ais_sound"), (False,True,"ulsan_ais_vibrate")])
def test_android_fcm_channel_selection(sound, vibrate, channel, registry, monkeypatch):
    client, _ = registry
    flags = {**SETTINGS, "sound": sound, "vibration": vibrate}
    post(client, "/register-watch", ships=["SEA"], notificationSettings=flags)
    monkeypatch.setattr(server, "firebase_ready", True)
    monkeypatch.setattr(server, "last_alert_sent_at", "")
    with patch.object(server.messaging, "send", return_value="accepted") as send:
        server.send_fcm_to_tokens(["device1"], "t", "b", {"eventType": "anchorage_completed:E2"})
        message = send.call_args.args[0]
        assert message.android.notification.channel_id == channel
        assert message.android.notification.sound == ("default" if sound else None)
        assert message.data["channelId"] == channel


def test_night_filter_and_urgent_forecast_are_per_device(registry, tmp_path, monkeypatch):
    client, store = registry
    for token in ("off", "night", "muted", "filtered", "normal"):
        current = {**SETTINGS, "enabled": token != "off", "quietNight": token == "night"}
        post(client, "/register-watch", token, ships=["SEA"], notificationSettings=current,
             notificationOffShips=["SEA"] if token == "muted" else [])
        post(client, "/v2/pilot-alert-settings", token, **{**POLICY, "disabledStatuses": ["urgent"] if token == "filtered" else []})
    monkeypatch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
    monkeypatch.setattr(server, "EVENT_FILE", tmp_path / "history")
    delivery = Mock(return_value={"success": 1})
    monkeypatch.setattr(server, "send_fcm_to_tokens", delivery)
    class NightClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026,12,21,23,5,tzinfo=KST).astimezone(tz)
    monkeypatch.setattr(server, "datetime", NightClock)
    for minute, status in enumerate(["PROCESSING", "P.O.B", "URGENT", "URGENT"]):
        server.record_pilot_alert_changes([{"shipName":"SEA","status":status,"time":"09:00","dayLabel":"내일"}],
                                         f"2026-12-21T23:0{minute}:00+09:00")
    targets = [(c.args[0][0], c.args[3]["urgent"]) for c in delivery.call_args_list]
    assert sorted(targets) == sorted([("normal","false"),("filtered","false"),("night","true"),("normal","true")])
