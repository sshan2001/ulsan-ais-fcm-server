"""Persist confirmed motion and berth-trip records without making storage authoritative."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import logging
from math import isfinite
from typing import TYPE_CHECKING, Callable, Protocol

from motion_judgment import EventKind, MotionEvent, MotionPhase, MotionState

if TYPE_CHECKING:
    from motion_integration import MotionTracker


_LOG = logging.getLogger(__name__)
_STATE_COLLECTION = "motion_states_v1"
_TRIP_COLLECTION = "berthing_trips_v1"
_RECENT_TRIPS = timedelta(days=90)
_RETRY_DELAY = timedelta(minutes=5)
_RPC_TIMEOUT = 2.0


def _document_key(identifier: str) -> str:
    return sha256(identifier.encode("utf-8")).hexdigest()


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected a timezone-aware timestamp")
    return value.astimezone(UTC)


def _optional_utc(value: datetime | None) -> datetime | None:
    return _utc(value) if value is not None else None


@dataclass(frozen=True)
class TransitionRecord:
    id: str
    kind: EventKind
    observed_at: datetime
    area_id: str | None = None
    delivery: str = "pending"

    @classmethod
    def for_event(cls, identity: str, event: MotionEvent, delivery: str) -> "TransitionRecord":
        key = _document_key(f"{identity}\n{event.kind.value}\n{_utc(event.observed_at).isoformat()}")
        return cls(key, event.kind, event.observed_at, event.area_id, delivery)


@dataclass(frozen=True)
class StoredMotion:
    identity: str
    state: MotionState
    names: tuple[str, ...] = ()
    call_signs: tuple[str, ...] = ()
    transitions: tuple[TransitionRecord, ...] = ()


@dataclass(frozen=True)
class BerthingTrip:
    trip_id: str
    ship_name: str
    pob_at: datetime
    berthed_at: datetime
    planned_berth: str
    actual_berth: str
    region: str
    loa_m: float | None = None
    time_zone: str = "Asia/Seoul"
    berth_key: str | None = None
    planned_berth_code: str | None = None


def _encode_state(record: StoredMotion) -> dict:
    state = record.state
    return {
        "identity": record.identity,
        "phase": state.phase.value,
        "lastObservedAt": _utc(state.last_observed_at),
        "referencePosition": None if state.reference_position is None else list(state.reference_position),
        "areaId": state.area_id,
        "anchorageRadiusM": state.anchorage_radius_m,
        "buoyRadiusM": state.buoy_radius_m,
        "missingSince": _optional_utc(state.missing_since),
        "signalLostAt": _optional_utc(state.signal_lost_at),
        "outerDeparturePending": state.outer_departure_pending,
        "departureAnchorage": state.departure_anchorage,
        "heldBeforeLoss": None if state.held_before_loss is None else state.held_before_loss.value,
        "names": list(record.names),
        "callSigns": list(record.call_signs),
        "transitions": [{
            "id": transition.id, "kind": transition.kind.value,
            "observedAt": _utc(transition.observed_at), "areaId": transition.area_id,
            "delivery": transition.delivery,
        } for transition in record.transitions],
    }


def _decode_state(data: dict) -> StoredMotion:
    identity = data["identity"]
    if not isinstance(identity, str) or not identity:
        raise ValueError("missing motion identity")
    phase = MotionPhase(data["phase"])
    position = data.get("referencePosition")
    if position is not None:
        lat, lon = position
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("invalid reference position")
        position = (float(lat), float(lon))
    elif phase in (MotionPhase.BERTHED, MotionPhase.ANCHORED):
        raise ValueError("missing reference position for a stopped ship")
    held = data.get("heldBeforeLoss")
    held_before_loss = MotionPhase(held) if held in (MotionPhase.BERTHED.value, MotionPhase.ANCHORED.value) else None
    if position is None:
        held_before_loss = None
    radius = float(data.get("anchorageRadiusM", 250.0))
    buoy_radius = data.get("buoyRadiusM")
    if not isinstance(buoy_radius, (float, int)) or not 350 <= buoy_radius <= 550:
        buoy_radius = None
    if not isfinite(radius) or radius <= 0:
        raise ValueError("invalid anchorage radius")
    transitions = tuple(TransitionRecord(
        row["id"], EventKind(row["kind"]), _utc(row["observedAt"]), row.get("areaId"), row["delivery"],
    ) for row in data.get("transitions", []))
    return StoredMotion(
        identity=identity,
        state=MotionState(
            phase=phase, last_observed_at=_utc(data["lastObservedAt"]), reference_position=position,
            area_id=data.get("areaId"), anchorage_radius_m=radius,
            buoy_radius_m=buoy_radius,
            departure_anchorage=data.get("departureAnchorage"),
            missing_since=_optional_utc(data.get("missingSince")), signal_lost_at=_optional_utc(data.get("signalLostAt")),
            outer_departure_pending=data.get("outerDeparturePending") is True,
            held_before_loss=held_before_loss,
        ),
        names=tuple(name for name in data.get("names", []) or [] if isinstance(name, str)),
        call_signs=tuple(sign for sign in data.get("callSigns", []) or [] if isinstance(sign, str)),
        transitions=transitions,
    )


def _decode_trip(data: dict) -> BerthingTrip:
    return BerthingTrip(
        trip_id=data["tripId"], ship_name=data["shipName"], pob_at=_utc(data["pobAt"]),
        berthed_at=_utc(data["berthedAt"]), planned_berth=data["plannedBerth"],
        actual_berth=data["actualBerth"], region=data["region"], loa_m=data.get("loaM"),
        time_zone=data.get("timeZone", "Asia/Seoul"), berth_key=data.get("berthKey"),
        planned_berth_code=data.get("plannedBerthCode"),
    )


class MotionStore(Protocol):
    def load_states(self) -> list[StoredMotion]: ...
    def save_state(self, record: StoredMotion) -> None: ...
    def load_recent_trips(self, since: datetime) -> list[BerthingTrip]: ...
    def save_trip(self, trip: BerthingTrip) -> None: ...


class MemoryMotionStore:
    def __init__(self) -> None:
        self._states: dict[str, StoredMotion] = {}
        self._trips: dict[str, BerthingTrip] = {}

    def load_states(self) -> list[StoredMotion]:
        return list(self._states.values())

    def save_state(self, record: StoredMotion) -> None:
        state = replace(record.state, _candidate=None, _outer_departure=None)
        self._states[record.identity] = replace(record, state=state)

    def load_recent_trips(self, since: datetime) -> list[BerthingTrip]:
        return [trip for trip in self._trips.values() if trip.berthed_at >= since]

    def save_trip(self, trip: BerthingTrip) -> None:
        self._trips[trip.trip_id] = trip


class FirestoreMotionStore:
    def __init__(self, client) -> None:
        self._client = client

    def _read(self, query, decode):
        from google.api_core.retry import Retry

        # Query.stream uses the retry predicate again if a stream breaks after a document.
        no_retry = Retry(predicate=lambda _: False)
        records = []
        for snapshot in query.stream(retry=no_retry, timeout=_RPC_TIMEOUT):
            try:
                records.append(decode(snapshot.to_dict()))
            except (KeyError, TypeError, ValueError, OverflowError):
                _LOG.warning("Skipped an invalid motion storage document")
        return records

    def load_states(self) -> list[StoredMotion]:
        return self._read(self._client.collection(_STATE_COLLECTION), _decode_state)

    def save_state(self, record: StoredMotion) -> None:
        doc = self._client.collection(_STATE_COLLECTION).document(_document_key(record.identity))
        doc.set(_encode_state(record), retry=None, timeout=_RPC_TIMEOUT)

    def load_recent_trips(self, since: datetime) -> list[BerthingTrip]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        query = self._client.collection(_TRIP_COLLECTION).where(filter=FieldFilter("berthedAt", ">=", _utc(since)))
        return self._read(query, _decode_trip)

    def save_trip(self, trip: BerthingTrip) -> None:
        doc = self._client.collection(_TRIP_COLLECTION).document(_document_key(trip.trip_id))
        doc.set({
            "tripId": trip.trip_id, "shipName": trip.ship_name, "pobAt": _utc(trip.pob_at),
            "berthedAt": _utc(trip.berthed_at), "plannedBerth": trip.planned_berth, "actualBerth": trip.actual_berth,
            "region": trip.region, "loaM": trip.loa_m, "timeZone": trip.time_zone,
            "berthKey": trip.berth_key, "plannedBerthCode": trip.planned_berth_code,
        }, retry=None, timeout=_RPC_TIMEOUT)


class MotionPersistence:
    """Load a checkpoint once, and back off failed I/O while live tracking continues."""

    def __init__(self, store: MotionStore | None = None, *, connect: Callable[[], MotionStore | None] | None = None):
        self._store = store
        self._connect = connect
        self._next_connect: datetime | None = None
        self._next_states_read: datetime | None = None
        self._next_trips_read: datetime | None = None
        self._next_write: datetime | None = None
        self._states_loaded = False
        self._trips_loaded = False
        self._latest: dict[str, StoredMotion] = {}
        self._dirty: dict[str, StoredMotion] = {}
        self._dirty_trips: dict[str, BerthingTrip] = {}

    def prepare(self, tracker: "MotionTracker", now: datetime) -> tuple[BerthingTrip, ...]:
        if self._store is None and self._connect and (self._next_connect is None or now >= self._next_connect):
            self._next_connect = now + _RETRY_DELAY
            try:
                self._store = self._connect()
            except Exception as error:
                _LOG.warning("Motion storage client unavailable (%s)", type(error).__name__)
        if self._store is None:
            return ()

        if not self._states_loaded and (self._next_states_read is None or now >= self._next_states_read):
            try:
                records = self._store.load_states()
            except Exception as error:
                self._next_states_read = now + _RETRY_DELAY
                _LOG.warning("Motion state restore failed (%s)", type(error).__name__)
            else:
                for record in records:
                    current = self._latest.get(record.identity)
                    if current and current.state.last_observed_at > record.state.last_observed_at:
                        continue
                    self._latest[record.identity] = record
                    self._dirty.pop(record.identity, None)
                    tracker.restore(
                        record.identity, record.state, names=record.names,
                        call_signs=record.call_signs, restored_at=now,
                    )
                self._states_loaded = True

        if not self._trips_loaded and (self._next_trips_read is None or now >= self._next_trips_read):
            try:
                trips = tuple(self._store.load_recent_trips(now - _RECENT_TRIPS))
            except Exception as error:
                self._next_trips_read = now + _RETRY_DELAY
                _LOG.warning("Berthing trip restore failed (%s)", type(error).__name__)
            else:
                self._trips_loaded = True
                for trip in trips:
                    self._dirty_trips.pop(trip.trip_id, None)
                return trips
        return ()

    def has_transition(self, identity: str, transition_id: str) -> bool:
        record = self._latest.get(identity)
        return record is not None and any(transition.id == transition_id for transition in record.transitions)

    def checkpoint(
        self, identity: str, state: MotionState, names: tuple[str, ...], call_signs: tuple[str, ...],
        now: datetime, *, transitions: tuple[TransitionRecord, ...] = (), promoted_from: str | None = None,
    ) -> None:
        previous = self._latest.get(identity)
        if promoted_from:
            previous = previous or self._latest.get(promoted_from)
            self._latest.pop(promoted_from, None)
            self._dirty.pop(promoted_from, None)
        record = StoredMotion(
            identity, replace(state, _candidate=None, _outer_departure=None), names, call_signs,
            transitions or (previous.transitions if previous else ()),
        )
        self._latest[identity] = record
        self._dirty[identity] = record
        self.flush(now)

    def remember_trip(self, trip: BerthingTrip, now: datetime) -> None:
        self._dirty_trips.setdefault(trip.trip_id, trip)
        self.flush(now)

    def flush(self, now: datetime) -> None:
        # Wait for the initial read before replacing any checkpoints on disk.
        if self._store is None or (self._next_write is not None and now < self._next_write):
            return
        try:
            if self._states_loaded:
                for identity, record in list(self._dirty.items()):
                    self._store.save_state(record)
                    del self._dirty[identity]
            if self._trips_loaded:
                for trip_id, trip in list(self._dirty_trips.items()):
                    self._store.save_trip(trip)
                    del self._dirty_trips[trip_id]
        except Exception as error:
            self._next_write = now + _RETRY_DELAY
            _LOG.warning("Motion storage save failed (%s)", type(error).__name__)
