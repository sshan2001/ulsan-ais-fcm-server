"""Per-ship timeline (2026-11-30): motion events and pilot plan/P.O.B changes with times, kept 180 days / 500 items."""

import threading
from datetime import UTC, datetime, timedelta

from motion_judgment import EventKind, MotionEvent
from ship_timeline import FirestoreTimelineStore, MemoryTimelineStore, ShipTimeline
from tests.test_motion_storage import FakeDocument, FakeFirestore

T0 = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)  # 한국 09:00


def row(ship="KEOYOUNG SUN 3", time="11:00", status="", origin="E-2", dest="SOIL#2", day="오늘"):
    return {"shipName": ship, "time": time, "status": status, "from": origin, "to": dest, "dayLabel": day}


def kinds(timeline, name, now=T0 + timedelta(hours=6)):
    return [entry.kind for entry in timeline.items_for(name, now)]


def test_motion_events_are_recorded_in_time_order():
    timeline = ShipTimeline(MemoryTimelineStore())
    timeline.record_motion("STENA", [
        MotionEvent(EventKind.BERTHED, T0 + timedelta(hours=1), "울산본항 4부두"),
        MotionEvent(EventKind.FAIRWAY_ENTERED, T0 + timedelta(minutes=30), "제1항로"),
    ], T0)
    assert kinds(timeline, "stena") == ["fairway_entered", "berthed"]
    assert timeline.items_for("STENA", T0)[1].place == "울산본항 4부두"


def test_same_pilot_row_every_minute_records_planned_once():
    timeline = ShipTimeline(MemoryTimelineStore())
    for minute in range(3):
        timeline.record_pilot([row()], T0 + timedelta(minutes=minute))
    assert kinds(timeline, "KEOYOUNG SUN3") == ["pilot_planned"]
    first = timeline.items_for("KEOYOUNG SUN3", T0)[0]
    assert (first.at, first.planned, first.origin, first.destination, first.date) == (T0, "11:00", "E-2", "SOIL#2", "2026-11-30")
    timeline.record_pilot([row(time="11:30")], T0 + timedelta(minutes=5))
    assert kinds(timeline, "KEOYOUNG SUN3") == ["pilot_planned", "pilot_planned"]


def test_tomorrow_board_row_is_dated_tomorrow():
    timeline = ShipTimeline(MemoryTimelineStore())
    timeline.record_pilot([row(day="내일", time="02:00")], T0)
    assert timeline.items_for("KEOYOUNG SUN 3", T0)[0].date == "2026-12-01"


def test_pob_recorded_once_when_status_becomes_pob():
    timeline = ShipTimeline(MemoryTimelineStore())
    timeline.record_pilot([row()], T0)
    timeline.record_pilot([row(status="P.O.B")], T0 + timedelta(minutes=64))
    timeline.record_pilot([row(status="P.O.B")], T0 + timedelta(minutes=65))
    entries = timeline.items_for("KEOYOUNG SUN 3", T0 + timedelta(hours=2))
    assert [e.kind for e in entries] == ["pilot_planned", "pilot_pob"]
    assert entries[1].at == T0 + timedelta(minutes=64)
    assert entries[1].source == "pilot"


def test_next_week_same_board_time_is_a_new_voyage():
    timeline = ShipTimeline(MemoryTimelineStore())
    timeline.record_pilot([row(time="07:00", status="P.O.B")], T0)
    next_week = T0 + timedelta(days=7)
    timeline.record_pilot([row(time="07:00")], next_week)
    timeline.record_pilot([row(time="07:00", status="P.O.B")], next_week + timedelta(hours=1))
    assert kinds(timeline, "KEOYOUNG SUN 3", next_week + timedelta(hours=2)) == [
        "pilot_planned", "pilot_pob", "pilot_planned", "pilot_pob",
    ]


def test_restart_does_not_log_the_same_pilot_plan_again():
    store = MemoryTimelineStore()
    before = ShipTimeline(store)
    before.record_pilot([row(status="P.O.B")], T0)
    before.flush(T0)

    after = ShipTimeline(store)  # server restarted: same forecast row comes in again
    after.record_pilot([row(status="P.O.B")], T0 + timedelta(hours=1))
    after.flush(T0 + timedelta(hours=1))
    entries = after.items_for("KEOYOUNG SUN 3", T0 + timedelta(hours=2))
    assert [(e.kind, e.at) for e in entries] == [("pilot_planned", T0), ("pilot_pob", T0)]


def test_restart_does_not_duplicate_a_plan_first_seen_on_tomorrows_board():
    store = MemoryTimelineStore()
    before = ShipTimeline(store)
    before.record_pilot([row(day="내일", time="02:00")], T0)  # 12-01 02:00 plan, seen 11-30 09:00
    before.flush(T0)
    after = ShipTimeline(store)  # restarted 30 hours later; the board now says 오늘
    later = T0 + timedelta(hours=30)
    after.record_pilot([row(day="오늘", time="02:00")], later)
    assert [(e.kind, e.at) for e in after.items_for("KEOYOUNG SUN 3", later)] == [("pilot_planned", T0)]


def test_pilot_row_without_route_has_empty_place():
    timeline = ShipTimeline(MemoryTimelineStore())
    timeline.record_pilot([row(origin="-", dest="-")], T0)
    entry = timeline.items_for("KEOYOUNG SUN 3", T0)[0]
    assert (entry.place, entry.origin, entry.destination) == ("", "", "")


