"""Per-ship timeline (2026-11-30): what happened to each ship, and when.

Motion events (outer_arrival, outer_departure, anchored, anchorage_departure, fairway_entered, berthed, departure)
and pilot forecast changes (pilot_planned = a dated plan first appears, pilot_pob = its status turns P.O.B)
are kept per ship for 180 days, at most 500 entries, in memory and in Firestore `ship_timeline_v1`
(one document per ship, read lazily per ship).

- A pilot plan is identified by its KST date (from the board's 오늘/내일) + time + from + to, so the same
  board time next week is a new plan, and a restart never logs the same plan twice.
- A ship's document is only written after it was read once, so a restart never overwrites history.
- All state is guarded by one lock; Firestore I/O happens outside it.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import logging
import threading
from typing import Callable, Iterable, Protocol

from mooring import BY_LABEL
from motion_integration import MotionUpdate
from motion_judgment import EventKind, MotionEvent, Observation, _distance_m

_LOG = logging.getLogger(__name__)
_COLLECTION = "ship_timeline_v1"
KEEP_DAYS = timedelta(days=180)
KEEP_ITEMS = 500
_RETRY_DELAY = timedelta(minutes=5)
_RPC_TIMEOUT = 2.0
_KST = timedelta(hours=9)
_ROW_FORGET = timedelta(hours=12)  # a board row unseen this long is forgotten (memory bound)
_EVIDENCE_WINDOW = timedelta(minutes=10)


def _fix(report: Observation, reference: tuple[float, float]) -> dict:
    return {
        "at": report.observed_at.astimezone(UTC).isoformat(),
        "lat": report.lat, "lon": report.lon, "speed": report.speed_knots,
        "course": report.course_degrees, "area": report.area_id,
        "distanceM": round(_distance_m(reference, report.position), 1),
    }


def _decision_evidence(update: MotionUpdate, event: MotionEvent) -> dict | None:
    if event.kind not in (EventKind.DEPARTURE, EventKind.BERTHED) or "T/S" in (event.area_id or ""):
        return None
    state = update.previous if event.kind is EventKind.DEPARTURE else update.state
    if not state or not state.reference_position:
        return None
    buoy = BY_LABEL.get(event.area_id)
    reference = buoy.center if buoy else state.reference_position
    evidence = {
        "reason": event.reason or ("buoy_stopped" if buoy else "berth_stopped"),
        "reference": list(reference), "buoyRadiusM": state.buoy_radius_m,
        "before": [_fix(p, reference) for p in update.prior_fixes
                   if timedelta(0) < event.observed_at - p.observed_at <= _EVIDENCE_WINDOW],
        "confirmed": _fix(update.observation, reference),
    }
    if event.outward_start:
        at, distance, reports = event.outward_start
        evidence["outwardStart"] = {"at": at.astimezone(UTC).isoformat(),
                                    "distanceM": round(distance, 1), "reports": reports}
    return evidence


def ship_key(name: object) -> str:
    """Same rule as app.normalize_ship_match_key: letters, digits and Hangul only, upper case."""
    text = str(name or "").strip().upper()
    return "".join(ch for ch in text if ch.isalnum() or ("가" <= ch <= "힣"))


def _similar(a: str, b: str) -> bool:
    """3.2.2 app rule: names of 5+ characters where one contains the other."""
    return a != b and len(a) >= 5 and len(b) >= 5 and (a in b or b in a)


def _is_pob(status: object) -> bool:
    upper = str(status or "").strip().upper()
    return "P.O.B" in upper or upper == "POB"


def _code(value: object) -> str:
    text = str(value or "").strip()
    return "" if text in ("-", "–") else text


def _plan_date(day_label: object, fetched_at: datetime) -> str:
    kst = fetched_at.astimezone(UTC) + _KST
    if str(day_label or "").strip() == "내일":
        kst += timedelta(days=1)
    return kst.date().isoformat()


@dataclass(frozen=True)
class TimelineEntry:
    kind: str
    at: datetime
    place: str = ""
    source: str = "ais"
    planned: str = ""
    origin: str = ""
    destination: str = ""
    date: str = ""  # pilot plans: KST date of the plan
    evidence: dict | None = None  # Internal only. Never expose raw fixes in the timeline API.

    def storage_json(self) -> dict:
        item = self.to_json()
        if self.evidence is not None:
            item["evidence"] = self.evidence
        return item

    def to_json(self) -> dict:
        return {
            "kind": self.kind, "at": self.at.astimezone(UTC).isoformat(), "place": self.place,
            "source": self.source, "planned": self.planned, "from": self.origin, "to": self.destination,
            "date": self.date,
        }

    @classmethod
    def from_json(cls, data: dict) -> "TimelineEntry":
        at = datetime.fromisoformat(str(data["at"]))
        if at.utcoffset() is None:
            raise ValueError("timeline time needs a time zone")
        return cls(
            kind=str(data["kind"]), at=at.astimezone(UTC), place=str(data.get("place") or ""),
            source=str(data.get("source") or "ais"), planned=str(data.get("planned") or ""),
            origin=str(data.get("from") or ""), destination=str(data.get("to") or ""),
            date=str(data.get("date") or ""),
            evidence=data["evidence"] if isinstance(data.get("evidence"), dict) else None,
        )

    @property
    def identity(self) -> tuple:
        if self.source == "pilot":
            return (self.kind, self.date, self.planned, self.origin, self.destination)
        return (self.kind, self.at, self.place)


class TimelineStore(Protocol):
    def load(self, key: str) -> tuple[str, list[dict]] | None: ...
    def save(self, key: str, name: str, items: list[dict]) -> None: ...


class MemoryTimelineStore:
    def __init__(self) -> None:
        self._docs: dict[str, tuple[str, list[dict]]] = {}

    def load(self, key: str) -> tuple[str, list[dict]] | None:
        doc = self._docs.get(key)
        return None if doc is None else (doc[0], [dict(item) for item in doc[1]])

    def save(self, key: str, name: str, items: list[dict]) -> None:
        self._docs[key] = (name, [dict(item) for item in items])


class FirestoreTimelineStore:
    def __init__(self, client) -> None:
        self._client = client

    def _doc(self, key: str):
        return self._client.collection(_COLLECTION).document(sha256(key.encode("utf-8")).hexdigest())

    def load(self, key: str) -> tuple[str, list[dict]] | None:
        snapshot = self._doc(key).get(retry=None, timeout=_RPC_TIMEOUT)
        if not getattr(snapshot, "exists", False):
            return None
        data = snapshot.to_dict() or {}
        items = data.get("items")
        return str(data.get("name") or key), [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def save(self, key: str, name: str, items: list[dict]) -> None:
        self._doc(key).set({"shipKey": key, "name": name, "items": items}, retry=None, timeout=_RPC_TIMEOUT)


class ShipTimeline:
    def __init__(self, store: TimelineStore | None = None, *, connect: Callable[[], TimelineStore | None] | None = None):
        self._store = store
        self._connect = connect
        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._next_try: datetime | None = None
        self._entries: dict[str, list[TimelineEntry]] = {}
        self._names: dict[str, str] = {}
        self._versions: dict[str, int] = {}
        self._dirty: set[str] = set()
        self._loaded: set[str] = set()
        # Only confirmed events wait for a single follow-up fix, keyed by vessel identity.
        self._followups: dict[str, tuple[str, tuple, datetime]] = {}
        # Board rows already seen: (ship key, date, time, from, to) -> (was P.O.B, last seen).
        self._pilot_rows: dict[tuple[str, str, str, str, str], tuple[bool, datetime]] = {}

    # ---- storage access (I/O outside the lock) ----
    def _store_ready(self, now: datetime) -> TimelineStore | None:
        if self._next_try is not None and now < self._next_try:
            return None
        if self._store is None and self._connect is not None:
            try:
                self._store = self._connect()
            except Exception as error:
                _LOG.warning("Timeline storage client unavailable (%s)", type(error).__name__)
        if self._store is None:
            self._next_try = now + _RETRY_DELAY
        return self._store

    def _ensure_loaded(self, key: str, now: datetime) -> bool:
        with self._lock:
            if key in self._loaded:
                return True
        store = self._store_ready(now)
        if store is None:
            return False
        try:
            doc = store.load(key)
        except Exception as error:
            self._next_try = now + _RETRY_DELAY
            _LOG.warning("Timeline load failed (%s)", type(error).__name__)
            return False
        with self._lock:
            if key not in self._loaded:
                self._merge(key, doc, now)
                self._loaded.add(key)
        return True

    def _merge(self, key: str, doc: tuple[str, list[dict]] | None, now: datetime) -> None:
        if doc is None:
            return
        name, items = doc
        current = self._entries.get(key, [])
        by_identity = {entry.identity: entry for entry in current}
        for item in items:
            try:
                stored = TimelineEntry.from_json(item)
            except (KeyError, TypeError, ValueError):
                _LOG.warning("Skipped an invalid timeline entry")
                continue
            existing = by_identity.get(stored.identity)
            if existing is None or stored.at < existing.at:
                by_identity[stored.identity] = stored  # keep the first time a plan was seen
        merged = sorted(by_identity.values(), key=lambda e: e.at)
        if current:
            self._touch(key)
        self._entries[key] = merged
        self._names.setdefault(key, name)
        recent = ((now.astimezone(UTC) + _KST).date() - timedelta(days=1)).isoformat()
        for entry in merged:
            if entry.source == "pilot" and entry.date >= recent:
                row_key = (key, entry.date, entry.planned, entry.origin, entry.destination)
                seen = self._pilot_rows.get(row_key, (False, now))
                self._pilot_rows[row_key] = (seen[0] or entry.kind == "pilot_pob", now)

    # ---- recording ----
    def _touch(self, key: str) -> None:
        self._dirty.add(key)
        self._versions[key] = self._versions.get(key, 0) + 1

    def _add(self, name: str, entry: TimelineEntry) -> None:
        key = ship_key(name)
        if not key:
            return
        current = self._entries.setdefault(key, [])
        if any(existing.identity == entry.identity for existing in current):
            return
        current.append(entry)
        self._names.setdefault(key, name.strip())
        self._touch(key)

    def record_updates(self, updates: Iterable[MotionUpdate], now: datetime) -> None:
        with self._lock:
            self._followups = {i: pending for i, pending in self._followups.items() if now <= pending[2]}
        for update in updates:
            # Legacy event-only producers have no usable raw AIS evidence.
            context = update if isinstance(update, MotionUpdate) else None
            if context:
                self._attach_next_fix(context)
            if update.events:
                self.record_motion(update.ship_name, update.events, now, update=context)

    def _attach_next_fix(self, update: MotionUpdate) -> None:
        with self._lock:
            pending = self._followups.pop(update.identity, None)
            if not pending:
                return
            key, identity, _ = pending
            entries = self._entries.get(key, [])
            for i in range(len(entries) - 1, -1, -1):
                entry = entries[i]
                if entry.identity != identity or not entry.evidence:
                    continue
                elapsed = update.observation.observed_at - entry.at
                if timedelta(0) < elapsed <= _EVIDENCE_WINDOW:
                    fix = _fix(update.observation, tuple(entry.evidence["reference"]))
                    entries[i] = replace(entry, evidence={**entry.evidence, "after": fix})
                    self._touch(key)
                return

    def record_motion(self, ship_name: str, events: Iterable[MotionEvent], now: datetime,
                      *, update: MotionUpdate | None = None) -> None:
        events = list(events)
        key = ship_key(ship_name)
        if not key or not events:
            return
        self._ensure_loaded(key, now)
        with self._lock:
            for event in events:
                at = event.observed_at.astimezone(UTC)
                evidence = _decision_evidence(update, event) if update else None
                entry = TimelineEntry(kind=event.kind.value, at=at, place=event.area_id or "", evidence=evidence)
                self._add(ship_name, entry)
                if evidence:
                    self._followups[update.identity] = (key, entry.identity, now + _EVIDENCE_WINDOW)
            self._trim(key, now)

    def record_pilot(self, rows: Iterable[dict], fetched_at: datetime) -> None:
        at = fetched_at.astimezone(UTC)
        rows = [row for row in rows if isinstance(row, dict) and ship_key(row.get("shipName"))]
        for key in {ship_key(row.get("shipName")) for row in rows}:
            self._ensure_loaded(key, at)  # so plans logged before a restart are not logged again
        with self._lock:
            touched = set()
            for row in rows:
                name = str(row.get("shipName") or "").strip()
                key = ship_key(name)
                time = str(row.get("time") or "").strip()
                origin, dest = _code(row.get("from")), _code(row.get("to"))
                date = _plan_date(row.get("dayLabel"), at)
                row_key = (key, date, time, origin, dest)
                pob = _is_pob(row.get("status"))
                seen = self._pilot_rows.get(row_key)
                route = f"{origin} → {dest}" if origin or dest else ""
                if seen is None:
                    self._add(name, TimelineEntry("pilot_planned", at, route, "pilot", time, origin, dest, date))
                if pob and not (seen and seen[0]):
                    self._add(name, TimelineEntry("pilot_pob", at, route, "pilot", time, origin, dest, date))
                self._pilot_rows[row_key] = (bool(seen and seen[0]) or pob, at)
                touched.add(key)
            for row_key, (_, last_seen) in list(self._pilot_rows.items()):
                if at - last_seen > _ROW_FORGET:
                    del self._pilot_rows[row_key]
            for key in touched:
                self._trim(key, at)

    def _trim(self, key: str, now: datetime) -> None:
        entries = self._entries.get(key)
        if not entries:
            return
        cutoff = now.astimezone(UTC) - KEEP_DAYS
        kept = sorted((e for e in entries if e.at >= cutoff), key=lambda e: e.at)[-KEEP_ITEMS:]
        if len(kept) != len(entries):
            self._touch(key)
        self._entries[key] = kept

    # ---- reading ----
    def items_for(self, ship_name: str, now: datetime) -> list[TimelineEntry]:
        key = ship_key(ship_name)
        if not key:
            return []
        self._ensure_loaded(key, now)
        cutoff = now.astimezone(UTC) - KEEP_DAYS
        with self._lock:
            own = list(self._entries.get(key, []))
            # Pilot board and AIS names can differ (e.g. 'KMTC BANGKOK' vs 'KMTC BANGKOK 0'):
            # borrow the missing source from a similar name, like the app's 3.2.2 rule.
            for source in ("pilot", "ais"):
                if not any(e.source == source for e in own):
                    for other, entries in self._entries.items():
                        if _similar(key, other):
                            own.extend(e for e in entries if e.source == source)
        return sorted((e for e in own if e.at >= cutoff), key=lambda e: e.at)

    # ---- storage ----
    def flush(self, now: datetime) -> None:
        if not self._flush_lock.acquire(blocking=False):
            return  # another thread is flushing
        try:
            with self._lock:
                pending = sorted(self._dirty)
            if not pending:
                return
            for key in pending:
                if not self._ensure_loaded(key, now):
                    return
            store = self._store_ready(now)
            if store is None:
                return
            with self._lock:
                batch = [
                    (key, self._names.get(key, key), [e.storage_json() for e in self._entries.get(key, [])], self._versions.get(key, 0))
                    for key in sorted(self._dirty) if key in self._loaded
                ]
            for key, name, items, version in batch:
                try:
                    store.save(key, name, items)
                except Exception as error:
                    self._next_try = now + _RETRY_DELAY
                    _LOG.warning("Timeline save failed (%s)", type(error).__name__)
                    return
                with self._lock:
                    if self._versions.get(key, 0) == version:
                        self._dirty.discard(key)
            self._next_try = None
        finally:
            self._flush_lock.release()
