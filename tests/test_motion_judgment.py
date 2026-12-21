from datetime import UTC, datetime, timedelta
from math import cos, degrees, radians

import pytest

from motion_judgment import (
    Area,
    EventKind,
    MotionPhase,
    Observation,
    advance_motion,
    note_missing,
    parse_ais_report_time,
)


BASE_TIME = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
BASE_LAT = 35.5
BASE_LON = 129.4
METRES_PER_DEGREE = 111_195


def report(
    minute,
    north=0,
    *,
    east=0,
    speed=0.0,
    area=Area.OPEN_WATER,
    area_id=None,
    length_m=None,
):
    return Observation(
        observed_at=None if minute is None else BASE_TIME + timedelta(minutes=minute),
        lat=BASE_LAT + north / METRES_PER_DEGREE,
        lon=BASE_LON + east / (METRES_PER_DEGREE * cos(radians(BASE_LAT))),
        speed_knots=speed,
        area=area,
        area_id=area_id,
        length_m=length_m,
    )


def play(state, *reports):
    events = []
    for new_report in reports:
        state, emitted = advance_motion(state, new_report)
        events.extend(emitted)
    return state, events


def kinds(events):
    return [item.kind for item in events]


def berth_report(minute, north=0, *, speed=0.0, area=Area.BERTH):
    return report(minute, north, speed=speed, area=area, area_id="P#1")


def anchored_report(minute, north=0, *, east=0, speed=0.0, length_m=None):
    return report(
        minute, north, east=east, speed=speed, area=Area.ANCHORAGE,
        area_id="E2", length_m=length_m,
    )


def test_ais_report_time_uses_korean_local_time():
    assert parse_ais_report_time("2026-11-29 23:05:00") == datetime(2026, 11, 29, 14, 5, tzinfo=UTC)


@pytest.mark.parametrize("value", [None, "", "bad", "2026-11-31 12:00:00", "12:00:00", 12])
def test_invalid_ais_report_time_is_unknown(value):
    assert parse_ais_report_time(value) is None


def test_duplicate_regressive_and_unknown_reports_cannot_confirm_a_berth():
    first = berth_report(1)
    state, events = play(None, first)
    assert EventKind.BERTHED not in kinds(events)

    unchanged, events = play(state, berth_report(1, 5), berth_report(0, 8), berth_report(None, 7))
    assert unchanged == state
    assert events == []

    final_report = berth_report(2, 7)
    state, events = play(state, final_report)
    assert state.phase == MotionPhase.BERTHED
    assert kinds(events) == [EventKind.BERTHED]
    assert events[0].observed_at == final_report.observed_at
    assert events[0].area_id == "P#1"
    assert state.last_observed_at == final_report.observed_at


@pytest.mark.parametrize(
    ("area", "phase"),
    [(Area.BERTH, MotionPhase.BERTHED), (Area.BUOY, MotionPhase.BERTHED), (Area.ANCHORAGE, MotionPhase.ANCHORED)],
)
def test_baseline_for_an_already_stopped_ship_is_quiet(area, phase):
    state, events = advance_motion(None, report(0, area=area, area_id="Z1"), baseline=True)
    assert not events
    state, events = play(state, report(1, area=area, area_id="Z1"))
    assert state.phase == phase
    assert events == []


@pytest.mark.parametrize("area", [Area.BERTH, Area.BUOY, Area.ANCHORAGE])
def test_passing_an_area_does_not_create_a_stop_event(area):
    _, events = play(
        None,
        report(0, -200, speed=5),
        report(1, -60, speed=5, area=area, area_id="Z1"),
        report(2, 30, speed=5, area=area, area_id="Z1"),
        report(3, 140, speed=5),
    )
    assert EventKind.ANCHORED not in kinds(events)
    assert EventKind.BERTHED not in kinds(events)


