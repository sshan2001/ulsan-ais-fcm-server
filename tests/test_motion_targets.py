from datetime import UTC, datetime, timedelta

from motion_integration import MotionTracker
from motion_judgment import EventKind, MotionPhase


START = datetime(2026, 11, 29, 3, tzinfo=UTC)
KST = "2026-11-29 12:"


def ais(name="SAMPLE STAR", mmsi="900000103", minute=0, **extra):
    return {
        "aisVsslNm": name,
        "aisMmsi": mmsi,
        "updtTm": f"{KST}{minute:02}:00",
        "lat": 35.5,
        "lot": 129.4,
        "sog": 0.1,
        **extra,
    }


def berth(lat, lon):
    return {"zoneType": "berth", "selectedZone": "울산본항 1부두"}


def observe(tracker, rows, pilots=(), watch=None, minute=0, **kwargs):
    return tracker.observe(
        rows, pilots, watch or {}, START + timedelta(minutes=minute), resolve_zone=berth, **kwargs,
    )


def test_targets_union_and_alias_mutes_resolve_by_exact_vessel():
    tracker = MotionTracker()
    rows = [ais(), ais("LEARNING STAR", "900000104"), ais("UNWATCHED STAR", "900000105")]
    watch = {
        "muted-alias": {"ships": ["Sample-Star", "900000103"], "notificationOffShips": ["sample star"]},
        "muted-mmsi": {"ships": ["SAMPLE STAR"], "notificationOffShips": ["MMSI 900000103"]},
        "enabled": {"ships": ["900000103", "SAMPLE STAR"], "notificationOffShips": ["UNWATCHED STAR"]},
    }
    updates = observe(tracker, rows, [{"shipName": "learning-star"}, {"shipName": "UNWATCHED"}], watch)
    by_mmsi = {update.mmsi: update for update in updates}
    assert set(by_mmsi) == {"900000103", "900000104"}
    watched = by_mmsi["900000103"]
    assert watched.ship_name == "SAMPLE STAR"
    assert set(watched.watch_names) == {"SAMPLE-STAR", "900000103", "SAMPLE STAR"}
    assert watched.recipient_tokens == ("enabled",)
    assert watched.muted_device_count == 2
    assert watched.zone == berth(35.5, 129.4)
    assert watched.observation.speed_knots == 0.1
    assert by_mmsi["900000104"].recipient_tokens == ()
    assert watched.pilot_rows == ()
    assert by_mmsi["900000104"].pilot_rows == ({"shipName": "learning-star"},)


def test_pilot_mmsi_and_unique_call_sign_disambiguate_duplicate_names():
    rows = [
        ais("DUPLICATE", "900000103", callSign="DS 111"),
        ais("DUPLICATE", "900000104", callSign="DS 222"),
    ]
    tracker = MotionTracker()
    assert not observe(tracker, rows, [{"shipName": "DUPLICATE"}])
    assert not observe(tracker, rows, [{"shipName": "DUPLICATE", "callSign": "WRONG"}])
    updates = observe(tracker, rows, [{"shipName": "DUPLICATE", "callSign": "ds-222"}])
    assert [record.mmsi for record in updates] == ["900000104"]
    updates = observe(
        tracker, rows, [{"mmsi": "900000103", "shipName": "NOT THE SAME", "callSign": "DS222"}],
    )
    assert [record.mmsi for record in updates] == ["900000103"]


def test_name_only_watch_does_not_send_to_ambiguous_vessels():
    tracker = MotionTracker()
    rows = [ais("SAME SHIP", "900000103"), ais("same-ship", "900000104")]
    watch = {
        "name-only": {"ships": ["SAME SHIP"]},
        "by-id": {"ships": ["900000104"]},
    }
    [update] = observe(tracker, rows, [{"shipName": "SAME SHIP"}], watch=watch)
    assert update.mmsi == "900000104"
    assert update.recipient_tokens == ("by-id",)
    assert update.pilot_rows == ()


def test_only_newest_source_report_counts_even_with_reversed_duplicate_rows():
    tracker = MotionTracker()
    watch = {"phone": {"ships": ["SAMPLE STAR"]}}
    newest = ais(minute=2)
    [initial] = observe(
        tracker,
        [newest, ais(minute=1), ais(minute=3, updtTm="bad", fetchedAt="2026-11-29T03:09:00Z")],
        watch=watch,
        minute=3,
        quiet_names={"sample-star"},
    )
    assert initial.raw == newest
    assert initial.baseline
    assert not initial.events
    assert initial.state.last_observed_at == START + timedelta(minutes=2)
    assert not observe(tracker, [newest, ais(minute=1)], watch=watch, minute=4)
    assert tracker.matched_watch_names == ("SAMPLE STAR",)
    [updated] = observe(tracker, [ais(minute=5)], watch=watch, minute=5)
    assert not updated.events
    assert updated.previous == initial.state
    assert updated.state.phase is MotionPhase.BERTHED


def test_missing_mmsi_temporarily_resolves_to_existing_unique_identity():
    tracker = MotionTracker()
    watch = {"phone": {"ships": ["sample-star"]}}
    [first] = observe(tracker, [ais()], watch=watch)
    [second] = observe(tracker, [ais(mmsi="", minute=1)], watch=watch, minute=1)
    assert second.mmsi == "900000103"
    assert second.previous == first.state
    assert {event.kind for event in second.events} == {EventKind.BERTHED}
    assert set(tracker.states) == {"900000103"}


def test_known_mmsi_can_reuse_a_unique_previous_anonymous_name():
    tracker = MotionTracker()
    watch = {"phone": {"ships": ["sample-star"]}}
    [first] = observe(tracker, [ais(mmsi="")], watch=watch)
    assert first.mmsi == "-"
    [second] = observe(tracker, [ais(minute=1)], watch=watch, minute=1)
    assert second.mmsi == "900000103"
    assert second.previous == first.state
    assert {event.kind for event in second.events} == {EventKind.BERTHED}
    assert set(tracker.states) == {"900000103"}


def test_still_watched_absence_differs_from_invalid_report_and_unselection():
    tracker = MotionTracker()
    watch = {"phone": {"ships": ["sample-star"]}}
    observe(tracker, [ais()], watch=watch)
    observe(tracker, [ais(minute=1, updtTm="-")], watch=watch, minute=1)
    assert tracker.states["900000103"].missing_since is None
    observe(tracker, [], minute=2)
    assert tracker.states["900000103"].missing_since is None
    # A populated successful list distinguishes this one ship's absence from a feed outage.
    other_ship = [ais("UNRELATED SHIP", "900000999")]
    observe(tracker, other_ship, watch=watch, minute=3)
    observe(tracker, other_ship, watch=watch, minute=1443)
    assert tracker.states["900000103"].phase is MotionPhase.SIGNAL_LOST


def test_same_call_sign_with_conflicting_known_name_does_not_add_pilot_vessel():
    tracker = MotionTracker()
    rows = [ais("ALPHA", callSign="DS111"), ais("BETA", "900000104", callSign="DS222")]
    assert not observe(tracker, rows, [{"shipName": "BETA", "callSign": "DS111"}])


def test_valid_secondary_mmsi_beats_unusable_primary_field():
    tracker = MotionTracker()
    [update] = observe(
        tracker, [ais(mmsi="not an MMSI", mmsiNo="900000103")],
        watch={"phone": {"ships": ["900000103"]}},
    )
    assert update.mmsi == "900000103"
