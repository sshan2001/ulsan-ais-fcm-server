from datetime import UTC, datetime, timedelta
from math import degrees

import pytest

from motion_integration import MotionTracker
from motion_judgment import EventKind, MotionPhase, MotionState


START = datetime(2026, 11, 29, 3, tzinfo=UTC)
MMSI = "900000103"
POSITION = (35.531730, 129.373200)
WATCH = {"sample-phone": {"ships": ["SAMPLE STAR"]}}


def report(minute, *, metres_north=0, speed=0.0, name="SAMPLE STAR", mmsi=MMSI, sign="AB-12"):
    return {
        "aisVsslNm": name,
        "aisMmsi": mmsi,
        "callSign": sign,
        "updtTm": (START + timedelta(hours=9, minutes=minute)).strftime("%Y-%m-%d %H:%M:%S"),
        "lat": POSITION[0] + degrees(metres_north / 6_371_000),
        "lot": POSITION[1],
        "sog": speed,
    }


def observe(tracker, rows, minute, *, zone="berth", watch=WATCH, pilots=(), **kwargs):
    return tracker.observe(
        rows, pilots, watch, START + timedelta(minutes=minute),
        resolve_zone=lambda *_: {"zoneType": zone, "selectedZone": "SAMPLE ZONE"}, **kwargs,
    )


def unrelated_report(minute):
    return report(minute, name="UNRELATED SHIP", mmsi="900000999", sign="ZZ99")


def test_restored_old_s_oil_label_follows_the_stored_position():
    tracker = MotionTracker()
    state = MotionState(MotionPhase.BERTHED, START, (35.39887, 129.39582), "S.OIL_B#2 부이")
    tracker.restore(MMSI, state, restored_at=START)
    assert tracker.states[MMSI].area_id == "S.OIL_B#1 부이"
    assert tracker.states[MMSI].reference_position == state.reference_position


def test_restore_keeps_the_last_confirmed_berth_and_ignores_its_duplicate_report():
    tracker = MotionTracker()
    confirmed_at = START + timedelta(minutes=1)
    state = MotionState(MotionPhase.BERTHED, confirmed_at, POSITION, "SAMPLE ZONE")
    tracker.restore(MMSI, state, names=("sample star",), call_signs=("ab-12",), restored_at=confirmed_at)

    assert observe(tracker, [report(1)], 2) == []
    [first_outside] = observe(tracker, [report(2, metres_north=22, speed=0.3)], 3)
    assert first_outside.previous == state
    assert first_outside.events == ()
    [second] = observe(tracker, [report(2.5, metres_north=29, speed=0.4)], 3.5)
    assert second.events == ()
    [departure] = observe(tracker, [report(3, metres_north=37, speed=0.5)], 4)
    assert [event.kind for event in departure.events] == [EventKind.DEPARTURE]
    assert departure.previous.reference_position == POSITION
    assert departure.identity == MMSI
    assert departure.names == ("SAMPLE STAR",)
    assert departure.call_signs == ("AB12",)


def test_restore_discards_unconfirmed_candidate_and_keeps_confirmed_anchor():
    original = MotionTracker()
    observe(original, [report(0)], 0, zone="anchorage", quiet_names=("SAMPLE STAR",))
    [anchored] = observe(original, [report(1)], 1, zone="anchorage")
    assert anchored.state.phase is MotionPhase.ANCHORED
    assert anchored.events == ()
    [first_outside] = observe(original, [report(2, metres_north=260, speed=0.4)], 2, zone="anchorage")
    assert first_outside.events == ()
    restarted = MotionTracker()
    restarted.restore(
        MMSI, first_outside.state, names=anchored.names, call_signs=anchored.call_signs,
        restored_at=START + timedelta(minutes=2),
    )

    [after_restart] = observe(restarted, [report(3, metres_north=270, speed=0.4)], 3, zone="anchorage")
    assert after_restart.state.phase is MotionPhase.ANCHORED
    assert after_restart.events == ()
    [second_outside] = observe(restarted, [report(4, metres_north=302, speed=0.5)], 4, zone="anchorage")
    assert second_outside.state.phase is MotionPhase.ANCHORED
    assert second_outside.events == ()
    [departure] = observe(restarted, [report(5, metres_north=316, speed=0.5)], 5, zone="anchorage")
    assert [event.kind for event in departure.events] == [EventKind.ANCHORAGE_DEPARTURE]