def test_low_speed_departure_requires_three_fresh_reports_and_fires_once():
    state, _ = play(None, berth_report(0), berth_report(1))
    berth_position = state.reference_position
    assert state.phase == MotionPhase.BERTHED

    state, events = play(state, berth_report(2, 9, speed=0.1), berth_report(3, 19, speed=0.2))
    assert events == []
    assert state.reference_position == berth_position

    state, events = play(state, berth_report(4, 22, speed=0.3))
    assert events == []
    assert state.phase == MotionPhase.BERTHED
    unresolved = state

    state, events = play(state, berth_report(4, 45, speed=0.5), berth_report(3, 54, speed=0.5))
    assert state == unresolved
    assert events == []

    state, events = play(state, berth_report(4.5, 29, speed=0.4))
    assert events == []
    confirmation = report(5, 38, speed=0.5)
    state, events = play(state, confirmation)
    assert state.phase == MotionPhase.DEPARTING
    assert kinds(events) == [EventKind.DEPARTURE]
    assert events[0].observed_at == confirmation.observed_at
    assert events[0].area_id == "P#1"

    _, events = play(state, report(6, 52, speed=0.5), report(7, 70, speed=0.5))
    assert events == []


def test_return_to_berth_cancels_departure_and_reberthing_enables_a_new_one():
    state, _ = play(None, berth_report(0), berth_report(1))
    state, events = play(state, berth_report(2, 25, speed=0.3), berth_report(3, 8, speed=0.1))
    assert events == []

    state, events = play(state, berth_report(4, 25, speed=0.3))
    assert events == []
    state, events = play(state, report(4.5, 35, speed=0.4), report(5, 47, speed=0.5))
    assert kinds(events) == [EventKind.DEPARTURE]

    state, events = play(state, berth_report(6, speed=0), berth_report(7, speed=0))
    assert state.phase == MotionPhase.BERTHED
    assert kinds(events) == [EventKind.BERTHED]
    _, events = play(state, berth_report(8, 25, speed=0.3), report(8.5, 34, speed=0.4), report(9, 42, speed=0.5))
    assert kinds(events) == [EventKind.DEPARTURE]


def test_repeated_position_outside_berth_with_speed_does_not_confirm_departure():
    state, _ = play(None, berth_report(0), berth_report(1))
    state, events = play(
        state, berth_report(2, 22, speed=0.1), berth_report(3, 22, speed=0.3),
        berth_report(4, 22, speed=0.5),
    )
    assert state.phase == MotionPhase.BERTHED
    assert not events
    state, events = play(state, report(5, 22.01, speed=0.1), report(6, 25, speed=0.1))
    assert state.phase == MotionPhase.BERTHED
    assert not events
    state, events = play(state, report(7, 28, speed=0.1), report(8, 31, speed=0.1))
    assert not events
    _, events = play(state, report(9, 34, speed=0.1), report(10, 38, speed=0.1))
    assert kinds(events) == [EventKind.DEPARTURE]
    assert events[0].observed_at == BASE_TIME + timedelta(minutes=10)


def test_exact_20_metre_boundary_starts_a_departure_candidate():
    state, _ = play(None, berth_report(0), berth_report(1))
    boundary = Observation(
        BASE_TIME + timedelta(minutes=2),
        BASE_LAT + degrees(20 / 6_371_000),
        BASE_LON,
        speed_knots=0.3,
    )
    state, events = play(state, boundary)
    assert not events
    state, events = play(state, report(3, 26, speed=0.3))
    assert not events
    _, events = play(state, report(4, 36, speed=0.3))
    assert kinds(events) == [EventKind.DEPARTURE]


def test_curved_departure_needs_sustained_progress_after_the_sideways_report():
    state, _ = play(None, berth_report(0), berth_report(1))
    state, events = play(state, report(2, 30, speed=0.3))
    assert not events
    state, events = play(state, report(3, 27, east=15, speed=0.4))
    assert not events
    _, events = play(state, report(4, 40, east=25, speed=0.4))
    assert kinds(events) == [EventKind.DEPARTURE]


