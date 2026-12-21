from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
import importlib
from math import degrees
import os
import tempfile
from unittest.mock import patch

import pytest

from motion_judgment import EventKind, MotionPhase


with tempfile.TemporaryDirectory() as data_dir, patch.dict(
    os.environ, {"AUTO_CHECK_ENABLED": "false", "DATA_DIR": data_dir},
):
    server = importlib.import_module("app")


SHIP = "SAMPLE STAR"
MMSI = "900000103"
PHONE = "sample-phone"
HEADERS = {"X-API-Key": "local-recovery-test-key", "X-Device-Token": PHONE}
BERTH = 35.531730, 129.373200
ANCHORAGE = 35.498, 129.399
KST = timezone(timedelta(hours=9))
FIRST_REPORT = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=30)


def report(minute, distance_m=0, speed=0.0, *, location=BERTH):
    lat, lon = location
    return {
        "aisVsslNm": SHIP,
        "aisMmsi": MMSI,
        "updtTm": (FIRST_REPORT + timedelta(minutes=minute)).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S"),
        "lat": lat + degrees(distance_m / 6_371_000),
        "lot": lon,
        "sog": speed,
    }


class LocalProcess:
    def __init__(self, client, fetch, send):
        self.client = client
        self.fetch = fetch
        self.send = send

    def collect(self, row, *, manual=False):
        self.fetch.return_value = [row]
        if not manual:
            return server.run_v2_auto_cycle()
        response = self.client.post("/check-ais-once", headers=HEADERS, json={"force": True})
        assert response.status_code == 200
        return response.json

    def history(self):
        response = self.client.get("/alert-history", headers=HEADERS)
        assert response.status_code == 200
        return response.json["recentHistory"]

    def sent_types(self):
        return [call.args[3]["eventType"].split(":")[0] for call in self.send.call_args_list]


@pytest.fixture
def store():
    from motion_storage import MemoryMotionStore

    class SampleStore(MemoryMotionStore):
        def __init__(self):
            super().__init__()
            self.writes = []
            self.reads = 0
            self.fail_writes = False
            self.fail_reads = False
            self.fail_confirming_delivery = False

        def load_states(self):
            self.reads += 1
            if self.fail_reads:
                raise PermissionError("synthetic Firestore read failure")
            return super().load_states()

        def save_state(self, record):
            self.writes.append(record)
            if self.fail_writes:
                raise RuntimeError("synthetic Firestore quota exhausted")
            if self.fail_confirming_delivery and any(row.delivery == "sent" for row in record.transitions):
                raise RuntimeError("synthetic Firestore delivery receipt write failure")
            return super().save_state(record)

    return SampleStore()


@contextmanager
def local_process(data, store):
    from app import MotionTracker
    from motion_storage import MotionPersistence

    data.mkdir()
    with (
        patch.multiple(
            server,
            AUTO_CHECK_ENABLED=False,
            SERVER_API_KEY=HEADERS["X-API-Key"],
            WATCH_FILE=data / "watch.json",
            EVENT_FILE=data / "history.json",
            AIS_ALERT_FILE=data / "ais-alert.json",
            AIS_SHIP_STATE_FILE=data / "ais-state.json",
            AIS_BASELINE_FILE=data / "ais-baseline.json",
            SERVER_HEALTH_FILE=data / "server-health.json",
            AIS_MOTION_MODE="active",
            firebase_ready=True,
            v2_ais_cache=server.V2FeedCache(),
            v2_pilot_cache=server.V2FeedCache(),
            motion_tracker=MotionTracker(),
            motion_persistence=MotionPersistence(store),
        ),
        patch.object(server, "init_firebase"),
        patch.object(server, "ensure_auto_checker_running"),
        patch.object(server, "update_health_from_check_result"),
        patch.object(server, "collect_v2_pilot_if_due"),
        patch.object(server, "fetch_upa_ais_list") as fetch,
        patch.object(server, "send_fcm_to_tokens", return_value={"ok": True, "success": 1, "errors": []}) as send,
    ):
        client = server.app.test_client()
        response = client.post("/register-watch", headers=HEADERS, json={"token": PHONE, "ships": [SHIP]})
        assert response.status_code == 200
        yield LocalProcess(client, fetch, send)