def test_restore_keeps_outer_departure_pending_but_requires_new_boundary_observations():
    def collect(tracker, minute, distance):
        return observe(
            tracker, [report(minute, metres_north=100 + 100 * minute, speed=6.0)], minute,
            zone="broad_area", outside_managed_distance=lambda *_: distance,
        )

    original = MotionTracker()
    original.restore(
        MMSI, MotionState(MotionPhase.DEPARTING, START, outer_departure_pending=True),
        names=("SAMPLE STAR",), restored_at=START,
    )
    collect(original, 1, 0)
    [first_outside] = collect(original, 2, 350)
    assert first_outside.events == ()
    assert first_outside.state.outer_departure_pending is True

    restarted = MotionTracker()
    restarted.restore(MMSI, first_outside.state, names=first_outside.names, restored_at=START + timedelta(minutes=2))
    [without_restart] = collect(original, 3, 410)
    assert [event.kind for event in without_restart.events] == [EventKind.OUTER_DEPARTURE]
    [after_restart] = collect(restarted, 3, 410)
    assert after_restart.events == ()
    assert after_restart.state.outer_departure_pending is True

    [new_candidate] = collect(restarted, 4, 470)
    assert new_candidate.events == ()
    [new_crossing] = collect(restarted, 5, 530)
    assert [event.kind for event in new_crossing.events] == [EventKind.OUTER_DEPARTURE]
    assert new_crossing.state.outer_departure_pending is False


def test_tracker_logs_the_ship_and_reason_once_when_outer_departure_evidence_expires(capsys):
    tracker = MotionTracker()
    tracker.restore(MMSI, MotionState(MotionPhase.DEPARTING, START, outer_departure_pending=True),
                    names=("SAMPLE STAR",), restored_at=START)

    for minute, distance in ((1, 0), (17, 320), (28, 321), (29, 324)):
        observe(tracker, [report(minute, metres_north=500 + minute, speed=6)], minute,
                zone="broad_area", outside_managed_distance=lambda *_: distance)

    logs = [line for line in capsys.readouterr().out.splitlines() if line.startswith("OUTER DEPARTURE evidence dropped:")]
    assert logs == [
        "OUTER DEPARTURE evidence dropped: SAMPLE STAR inside_window_expired",
        "OUTER DEPARTURE evidence dropped: SAMPLE STAR confirmation_window_expired",
    ]


def test_tracker_logs_discarded_outer_departure_evidence_once_when_the_signal_is_lost(capsys):
    tracker = MotionTracker()
    tracker.restore(MMSI, MotionState(MotionPhase.DEPARTING, START, outer_departure_pending=True),
                    names=("SAMPLE STAR",), restored_at=START)
    observe(tracker, [report(1, metres_north=500, speed=6)], 1,
            zone="broad_area", outside_managed_distance=lambda *_: 0)
    observe(tracker, [report(2, metres_north=1000, speed=6)], 2,
            zone="broad_area", outside_managed_distance=lambda *_: 320)
    for minute in (3, 24 * 60 + 3, 24 * 60 + 4):
        observe(tracker, [unrelated_report(minute)], minute)

    assert tracker.states[MMSI].phase is MotionPhase.SIGNAL_LOST
    assert capsys.readouterr().out.splitlines() == ["OUTER DEPARTURE evidence dropped: SAMPLE STAR signal_lost"]


