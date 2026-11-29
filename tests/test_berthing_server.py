from datetime import UTC, datetime, timedelta, timezone
from html import escape
import importlib
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from motion_storage import BerthingTrip, MemoryMotionStore, MotionPersistence


with tempfile.TemporaryDirectory() as data_dir, patch.dict(
    os.environ, {"AUTO_CHECK_ENABLED": "false", "DATA_DIR": data_dir},
):
    server = importlib.import_module("app")


KST = timezone(timedelta(hours=9))
START = datetime(2026, 11, 29, 23, 40, tzinfo=KST)
SHIP = "SAMPLE STAR"
HEADERS = {"X-API-Key": "local-berthing-test-key"}
EMPTY_BOARD = "<table><tr><td>조회된 자료가 없습니다.</td></tr></table>"


def board(status, *, destination="P#1", clock="23:55", origin="P/S"):
    cells = [""] * 20
    cells[0], cells[1], cells[3], cells[4] = "1", status, clock, SHIP
    cells[6], cells[8], cells[10], cells[11], cells[19] = "D7TEST", "123.5", origin, destination, "sample"
    return "<table><tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in cells) + "</tr></table>"


def ais_at(instant):
    return {
        "aisVsslNm": SHIP,
        "aisMmsi": "900000103",
        "callSign": "D7TEST",
        "updtTm": instant.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S"),
        "lat": 35.531730,
        "lot": 129.373200,
        "sog": 0.0,
    }


def at(minutes):
    return START + timedelta(minutes=minutes)


class LocalStore(MemoryMotionStore):
    def __init__(self):
        super().__init__()
        self.trip_writes = []
        self.accept_trip_writes = True

    def save_trip(self, trip):
        self.trip_writes.append(trip)
        if not self.accept_trip_writes:
            raise OSError("synthetic Firestore write failure")
        super().save_trip(trip)


@pytest.fixture
def local_server(monkeypatch, tmp_path):
    clock = SimpleNamespace(now=START)

    class LocalDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz) if tz is not None else clock.now.replace(tzinfo=None)

    store = LocalStore()
    for key, value in {
        "AUTO_CHECK_ENABLED": False, "AIS_MOTION_MODE": "active", "SERVER_API_KEY": HEADERS["X-API-Key"],
        "WATCH_FILE": tmp_path / "watch.json", "EVENT_FILE": tmp_path / "history.json",
        "AIS_ALERT_FILE": tmp_path / "ais-alert.json", "AIS_SHIP_STATE_FILE": tmp_path / "ais-state.json",
        "AIS_BASELINE_FILE": tmp_path / "baseline.json", "firebase_ready": False,
        "v2_ais_cache": server.V2FeedCache(), "v2_pilot_cache": server.V2FeedCache(),
        "_next_v2_pilot_poll": 0.0, "PILOT_POLL_INTERVAL_SECONDS": 60, "datetime": LocalDatetime,
        "motion_tracker": server.MotionTracker(), "motion_persistence": MotionPersistence(store),
        "pilot_alert_tracker": server.PilotAlertTracker(),
        "init_firebase": Mock(), "ensure_auto_checker_running": Mock(),
        "fetch_upa_ais_list": Mock(), "send_fcm_to_tokens": Mock(),
    }.items():
        monkeypatch.setattr(server, key, value)
    if hasattr(server, "berthing_learner"):
        monkeypatch.setattr(server, "berthing_learner", type(server.berthing_learner)())
    monkeypatch.setattr(server.time, "monotonic", lambda: 100 + (clock.now - START).total_seconds())
    post = Mock()
    monkeypatch.setattr(server.requests, "post", post)
    client = server.app.test_client()

    def cycle(instant, today=EMPTY_BOARD, tomorrow=EMPTY_BOARD, ais=()):
        clock.now = instant
        server.fetch_upa_ais_list.return_value = list(ais)
        post.side_effect = [Mock(content=html.encode("utf-8")) for html in (today, tomorrow)]
        return server.run_v2_auto_cycle()

    def forecast():
        response = client.get("/v2/pilot-forecast", headers=HEADERS)
        assert response.status_code == 200
        return response.json

    return SimpleNamespace(cycle=cycle, forecast=forecast, post=post, store=store)


def assert_estimate(item, *, base, minutes, basis, kind, samples=None):
    estimate = item["berthingEstimate"]
    assert datetime.fromisoformat(estimate["baseAt"]) == base
    assert datetime.fromisoformat(estimate["estimatedAt"]) == base + timedelta(minutes=minutes)
    assert estimate["baseKind"] == kind
    assert estimate["durationMinutes"] == minutes
    assert estimate["basis"] == basis
    if samples is not None:
        assert estimate["sampleCount"] == samples