def test_realistic_slow_buoy_departure_not_replayed_after_two_restarts(tmp_path, store):
    from mooring import BY_LABEL
    center = BY_LABEL["S.OIL_B#1 부이"].center

    def outward(minute):
        # One new fix per minute, 0.4 knots = 12.35 metres per minute.
        return report(minute, 390 + (minute - 2) * 0.4 * 1852 / 60, 0.4, location=center)

    with local_process(tmp_path / "moored", store) as process:
        process.collect(report(0, 390, location=center))
        process.collect(report(1, 390, location=center))
        process.collect({**report(2, 390, location=center), "aisVsslLen": 370})
        assert process.sent_types() == []
        assert store.load_states()[0].state.buoy_radius_m == 470
    with local_process(tmp_path / "moving", store) as process:
        for minute in range(3, 11):
            process.collect(outward(minute))
        assert process.sent_types() == []
        for minute in (11, 11, 10, 12):
            process.collect(outward(minute))
        assert process.sent_types() == ["departure_detected"]
        assert len(process.history()) == 1
    with local_process(tmp_path / "underway", store) as process:
        for minute in (11, 12, 13, 14):
            process.collect(outward(minute))
        assert process.sent_types() == []


def test_sent_departure_is_not_replayed_with_fresh_process_and_local_files(tmp_path, store):
    with local_process(tmp_path / "first", store) as first:
        first.collect(report(0))
        first.collect(report(1))
        first.collect(report(2, 22, 0.3))
        first.collect(report(2.5, 29, 0.4))
        departure = first.collect(report(3, 37, 0.5))
        assert departure["eventCount"] == 1
        assert first.sent_types() == ["departure_detected"]
        assert len(first.history()) == 1

    stored = {row.identity: row for row in store.load_states()}[MMSI]
    assert stored.state.phase is MotionPhase.DEPARTING
    assert any(row.kind is EventKind.DEPARTURE and row.delivery == "sent" for row in stored.transitions)
    assert len(store.writes) == 3  # Confirmed berth, departure reservation, accepted receipt.
    writes = len(store.writes)
    with local_process(tmp_path / "restarted", store) as restarted:
        restarted.collect(report(3, 37, 0.5), manual=True)
        restarted.collect(report(2, 22, 0.3))
        restarted.collect(report(4, 55, 0.5))
        assert server.motion_tracker.states[MMSI].phase is MotionPhase.DEPARTING
        assert restarted.sent_types() == []
        assert restarted.history() == []
        assert len(store.writes) == writes


@pytest.mark.parametrize(
    "location, phase, drift_m",
    [(BERTH, MotionPhase.BERTHED, 8), (ANCHORAGE, MotionPhase.ANCHORED, 110)],
)
def test_restored_stop_retains_reference_without_repeating_alert_or_writes(tmp_path, store, location, phase, drift_m):
    with local_process(tmp_path / "first", store) as first:
        first.collect(report(0, location=location))
        first.collect(report(1, location=location))
        assert server.motion_tracker.states[MMSI].phase is phase
        assert len(store.writes) == 1
        writes = len(store.writes)
        first.collect(report(1, location=location))
        first.collect(report(2, drift_m, location=location))
        assert len(store.writes) == writes

    with local_process(tmp_path / "restarted", store) as restarted:
        restarted.collect(report(3, drift_m, location=location))
        state = server.motion_tracker.states[MMSI]
        assert state.phase is phase
        assert state.reference_position == pytest.approx(location)
        assert restarted.sent_types() == []
        assert len(store.writes) == writes