def test_restored_aliases_and_call_sign_select_a_vessel_even_if_the_live_name_changes():
    tracker = MotionTracker()
    state = MotionState(MotionPhase.APPROACH, START)
    tracker.restore(MMSI, state, names=(" Prior-Name ",), call_signs=("AB-12",), restored_at=START)

    [update] = observe(
        tracker, [report(1, name="NEW NAME", mmsi="")], 1, watch={},
        pilots=[{"shipName": "PRIOR NAME", "callSign": "ab12"}],
    )
    assert update.identity == MMSI
    assert update.names == ("NEW NAME", "PRIOR-NAME")
    assert update.call_signs == ("AB12",)
    assert update.previous == state


def test_signal_loss_is_exported_once_without_a_new_ais_timestamp():
    tracker = MotionTracker()
    tracker.restore(
        MMSI, MotionState(MotionPhase.ANCHORED, START, POSITION, "SAMPLE ZONE"),
        names=("SAMPLE STAR",), call_signs=("AB12",), restored_at=START,
    )

    assert observe(tracker, [unrelated_report(1)], 1) == []
    assert tracker.signal_losses == ()
    assert observe(tracker, [unrelated_report(1441)], 1441) == []
    [loss] = tracker.signal_losses
    assert loss.identity == MMSI
    assert loss.names == ("SAMPLE STAR",)
    assert loss.call_signs == ("AB12",)
    assert loss.state.phase is MotionPhase.SIGNAL_LOST
    assert loss.state.last_observed_at == START

    assert observe(tracker, [unrelated_report(1442)], 1442) == []
    assert tracker.signal_losses == ()


def test_missing_start_checkpoint_is_exported_once_before_the_24_hour_loss():
    tracker = MotionTracker()
    tracker.restore(
        MMSI, MotionState(MotionPhase.ANCHORED, START, POSITION, "SAMPLE ZONE"),
        names=("sample star",), call_signs=("ab-12",), restored_at=START,
    )
    assert tracker.missing_starts == tracker.signal_losses == ()

    assert observe(tracker, [unrelated_report(1)], 1) == []
    [begin] = tracker.missing_starts
    assert begin.identity == MMSI
    assert begin.names == ("SAMPLE STAR",)
    assert begin.call_signs == ("AB12",)
    assert begin.state.phase is MotionPhase.ANCHORED
    assert begin.state.last_observed_at == START
    assert begin.state.missing_since == START + timedelta(minutes=1)
    assert tracker.signal_losses == ()

    observe(tracker, [unrelated_report(2)], 2)
    assert tracker.missing_starts == tracker.signal_losses == ()
    observe(tracker, [unrelated_report(1441)], 1441)
    assert tracker.missing_starts == ()
    assert len(tracker.signal_losses) == 1
    observe(tracker, [unrelated_report(1442)], 1442)
    assert tracker.missing_starts == tracker.signal_losses == ()


def test_saved_missing_start_survives_restart_midway_through_24_hours():
    first = MotionTracker()
    first.restore(
        MMSI, MotionState(MotionPhase.BERTHED, START, POSITION, "SAMPLE ZONE"),
        names=("SAMPLE STAR",), restored_at=START,
    )
    observe(first, [unrelated_report(1)], 1)
    [begin] = first.missing_starts

    restarted = MotionTracker()
    restarted.restore(
        begin.identity, begin.state, names=begin.names, call_signs=begin.call_signs,
        restored_at=START + timedelta(hours=12),
    )
    for minute in (720, 1440):
        observe(restarted, [unrelated_report(minute)], minute)
        assert restarted.missing_starts == restarted.signal_losses == ()
        assert restarted.states[MMSI].missing_since == START + timedelta(minutes=1)
    observe(restarted, [unrelated_report(1441)], 1441)
    [lost] = restarted.signal_losses
    assert lost.state.missing_since == begin.state.missing_since
    assert lost.state.phase is MotionPhase.SIGNAL_LOST
    assert restarted.missing_starts == ()


