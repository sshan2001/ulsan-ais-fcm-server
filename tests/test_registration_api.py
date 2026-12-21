"""The production registration endpoints must not depend on a previous app launch."""
import importlib
import os
import tempfile
from unittest.mock import Mock, patch

import pytest

with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, DATA_DIR=directory, AUTO_CHECK_ENABLED="false"):
    server = importlib.import_module("app")

HEADERS = {"X-API-Key": "test-key"}
POLICY = {"enabled": True, "notifyNew": False, "disabledStatuses": ["urgent"]}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    from device_registry import DeviceRegistry
    from registration_storage import MemoryRegistrationStore
    store = Mock(wraps=MemoryRegistrationStore())
    for name in ("WATCH_FILE", "TOKENS_FILE", "AIS_BASELINE_FILE", "AIS_SHIP_STATE_FILE"):
        monkeypatch.setattr(server, name, tmp_path / name)
    monkeypatch.setattr(server, "init_firebase", lambda: None)
    monkeypatch.setattr(server, "ensure_auto_checker_running", lambda: None)
    monkeypatch.setattr(server, "SERVER_API_KEY", HEADERS["X-API-Key"])
    monkeypatch.setattr(server, "registration_cache", DeviceRegistry(lambda: store))
    return server.app.test_client(), store


def post(client, url, token="device1", **kwargs):
    return client.post(url, json={"token": token, **kwargs}, headers=HEADERS)


def test_registered_devices_settings_mute_and_removal_write_through(registry):
    client, store = registry
    assert post(client, "/register-token", version="332").status_code == 200
    assert store.load_tokens()[0]["version"] == "332"
    assert post(client, "/register-watch", ships=["MERCURY", "STAR"]).status_code == 200
    assert post(client, "/my-watch", token="device2", ships=["STAR"]).status_code == 200
    assert post(client, "/set-ship-notification", shipName="STAR", enabled=False).status_code == 200
    assert post(client, "/v2/pilot-alert-settings", **POLICY).status_code == 200
    saved = store.load_watch()
    assert saved["device1"]["notificationOffShips"] == ["STAR"]
    assert saved["device1"]["pilotAlertSettings"] == POLICY
    assert saved["device2"]["ships"] == ["STAR"]
    assert post(client, "/unregister-watch", ships=["MERCURY"]).status_code == 200
    assert store.load_watch()["device1"]["notificationOffShips"] == []
    assert post(client, "/unregister-watch", ships=[]).status_code == 200
    assert set(store.load_watch()) == {"device2"}


def test_repeated_sync_avoids_firestore_reads_and_writes(registry):
    client, store = registry
    for _ in range(5):
        for device in ("a", "b", "c"):
            assert post(client, "/register-token", device, version="332").status_code == 200
            assert post(client, "/register-watch", device, ships=["SUN 3"]).status_code == 200
            assert post(client, "/v2/pilot-alert-settings", device, **POLICY).status_code == 200
            assert post(client, "/watch-status", device).json["myWatchCount"] == 1
    assert store.load_watch.call_count == store.load_tokens.call_count == 1
    assert store.save_watch.call_count == 6
    assert store.save_token.call_count == 3