@pytest.mark.parametrize("fail_reads", [False, True])
def test_remote_failures_leave_live_judgment_and_history_working(tmp_path, store, fail_reads):
    store.fail_reads = fail_reads
    store.fail_writes = True
    with local_process(tmp_path / "failure", store) as process:
        process.collect(report(0))
        process.collect(report(1))
        first_leg = [(2, 22, 0.3), (2.5, 29, 0.4), (3, 37, 0.5), (4, 56, 0.5)]
        second_leg = [(5, 0, 0), (6, 0, 0), (7, 22, 0.3), (7.5, 29, 0.4), (8, 37, 0.5)]
        for minute, distance, speed in first_leg + second_leg:
            assert process.collect(report(minute, distance, speed))["ok"]
        assert process.sent_types() == ["departure_detected", "berth_completed", "departure_detected"]
        assert len(process.history()) == 3
        assert process.collect(report(8, 37, 0.5))["eventCount"] == 0
        assert store.reads >= 1
        assert len(store.writes) == (0 if fail_reads else 1)


def test_uncertain_delivery_after_receipt_write_failure_is_not_resent(tmp_path, store):
    with local_process(tmp_path / "first", store) as first:
        first.collect(report(0))
        first.collect(report(1))
        first.collect(report(2, 22, 0.3))
        first.collect(report(2.5, 29, 0.4))
        store.fail_confirming_delivery = True
        first.collect(report(3, 37, 0.5))
        assert first.sent_types() == ["departure_detected"]
        assert len(first.history()) == 1

    stored = {row.identity: row for row in store.load_states()}[MMSI]
    assert any(row.kind is EventKind.DEPARTURE and row.delivery == "sending" for row in stored.transitions)
    with local_process(tmp_path / "restarted", store) as restarted:
        restarted.collect(report(3, 37, 0.5))
        restarted.collect(report(4, 55, 0.5))
        assert restarted.sent_types() == []


def test_restart_cannot_recover_a_reference_that_was_never_written(tmp_path, store):
    store.fail_writes = True
    with local_process(tmp_path / "first", store) as first:
        first.collect(report(0))
        first.collect(report(1))
        assert server.motion_tracker.states[MMSI].phase is MotionPhase.BERTHED
        assert store.load_states() == []

    store.fail_writes = False
    with local_process(tmp_path / "restarted", store) as restarted:
        restarted.collect(report(2, 22, 0.3))
        assert server.motion_tracker.states[MMSI].phase is MotionPhase.APPROACH
        restarted.collect(report(2.5, 29, 0.4))
        restarted.collect(report(3, 37, 0.5))
        # With no durable berth reference, these slow reports cannot establish a departure.
        assert restarted.sent_types() == []


def test_unrecorded_departure_can_replay_if_store_failed_until_restart(tmp_path, store):
    reports = (report(2, 22, 0.3), report(2.5, 29, 0.4), report(3, 37, 0.5))
    with local_process(tmp_path / "first", store) as first:
        first.collect(report(0))
        first.collect(report(1))
        store.fail_writes = True
        for row in reports:
            first.collect(row)
        assert first.sent_types() == ["departure_detected"]
        assert store.load_states()[0].state.phase is MotionPhase.BERTHED

    store.fail_writes = False
    with local_process(tmp_path / "restarted", store) as restarted:
        # The previous berth survives, but there is no record of the first dispatch.
        for row in reports:
            restarted.collect(row)
        assert restarted.sent_types() == ["departure_detected"]


def test_muted_transition_is_recorded_as_not_sent_and_does_not_replay_on_new_registration(tmp_path, store):
    with local_process(tmp_path / "first", store) as first:
        response = first.client.post("/set-ship-notification", headers=HEADERS, json={
            "token": PHONE, "shipName": SHIP, "enabled": False,
        })
        assert response.status_code == 200
        for minute, distance, speed in ((0, 0, 0), (1, 0, 0), (2, 22, 0.3), (2.5, 29, 0.4), (3, 37, 0.5)):
            first.collect(report(minute, distance, speed))
        assert first.sent_types() == []

    stored = {row.identity: row for row in store.load_states()}[MMSI]
    assert any(row.kind is EventKind.DEPARTURE and row.delivery == "not_sent" for row in stored.transitions)
    with local_process(tmp_path / "restarted", store) as restarted:
        restarted.collect(report(3, 37, 0.5))
        restarted.collect(report(4, 55, 0.5))
        assert restarted.sent_types() == []
