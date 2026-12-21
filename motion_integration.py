"""Match one successful AIS collection to the motion judgment's vessel states."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from math import isfinite
import re
from typing import Callable, Iterable, Mapping

from mooring import BY_LABEL
from motion_judgment import (
    Area,
    MotionEvent,
    MotionPhase,
    MotionState,
    Observation,
    advance_motion,
    note_missing,
    parse_ais_report_time,
    restored_buoy_label,
)


_NAME_FIELDS = ("aisVsslNm", "vsslNm", "shipName", "name", "vslNm", "vesselName", "vsl_eng_nm")
_MMSI_FIELDS = ("aisMmsi", "mmsi", "MMSI", "mmsiNo")
_CALL_FIELDS = ("callSign", "callsign", "call_sign", "aisCallSign", "vsslCallSign", "cSign")
_LAT_FIELDS = ("lat", "latitude", "la", "vslLat")
_LON_FIELDS = ("lot", "lon", "lng", "longitude", "vslLot")
_SPEED_FIELDS = ("sog", "speed", "spd", "knots")
_LENGTH_FIELDS = ("length", "loa", "vsslLen", "shipLength")
_MMSI = re.compile(r"(?:MMSI\s*:?\s*)?([0-9]{9})", re.IGNORECASE)
_AREAS = {
    "berth": Area.BERTH,
    "buoy": Area.BUOY,
    "anchorage": Area.ANCHORAGE,
    "route": Area.FAIRWAY,
    "fairway": Area.FAIRWAY,
}
_UNSELECTED_RETENTION = timedelta(hours=24)


def _report_outer_evidence_drop(ship_name: str, reason: str) -> None:
    print(f"OUTER DEPARTURE evidence dropped: {' '.join(ship_name.split())} {reason}", flush=True)


@dataclass(frozen=True)
class MotionUpdate:
    identity: str
    names: tuple[str, ...]
    call_signs: tuple[str, ...]
    ship_name: str
    mmsi: str
    raw: dict
    zone: dict
    observation: Observation
    watch_names: tuple[str, ...]
    recipient_tokens: tuple[str, ...]
    muted_device_count: int
    previous: MotionState | None
    state: MotionState
    events: tuple[MotionEvent, ...]
    baseline: bool
    promoted_from: str | None = None
    pilot_rows: tuple[dict, ...] | None = None
    prior_fixes: tuple[Observation, ...] = ()


@dataclass(frozen=True)
class MotionCheckpoint:
    identity: str
    state: MotionState
    names: tuple[str, ...]
    call_signs: tuple[str, ...]
    promoted_from: str | None = None


@dataclass
class _Vessel:
    names: set[str] = field(default_factory=set)
    call_signs: set[str] = field(default_factory=set)
    rows: list[dict] = field(default_factory=list)

    def add(self, row: dict) -> None:
        self.rows.append(row)
        if name := _text(row, _NAME_FIELDS).upper():
            self.names.add(name)
        if sign := _key(_text(row, _CALL_FIELDS)):
            self.call_signs.add(sign)


@dataclass
class _Remembered:
    state: MotionState
    names: set[str]
    call_signs: set[str]
    selected_at: datetime
    promoted_from: str | None = None
    recent: tuple[Observation, ...] = ()


@dataclass
class _Targets:
    watch_names: set[str] = field(default_factory=set)
    recipients: set[str] = field(default_factory=set)
    muted_count: int = 0
    pilot_rows: list[dict] = field(default_factory=list)


def _text(row: Mapping, fields: tuple[str, ...]) -> str:
    for field_name in fields:
        value = row.get(field_name)
        if isinstance(value, (str, int, float)):
            text = str(value).strip()
            if text.upper() not in {"", "-", "UNKNOWN", "NONE", "N/A"}:
                return text
    return ""


def _key(value: str) -> str:
    return "".join(character for character in value.upper() if character.isalnum())


def _mmsi(value: str) -> str:
    match = _MMSI.fullmatch(value)
    return match[1] if match and match[1] != "000000000" else ""


def _row_mmsi(row: Mapping) -> str:
    for field_name in _MMSI_FIELDS:
        if number := _mmsi(str(row.get(field_name, "")).strip()):
            return number
    return ""


def _number(row: Mapping, fields: tuple[str, ...]) -> float | None:
    for field_name in fields:
        try:
            value = float(row[field_name])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if isfinite(value):
            return value
    return None


def _buoy_length(raw: Mapping, pilots: Iterable[dict]) -> float | None:
    # UPA uses zero for an unknown length. Only use an unambiguous matched pilot length.
    for name in ("aisVsslLen", *_LENGTH_FIELDS):
        length = _number(raw, (name,))
        if length is not None and 0 < length <= 450:
            return length
    lengths = {_number(row, ("loa",)) for row in pilots}
    valid = {length for length in lengths if length is not None and 0 < length <= 450}
    return valid.pop() if len(valid) == 1 else None


def _names_and_signs(vessels: Mapping[str, _Vessel]) -> tuple[dict, dict]:
    names = defaultdict(set)
    signs = defaultdict(set)
    for identity, vessel in vessels.items():
        for name in vessel.names:
            names[_key(name)].add(identity)
        for sign in vessel.call_signs:
            signs[sign].add(identity)
    return names, signs


def _select_identity(
    name: str, mmsi: str, sign: str, vessels: Mapping[str, _Vessel], names: Mapping, signs: Mapping,
) -> str | None:
    if mmsi:
        return mmsi if mmsi in vessels else None
    named = names.get(_key(name), set())
    if sign:
        signed = signs.get(sign, set())
        matching = named & signed if named else signed
        if matching:
            return next(iter(matching)) if len(matching) == 1 else None
        if signed or any(vessels[identity].call_signs for identity in named):
            return None  # The available name and call sign point to different vessels.
    return next(iter(named)) if len(named) == 1 else None


def _watch_values(record: Mapping, field_name: str) -> set[str]:
    values = record.get(field_name)
    return {
        value.strip().upper() for value in values
        if isinstance(value, str) and value.strip()
    } if isinstance(values, list) else set()


def _match_targets(vessels: Mapping[str, _Vessel], pilots: Iterable[dict], watch: Mapping) -> dict[str, _Targets]:
    names, signs = _names_and_signs(vessels)
    targets = defaultdict(_Targets)
    for token, record in watch.items():
        if not isinstance(token, str) or not token.strip() or not isinstance(record, dict):
            continue
        muted = _watch_values(record, "notificationOffShips")
        muted_names = {_key(name) for name in muted if not _mmsi(name)}
        muted_ids = {_mmsi(name) for name in muted}
        watched = defaultdict(set)
        for name in _watch_values(record, "ships"):
            if identity := _select_identity(name, _mmsi(name), "", vessels, names, signs):
                watched[identity].add(name)
        for identity, watch_names in watched.items():
            target = targets[identity]
            target.watch_names.update(watch_names)
            vessel_name_keys = {_key(name) for name in vessels[identity].names | watch_names}
            if identity in muted_ids or vessel_name_keys & muted_names:
                target.muted_count += 1
            else:
                target.recipients.add(token)
    for pilot in pilots:
        if not isinstance(pilot, dict):
            continue
        identity = _select_identity(
            _text(pilot, _NAME_FIELDS), _row_mmsi(pilot),
            _key(_text(pilot, _CALL_FIELDS)), vessels, names, signs,
        )
        if identity:
            targets[identity].pilot_rows.append(pilot)
    return targets


def _newest_position(rows: Iterable[dict]) -> tuple[dict, datetime, float, float] | None:
    newest = None
    for row in rows:
        observed_at = parse_ais_report_time(row.get("updtTm"))
        if observed_at is None or (newest is not None and observed_at <= newest[1]):
            continue
        lat, lon = _number(row, _LAT_FIELDS), _number(row, _LON_FIELDS)
        if lat is not None and lon is not None and lat != 0 and lon != 0:
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                newest = row, observed_at, lat, lon
    return newest


class MotionTracker:
    """Keep per-vessel evidence across collections. The caller serializes updates."""

    def __init__(self) -> None:
        self._remembered: dict[str, _Remembered] = {}
        self.matched_watch_names: tuple[str, ...] = ()
        self.missing_starts: tuple[MotionCheckpoint, ...] = ()
        self.signal_losses: tuple[MotionCheckpoint, ...] = ()

    @property
    def states(self) -> dict[str, MotionState]:
        return {identity: vessel.state for identity, vessel in self._remembered.items()}

    def restore(
        self,
        identity: str,
        state: MotionState,
        *,
        names: Iterable[str] = (),
        call_signs: Iterable[str] = (),
        restored_at: datetime,
    ) -> None:
        current = self._remembered.get(identity)
        if current and state.last_observed_at <= current.state.last_observed_at:
            return
        self._remembered[identity] = _Remembered(
            replace(state, area_id=restored_buoy_label(state), _candidate=None, _outer_departure=None),
            {name.strip().upper() for name in names if name.strip()},
            {_key(sign) for sign in call_signs} - {""},
            restored_at,
        )

    def _catalogue(self, ais_rows: Iterable[dict]) -> dict[str, _Vessel]:
        vessels = {
            identity: _Vessel(set(memory.names), set(memory.call_signs))
            for identity, memory in self._remembered.items()
        }
        anonymous = defaultdict(list)
        for row in ais_rows:
            if not isinstance(row, dict):
                continue
            if identity := _row_mmsi(row):
                vessels.setdefault(identity, _Vessel()).add(row)
            elif name := _key(_text(row, _NAME_FIELDS)):
                anonymous[name].append(row)

        known = {identity: vessel for identity, vessel in vessels.items() if _mmsi(identity)}
        names, signs = _names_and_signs(known)
        # Promote a remembered anonymous identity when a unique MMSI becomes available.
        for identity in tuple(self._remembered):
            if not identity.startswith("name:"):
                continue
            vessel = vessels[identity]
            possible = set().union(*(names.get(_key(name), set()) for name in vessel.names))
            if len(possible) != 1:
                continue
            mmsi = next(iter(possible))
            identified = known[mmsi]
            if not identified.rows or (
                vessel.call_signs and identified.call_signs and not vessel.call_signs & identified.call_signs
            ):
                continue
            memory = self._remembered.pop(identity)
            identified.names.update(vessel.names)
            identified.call_signs.update(vessel.call_signs)
            canonical = self._remembered.get(mmsi)
            if canonical is None or memory.state.last_observed_at > canonical.state.last_observed_at:
                memory.promoted_from = identity
                self._remembered[mmsi] = memory
            del vessels[identity]

        names, signs = _names_and_signs(known)
        for name_key, rows in anonymous.items():
            call_signs = {_key(_text(row, _CALL_FIELDS)) for row in rows} - {""}
            if len(call_signs) > 1:
                continue
            name = _text(rows[0], _NAME_FIELDS)
            sign = next(iter(call_signs), "")
            identity = _select_identity(name, "", sign, known, names, signs)
            if identity is None:
                if name_key in names or sign in signs:
                    continue
                identity = f"name:{name_key}"
                previous = vessels.get(identity)
                if previous and previous.call_signs and sign and sign not in previous.call_signs:
                    continue
            vessel = vessels.setdefault(identity, _Vessel())
            for row in rows:
                vessel.add(row)
        return vessels

    def observe(
        self,
        ais_rows: Iterable[dict],
        pilot_rows: Iterable[dict],
        watch: Mapping,
        checked_at: datetime,
        *,
        resolve_zone: Callable[[float, float], dict],
        quiet_names: Iterable[str] = (),
        outside_managed_distance: Callable[[float, float], float | None] | None = None,
    ) -> list[MotionUpdate]:
        """Advance selected vessels from a successful poll, sharing its AIS rows with the API."""
        ais_rows = tuple(ais_rows)
        # An empty or nameless provider response cannot establish another ship's
        # absence. A usable MMSI position in it may still advance that ship.
        can_observe_absence = any(
            isinstance(row, dict) and _key(_text(row, _NAME_FIELDS)) for row in ais_rows
        )
        vessels = self._catalogue(ais_rows)
        targets = _match_targets(vessels, pilot_rows, watch)
        self.matched_watch_names = tuple(sorted({
            name for identity, target in targets.items() if vessels[identity].rows
            for name in target.watch_names
        }))
        quiet = {_mmsi(name) or _key(name) for name in quiet_names}
        updates = []
        missing_starts = []
        signal_losses = []
        for identity, target in targets.items():
            vessel = vessels[identity]
            memory = self._remembered.get(identity)
            previous = memory.state if memory else None
            if memory:
                memory.selected_at = checked_at
                memory.names = vessel.names
                memory.call_signs = vessel.call_signs
            newest = _newest_position(vessel.rows)
            if newest is None:
                if memory and not vessel.rows and can_observe_absence:
                    state = note_missing(memory.state, checked_at, feed_succeeded=True)
                    if state is not None:
                        if memory.state.missing_since is None and state.missing_since is not None:
                            missing_starts.append(MotionCheckpoint(
                                identity, state, tuple(sorted(memory.names)), tuple(sorted(memory.call_signs)),
                                memory.promoted_from,
                            ))
                            memory.promoted_from = None
                        if state.phase is MotionPhase.SIGNAL_LOST and memory.state.phase is not MotionPhase.SIGNAL_LOST:
                            if memory.state._outer_departure is not None:
                                _report_outer_evidence_drop(min(memory.names, default=identity), "signal_lost")
                            signal_losses.append(MotionCheckpoint(
                                identity, state, tuple(sorted(memory.names)), tuple(sorted(memory.call_signs)),
                                memory.promoted_from,
                            ))
                            memory.promoted_from = None
                        memory.state = state
                continue
            raw, observed_at, lat, lon = newest
            if previous and observed_at <= previous.last_observed_at:
                continue
            zone = resolve_zone(lat, lon)
            area = _AREAS.get(zone.get("zoneType"), Area.OPEN_WATER)
            outside_distance = None
            if outside_managed_distance is not None and previous is not None and (
                previous.phase in (MotionPhase.BERTHED, MotionPhase.ANCHORED) or previous.outer_departure_pending
            ):
                outside_distance = 0.0 if area is not Area.OPEN_WATER else outside_managed_distance(lat, lon)
            course = _number(raw, ("cog", "course", "courseOverGround"))
            length = _number(raw, _LENGTH_FIELDS)
            if area is Area.BUOY or (previous and previous.phase is MotionPhase.BERTHED and previous.area_id in BY_LABEL):
                length = _buoy_length(raw, target.pilot_rows)
            report = Observation(
                observed_at=observed_at, lat=lat, lon=lon, speed_knots=_number(raw, _SPEED_FIELDS),
                area=area, area_id=zone.get("selectedZone"), length_m=length,
                outside_managed_distance_m=outside_distance,
                course_degrees=course if course is not None and 0 <= course < 360 else None,
            )
            names = vessel.names | target.watch_names
            baseline = previous is None and bool(
                identity in quiet or quiet & {_mmsi(name) or _key(name) for name in names}
            )
            ship_name = _text(raw, _NAME_FIELDS).upper() or min(vessel.names, default=identity)
            state, events = advance_motion(
                previous, report, baseline=baseline,
                on_outer_evidence_dropped=lambda reason: _report_outer_evidence_drop(ship_name, reason),
            )
            if state is None or state is previous:
                continue
            prior = memory.recent if memory else ()
            self._remembered[identity] = _Remembered(
                state, vessel.names, vessel.call_signs, checked_at, recent=(*prior[-1:], report),
            )
            updates.append(MotionUpdate(
                identity=identity, names=tuple(sorted(vessel.names)), call_signs=tuple(sorted(vessel.call_signs)),
                ship_name=ship_name,
                mmsi=_mmsi(identity) or "-", raw=raw, zone=zone, observation=report,
                watch_names=tuple(sorted(target.watch_names)), recipient_tokens=tuple(sorted(target.recipients)),
                muted_device_count=target.muted_count, previous=previous, state=state,
                events=events, baseline=baseline, promoted_from=memory.promoted_from if memory else None,
                pilot_rows=tuple(target.pilot_rows),
                prior_fixes=prior,
            ))
        self._remembered = {
            identity: memory for identity, memory in self._remembered.items()
            if identity in targets or checked_at - memory.selected_at < _UNSELECTED_RETENTION
        }
        self.missing_starts = tuple(missing_starts)
        self.signal_losses = tuple(signal_losses)
        return updates