@pytest.mark.parametrize("accept_trip_writes", [True, False])
def test_real_collection_pairs_pob_with_ais_berth_across_midnight_without_fcm(local_server, accept_trip_writes):
    for index, duration in enumerate((34, 40, 54, 72)):
        MemoryMotionStore.save_trip(local_server.store, preset_trip(index, duration, "P#1"))
    local_server.store.accept_trip_writes = accept_trip_writes
    local_server.cycle(at(0), board("PROCESSING"))
    first = local_server.forecast()
    assert set(first) == {"items", "fetchedAt", "stale", "failedAt"}
    expected = {
        "dayLabel": "오늘", "shipName": SHIP, "time": "23:55", "status": "PROCESSING",
        "from": "P/S", "to": "P#1", "callSign": "D7TEST", "loa": "123.5", "remarks": "sample",
    }
    assert {key: value for key, value in first["items"][0].items() if key != "berthingEstimate"} == expected
    assert_estimate(first["items"][0], base=at(15), minutes=60, basis="default", kind="scheduledPilot")

    local_server.cycle(at(19), board("P.O.B"))
    assert_estimate(local_server.forecast()["items"][0], base=at(19), minutes=60,
                    basis="default", kind="observedPob")
    # The P.O.B row disappears from the provider before the final two AIS reports arrive.
    local_server.cycle(at(66), ais=[ais_at(at(64))])
    local_server.cycle(at(69), ais=[ais_at(at(67))])
    local_server.cycle(at(70), ais=[ais_at(at(67))])
    assert len(local_server.store.trip_writes) == 1
    trip = local_server.store.trip_writes[0]
    assert trip.ship_name == SHIP
    assert trip.pob_at == at(19)
    assert trip.berthed_at == at(67)
    assert (trip.berthed_at - trip.pob_at).total_seconds() == 48 * 60
    assert trip.actual_berth == "울산본항 1부두"
    assert trip.planned_berth_code == "P#1"
    assert (trip.region, trip.loa_m, trip.time_zone) == ("본항", 123.5, "Asia/Seoul")
    assert len(local_server.store.load_recent_trips(at(-6 * 1440))) == (5 if accept_trip_writes else 4)
    local_server.cycle(at(80), board("PROCESSING", clock="01:55"))
    assert_estimate(local_server.forecast()["items"][0], base=at(135), minutes=48,
                    basis="berth", kind="scheduledPilot", samples=5)
    assert server.fetch_upa_ais_list.call_count == 6
    assert local_server.post.call_count == 12
    server.send_fcm_to_tokens.assert_not_called()


def test_first_pob_seen_is_not_learned_and_partial_poll_retains_old_board(local_server):
    local_server.cycle(at(0), board("P.O.B"))
    current = local_server.forecast()["items"][0]
    assert_estimate(current, base=at(15), minutes=60, basis="default", kind="scheduledPilot")
    local_server.cycle(at(5), board("PROCESSING"), tomorrow="<html>connection unavailable</html>")
    stale = local_server.forecast()
    assert stale["stale"] is True
    assert stale["items"] == [current]
    local_server.cycle(at(19), board("P.O.B"))
    assert local_server.forecast()["items"] == [current]
    local_server.cycle(at(66), ais=[ais_at(at(64))])
    local_server.cycle(at(69), ais=[ais_at(at(67))])
    assert local_server.store.trip_writes == []


def test_confirmed_pob_supplies_an_estimate_when_the_forecast_time_is_unknown(local_server):
    local_server.cycle(at(0), board("PROCESSING", clock="-"))
    assert "berthingEstimate" not in local_server.forecast()["items"][0]

    local_server.cycle(at(19), board("P.O.B", clock="-"))
    item = local_server.forecast()["items"][0]
    assert item["time"] == "-"
    assert_estimate(item, base=at(19), minutes=60, basis="default", kind="observedPob")


def test_four_hour_limit_uses_ais_observation_time_even_when_report_arrives_later(local_server):
    local_server.cycle(at(0), board("PROCESSING"))
    local_server.cycle(at(19), board("P.O.B"))
    local_server.cycle(at(258), ais=[ais_at(at(257))])
    local_server.cycle(at(260), ais=[ais_at(at(259))])

    assert len(local_server.store.trip_writes) == 1
    trip = local_server.store.trip_writes[0]
    assert trip.berthed_at - trip.pob_at == timedelta(hours=4)


def preset_trip(index, duration, code):
    pilot = importlib.import_module("pilot_alerts_v2")
    kwargs = {}
    if hasattr(pilot, "berthing_destination") and "berth_key" in BerthingTrip.__dataclass_fields__:
        kwargs = {"berth_key": pilot.berthing_destination(code).key, "planned_berth_code": code}
    arrival = at(-1440 * (index + 1))
    berth_name = "울산본항 1부두" if code == "P#1" else "울산본항 2부두"
    return BerthingTrip(f"seed-{index}", f"SHIP {index}", arrival - timedelta(minutes=duration),
                        arrival, berth_name, berth_name, "본항", **kwargs)


@pytest.mark.parametrize(("records", "basis", "minutes", "samples"), [
    ([(34, "P#1"), (40, "P#1"), (52, "P#1"), (65, "P#1"), (92, "P#1"), (200, "P#2")],
     "berth", 52, 5),
    ([(38, "P#1"), (42, "P#1"), (55, "P#1"), (59, "P#1"), (76, "P#2")],
     "region", 55, 5),
    ([(34, "P#1"), (45, "P#1"), (52, "P#1"), (90, "P#2")], "default", 60, None),
])
def test_forecast_endpoint_uses_restored_berth_then_region_then_default(local_server, records, basis, minutes, samples):
    for index, (duration, code) in enumerate(records):
        local_server.store.save_trip(preset_trip(index, duration, code))
    local_server.cycle(at(0), board("PROCESSING"))
    data = local_server.forecast()
    assert data["items"][0]["time"] == "23:55"
    assert data["items"][0]["to"] == "P#1"
    assert_estimate(data["items"][0], base=at(15), minutes=minutes, basis=basis,
                    kind="scheduledPilot", samples=samples)