def test_departure_and_fairway_entry_are_confirmed_on_separate_reports():
    state, _ = play(None, berth_report(0), berth_report(1))
    state, events = play(
        state,
        berth_report(2, 22, speed=0.3),
        berth_report(2.5, 32, speed=0.4),
        report(3, 45, speed=0.5, area=Area.FAIRWAY, area_id="F1"),
    )
    assert kinds(events) == [EventKind.DEPARTURE]
    _, events = play(
        state,
        report(4, 70, speed=0.5, area=Area.FAIRWAY, area_id="F1"),
        report(5, 95, speed=0.5, area=Area.FAIRWAY, area_id="F2"),
    )
    assert kinds(events) == [EventKind.FAIRWAY_ENTERED]
    assert events[0].observed_at == BASE_TIME + timedelta(minutes=4)


def test_slow_outbound_reports_in_same_berth_area_do_not_reestablish_a_berth():
    state, _ = play(None, berth_report(0), berth_report(1))
    state, events = play(
        state,
        berth_report(2, 22, speed=0.3),
        berth_report(3, 28, speed=0.1),
        berth_report(4, 34, speed=0.1),
        berth_report(5, 41, speed=0.2),
        berth_report(6, 52, speed=0.3),
        berth_report(7, 67, speed=0.5),
    )
    assert state.phase == MotionPhase.DEPARTING
    assert kinds(events) == [EventKind.DEPARTURE]


def test_berth_rejects_stale_outward_motion_and_sideways_wandering():
    state, _ = play(None, berth_report(0), berth_report(1))
    state, events = play(state, berth_report(2, 22, speed=1), berth_report(13, 33, speed=1),
                         berth_report(14, 1), berth_report(15, 30, speed=0.3),
                         report(16, 27, east=15, speed=0.4, area=Area.BERTH, area_id="P#1"),
                         berth_report(17, 31, speed=0.4), berth_report(18, 28, speed=0.4))
    assert not events
    assert state.phase == MotionPhase.BERTHED
    state, events = play(state, berth_report(19, 43, speed=1.1), berth_report(20, 58, speed=1.5))
    assert kinds(events) == [EventKind.DEPARTURE]
    assert events[0].observed_at == BASE_TIME + timedelta(minutes=20)


def test_buoy_stop_does_not_depart_on_zero_speed_or_old_reports():
    def buoy(minute, distance, speed=0):
        return Observation(BASE_TIME + timedelta(minutes=minute), 35.4388 + distance / METRES_PER_DEGREE,
                           129.3934, speed, Area.BUOY if distance <= 350 else Area.OPEN_WATER,
                           "SK_B#2 부이" if distance <= 350 else None)
    state, _ = play(None, buoy(0, 290), buoy(1, 290))
    state, events = play(state, buoy(2, 360), buoy(3, 380), buoy(4, 385),
                         buoy(5, 360, 2), buoy(16, 410, 2))
    assert not events
    state, events = play(state, buoy(17, 449, 2), buoy(18, 490, 2))
    assert kinds(events) == [EventKind.DEPARTURE]


def test_anchor_swing_does_not_repeat_alerts_or_move_the_anchor_reference():
    state, events = play(None, anchored_report(0), anchored_report(1))
    assert kinds(events).count(EventKind.ANCHORED) == 1
    assert state.phase == MotionPhase.ANCHORED
    anchor_position = state.reference_position

    state, events = play(
        state,
        anchored_report(2, 243, speed=0.4),
        anchored_report(3, east=240, speed=0.5),
        anchored_report(4, -239, speed=0.4),
        report(5, east=-238, speed=0.5),
        anchored_report(6, 12, speed=0.1),
    )
    assert events == []
    assert state.phase == MotionPhase.ANCHORED
    assert state.reference_position == anchor_position

    state, events = play(state, report(7, 268, speed=0.4))
    assert events == []
    assert state.phase == MotionPhase.ANCHORED
    state, events = play(state, report(8, 300, speed=0.5))
    assert events == []
    state, events = play(state, report(9, 312, speed=0.5))
    assert kinds(events) == [EventKind.ANCHORAGE_DEPARTURE]
    assert events[0].area_id == "E2"
    _, events = play(state, report(10, 350, speed=0.5))
    assert not events


