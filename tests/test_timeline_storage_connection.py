from datetime import UTC, datetime, timedelta
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
from firebase_admin import firestore

from motion_judgment import EventKind, MotionEvent
from ship_timeline import FirestoreTimelineStore, ShipTimeline


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_CHECK_ENABLED", "false")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app_file = Path(__file__).resolve().parents[1] / "app.py"
    spec = spec_from_file_location("_test_timeline_server_app", app_file)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_timeline_server_uses_its_own_settings_when_app_is_already_loaded(monkeypatch, tmp_path, request):
    other_data_dir = tmp_path / "first-import"
    monkeypatch.setenv("AUTO_CHECK_ENABLED", "false")
    monkeypatch.setenv("DATA_DIR", str(other_data_dir))
    shared = import_module("app")
    monkeypatch.setattr(shared, "DATA_DIR", other_data_dir)
    monkeypatch.setattr(shared, "WATCH_FILE", other_data_dir / "watchlist.json")
    monkeypatch.setattr(shared, "AUTO_CHECK_ENABLED", True)

    timeline_server = request.getfixturevalue("server")

    assert timeline_server.DATA_DIR == tmp_path
    assert timeline_server.WATCH_FILE.parent == tmp_path
    assert timeline_server.AUTO_CHECK_ENABLED is False


def test_timeline_connects_directly_using_the_existing_firebase_app(server, monkeypatch):
    app = object()
    get_app = Mock(return_value=app)
    database = Mock()
    client = Mock(return_value=database)
    motion_connection = Mock(side_effect=AssertionError("Timeline should not use the motion store"))
    monkeypatch.setattr(server, "firebase_ready", True)
    monkeypatch.setattr(server.firebase_admin, "get_app", get_app)
    monkeypatch.setattr(firestore, "client", client)
    monkeypatch.setattr(server, "_connect_motion_storage", motion_connection)

    store = server._connect_timeline_storage()

    assert isinstance(store, FirestoreTimelineStore)
    get_app.assert_called_once_with()
    client.assert_called_once_with(app=app)
    motion_connection.assert_not_called()
    store.save("SAMPLE", "Sample", [])
    database.collection.assert_called_once_with("ship_timeline_v1")


def test_timeline_waits_for_a_ready_firebase_app(server, monkeypatch):
    get_app = Mock(side_effect=ValueError("Default app unavailable"))
    client = Mock()
    monkeypatch.setattr(server.firebase_admin, "get_app", get_app)
    monkeypatch.setattr(firestore, "client", client)
    monkeypatch.setattr(server, "firebase_ready", False)

    assert server._connect_timeline_storage() is None
    get_app.assert_not_called()

    monkeypatch.setattr(server, "firebase_ready", True)
    assert server._connect_timeline_storage() is None
    get_app.assert_called_once_with()
    client.assert_not_called()


def test_timeline_keeps_and_retries_updates_when_the_firestore_client_is_unavailable(server, monkeypatch):
    app = object()
    database = Mock()
    document = database.collection.return_value.document.return_value
    document.get.return_value.exists = False
    client = Mock(side_effect=[RuntimeError("Temporary connection failure"), database])
    monkeypatch.setattr(server, "firebase_ready", True)
    monkeypatch.setattr(server.firebase_admin, "get_app", Mock(return_value=app))
    monkeypatch.setattr(firestore, "client", client)
    timeline = ShipTimeline(connect=server._connect_timeline_storage)
    now = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    event = MotionEvent(EventKind.DEPARTURE, now, "울산본항 4부두")

    timeline.record_motion("SAMPLE", [event], now)
    timeline.flush(now)
    assert [entry.kind for entry in timeline.items_for("SAMPLE", now)] == ["departure"]
    client.assert_called_once_with(app=app)
    document.set.assert_not_called()

    timeline.flush(now + timedelta(minutes=5))

    assert client.call_count == 2
    document.set.assert_called_once()
    assert document.set.call_args.args[0]["items"][0]["kind"] == "departure"
