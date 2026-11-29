import importlib
import json
import os
import tempfile
from unittest.mock import patch

import pytest


with tempfile.TemporaryDirectory() as data_dir, patch.dict(
    os.environ, {"AUTO_CHECK_ENABLED": "false", "DATA_DIR": data_dir}
):
    service = importlib.import_module("app")


API_HEADERS = {"X-API-Key": "history-test-key"}
EVENT_TIME = "2026-11-29T03:00:00+00:00"
SENT_AT = "2026-11-29T03:01:00+00:00"


def _ais_entry(kind, ship, code, recipients=None):
    event = {"shipName": ship, "eventType": code, "eventTime": EVENT_TIME, "sentAt": SENT_AT}
    entry = {
        "type": kind,
        "events": [{**event, "success": 1}],
        "sentShips": [event],
        "time": SENT_AT,
    }
    if recipients is not None:
        entry["recipientTokens"] = recipients
    return entry


@pytest.fixture
def history_client(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "SERVER_API_KEY", API_HEADERS["X-API-Key"])
    monkeypatch.setattr(service, "EVENT_FILE", tmp_path / "events.json")
    monkeypatch.setattr(service, "AIS_ALERT_FILE", tmp_path / "alert-state.json")
    monkeypatch.setattr(service, "init_firebase", lambda: None)
    monkeypatch.setattr(service, "ensure_auto_checker_running", lambda: None)
    automated = _ais_entry("check_ais_state_change", "ALPHA", "departure_detected", ["mock-phone-a"])
    manual = _ais_entry("check_ais_once_state_change", "BRAVO", "berth_completed:P1", ["mock-phone-b"])
    legacy = _ais_entry("check_ais_state_change", "LEGACY", "anchorage_completed:E1")
    pilot = {
        "type": "pilot_forecast_changed",
        "shipName": "PILOT",
        "recipientTokens": ["mock-phone-a"],
        "time": SENT_AT,
    }
    automated["events"][0]["observation"] = {
        "lat": 35.5,
        "recipientTokens": ["mock-phone-a"],
    }
    service.write_json(service.EVENT_FILE, [automated, manual, legacy, pilot])
    return service.app.test_client()


def _ship_names(response):
    return [
        entry["events"][0]["shipName"] if "events" in entry else entry["shipName"]
        for entry in response.json["recentHistory"]
    ]


@pytest.mark.parametrize(
    ("token", "names"),
    [
        ("mock-phone-a", ["ALPHA", "LEGACY", "PILOT"]),
        ("mock-phone-b", ["BRAVO", "LEGACY"]),
        ("mock-muted-phone", ["LEGACY"]),
    ],
)
def test_device_history_only_includes_new_ais_events_sent_to_that_device(history_client, token, names):
    response = history_client.get("/alert-history", headers={**API_HEADERS, "X-Device-Token": token})
    assert response.status_code == 200
    assert _ship_names(response) == names
    assert response.json["historyCount"] == len(names)


def test_legacy_history_keeps_ais_records_and_their_existing_response_shape(history_client):
    response = history_client.get("/alert-history", headers=API_HEADERS)
    assert response.status_code == 200
    assert _ship_names(response) == ["ALPHA", "BRAVO", "LEGACY"]
    assert set(response.json) == {
        "ok", "historyCount", "recentHistory", "cooldownCount", "cooldownState", "cooldownMinutes", "time",
    }
    entry = response.json["recentHistory"][0]
    assert entry["events"][0]["eventTime"] == EVENT_TIME
    assert entry["sentShips"][0]["sentAt"] == SENT_AT


@pytest.mark.parametrize("token", ["mock-phone-a", ""])
def test_history_redacts_recipient_metadata_even_inside_events(history_client, token):
    response = history_client.get("/alert-history", headers={**API_HEADERS, "X-Device-Token": token})
    public_data = json.dumps(response.json)
    assert "recipientTokens" not in public_data
    assert "mock-phone-a" not in public_data
    assert "mock-phone-b" not in public_data
    observation = response.json["recentHistory"][0]["events"][0]["observation"]
    assert observation == {"lat": 35.5}
    assert service.read_json(service.EVENT_FILE, [])[0]["recipientTokens"] == ["mock-phone-a"]
