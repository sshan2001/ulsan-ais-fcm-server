from datetime import UTC, datetime, timedelta
from math import degrees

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


def test_restore_keeps_the_last_confirmed_berth_and_ignores_its_duplicate_report():
    tracker = MotionTracker()
    confirmed_at = START + timedelta(minutes=1)
    state = MotionState(MotionPhase.BERTHED, confirmed_at, POSITION, "SAMPLE ZONE")
    tracker.restore(MMSI, state, names=("sample star",), call_signs=("ab-12",), restored_at=confirmed_at)

    assert observe(tracker, [report(1)], 2) == []
    [first_outside] = observe(tracker, [report(2, metres_north=22, speed=0.3)], 3)
    assert first_outside.previous == state
    assert first_outside.events == ()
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
    [first_outside] = observe(original, [report(2, metres_north=260, speed=0.2)], 2, zone="anchorage")
    restarted = MotionTracker()
    restarted.restore(
        MMSI, first_outside.state, names=anchored.names, call_signs=anchored.call_signs,
        restored_at=START + timedelta(minutes=2),
    )

    [after_restart] = observe(restarted, [report(3, metres_north=270, speed=0.4)], 3, zone="anchorage")
    assert after_restart.state.phase is MotionPhase.ANCHORED
    assert after_restart.events == ()
    [departure] = observe(restarted, [report(4, metres_north=280, speed=0.5)], 4, zone="anchorage")
    assert [event.kind for event in departure.events] == [EventKind.ANCHORAGE_DEPARTURE]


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

    assert observe(tracker, [], 1) == []
    assert tracker.signal_losses == ()
    assert observe(tracker, [], 1441) == []
    [loss] = tracker.signal_losses
    assert loss.identity == MMSI
    assert loss.names == ("SAMPLE STAR",)
    assert loss.call_signs == ("AB12",)
    assert loss.state.phase is MotionPhase.SIGNAL_LOST
    assert loss.state.last_observed_at == START

    assert observe(tracker, [], 1442) == []
    assert tracker.signal_losses == ()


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