def test_slow_swing_just_outside_anchor_radius_does_not_create_repeated_events():
    state, _ = play(None, anchored_report(0), anchored_report(3))
    reference = state.reference_position

    # PACIFIC GAS-like excursions followed by another stationary pair in E2.
    state, events = play(
        state,
        anchored_report(10, 254.8, speed=0.1),
        anchored_report(13, 260.1, speed=0.1),
        anchored_report(19, 250.7),
        anchored_report(25, 249.8),
        anchored_report(31, 505.2, speed=0.1),
        anchored_report(34, 514.45, speed=0.1),
        anchored_report(40, 499.1, speed=0.1),
        anchored_report(43, 498.65, speed=0.1),
    )

    assert events == []
    assert state.phase is MotionPhase.ANCHORED
    assert state.reference_position == reference
    assert not state.outer_departure_pending


def test_tangential_movement_alone_does_not_confirm_anchorage_departure():
    state, _ = play(None, anchored_report(0), anchored_report(1))
    state, events = play(
        state,
        anchored_report(2, 270, speed=0.7),
        anchored_report(3, 270, east=18, speed=0.7),
        anchored_report(4, 270, east=36, speed=0.7),
    )
    assert events == []
    assert state.phase is MotionPhase.ANCHORED


def test_anchorage_departure_accumulates_small_steps_at_ordinary_speed():
    state, _ = play(None, anchored_report(0), anchored_report(1))
    state, events = play(
        state, anchored_report(2, 260, speed=0.8), anchored_report(2.12, 263, speed=0.8),
    )
    assert events == []

    _, events = play(state, anchored_report(2.24, 266, speed=0.8))
    assert kinds(events) == [EventKind.ANCHORAGE_DEPARTURE]


def test_anchorage_departure_restarts_after_old_candidate_expires():
    state, _ = play(None, anchored_report(0), anchored_report(1))
    state, events = play(
        state, anchored_report(2, 270, speed=1.2), anchored_report(13, 321, speed=1.2),
    )
    assert events == []
    assert state.phase is MotionPhase.ANCHORED

    _, events = play(state, anchored_report(14, 335, speed=1.2))
    assert kinds(events) == [EventKind.ANCHORAGE_DEPARTURE]


def test_slow_anchorage_departure_can_use_continuing_movement_in_fairway():
    state, _ = play(None, anchored_report(0), anchored_report(1))
    state, events = play(
        state,
        anchored_report(2, 270, speed=0.3),
        report(3, 284, speed=0.3, area=Area.FAIRWAY, area_id="F1"),
    )
    assert events == []
    state, events = play(state, report(4, 300, speed=0.3, area=Area.FAIRWAY, area_id="F1"))
    assert kinds(events) == [EventKind.ANCHORAGE_DEPARTURE]
    _, events = play(state, report(5, 321, speed=0.3, area=Area.FAIRWAY, area_id="F1"))
    assert kinds(events) == [EventKind.FAIRWAY_ENTERED]


@pytest.mark.parametrize(
    ("length_m", "inside", "outside"),
    [(25, 190, 210), (120, 260, 280), (230, 290, 310)],
)
def test_anchorage_radius_uses_length_and_limits(length_m, inside, outside):
    state, _ = play(None, anchored_report(0, length_m=length_m), anchored_report(1, length_m=length_m))
    state, events = play(
        state,
        report(2, inside - 15, speed=2),
        report(3, inside, speed=2),
    )
    assert events == []
    assert state.phase == MotionPhase.ANCHORED
    _, events = play(state, report(4, outside, speed=2), report(5, outside + 20, speed=2))
    assert kinds(events) == [EventKind.ANCHORAGE_DEPARTURE]