def test_keeps_180_days_and_500_items():
    timeline = ShipTimeline(MemoryTimelineStore())
    old = MotionEvent(EventKind.ANCHORED, T0 - timedelta(days=181), "E1 묘박지")
    timeline.record_motion("A", [old], T0)
    assert kinds(timeline, "A", T0) == []
    events = [MotionEvent(EventKind.ANCHORED, T0 + timedelta(minutes=i), "E1") for i in range(520)]
    timeline.record_motion("B", events, T0)
    items = timeline.items_for("B", T0 + timedelta(days=1))
    assert len(items) == 500
    assert items[0].at == T0 + timedelta(minutes=20)


def test_duplicate_motion_event_is_not_stored_twice():
    timeline = ShipTimeline(MemoryTimelineStore())
    event = MotionEvent(EventKind.BERTHED, T0, "4부두")
    timeline.record_motion("A", [event], T0)
    timeline.record_motion("A", [event], T0 + timedelta(minutes=1))
    assert kinds(timeline, "A") == ["berthed"]


class FlakyStore(MemoryTimelineStore):
    def __init__(self):
        super().__init__()
        self.fail_load = True
        self.saves = []
        self.loads = []

    def load(self, key):
        self.loads.append(key)
        if self.fail_load:
            raise RuntimeError("offline")
        return super().load(key)

    def save(self, key, name, items):
        self.saves.append((key, name, len(items)))
        super().save(key, name, items)


def test_does_not_write_before_successful_load():
    store = FlakyStore()
    store._docs["OLDSHIP"] = ("OLD SHIP", [
        {"kind": "berthed", "at": (T0 - timedelta(days=1)).isoformat(), "place": "4부두", "source": "ais"},
    ])
    timeline = ShipTimeline(store)
    timeline.record_motion("OLD SHIP", [MotionEvent(EventKind.DEPARTURE, T0, "4부두")], T0)
    timeline.flush(T0)
    assert store.saves == []
    assert kinds(timeline, "OLD SHIP", T0 + timedelta(minutes=1)) == ["departure"]

    store.fail_load = False
    timeline.flush(T0 + timedelta(minutes=7))  # retry after the 5 minute back-off
    assert store.saves == [("OLDSHIP", "OLD SHIP", 2)]
    assert kinds(timeline, "OLD SHIP", T0 + timedelta(minutes=8)) == ["berthed", "departure"]


def test_loads_only_the_ship_that_is_asked_for():
    store = FlakyStore()
    store.fail_load = False
    store._docs["AAAAA"] = ("AAAAA", [{"kind": "berthed", "at": T0.isoformat(), "place": "1", "source": "ais"}])
    store._docs["BBBBB"] = ("BBBBB", [{"kind": "berthed", "at": T0.isoformat(), "place": "2", "source": "ais"}])
    timeline = ShipTimeline(store)
    assert kinds(timeline, "AAAAA") == ["berthed"]
    assert store.loads == ["AAAAA"]


def test_entry_added_while_saving_is_saved_on_the_next_flush():
    store = MemoryTimelineStore()
    timeline = ShipTimeline(store)
    timeline.record_motion("A", [MotionEvent(EventKind.ANCHORED, T0, "E1")], T0)
    original_save = store.save
    added = []

    def save_and_race(key, name, items):
        if not added:  # another thread records while this save is in flight
            added.append(True)
            worker = threading.Thread(target=timeline.record_motion, args=(
                "A", [MotionEvent(EventKind.BERTHED, T0 + timedelta(hours=1), "4부두")], T0))
            worker.start()
            worker.join()
        original_save(key, name, items)

    store.save = save_and_race
    timeline.flush(T0)
    timeline.flush(T0 + timedelta(seconds=1))
    assert [item["kind"] for item in store.load("A")[1]] == ["anchored", "berthed"]


def test_pilot_and_ais_names_that_differ_are_joined():
    timeline = ShipTimeline(MemoryTimelineStore())
    timeline.record_pilot([row(ship="KMTC BANGKOK")], T0)
    timeline.record_motion("KMTC BANGKOK 0", [MotionEvent(EventKind.BERTHED, T0 + timedelta(hours=1), "신항")], T0)
    assert kinds(timeline, "KMTC BANGKOK") == ["pilot_planned", "berthed"]
    assert kinds(timeline, "KMTC BANGKOK 0") == ["pilot_planned", "berthed"]


class GettableDocument(FakeDocument):
    def get(self, *, timeout, retry):
        assert timeout > 0 and retry is None
        data = self.database.docs.get((self.collection, self.key))

        class Snapshot:
            exists = data is not None

            def to_dict(self_inner):
                return dict(data or {})

        return Snapshot()


class GettableFirestore(FakeFirestore):
    def collection(self, name):
        outer = self

        class Collection:
            def document(self, key):
                return GettableDocument(outer, name, key)

        return Collection()


def test_firestore_document_round_trip():
    database = GettableFirestore()
    timeline = ShipTimeline(FirestoreTimelineStore(database))
    timeline.record_pilot([row(status="P.O.B")], T0)
    timeline.flush(T0)
    assert any(collection == "ship_timeline_v1" for collection, _ in database.writes)

    reloaded = ShipTimeline(FirestoreTimelineStore(database))
    assert kinds(reloaded, "KEOYOUNG SUN 3") == ["pilot_planned", "pilot_pob"]