def test_three_devices_seven_ships_1440_stable_polls_do_not_repeat_storage_io(registry, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from device_registry import DeviceRegistry
    from pilot_alerts_v2 import PilotAlertTracker
    client, store = registry
    monkeypatch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
    send = Mock()
    monkeypatch.setattr(server, "send_fcm_to_tokens", send)
    for n in range(3):
        token = f"phone-{n}"
        assert post(client, "/register-token", token, version="332").status_code == 200
        assert post(client, "/register-watch", token, ships=["SUN", f"A{n}", f"B{n}"]).status_code == 200
        assert post(client, "/v2/pilot-alert-settings", token, **POLICY).status_code == 200
    start = datetime(2026, 12, 21, tzinfo=UTC)
    row = {"shipName": "SUN", "status": "PROCESSING", "time": "16:00", "dayLabel": "2026-12-22"}
    server.record_pilot_alert_changes([row], start.isoformat())
    assert (store.save_watch.call_count, store.save_token.call_count, store.save_pilot.call_count) == (6, 3, 1)
    store.reset_mock()
    monkeypatch.setattr(server, "registration_cache", DeviceRegistry(lambda: store))
    monkeypatch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
    for minute in range(1, 1441):
        watch = server._watch_snapshot()
        assert len(watch) == len(server._token_snapshot()) == 3
        assert len({ship for record in watch.values() for ship in record["ships"]}) == 7
        server.record_pilot_alert_changes([row], (start + timedelta(minutes=minute)).isoformat())
    assert (store.load_watch.call_count, store.load_tokens.call_count, store.load_pilot.call_count) == (1, 1, 1)
    assert not store.save_watch.called and not store.save_token.called and not store.save_pilot.called
    send.assert_not_called()


def test_read_or_write_failure_never_claims_success_or_replaces_data(registry):
    client, store = registry
    store.load_watch.side_effect = RuntimeError("private storage detail")
    failed = post(client, "/register-watch", ships=["SEA"])
    assert failed.status_code == 503
    assert b"private" not in failed.data
    store.save_watch.assert_not_called()
    store.load_watch.side_effect = None
    assert post(client, "/register-watch", ships=["SEA"]).status_code == 200
    store.save_watch.side_effect = TimeoutError()
    assert post(client, "/unregister-watch", ships=[]).status_code == 503
    assert post(client, "/watch-status").json["ships"] == ["SEA"]
    store.save_watch.side_effect = None
    assert post(client, "/unregister-watch", ships=[]).status_code == 200
    assert store.load_watch() == {}


def test_fresh_server_restores_even_without_a_single_registration_request(registry, tmp_path, monkeypatch):
    from device_registry import DeviceRegistry
    client, store = registry
    post(client, "/register-watch", ships=["SEA", "PORT"], notificationOffShips=["PORT"])
    post(client, "/register-token", version="332")
    post(client, "/v2/pilot-alert-settings", **POLICY)
    monkeypatch.setattr(server, "registration_cache", DeviceRegistry(lambda: store))
    monkeypatch.setattr(server, "WATCH_FILE", tmp_path / "empty-watch")
    monkeypatch.setattr(server, "TOKENS_FILE", tmp_path / "empty-tokens")
    health = server.build_server_health_payload()
    assert (health["watchDeviceCount"], health["totalWatchShips"], health["tokenCount"]) == (1, 2, 1)
    assert server.tokens_for_ship("SEA") == ["device1"]
    assert not server.tokens_for_ship("PORT")
    assert server._watch_snapshot()["device1"]["pilotAlertSettings"] == POLICY
    assert server.registration_cache.restored_ships == {"SEA", "PORT"}
    assert store.load_watch.call_count == 2
    assert not server.WATCH_FILE.exists()


def test_first_pilot_change_during_restart_is_sent_once_and_only_to_existing_watchers(registry, monkeypatch, tmp_path):
    from device_registry import DeviceRegistry
    from pilot_alerts_v2 import PilotAlertTracker
    client, store = registry
    delivery = Mock(return_value={"success": 1})
    monkeypatch.setattr(server, "send_fcm_to_tokens", delivery)
    monkeypatch.setattr(server, "EVENT_FILE", tmp_path / "history")
    monkeypatch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
    post(client, "/register-watch", ships=["SEA"])
    post(client, "/v2/pilot-alert-settings", **POLICY)
    row = {"shipName": "SEA", "status": "PROCESSING", "time": "16:00", "dayLabel": "오늘"}
    server.record_pilot_alert_changes([row], "2026-12-21T13:00:00+09:00")
    delivery.assert_not_called()
    post(client, "/register-watch", token="new", ships=["SEA"])
    post(client, "/v2/pilot-alert-settings", token="new", **POLICY)
    for minute in (1, 2):
        monkeypatch.setattr(server, "registration_cache", DeviceRegistry(lambda: store))
        monkeypatch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
        server.record_pilot_alert_changes([{**row, "status": "P.O.B"}], f"2026-12-21T13:0{minute}:00+09:00")
    delivery.assert_called_once()
    assert delivery.call_args.args[0] == ["device1"]


def test_only_accepted_pilot_push_appears_in_the_receiving_devices_history(registry, monkeypatch, tmp_path):
    from pilot_alerts_v2 import PilotAlertTracker
    client, store = registry
    delivery = Mock(side_effect=lambda tokens, *_: {"success": int("ok" in tokens)})
    monkeypatch.setattr(server, "send_fcm_to_tokens", delivery)
    monkeypatch.setattr(server, "EVENT_FILE", tmp_path / "history")
    monkeypatch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
    for token in ("ok", "bad"):
        post(client, "/register-watch", token, ships=["SEA"])
        post(client, "/v2/pilot-alert-settings", token, **POLICY)
    for minute, status in enumerate(("PROCESSING", "P.O.B", "P.O.B", "P.O.B")):
        row = {"shipName": "SEA", "status": status, "time": "16:00", "dayLabel": "오늘"}
        server.record_pilot_alert_changes([row], f"2026-12-21T13:0{minute}:00+09:00")
    for token, expected in (("ok", 1), ("bad", 0)):
        res = client.get("/alert-history", headers={**HEADERS, "X-Device-Token": token})
        assert res.json["historyCount"] == expected
    assert store.save_pilot.call_count == 2
    assert delivery.call_count == 2
