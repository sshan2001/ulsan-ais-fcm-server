"""Exercise background alerts with fresh processes and no returning app calls."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
import importlib
from math import degrees
import os
import tempfile
from unittest.mock import Mock, patch

import pytest

from device_registry import DeviceRegistry
from motion_judgment import EventKind, MotionPhase
from motion_storage import MemoryMotionStore, MotionPersistence
from pilot_alerts_v2 import PilotAlertTracker
from registration_storage import MemoryRegistrationStore
from ship_timeline import MemoryTimelineStore, ShipTimeline


with tempfile.TemporaryDirectory() as import_dir, patch.dict(
    os.environ, DATA_DIR=import_dir, AUTO_CHECK_ENABLED="false",
):
    server = importlib.import_module("app")


SHIP = "RESTART STAR"
MMSI = "900000122"
PHONE = "restart-enabled"
MUTED_PHONE = "restart-ship-muted"
STATUS_MUTED_PHONE = "restart-status-muted"
PILOT_DISABLED_PHONE = "restart-pilot-disabled"
HEADERS = {"X-API-Key": "local-restart-test-key"}
KST = timezone(timedelta(hours=9))
BERTH = 35.531730, 129.373200
START = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=30)


def ais_report(minute, distance_m=0, speed=0.0):
    return {
        "aisVsslNm": SHIP,
        "aisMmsi": MMSI,
        "updtTm": (START + timedelta(minutes=minute)).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S"),
        "lat": BERTH[0] + degrees(distance_m / 6_371_000),
        "lot": BERTH[1],
        "sog": speed,
    }


def forecast(status="PROCESSING", clock="09:15"):
    return {
        "shipName": SHIP, "dayLabel": "오늘", "time": clock, "status": status,
        "from": "P/S", "to": "SOILA2", "callSign": "", "loa": "", "remarks": "",
    }


class RestartedProcess:
    def __init__(self, clock, fetch_ais, fetch_pilot, send):
        self.clock = clock
        self.fetch_ais = fetch_ais
        self.fetch_pilot = fetch_pilot
        self.send = send

    def collect(self, minute, distance_m=0, speed=0.0, *, pilots=()):
        self.clock[0] = START + timedelta(minutes=minute)
        self.fetch_ais.return_value = [ais_report(minute, distance_m, speed)]
        self.fetch_pilot.return_value = list(pilots)
        # Advance a whole virtual provider poll; never invoke an app endpoint.
        server._next_v2_pilot_poll = 0
        result = server.run_v2_auto_cycle()
        assert result["ok"]
        return result

    def delivered(self):
        return [
            (call.args[0], call.args[3]["eventType"].split(":")[0])
            for call in self.send.call_args_list
        ]

    def history(self, token):
        entries = server.read_json(server.EVENT_FILE, [])
        visible = server.visible_history_for_device(entries, token)
        assert all("recipientTokens" not in entry for entry in visible)
        return visible


@pytest.fixture
def fresh_process(tmp_path, monkeypatch):
    registrations = MemoryRegistrationStore()
    motion = MemoryMotionStore()

    @contextmanager
    def boot(label):
        data = tmp_path / label
        data.mkdir()
        clock = [START]

        class ProcessClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

        with monkeypatch.context() as process_patch:
            for name in (
                "WATCH_FILE", "TOKENS_FILE", "EVENT_FILE", "AIS_ALERT_FILE",
                "AIS_SHIP_STATE_FILE", "AIS_BASELINE_FILE", "SERVER_HEALTH_FILE", "PORTMIS_FILE",
            ):
                process_patch.setattr(server, name, data / f"{name}.json")
            process_patch.setattr(server, "AUTO_CHECK_ENABLED", False)
            process_patch.setattr(server, "SERVER_API_KEY", HEADERS["X-API-Key"])
            process_patch.setattr(server, "AIS_MOTION_MODE", "active")
            process_patch.setattr(server, "firebase_ready", True)
            process_patch.setattr(server, "datetime", ProcessClock)
            process_patch.setattr(server, "registration_cache", DeviceRegistry(lambda: registrations))
            process_patch.setattr(server, "motion_persistence", MotionPersistence(motion))
            process_patch.setattr(server, "motion_tracker", server.MotionTracker())
            process_patch.setattr(server, "pilot_alert_tracker", PilotAlertTracker())
            process_patch.setattr(server, "berthing_learner", server.BerthingLearner())
            process_patch.setattr(server, "ship_timeline", ShipTimeline(MemoryTimelineStore()))
            process_patch.setattr(server, "v2_ais_cache", server.V2FeedCache())
            process_patch.setattr(server, "v2_pilot_cache", server.V2FeedCache())
            process_patch.setattr(server, "_next_v2_pilot_poll", 0)
            for name in ("init_firebase", "ensure_auto_checker_running", "update_health_from_check_result"):
                process_patch.setattr(server, name, Mock())
            fetch_ais, fetch_pilot = Mock(), Mock()
            send = Mock(return_value={"ok": True, "success": 1, "errors": []})
            process_patch.setattr(server, "fetch_upa_ais_list", fetch_ais)
            process_patch.setattr(server, "fetch_pilot_forecast_rows", fetch_pilot)
            process_patch.setattr(server, "send_fcm_to_tokens", send)
            assert not list(data.iterdir())
            yield RestartedProcess(clock, fetch_ais, fetch_pilot, send)

    return boot, registrations, motion


def test_move_from_m1_to_m2_keeps_separate_filters_after_restart(fresh_process):
    boot, _, _ = fresh_process
    def observe(process, minute, lat, speed):
        process.clock[0] = START + timedelta(minutes=minute)
        process.fetch_ais.return_value = [{**ais_report(minute, speed=speed), "lat": lat, "lot": 129.398}]
        process.fetch_pilot.return_value = []
        assert server.run_v2_auto_cycle()["ok"]

    with boot("anchor") as process:
        client = server.app.test_client()
        for phone, exclude in ((PHONE, "anchorage_completed"), (MUTED_PHONE, "anchorage_move")):
            flags = {"enabled": True, "quietNight": False, "vibration": True, "sound": True,
                     "channelVersion": 1, "disabledAisEvents": [exclude, "departure_detected"]}
            assert client.post("/register-watch", headers=HEADERS, json={
                "token": phone, "ships": [SHIP], "notificationSettings": flags,
            }).status_code == 200
        for minute, lat, speed in [(0, 35.498, 0), (1, 35.498, 0), (2, 35.4954, 2), (3, 35.4948, 2)]:
            observe(process, minute, lat, speed)
        assert not process.delivered()
    with boot("second-anchor") as process:
        for minute in (4, 5, 6):
            observe(process, minute, 35.494, 0)
        assert process.delivered() == [([PHONE], "anchorage_move")]
        assert "M1" in process.send.call_args.args[1] and "M2" in process.send.call_args.args[1]


@pytest.mark.parametrize("disable", ["all", "departure_detected"])
def test_device_policy_filters_real_ais_transition_without_replaying_it(fresh_process, disable):
    boot, registrations, _ = fresh_process
    with boot("register") as process:
        client = server.app.test_client()
        for phone in (PHONE, MUTED_PHONE):
            flags = {"enabled": disable != "all" or phone == PHONE, "quietNight": False,
                     "vibration": True, "sound": True, "channelVersion": 1,
                     "disabledAisEvents": [disable] if phone != PHONE and disable != "all" else []}
            response = client.post("/register-watch", headers=HEADERS, json={
                "token": phone, "ships": [SHIP], "notificationSettings": flags,
            })
            assert response.status_code == 200
        process.collect(0)
        process.collect(1)
    with boot("outward") as process:
        for minute, distance in ((2, 22), (3, 33), (4, 46), (5, 58)):
            result = process.collect(minute, distance, 0.4)
            assert result["errors"] == []
        assert process.delivered() == [([PHONE], "departure_detected")]
        assert len(process.history(PHONE)) == 1
        assert not process.history(MUTED_PHONE)
    with boot("same-trip") as process:
        process.collect(5, 58, 0.4)
        process.collect(6, 70, 0.4)
        assert process.delivered() == []


def register_missing_watch(name):
    client = server.app.test_client()
    for phone in (PHONE, MUTED_PHONE, "legacy"):
        body = {"token": phone, "ships": [name]}
        if phone != "legacy":
            body["notificationSettings"] = {
                "enabled": True, "sound": False, "vibration": True, "quietNight": False,
                "missingAlerts": True, "channelVersion": 1, "disabledAisEvents": [],
            }
        if phone == MUTED_PHONE:
            body["notificationOffShips"] = [name]
        assert client.post("/register-watch", headers=HEADERS, json=body).status_code == 200


def test_due_missing_ship_once_even_after_restarting(fresh_process):
    boot, _, _ = fresh_process
    due = (START + timedelta(minutes=1)).astimezone(KST)
    row = {**forecast(clock=due.strftime("%H:%M")), "dayLabel": due.date().isoformat(), "shipName": "DUE STAR"}
    with boot("subscribe"):
        register_missing_watch("DUE STAR")
    with boot("no-ais") as process:
        process.collect(1, pilots=[row])
        process.collect(2, pilots=[row])
        assert process.delivered() == [([PHONE], "scheduled_missing_ais")]
        assert len(process.history(PHONE)) == 1
        assert not process.history(MUTED_PHONE)
    with boot("no-ais-restarted") as process:
        process.collect(3, pilots=[row])
        assert process.delivered() == []


def test_no_signal_clock_survives_restart_midway(fresh_process):
    boot, _, _ = fresh_process
    def absent(process, minute):
        process.clock[0] = START + timedelta(minutes=minute)
        process.fetch_ais.return_value = [{**ais_report(minute), "aisVsslNm": "OTHER", "aisMmsi": "900000223"}]
        process.fetch_pilot.return_value = []
        assert server.run_v2_auto_cycle()["ok"]
    with boot("subscribe") as process:
        register_missing_watch(SHIP)
        process.collect(0)
        process.collect(1)
        absent(process, 2)
        assert not process.delivered()
    with boot("12h-gap") as process:
        absent(process, 722)
        absent(process, 1441)
        assert not process.delivered()
        absent(process, 1442)
        assert process.delivered() == [([PHONE], "long_no_signal")]
    with boot("already-sent") as process:
        absent(process, 1443)
        assert not process.delivered()


def test_gunicorn_starts_single_background_loop_before_first_request(monkeypatch):
    import runpy
    from pathlib import Path
    monkeypatch.setattr(server, "AUTO_CHECK_ENABLED", True)
    monkeypatch.setattr(server, "auto_checker_started", False)
    monkeypatch.setattr(server, "auto_checker_pid", 0)
    monkeypatch.setattr(server, "auto_checker_thread", None)
    config = runpy.run_path(str(Path(server.__file__).with_name("gunicorn.conf.py")))
    assert config.get("workers") == 1
    hook = config["post_worker_init"]
    with patch.object(server.threading, "Thread") as thread:
        hook(None)
        server.ensure_auto_checker_running()
        thread.assert_called_once_with(target=server.auto_checker_loop, daemon=True)
        thread.return_value.start.assert_called_once()


def test_disabled_missing_notifications_skip_schedule_lookup(fresh_process):
    boot, _, _ = fresh_process
    with boot("disabled") as process:
        register_missing_watch("DUE STAR")
        flags = {"enabled": True, "quietNight": False, "vibration": True, "sound": False,
                 "missingAlerts": True, "disabledAisEvents": ["long_no_signal", "scheduled_missing_ais"]}
        assert server.app.test_client().post("/register-watch", headers=HEADERS, json={
            "token": PHONE, "ships": ["DUE STAR"], "notificationSettings": flags,
        }).status_code == 200
        with patch.object(server, "portmis_filtered_items", return_value={"items": []}) as portmis:
            process.collect(1)
            portmis.assert_not_called()
        assert not process.delivered()


def test_migrated_watches_alone_receive_one_departure_without_separate_token_list(fresh_process):
    boot, registrations, _ = fresh_process
    # Older installations stored a push address in the watch list only.
    registrations.save_watch(PHONE, {"ships": [SHIP], "notificationOffShips": []})
    assert not registrations.load_tokens()
    with boot("docked") as process:
        process.collect(0)
        process.collect(1)
        assert not process.delivered()
    with boot("departing") as process:
        for minute, distance in ((2, 22), (3, 34), (4, 46)):
            process.collect(minute, distance, 0.4)
        assert process.delivered() == [([PHONE], "departure_detected")]


def register_first_process_devices(*, pilot=False):
    """Called only before a restart, exactly as a user setting up the app."""
    client = server.app.test_client()
    phones = [PHONE, MUTED_PHONE]
    if pilot:
        phones += [STATUS_MUTED_PHONE, PILOT_DISABLED_PHONE]
    for token in phones:
        response = client.post("/register-token", headers=HEADERS, json={"token": token, "version": "test"})
        assert response.status_code == 200
        response = client.post("/register-watch", headers=HEADERS, json={"token": token, "ships": [SHIP]})
        assert response.status_code == 200
        if pilot:
            response = client.post("/v2/pilot-alert-settings", headers=HEADERS, json={
                "token": token, "enabled": token != PILOT_DISABLED_PHONE, "notifyNew": True,
                "disabledStatuses": ["pob"] if token == STATUS_MUTED_PHONE else [],
            })
            assert response.status_code == 200
    response = client.post("/set-ship-notification", headers=HEADERS, json={
        "token": MUTED_PHONE, "shipName": SHIP, "enabled": False,
    })
    assert response.status_code == 200


def test_auto_ais_restores_settings_and_sends_one_slow_departure_without_app_reopening(fresh_process):
    boot, registrations, motion = fresh_process
    with boot("initial") as process:
        register_first_process_devices()
        process.collect(0)
        process.collect(1)
        assert process.delivered() == []
        assert motion.load_states()[0].state.phase is MotionPhase.BERTHED
    assert registrations.load_watch().get(MUTED_PHONE, {}).get("notificationOffShips") == [SHIP]

    with boot("restarted") as process:
        # The identical provider fix after startup is quiet, without register-watch/my-watch.
        process.collect(1)
        assert process.delivered() == []
        for minute, metres, speed in ((2, 22, 0.3), (2.5, 29, 0.4), (3, 37, 0.5)):
            process.collect(minute, metres, speed)
        assert process.delivered() == [([PHONE], "departure_detected")]
        assert len(process.history(PHONE)) == 1
        assert process.history(MUTED_PHONE) == []
        process.collect(3, 37, 0.5)
        process.collect(4, 55, 0.5)
        assert process.delivered() == [([PHONE], "departure_detected")]
    stored = motion.load_states()[0]
    assert stored.state.phase is MotionPhase.DEPARTING
    assert sum(row.kind is EventKind.DEPARTURE and row.delivery == "sent" for row in stored.transitions) == 1

    with boot("restarted_again") as process:
        for minute, metres in ((3, 37), (4, 55), (5, 70)):
            process.collect(minute, metres, 0.5)
        assert process.delivered() == []
        assert process.history(PHONE) == process.history(MUTED_PHONE) == []
    assert registrations.load_watch()[MUTED_PHONE]["notificationOffShips"] == [SHIP]


def test_auto_pilot_restores_device_policy_and_deduplicates_across_three_processes(fresh_process):
    boot, registrations, _motion = fresh_process
    with boot("initial") as process:
        register_first_process_devices(pilot=True)
        process.collect(0, pilots=[forecast()])
        assert process.delivered() == []

    with boot("restarted") as process:
        process.collect(1, pilots=[forecast()])
        assert process.delivered() == []
        process.collect(2, pilots=[forecast("P.O.B")])
        assert process.delivered() == [([PHONE], "pilot_forecast_changed")]
        process.collect(3, pilots=[forecast("POB", "9:15")])
        assert process.delivered() == [([PHONE], "pilot_forecast_changed")]
        assert len(process.history(PHONE)) == 1
        for token in (MUTED_PHONE, STATUS_MUTED_PHONE, PILOT_DISABLED_PHONE):
            assert process.history(token) == []

    with boot("restarted_again") as process:
        process.collect(4, pilots=[forecast("P.O.B")])
        assert process.delivered() == []
        # A real later time change is still eligible after deduplication.
        process.collect(5, pilots=[forecast("P.O.B", "09:16")])
        assert process.delivered() == [([PHONE], "pilot_forecast_changed")]
        assert len(process.history(PHONE)) == 1
        for token in (MUTED_PHONE, STATUS_MUTED_PHONE, PILOT_DISABLED_PHONE):
            assert process.history(token) == []
    assert registrations.load_watch()[MUTED_PHONE]["notificationOffShips"] == [SHIP]
    assert registrations.load_watch()[STATUS_MUTED_PHONE]["pilotAlertSettings"]["disabledStatuses"] == ["pob"]
    assert registrations.load_watch()[PILOT_DISABLED_PHONE]["pilotAlertSettings"]["enabled"] is False


def test_registered_ship_without_saved_motion_starts_quietly_after_restart(fresh_process):
    boot, _registrations, motion = fresh_process
    with boot("registration_only"):
        register_first_process_devices()
        assert motion.load_states() == []

    with boot("first_background_collection") as process:
        # The app never returned after registration, and the server has no AIS baseline file.
        for minute in (0, 1, 2):
            result = process.collect(minute)
            assert result["eventCount"] == 0
        assert process.delivered() == []
        assert process.history(PHONE) == process.history(MUTED_PHONE) == []
        assert [entry.state.phase for entry in motion.load_states()] == [MotionPhase.BERTHED]
