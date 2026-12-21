"""Confirmed outer departure needs a berth or anchorage departure and fresh boundary evidence."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from motion_judgment import (
    Area,
    EventKind,
    MotionPhase,
    Observation,
    advance_motion,
    note_missing,
)


T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
_BASE_LAT = 35.5
_BASE_LON = 129.4
_METRES_PER_DEGREE = 111_195.0


def report(minute, distance=0.0, *, north=None, speed=4.0, area=Area.OPEN_WATER, area_id=None):
    # Boundary distance is supplied by the integration's geometry, independently
    # of the pure motion module's berth-reference movement calculation.
    return Observation(
        observed_at=None if minute is None else T0 + timedelta(minutes=minute),
        lat=_BASE_LAT + (100.0 if minute is None else minute * 100.0) / _METRES_PER_DEGREE
        if north is None else _BASE_LAT + north / _METRES_PER_DEGREE,
        lon=_BASE_LON,
        speed_knots=speed,
        area=area,
        area_id=area_id,
        outside_managed_distance_m=distance,
    )


def play(state, *observations):
    events = []
    for observation in observations:
        state, emitted = advance_motion(state, observation)
        events.extend(emitted)
    return state, events


def outer_events(events):
    return [event for event in events if event.kind is EventKind.OUTER_DEPARTURE]


def departed(*, distance=0.0):
    state, _ = advance_motion(
        None, report(0, distance, north=0, speed=0, area=Area.BERTH, area_id="P#1"),
        baseline=True,
    )
    state, _ = play(state, report(1, distance, north=0, speed=0, area=Area.BERTH, area_id="P#1"))
    assert state.phase is MotionPhase.BERTHED
    state, events = play(
        state,
        report(2, distance, north=25, speed=0.3),
        report(2.5, distance, north=34, speed=0.4),
        report(3, distance, north=45, speed=0.5),
    )
    assert [event.kind for event in events] == [EventKind.DEPARTURE]
    return state


def test_outer_departure_survives_fairway_entry_and_records_the_confirming_ais_time_once():
    state = departed()
    state, events = play(
        state,
        report(4, 0, north=80, area=Area.FAIRWAY, area_id="F1"),
        report(5, 0, north=130, area=Area.FAIRWAY, area_id="F1"),
    )
    assert state.phase is MotionPhase.FAIRWAY
    assert [event.kind for event in events] == [EventKind.FAIRWAY_ENTERED]

    confirmation = report(7, 350)
    state, events = play(state, report(6, 300), confirmation)
    assert len(outer_events(events)) == 1
    assert outer_events(events)[0].observed_at == confirmation.observed_at
    assert outer_events(events)[0].kind.value == "outer_departure"

    _, events = play(state, report(8, 450), report(9, 600), report(10, 0), report(11, 300), report(12, 350))
    assert outer_events(events) == []


@pytest.mark.parametrize(
    ("first_distance", "confirm_distance", "confirmed"),
    [(300.0, 350.0, True), (299.99, 349.99, False), (300.0, 349.99, False), (325.0, 375.0, True)],
)
def test_outer_departure_distance_thresholds_are_inclusive(first_distance, confirm_distance, confirmed):
    _, events = play(departed(), report(4, first_distance), report(5, confirm_distance))
    assert bool(outer_events(events)) is confirmed


@pytest.mark.parametrize(
    ("inside_to_candidate", "candidate_to_confirm", "confirmed"),
    [(15, 10, True), (15 + 1 / 60, 1, True), (1, 10 + 1 / 60, False)],
)
def test_outer_departure_time_windows_use_the_last_inside_fix_and_are_inclusive(
    inside_to_candidate, candidate_to_confirm, confirmed,
):
    # Reaching the boundary may take much longer than 15 minutes after leaving
    # the berth. The window starts at the most recent inside observation.
    inside_minute = 30
    first_minute = inside_minute + inside_to_candidate
    _, events = play(
        departed(),
        report(inside_minute, 0),
        report(first_minute, 300),
        report(first_minute + candidate_to_confirm, 350),
    )
    assert bool(outer_events(events)) is confirmed


def test_stale_or_unknown_time_cannot_confirm_or_consume_an_outer_departure():
    state, _ = play(departed(), report(4, 300))
    unchanged, events = play(state, report(4, 350), report(3, 450), report(None, 500))
    assert unchanged == state
    assert outer_events(events) == []

    _, events = play(unchanged, report(5, 350))
    assert len(outer_events(events)) == 1


@pytest.mark.parametrize("position", [(0, 0), (float("nan"), _BASE_LON), (91, _BASE_LON)])
def test_invalid_position_cannot_confirm_an_outer_departure(position):
    state, _ = play(departed(), report(4, 300))
    bad = replace(report(5, 350), lat=position[0], lon=position[1])
    unchanged, events = play(state, bad)
    assert unchanged == state
    assert outer_events(events) == []

    _, events = play(unchanged, report(6, 350))
    assert len(outer_events(events)) == 1


@pytest.mark.parametrize("distance", [None, -1.0, float("nan"), float("inf")])
def test_unknown_or_invalid_boundary_distance_cannot_confirm_an_outer_departure(distance):
    state, _ = play(departed(), report(4, 300))
    _, events = play(state, report(5, distance))
    assert outer_events(events) == []


def test_without_an_inside_fix_outer_departure_needs_two_outward_increases():
    state, events = play(departed(distance=None), report(4, 300), report(5, 350))
    assert outer_events(events) == []
    _, events = play(state, report(6, 400))
    assert len(outer_events(events)) == 1


def test_moving_toward_the_boundary_and_repeated_outside_fixes_do_not_confirm():
    _, events = play(
        departed(),
        report(4, 400), report(5, 390), report(6, 380), report(7, 380), report(8, 380),
    )
    assert outer_events(events) == []


def test_reentry_discards_the_old_candidate_but_allows_a_fresh_crossing():
    state, events = play(departed(), report(4, 300), report(5, 0), report(6, 350))
    assert outer_events(events) == []
    _, events = play(state, report(7, 400))
    assert len(outer_events(events)) == 1


def test_expired_candidate_cannot_confirm_but_new_inside_evidence_can_start_again():
    state, events = play(departed(), report(4, 300), report(14 + 1 / 60, 350))
    assert outer_events(events) == []
    _, events = play(state, report(16, 0), report(17, 300), report(18, 350))
    assert len(outer_events(events)) == 1


def test_ship_resumes_after_a_long_ais_gap_and_records_the_new_confirmation_once():
    state = departed()
    state = note_missing(state, T0 + timedelta(minutes=4), feed_succeeded=True)
    state = note_missing(state, T0 + timedelta(minutes=20), feed_succeeded=True)
    state, events = play(state, report(24, 355), report(25, 404))
    assert outer_events(events) == []

    confirmation = report(26, 405)
    _, events = play(state, confirmation, report(27, 460))
    assert [event.observed_at for event in outer_events(events)] == [confirmation.observed_at]


def test_steady_distance_near_boundary_does_not_confirm_after_expiry():
    state, events = play(
        departed(), report(4, 320), report(15, 320), report(16, 319),
        report(17, 325), report(22, 345), report(28, 340), report(29, 340),
    )
    assert outer_events(events) == []
    assert state.outer_departure_pending


def test_confirmation_timeout_rearms_but_does_not_confirm_on_the_same_observation():
    state, events = play(departed(), report(4, 320), report(15, 380))
    assert outer_events(events) == []
    confirmation = report(16, 430)
    _, events = play(state, confirmation)
    assert [event.observed_at for event in outer_events(events)] == [confirmation.observed_at]


def test_a_ship_without_a_confirmed_berth_departure_cannot_report_outer_departure():
    state, _ = advance_motion(None, report(0, 0), baseline=True)
    _, events = play(state, report(1, 0), report(2, 300), report(3, 350))
    assert outer_events(events) == []


def test_leaving_an_anchorage_directly_records_one_outer_departure():
    state, _ = advance_motion(
        None, report(0, 0, north=0, speed=0, area=Area.ANCHORAGE, area_id="E2"), baseline=True,
    )
    state, _ = play(state, report(1, 0, north=0, speed=0, area=Area.ANCHORAGE, area_id="E2"))
    state, events = play(state, report(2, 0, north=270), report(3, 0, north=290))
    assert [event.kind for event in events] == [EventKind.ANCHORAGE_DEPARTURE]
    confirmation = report(5, 350)
    _, events = play(state, report(4, 300), confirmation, report(6, 430), report(7, 500))
    assert [event.observed_at for event in outer_events(events)] == [confirmation.observed_at]


def test_a_provisional_stop_does_not_erase_an_existing_departure_opportunity():
    _, events = play(
        departed(),
        report(4, 0, north=100, speed=0, area=Area.BERTH, area_id="P#2"),
        report(5, 300), report(6, 350),
    )
    assert len(outer_events(events)) == 1


def test_confirmed_reberthing_cancels_the_old_candidate_and_new_departure_opens_one_more():
    state, _ = play(departed(), report(4, 300))
    state, _ = play(state, report(5, 0, north=100, speed=0, area=Area.BERTH, area_id="P#2"))
    reasons = []
    state, events = advance_motion(
        state, report(6, 0, north=100, speed=0, area=Area.BERTH, area_id="P#2"),
        on_outer_evidence_dropped=reasons.append,
    )
    assert state.phase is MotionPhase.BERTHED
    assert [event.kind for event in events] == [EventKind.BERTHED]
    assert reasons == []  # the candidate already ended when the ship came back inside; no noisy log
    state, events = play(state, report(7, 300, north=130), report(8, 350, north=150))
    assert [event.kind for event in events] == [EventKind.DEPARTURE]
    assert outer_events(events) == []
    _, events = play(state, report(9, 0), report(10, 300), report(11, 350))
    assert len(outer_events(events)) == 1


def test_departure_after_berth_then_anchorage_starts_fresh_boundary_evidence():
    state, _ = play(departed(), report(4, 300))
    state, events = play(
        state,
        report(5, 0, north=100, speed=0, area=Area.ANCHORAGE, area_id="E2"),
        report(6, 0, north=100, speed=0, area=Area.ANCHORAGE, area_id="E2"),
    )
    assert state.phase is MotionPhase.ANCHORED
    assert [event.kind for event in events] == [EventKind.ANCHORED]
    assert not state.outer_departure_pending
    state, events = play(state, report(7, 0, north=370), report(8, 0, north=390))
    assert [event.kind for event in events] == [EventKind.ANCHORAGE_DEPARTURE]
    confirmation = report(11, 420)
    _, events = play(state, report(9, 370), report(10, 395), confirmation, report(12, 500))
    assert [event.observed_at for event in outer_events(events)] == [confirmation.observed_at]


def test_confirmed_signal_loss_discards_old_crossing_evidence():
    state, _ = play(departed(), report(4, 300))
    state = note_missing(state, T0 + timedelta(minutes=5), feed_succeeded=True)
    state = note_missing(state, T0 + timedelta(days=1, minutes=5), feed_succeeded=True)
    assert state.phase is MotionPhase.SIGNAL_LOST
    state, _ = play(state, report(24 * 60 + 6, 350))
    _, events = play(state, report(24 * 60 + 7, 400))
    assert outer_events(events) == []


def test_slow_drift_outside_does_not_record_an_outer_departure():
    # A ship drifting or swinging at anchor beyond the boundary (0.3–0.5 kn) is not leaving port.
    state = departed()
    observations = [report(5 + i * 3, 300 + i * 30, speed=0.4) for i in range(12)]  # ~0.3 kn: +30 m per 3 min
    state, events = play(state, *observations)
    assert outer_events(events) == []


def test_departure_that_was_never_confirmed_expires_after_six_hours():
    state = departed()
    state = note_missing(state, T0 + timedelta(minutes=10), feed_succeeded=True)
    later = 6 * 60 + 30  # back 6.5 hours later, waiting outside, then moving
    reasons = []
    state, _ = advance_motion(state, report(later, 400), on_outer_evidence_dropped=reasons.append)
    assert not state.outer_departure_pending
    assert reasons == ["pending_expired"]
    _, events = play(state, report(later + 1, 460), report(later + 2, 520))
    assert outer_events(events) == []


def test_normal_stop_without_an_outside_candidate_logs_nothing():
    state, _ = play(departed(), report(4, 0))
    state, _ = play(state, report(5, 0, north=100, speed=0, area=Area.BERTH, area_id="P#2"))
    reasons = []
    state, _ = advance_motion(
        state, report(6, 0, north=100, speed=0, area=Area.BERTH, area_id="P#2"),
        on_outer_evidence_dropped=reasons.append,
    )
    assert state.phase is MotionPhase.BERTHED
    assert reasons == []
