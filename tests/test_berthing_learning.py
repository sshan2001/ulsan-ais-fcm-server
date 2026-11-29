from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from berthing_learning import BerthingLearner
from motion_integration import MotionUpdate
from motion_judgment import Area, EventKind, MotionEvent, MotionPhase, MotionState, Observation
from motion_storage import BerthingTrip
from pilot_alerts_v2 import berthing_destination


KST = timezone(timedelta(hours=9))
NOON = datetime(2026, 11, 29, 12, tzinfo=KST)
MMSI = "900000103"


def forecast(**values):
    return {
        "shipName": "SAMPLE STAR", "callSign": "D7STAR", "dayLabel": "오늘",
        "time": "11:55", "from": "P/S", "to": "OTK1", "loa": "123.5 m", "status": "PROCESSING",
        **values,
    }


def berth(at, *, area=Area.BERTH, name="온산항 OTK1부두", previous=MotionPhase.APPROACH, quiet=False, **values):
    return MotionUpdate(
        identity=MMSI, names=("SAMPLE STAR",), call_signs=("D7STAR",), ship_name="SAMPLE STAR", mmsi=MMSI,
        raw={}, zone={"selectedZone": name}, observation=Observation(at, 35.46, 129.34, 0.0, area, name),
        watch_names=(), recipient_tokens=(), muted_device_count=0,
        previous=MotionState(previous, at - timedelta(minutes=1)),
        state=MotionState(MotionPhase.BERTHED, at, (35.46, 129.34), name),
        events=() if quiet else (MotionEvent(EventKind.BERTHED, at, name),), baseline=quiet, **values,
    )


def estimate(learner, row, fetched_at=NOON, now=NOON):
    return learner.with_estimates([row], fetched_at, now)[0].get("berthingEstimate")


def confirmed(learner, row=None, at=NOON):
    row = row or forecast()
    learner.observe_forecast([row], at - timedelta(minutes=1))
    changed = {**row, "status": "P.O.B"}
    learner.observe_forecast([changed], at)
    return changed


def sample_trip(trip_id, minutes, *, destination="OTK1", ago=timedelta(days=1)):
    place = berthing_destination(destination)
    berthed = NOON - ago
    return BerthingTrip(
        trip_id, f"SAMPLE {trip_id}", berthed - timedelta(minutes=minutes), berthed,
        place.name, place.name, place.region, berth_key=place.key, planned_berth_code=destination,
    )


def test_known_pob_and_confirmed_ais_pair_once_without_any_subscriber():
    learner = BerthingLearner()
    row = forecast()
    learner.observe_forecast([row], NOON - timedelta(minutes=1))
    scheduled = estimate(learner, row)
    assert scheduled["baseKind"] == "scheduledPilot"
    assert datetime.fromisoformat(scheduled["baseAt"]) == NOON - timedelta(minutes=5)

    row = {**row, "status": "P.O.B"}
    learner.observe_forecast([row], NOON)
    learner.observe_forecast([row], NOON + timedelta(minutes=5))
    after_pob = estimate(learner, row, NOON + timedelta(minutes=5))
    assert after_pob["baseKind"] == "observedPob"
    assert datetime.fromisoformat(after_pob["baseAt"]) == NOON
    assert datetime.fromisoformat(after_pob["estimatedAt"]) == NOON + timedelta(minutes=60)

    # A P.O.B row can vanish from the pilot board before its AIS berth confirmation.
    learner.observe_forecast([], NOON + timedelta(minutes=10))
    assert learner.pending_rows(NOON + timedelta(minutes=20))[0]["shipName"] == row["shipName"]
    update = berth(NOON + timedelta(minutes=42), quiet=True)
    trip = learner.observe_berthing(update)
    assert trip is not None
    assert trip.pob_at == NOON
    assert trip.berthed_at == update.observation.observed_at
    assert trip.loa_m == 123.5
    assert trip.time_zone == "Asia/Seoul"
    assert trip.planned_berth_code == "OTK1"
    assert trip.actual_berth == update.observation.area_id
    assert learner.observe_berthing(update) is None
    assert learner.pending_rows(NOON + timedelta(minutes=43)) == []


def test_initial_pob_has_no_observed_timestamp_and_cannot_produce_a_sample():
    learner = BerthingLearner()
    row = forecast(status="P.O.B")
    learner.observe_forecast([row], NOON)
    learner.observe_forecast([row], NOON + timedelta(minutes=1))
    result = estimate(learner, row)
    assert result["baseKind"] == "scheduledPilot"
    assert datetime.fromisoformat(result["baseAt"]) == NOON - timedelta(minutes=5)
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=42))) is None


@pytest.mark.parametrize("minutes,learns", [(9, False), (10, True), (240, True), (241, False)])
def test_sample_duration_boundaries(minutes, learns):
    learner = BerthingLearner()
    confirmed(learner)
    assert (learner.observe_berthing(berth(NOON + timedelta(minutes=minutes))) is not None) is learns


def test_late_collection_keeps_the_target_at_the_inclusive_ais_duration_limit():
    learner = BerthingLearner()
    row = confirmed(learner)
    assert learner.pending_rows(NOON + timedelta(minutes=242)) == [row]
    assert learner.pending_rows(NOON + timedelta(minutes=246)) == []
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=240), pilot_rows=(row,))) is not None


