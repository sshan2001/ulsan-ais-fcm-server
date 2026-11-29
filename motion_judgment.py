"""Pure AIS motion decisions. Zone classification and delivery are caller responsibilities."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import atan2, cos, isfinite, radians, sin, sqrt

from v2_feeds import ais_observed_at


class Area(StrEnum):
    OPEN_WATER = "open_water"
    BERTH = "berth"
    BUOY = "buoy"
    ANCHORAGE = "anchorage"
    FAIRWAY = "fairway"


class MotionPhase(StrEnum):
    APPROACH = "approach"
    BERTHED = "berthed"
    ANCHORED = "anchored"
    FAIRWAY = "fairway"
    DEPARTING = "departing"
    SIGNAL_LOST = "signal_lost"


class EventKind(StrEnum):
    OUTER_ARRIVAL = "outer_arrival"
    BERTHED = "berthed"
    DEPARTURE = "departure"
    ANCHORED = "anchored"
    ANCHORAGE_DEPARTURE = "anchorage_departure"
    FAIRWAY_ENTERED = "fairway_entered"


Position = tuple[float, float]
_EARTH_RADIUS_M = 6_371_000
_BERTH_RADIUS_M = 20.0
_DEFAULT_ANCHORAGE_RADIUS_M = 250.0
_STOPPED_MAX_KNOTS = 0.5
_OUTWARD_CONFIRMATION_M = 5.0
_POSITION_NOISE_M = 10.0
_DISTANCE_EPSILON_M = 0.000001
_SIGNAL_LOST_AFTER = timedelta(hours=24)


@dataclass(frozen=True)
class Observation:
    observed_at: datetime | None
    lat: float
    lon: float
    speed_knots: float | None = None
    area: Area = Area.OPEN_WATER
    area_id: str | None = None
    length_m: float | None = None

    @property
    def position(self) -> Position:
        return self.lat, self.lon


@dataclass(frozen=True)
class MotionEvent:
    kind: EventKind
    observed_at: datetime
    area_id: str | None = None


@dataclass(frozen=True)
class _Candidate:
    phase: MotionPhase
    position: Position
    area_id: str | None = None
    quiet: bool = False


@dataclass(frozen=True)
class MotionState:
    phase: MotionPhase
    last_observed_at: datetime
    reference_position: Position | None = None
    area_id: str | None = None
    anchorage_radius_m: float = _DEFAULT_ANCHORAGE_RADIUS_M
    missing_since: datetime | None = None
    signal_lost_at: datetime | None = None
    _candidate: _Candidate | None = None


def parse_ais_report_time(updt_tm: object) -> datetime | None:
    """Read only the UPA source timestamp, with the feed's Korean time rules."""
    try:
        normalized = ais_observed_at({"updtTm": updt_tm})
        return datetime.fromisoformat(normalized) if normalized is not None else None
    except (ValueError, OverflowError):
        return None


def _as_utc(value: datetime | None) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    try:
        return value.astimezone(UTC) if value.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _distance_m(first: Position, second: Position) -> float:
    lat1, lon1 = first
    lat2, lon2 = second
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_M * atan2(sqrt(a), sqrt(max(0.0, 1.0 - a)))


def _centre(first: Position, second: Position) -> Position:
    lat1, lon1 = first
    lat2, lon2 = second
    longitude_delta = (lon2 - lon1 + 180) % 360 - 180
    return (lat1 + lat2) / 2, (lon1 + longitude_delta / 2 + 180) % 360 - 180


def _anchorage_radius(length_m: float | None) -> float:
    if length_m is None or not isfinite(length_m) or length_m <= 0:
        return _DEFAULT_ANCHORAGE_RADIUS_M
    return min(300.0, max(200.0, length_m + 150.0))


def _stop_phase(report: Observation) -> MotionPhase | None:
    if report.speed_knots is None or not 0 <= report.speed_knots <= _STOPPED_MAX_KNOTS:
        return None
    if report.area in (Area.BERTH, Area.BUOY):
        return MotionPhase.BERTHED
    if report.area is Area.ANCHORAGE:
        return MotionPhase.ANCHORED
    return None


