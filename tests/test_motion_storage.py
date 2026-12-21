from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from motion_integration import MotionTracker
from motion_judgment import EventKind, MotionEvent, MotionPhase, MotionState
from motion_storage import (
    BerthingTrip,
    FirestoreMotionStore,
    MemoryMotionStore,
    MotionPersistence,
    StoredMotion,
    TransitionRecord,
)


REPORTED_AT = datetime(2026, 11, 29, 3, 8, tzinfo=UTC)
STATE_COLLECTION = "motion_states_v1"
TRIP_COLLECTION = "berthing_trips_v1"


def test_buoy_radius_survives_storage_and_legacy_documents_still_load():
    from motion_storage import _decode_state, _encode_state
    state = MotionState(MotionPhase.BERTHED, REPORTED_AT, reference_position=(35.399, 129.393),
                        area_id="S.OIL_B#1 부이", buoy_radius_m=470)
    data = _encode_state(StoredMotion(identity="900000101", state=state))
    assert _decode_state(data).state == state
    del data["buoyRadiusM"]
    assert _decode_state(data).state.buoy_radius_m is None


class FakeSnapshot:
    def __init__(self, key, data):
        self.id = key
        self.data = data

    def to_dict(self):
        return self.data.copy()


class FakeDocument:
    def __init__(self, database, collection, key):
        self.database = database
        self.collection = collection
        self.key = key

    def set(self, data, *, timeout, retry):
        assert timeout > 0
        assert retry is None
        self.database.writes.append((self.collection, self.key))
        self.database.docs[self.collection, self.key] = data.copy()


class FakeCollection:
    def __init__(self, database, name, constraint=None):
        self.database = database
        self.name = name
        self.constraint = constraint

    def document(self, key):
        assert key and "/" not in key
        return FakeDocument(self.database, self.name, key)

    def where(self, field=None, operator=None, value=None, *, filter=None):
        if filter is not None:
            field, operator, value = filter.field_path, filter.op_string, filter.value
        assert (field, operator) == ("berthedAt", ">=")
        return FakeCollection(self.database, self.name, (field, operator, value))

    def stream(self, *, timeout, retry):
        assert timeout > 0
        self.database.reads.append((self.name, self.constraint))
        for (collection, key), data in self.database.docs.items():
            if collection != self.name:
                continue
            if self.constraint:
                field, _, minimum = self.constraint
                if data.get(field, datetime.min.replace(tzinfo=UTC)) < minimum:
                    continue
            yield FakeSnapshot(key, data)


class FakeFirestore:
    def __init__(self):
        self.docs = {}
        self.reads = []
        self.writes = []

    def collection(self, name):
        return FakeCollection(self, name)


def stored_state(delivery="pending"):
    return StoredMotion(
        identity="900000103",
        state=MotionState(
            phase=MotionPhase.ANCHORED,
            last_observed_at=REPORTED_AT,
            reference_position=(35.45, 129.40),
            area_id="M1",
            anchorage_radius_m=272.5,
        ),
        names=("SAMPLE STAR",),
        call_signs=("D7TEST",),
        transitions=(TransitionRecord("900000103-anchor-0308", EventKind.ANCHORED, REPORTED_AT, "M1", delivery),),
    )


def trip(trip_id, berthed_at):
    return BerthingTrip(
        trip_id, "SAMPLE STAR", berthed_at - timedelta(minutes=42), berthed_at,
        "MB1", "울산본항 1부두", "본항", 121.2, "Asia/Seoul",
    )


@pytest.mark.parametrize("delivery", ["pending", "sending", "sent", "not_sent", "unconfirmed"])
def test_firestore_restores_confirmed_state_reference_and_delivery_status(delivery):
    firestore = FakeFirestore()
    record = stored_state(delivery)
    FirestoreMotionStore(firestore).save_state(record)

    restored = FirestoreMotionStore(firestore).load_states()

    assert restored == [record]
    assert firestore.reads == [(STATE_COLLECTION, None)]
    assert len(firestore.writes) == 1
    assert firestore.writes[0][0] == STATE_COLLECTION


def test_firestore_motion_documents_without_outer_departure_flag_restore_as_not_pending():
    firestore = FakeFirestore()
    store = FirestoreMotionStore(firestore)
    record = stored_state("sent")
    store.save_state(record)
    [document] = firestore.docs.values()
    document.pop("outerDeparturePending", None)

    [restored] = FirestoreMotionStore(firestore).load_states()

    assert restored.state.outer_departure_pending is False
    assert restored == record