@pytest.mark.parametrize("rows", [[], [None, {}], [{"aisVsslNm": "UNKNOWN"}], [{"aisVsslNm": "---"}]])
def test_empty_or_nameless_feed_cannot_start_or_confirm_missing(rows):
    tracker = MotionTracker()
    initial = MotionState(MotionPhase.BERTHED, START, POSITION, "SAMPLE ZONE")
    tracker.restore(MMSI, initial, names=("SAMPLE STAR",), restored_at=START)
    for minute in (1, 1441):
        observe(tracker, rows, minute)
        assert tracker.states[MMSI] == initial
        assert tracker.missing_starts == tracker.signal_losses == ()

    # A later successful list can start absence, but the outage did not start its clock.
    observe(tracker, [unrelated_report(1442)], 1442)
    [begin] = tracker.missing_starts
    assert begin.state.missing_since == START + timedelta(minutes=1442)
    observe(tracker, rows, 2882)
    assert tracker.states[MMSI] == begin.state
    assert tracker.missing_starts == tracker.signal_losses == ()


def test_nameless_feed_still_advances_an_identified_vessel_without_marking_others_missing():
    tracker = MotionTracker()
    tracker.restore(
        MMSI, MotionState(MotionPhase.BERTHED, START, POSITION, "SAMPLE ZONE"),
        names=("SAMPLE STAR",), restored_at=START,
    )
    tracker.restore(
        "900000104", MotionState(MotionPhase.BERTHED, START, POSITION, "SAMPLE ZONE"),
        names=("OTHER SHIP",), restored_at=START,
    )
    watch = {"phone": {"ships": [MMSI, "OTHER SHIP"]}}
    [update] = observe(tracker, [report(1, name="")], 1, watch=watch)
    assert update.identity == MMSI
    assert update.state.last_observed_at == START + timedelta(minutes=1)
    assert tracker.states["900000104"].missing_since is None
    assert tracker.missing_starts == tracker.signal_losses == ()


def test_fresh_return_clears_missing_start_and_a_later_absence_opens_a_new_one():
    tracker = MotionTracker()
    tracker.restore(
        MMSI, MotionState(MotionPhase.BERTHED, START, POSITION, "SAMPLE ZONE"),
        names=("SAMPLE STAR",), restored_at=START,
    )
    observe(tracker, [unrelated_report(1)], 1)
    [begin] = tracker.missing_starts
    [returned] = observe(tracker, [report(2)], 2)
    assert returned.previous.missing_since == begin.state.missing_since
    assert returned.state.missing_since is None
    assert tracker.missing_starts == tracker.signal_losses == ()
    observe(tracker, [unrelated_report(3)], 3)
    [again] = tracker.missing_starts
    assert again.state.missing_since == START + timedelta(minutes=3)


def test_restoring_older_state_never_rewinds_live_observations():
    tracker = MotionTracker()
    observe(tracker, [report(1)], 1)
    [live] = observe(tracker, [report(2)], 2)
    tracker.restore(MMSI, MotionState(MotionPhase.APPROACH, START), restored_at=START)

    assert tracker.states[MMSI] == live.state


def test_mmsi_promotion_survives_a_duplicate_observation_until_the_next_checkpoint():
    tracker = MotionTracker()
    anonymous = "name:SAMPLESTAR"
    state = MotionState(MotionPhase.BERTHED, START, POSITION, "SAMPLE ZONE")
    tracker.restore(anonymous, state, names=("SAMPLE STAR",), call_signs=("AB12",), restored_at=START)

    assert observe(tracker, [report(0)], 1) == []
    [update] = observe(tracker, [report(2)], 2)
    assert update.identity == MMSI
    assert update.promoted_from == anonymous
    assert update.previous == state
    assert update.events == ()

    [later] = observe(tracker, [report(3)], 3)
    assert later.promoted_from is None