def _advance_unheld(
    state: MotionState, report: Observation, *, quiet_stop: bool = False,
) -> tuple[MotionState, tuple[MotionEvent, ...]]:
    candidate = state._candidate
    stop = _stop_phase(report)
    stop_radius = _BERTH_RADIUS_M
    prior_stop = MotionPhase.BERTHED if state.phase is MotionPhase.DEPARTING else MotionPhase.ANCHORED
    prior_radius = _BERTH_RADIUS_M if prior_stop is MotionPhase.BERTHED else state.anchorage_radius_m
    if (
        stop is prior_stop
        and state.area_id == report.area_id
        and state.reference_position is not None
        and _distance_m(state.reference_position, report.position) >= prior_radius - _DISTANCE_EPSILON_M
    ):
        # A slow ship can keep moving in the same chart area after a departure.
        # A new stop beyond its old range needs stronger stationary evidence.
        if report.speed_knots != 0:
            stop = None
        stop_radius = _POSITION_NOISE_M

    if stop is not None:
        if (
            candidate is not None
            and candidate.phase is stop
            and candidate.area_id == report.area_id
            and _distance_m(candidate.position, report.position) <= stop_radius + _DISTANCE_EPSILON_M
        ):
            next_state = MotionState(
                phase=stop,
                last_observed_at=state.last_observed_at,
                reference_position=_centre(candidate.position, report.position),
                area_id=report.area_id,
                anchorage_radius_m=_anchorage_radius(report.length_m),
            )
            kind = EventKind.BERTHED if stop is MotionPhase.BERTHED else EventKind.ANCHORED
            events = () if candidate.quiet else (MotionEvent(kind, state.last_observed_at, report.area_id),)
            return next_state, events
        return replace(state, _candidate=_Candidate(stop, report.position, report.area_id, quiet_stop)), ()

    if report.area is Area.FAIRWAY and state.phase is not MotionPhase.FAIRWAY:
        if (
            candidate is not None
            and candidate.phase is MotionPhase.FAIRWAY
            and _distance_m(candidate.position, report.position) >= _POSITION_NOISE_M
        ):
            return (
                MotionState(MotionPhase.FAIRWAY, state.last_observed_at, area_id=report.area_id),
                (MotionEvent(EventKind.FAIRWAY_ENTERED, state.last_observed_at, report.area_id),),
            )
        return replace(state, _candidate=_Candidate(MotionPhase.FAIRWAY, report.position)), ()

    return replace(state, _candidate=None), ()


def _advance_held(
    state: MotionState, report: Observation, reference: Position,
) -> tuple[MotionState, tuple[MotionEvent, ...]]:
    berth = state.phase is MotionPhase.BERTHED
    distance = _distance_m(reference, report.position)
    outside = (
        distance >= _BERTH_RADIUS_M - _DISTANCE_EPSILON_M
        if berth
        else distance > state.anchorage_radius_m + _DISTANCE_EPSILON_M
    )
    if not outside:
        return replace(state, _candidate=None), ()

    phase = MotionPhase.DEPARTING if berth else MotionPhase.APPROACH
    candidate = state._candidate
    if candidate is not None:
        previous_distance = _distance_m(reference, candidate.position)
        progress = distance - previous_distance
        farther = progress >= _OUTWARD_CONFIRMATION_M - _DISTANCE_EPSILON_M
        moving_outside = (
            progress >= -_DISTANCE_EPSILON_M
            and _distance_m(candidate.position, report.position) >= _POSITION_NOISE_M
        )
        if farther or moving_outside:
            event = MotionEvent(
                EventKind.DEPARTURE if berth else EventKind.ANCHORAGE_DEPARTURE,
                state.last_observed_at,
                state.area_id,
            )
            departed = MotionState(
                phase,
                state.last_observed_at,
                reference_position=reference,
                area_id=state.area_id,
                anchorage_radius_m=state.anchorage_radius_m,
            )
            # This report can start a fairway candidate. It cannot confirm a second event.
            next_state, _ = _advance_unheld(departed, report)
            return next_state, (event,)
        if progress >= -_DISTANCE_EPSILON_M:
            # Preserve the first outside fix so small, genuine progress accumulates.
            return state, ()
    return replace(state, _candidate=_Candidate(phase, report.position)), ()


def advance_motion(
    state: MotionState | None, report: Observation, *, baseline: bool = False,
) -> tuple[MotionState | None, tuple[MotionEvent, ...]]:
    """Advance one ship only when its source reports a newer valid position."""
    observed_at = _as_utc(report.observed_at)
    if (
        observed_at is None
        or report.position == (0, 0)
        or not (-90 <= report.lat <= 90 and -180 <= report.lon <= 180)
    ):
        return state, ()
    if state is not None and observed_at <= state.last_observed_at:
        return state, ()
    if (
        state is not None and state.signal_lost_at is not None
        and observed_at <= state.signal_lost_at
    ):
        return state, ()

    if state is None or state.phase is MotionPhase.SIGNAL_LOST:
        initial = MotionState(MotionPhase.APPROACH, observed_at)
        next_state, _ = _advance_unheld(initial, report, quiet_stop=baseline)
        events = () if baseline else (MotionEvent(EventKind.OUTER_ARRIVAL, observed_at),)
        return next_state, events

    updated = replace(state, last_observed_at=observed_at, missing_since=None)
    if updated.phase in (MotionPhase.BERTHED, MotionPhase.ANCHORED) and updated.reference_position is not None:
        return _advance_held(updated, report, updated.reference_position)
    return _advance_unheld(updated, report)


def note_missing(
    state: MotionState | None, checked_at: datetime, *, feed_succeeded: bool,
) -> MotionState | None:
    """Observe an absent ship in a successful feed without inventing a report time."""
    if state is None or not feed_succeeded:
        return state
    when = _as_utc(checked_at)
    if when is None or when <= state.last_observed_at:
        return state
    if state.signal_lost_at is not None:
        return replace(state, signal_lost_at=when) if when > state.signal_lost_at else state
    since = state.missing_since or when
    if when < since:
        return state
    if when - since >= _SIGNAL_LOST_AFTER:
        return MotionState(
            MotionPhase.SIGNAL_LOST, state.last_observed_at,
            missing_since=since, signal_lost_at=when,
        )
    return replace(state, missing_since=since, _candidate=None)