@pytest.mark.parametrize("pending", [True, False])
def test_outer_departure_status_survives_a_firestore_checkpoint_and_tracker_restart(pending):
    firestore = FakeFirestore()
    store = FirestoreMotionStore(firestore)
    record = stored_state("sent")
    state = MotionState(MotionPhase.DEPARTING, REPORTED_AT, outer_departure_pending=True)
    writer = MotionPersistence(store)
    writer.prepare(MotionTracker(), REPORTED_AT)
    writer.checkpoint(record.identity, state, record.names, record.call_signs, REPORTED_AT)
    if not pending:
        completed = REPORTED_AT + timedelta(minutes=1)
        state = replace(state, last_observed_at=completed, outer_departure_pending=False)
        writer.checkpoint(record.identity, state, record.names, record.call_signs, completed)

    [document] = firestore.docs.values()
    assert document["outerDeparturePending"] is pending
    restarted = MotionTracker()
    MotionPersistence(FirestoreMotionStore(firestore)).prepare(restarted, REPORTED_AT + timedelta(minutes=2))

    assert restarted.states[record.identity].outer_departure_pending is pending


def test_transition_ids_use_the_actual_observation_instant_independently_of_delivery_status():
    utc_event = MotionEvent(EventKind.ANCHORED, REPORTED_AT, "M1")
    kst = timezone(timedelta(hours=9))
    kst_event = replace(utc_event, observed_at=REPORTED_AT.astimezone(kst))
    pending = TransitionRecord.for_event("900000103", utc_event, "pending")
    sent = TransitionRecord.for_event("900000103", kst_event, "sent")

    assert pending.id == sent.id
    assert pending.id != TransitionRecord.for_event("900000104", utc_event, "pending").id
    later = replace(utc_event, observed_at=REPORTED_AT + timedelta(minutes=1))
    assert pending.id != TransitionRecord.for_event("900000103", later, "pending").id
    departure = replace(utc_event, kind=EventKind.ANCHORAGE_DEPARTURE)
    assert pending.id != TransitionRecord.for_event("900000103", departure, "pending").id


def test_firestore_delivery_update_reuses_vessel_document_and_replaces_status():
    firestore = FakeFirestore()
    store = FirestoreMotionStore(firestore)
    pending = stored_state()
    sent = replace(pending, transitions=(replace(pending.transitions[0], delivery="sent"),))
    store.save_state(pending)
    store.save_state(sent)

    assert len(firestore.writes) == 2
    assert firestore.writes[0] == firestore.writes[1]
    assert FirestoreMotionStore(firestore).load_states() == [sent]


def test_firestore_skips_a_corrupt_state_document_when_restoring_other_vessels():
    firestore = FakeFirestore()
    store = FirestoreMotionStore(firestore)
    record = stored_state("sent")
    store.save_state(record)
    firestore.docs[STATE_COLLECTION, "broken"] = {"phase": "unknown", "lastObservedAt": "broken"}

    assert FirestoreMotionStore(firestore).load_states() == [record]


def test_recent_firestore_trips_query_by_berthing_time_and_keep_one_document_per_trip():
    firestore = FakeFirestore()
    store = FirestoreMotionStore(firestore)
    cutoff = REPORTED_AT - timedelta(days=90)
    recent = trip("SAMPLE STAR/2026-11-29", REPORTED_AT.astimezone(timezone(timedelta(hours=9))))
    corrected = replace(recent, actual_berth="울산본항 2부두")
    boundary = trip("at-cutoff", cutoff)
    store.save_trip(recent)
    store.save_trip(corrected)
    store.save_trip(boundary)
    store.save_trip(trip("before-cutoff", cutoff - timedelta(seconds=1)))

    reloaded = FirestoreMotionStore(firestore).load_recent_trips(cutoff)

    assert {item.trip_id: item for item in reloaded} == {
        corrected.trip_id: corrected,
        boundary.trip_id: boundary,
    }
    assert firestore.reads == [(TRIP_COLLECTION, ("berthedAt", ">=", cutoff))]
    assert firestore.writes[0] == firestore.writes[1]
    assert len({key for collection, key in firestore.writes if collection == TRIP_COLLECTION}) == 3


def test_memory_store_defaults_to_empty_and_upserts_states_and_recent_trips():
    store = MemoryMotionStore()
    assert store.load_states() == []
    assert store.load_recent_trips(REPORTED_AT) == []

    pending = stored_state()
    sent = stored_state("sent")
    store.save_state(pending)
    store.save_state(sent)
    arriving = trip("one-trip", REPORTED_AT)
    store.save_trip(arriving)
    store.save_trip(replace(arriving, region="온산"))
    store.save_trip(trip("older", REPORTED_AT - timedelta(days=91)))

    assert store.load_states() == [sent]
    assert store.load_recent_trips(REPORTED_AT - timedelta(days=90)) == [replace(arriving, region="온산")]