@pytest.mark.parametrize("row,observation", [
    ({"from": "OTK2"}, {}), ({"to": "M1"}, {}),
    ({}, {"name": "온산항 OTK2부두"}), ({}, {"area": Area.BUOY}),
    ({}, {"previous": MotionPhase.BERTHED}),
])
def test_outbound_legs_wrong_berths_and_continued_stops_do_not_learn(row, observation):
    learner = BerthingLearner()
    confirmed(learner, forecast(**row))
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=40), **observation)) is None


def test_two_overlapping_pob_voyages_for_same_ship_cannot_be_assigned_from_one_ais_berth():
    learner = BerthingLearner()
    rows = [forecast(time="11:30"), forecast(time="12:30")]
    learner.observe_forecast(rows, NOON - timedelta(minutes=1))
    learner.observe_forecast([{**row, "status": "P.O.B"} for row in rows], NOON)
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=42))) is None


def test_known_mmsi_precedes_name_and_mismatching_available_call_sign_is_rejected():
    learner = BerthingLearner()
    confirmed(learner, forecast(mmsi=MMSI, shipName="SAMPLE ALIAS", callSign="D7ALIAS"))
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=42))) is not None

    learner = BerthingLearner()
    confirmed(learner, forecast(callSign="D7OTHER"))
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=42))) is None


def test_watched_ais_vessel_with_no_unique_pilot_binding_cannot_supply_a_sample():
    learner = BerthingLearner()
    confirmed(learner)
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=42), pilot_rows=())) is None


def test_rollover_preserves_same_trip_and_unique_clock_adjustment_before_pob():
    learner = BerthingLearner()
    yesterday = datetime(2026, 11, 29, 23, 58, tzinfo=KST)
    learner.observe_forecast([forecast(time="00:15", dayLabel="내일")], yesterday)
    after_midnight = yesterday + timedelta(minutes=3)
    row = forecast(time="00:22", status="P.O.B")
    learner.observe_forecast([row], after_midnight)
    result = estimate(learner, row, after_midnight, after_midnight)
    assert result["baseKind"] == "observedPob"
    assert datetime.fromisoformat(result["estimatedAt"]).astimezone(KST).strftime("%d %H:%M") == "30 01:01"
    trip = learner.observe_berthing(berth(after_midnight + timedelta(minutes=30)))
    assert trip is not None
    assert trip.pob_at == after_midnight


def test_unique_forecast_can_gain_a_valid_clock_as_pob_is_confirmed():
    learner = BerthingLearner()
    learner.observe_forecast([forecast(time="-")], NOON - timedelta(minutes=1))
    row = forecast(time="12:05", status="P.O.B")
    learner.observe_forecast([row], NOON)
    assert estimate(learner, row)["baseKind"] == "observedPob"
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=45))) is not None


def test_observed_pob_supplies_the_base_for_a_unique_forecast_without_a_clock():
    learner = BerthingLearner()
    row = forecast(time="-")
    learner.observe_forecast([row], NOON - timedelta(minutes=1))
    assert estimate(learner, row) is None
    boarded = {**row, "status": "P.O.B"}
    learner.observe_forecast([boarded], NOON)
    result = estimate(learner, boarded)
    assert result["baseKind"] == "observedPob"
    assert datetime.fromisoformat(result["baseAt"]) == NOON
    assert learner.observe_berthing(berth(NOON + timedelta(minutes=45))) is not None


def test_five_samples_choose_berth_then_region_then_default_and_even_median():
    learner = BerthingLearner()
    row = forecast()
    local = [sample_trip(str(minutes), minutes) for minutes in [30, 40, 50, 70]]
    learner.add_trips([*local, local[0], sample_trip("old", 200, ago=timedelta(days=91)), sample_trip("invalid", 241)])
    base = estimate(learner, row)
    assert (base["basis"], base["durationMinutes"], base["sampleCount"]) == ("default", 60, 0)

    learner.add_trips([sample_trip("onsan-other-berth", 80, destination="OTK2")])
    regional = estimate(learner, row)
    assert (regional["basis"], regional["basisName"], regional["durationMinutes"], regional["sampleCount"]) == (
        "region", "온산", 50, 5,
    )
    learner.add_trips([sample_trip("outlying-valid", 240)])
    berth_only = estimate(learner, row)
    assert (berth_only["basis"], berth_only["durationMinutes"], berth_only["sampleCount"]) == ("berth", 50, 5)
    learner.add_trips([sample_trip("also-local", 61)])
    even = estimate(learner, row)
    assert (even["basis"], even["durationMinutes"], even["sampleCount"]) == ("berth", 55.5, 6)


def test_ineligible_rows_stay_bytewise_equivalent_and_missing_schedule_stays_unknown():
    learner = BerthingLearner()
    rows = [forecast(**fields) for fields in ({"from": "OTK2"}, {"to": "E2"}, {"time": "-"}, {"time": "24:02"})]
    assert learner.with_estimates(rows, NOON, NOON) == rows


def test_historical_samples_require_matching_berths_and_accept_old_exact_labels():
    learner = BerthingLearner()
    trips = [sample_trip(str(minutes), minutes) for minutes in [30, 40, 50, 70]]
    bad = replace(sample_trip("wrong", 10), actual_berth="온산항 OTK2부두")
    learner.add_trips([*trips, bad])
    assert estimate(learner, forecast())["basis"] == "default"

    old = replace(sample_trip("old-format", 72), berth_key=None, planned_berth_code=None)
    learner.add_trips([old])
    result = estimate(learner, forecast())
    assert (result["basis"], result["durationMinutes"], result["sampleCount"]) == ("berth", 50, 5)