def test_leaving_same_anchorage_at_low_speed_does_not_report_anchoring_again():
    state, _ = play(None, anchored_report(0), anchored_report(1))
    state, events = play(
        state, anchored_report(2, 270, speed=0.4), anchored_report(3, 290, speed=0.4),
        anchored_report(4, 304, speed=0.4),
    )
    assert state.phase == MotionPhase.ANCHORED
    assert events == []

    state, events = play(state, anchored_report(5, 319, speed=0.5), anchored_report(6, 335, speed=0.5))
    assert state.phase == MotionPhase.APPROACH
    assert kinds(events) == [EventKind.ANCHORAGE_DEPARTURE]
    assert events[0].observed_at == BASE_TIME + timedelta(minutes=5)


def test_fairway_entry_alerts_once_during_continuing_fairway_movement():
    state, events = play(
        None,
        report(0, -50, speed=3),
        report(1, speed=3, area=Area.FAIRWAY, area_id="F1"),
        report(2, 100, speed=3, area=Area.FAIRWAY, area_id="F1"),
        report(3, 200, speed=3, area=Area.FAIRWAY, area_id="F1"),
    )
    assert state.phase == MotionPhase.FAIRWAY
    assert kinds(events) == [EventKind.OUTER_ARRIVAL, EventKind.FAIRWAY_ENTERED]


def test_supplier_failure_alone_cannot_mark_loss_or_trigger_a_new_arrival():
    state, events = play(None, report(0))
    assert kinds(events) == [EventKind.OUTER_ARRIVAL]
    state_before_failure = state
    state = note_missing(state, BASE_TIME + timedelta(hours=26), feed_succeeded=False)
    assert state == state_before_failure
    _, events = play(state, report(26 * 60 + 1))
    assert not events


def test_confirmed_24h_absence_allows_one_new_arrival_after_signal_recovers():
    state, _ = play(None, report(0))
    missing_since = BASE_TIME + timedelta(minutes=1)
    state = note_missing(state, missing_since, feed_succeeded=True)
    state = note_missing(state, missing_since + timedelta(hours=23, minutes=59), feed_succeeded=True)
    assert state.phase != MotionPhase.SIGNAL_LOST
    state = note_missing(state, missing_since + timedelta(hours=24), feed_succeeded=True)
    assert state.phase == MotionPhase.SIGNAL_LOST
    unchanged, events = play(state, report(0))
    assert unchanged == state
    assert not events
    unchanged, events = play(state, report(5))
    assert unchanged == state
    assert not events
    state, events = play(state, report(24 * 60 + 2), report(24 * 60 + 3))
    assert kinds(events) == [EventKind.OUTER_ARRIVAL]
    assert state.phase == MotionPhase.APPROACH


def test_missing_position_does_not_count_as_a_detection():
    placeholder = Observation(BASE_TIME, 0, 0)
    state, events = play(None, placeholder)
    assert state is None
    assert not events


def _lost_at_anchor():
    state, events = play(None, report(0, -500, speed=3), anchored_report(1), anchored_report(2))
    assert state.phase == MotionPhase.ANCHORED
    missing_since = BASE_TIME + timedelta(minutes=3)
    state = note_missing(state, missing_since, feed_succeeded=True)
    state = note_missing(state, missing_since + timedelta(hours=24), feed_succeeded=True)
    assert state.phase == MotionPhase.SIGNAL_LOST
    return state


def test_signal_returning_at_the_same_anchor_spot_is_not_a_new_arrival():
    lost = _lost_at_anchor()
    state, events = play(lost, anchored_report(3 * 24 * 60, 40, speed=0.1))
    assert not events
    assert state.phase == MotionPhase.ANCHORED
    assert state.signal_lost_at is None
    assert state.held_before_loss is None
    # It keeps judging from the old anchor spot, so a later real departure is still noticed.
    assert state.reference_position == pytest.approx((BASE_LAT, BASE_LON))


def test_signal_returning_away_from_the_old_anchor_spot_is_a_new_arrival():
    lost = _lost_at_anchor()
    _, events = play(lost, anchored_report(3 * 24 * 60, 2000))
    assert kinds(events)[0] == EventKind.OUTER_ARRIVAL
    _, events = play(lost, anchored_report(3 * 24 * 60, 40, speed=4))
    assert kinds(events)[0] == EventKind.OUTER_ARRIVAL