def test_delayed_restore_does_not_overwrite_a_newer_saved_checkpoint():
    class InitiallyUnreadable(MemoryMotionStore):
        readable = False

        def load_states(self):
            if not self.readable:
                raise PermissionError("synthetic failure to read saved motion")
            return super().load_states()

    store = InitiallyUnreadable()
    saved = stored_state("sent")
    store.save_state(saved)
    tracker = MotionTracker()
    persistence = MotionPersistence(store)
    older = MotionState(MotionPhase.APPROACH, REPORTED_AT - timedelta(minutes=3))
    persistence.prepare(tracker, REPORTED_AT)
    tracker.restore(saved.identity, older, names=saved.names, restored_at=REPORTED_AT)
    persistence.checkpoint(saved.identity, older, saved.names, saved.call_signs, REPORTED_AT)

    store.readable = True
    retry_at = REPORTED_AT + timedelta(minutes=5)
    persistence.prepare(tracker, retry_at)
    persistence.flush(retry_at)

    assert store.load_states() == [saved]
    assert tracker.states[saved.identity] == saved.state


def test_failed_write_retries_only_the_latest_delivery_receipt():
    class TemporarilyUnavailable(MemoryMotionStore):
        def __init__(self):
            super().__init__()
            self.attempted_deliveries = []

        def save_state(self, record):
            self.attempted_deliveries.append(record.transitions[0].delivery)
            if len(self.attempted_deliveries) == 1:
                raise RuntimeError("synthetic quota error")
            super().save_state(record)

    store = TemporarilyUnavailable()
    persistence = MotionPersistence(store)
    persistence.prepare(MotionTracker(), REPORTED_AT)
    sending = stored_state("sending")
    sent = stored_state("sent")
    for record in (sending, sent):
        persistence.checkpoint(
            record.identity, record.state, record.names, record.call_signs, REPORTED_AT,
            transitions=record.transitions,
        )
    persistence.flush(REPORTED_AT + timedelta(minutes=1))
    assert store.attempted_deliveries == ["sending"]
    assert persistence.has_transition(sent.identity, sent.transitions[0].id)

    persistence.flush(REPORTED_AT + timedelta(minutes=5))
    persistence.flush(REPORTED_AT + timedelta(minutes=6))
    assert store.attempted_deliveries == ["sending", "sent"]
    assert store.load_states() == [sent]


def test_new_berthing_metadata_is_optional_and_round_trips_in_firestore():
    firestore = FakeFirestore()
    store = FirestoreMotionStore(firestore)
    original = trip("original", REPORTED_AT)
    learned = replace(
        trip("learned", REPORTED_AT), planned_berth="울산본항 1부두",
        berth_key="port-berth-one", planned_berth_code="P#1",
    )
    store.save_trip(original)
    store.save_trip(learned)
    assert store.load_recent_trips(REPORTED_AT) == [original, learned]


def test_trip_writes_retry_without_creating_a_second_sample():
    class Store(MemoryMotionStore):
        def __init__(self):
            super().__init__()
            self.attempts = []

        def save_trip(self, record):
            self.attempts.append(record.trip_id)
            if len(self.attempts) == 1:
                raise RuntimeError("synthetic quota error")
            super().save_trip(record)

    store = Store()
    tracker = MotionTracker()
    persistence = MotionPersistence(store)
    learned = trip("one-visit", REPORTED_AT)
    assert persistence.prepare(tracker, REPORTED_AT) == ()
    persistence.remember_trip(learned, REPORTED_AT)
    persistence.flush(REPORTED_AT + timedelta(minutes=4))
    assert store.attempts == [learned.trip_id]
    persistence.flush(REPORTED_AT + timedelta(minutes=5))

    assert store.attempts == [learned.trip_id, learned.trip_id]
    restarted = MotionPersistence(store)
    assert restarted.prepare(MotionTracker(), REPORTED_AT + timedelta(minutes=6)) == (learned,)
    assert restarted.prepare(MotionTracker(), REPORTED_AT + timedelta(minutes=7)) == ()


def test_stop_remembered_through_signal_loss_round_trips():
    from datetime import UTC, datetime

    from motion_judgment import MotionPhase, MotionState
    from motion_storage import StoredMotion, _decode_state, _encode_state

    at = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)
    state = MotionState(
        MotionPhase.SIGNAL_LOST, at, reference_position=(35.4, 129.5), area_id="E1",
        missing_since=at, signal_lost_at=at, held_before_loss=MotionPhase.ANCHORED,
    )
    restored = _decode_state(_encode_state(StoredMotion(identity="900000101", state=state))).state
    assert restored.held_before_loss is MotionPhase.ANCHORED
    assert restored.reference_position == (35.4, 129.5)
    old = _encode_state(StoredMotion(identity="900000101", state=state))
    del old["heldBeforeLoss"]
    assert _decode_state(old).state.held_before_loss is None
