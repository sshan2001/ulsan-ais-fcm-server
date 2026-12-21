"""Pure AIS motion decisions. Zone classification and delivery are caller responsibilities."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import atan2, cos, isfinite, radians, sin, sqrt

from v2_feeds import ais_observed_at
from mooring import BY_LABEL, OIL_BUOYS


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
    OUTER_DEPARTURE = "outer_departure"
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
_ANCHORAGE_DEPARTURE_MAX_AGE = timedelta(minutes=10)
_SLOW_ANCHORAGE_DEPARTURE_REPORTS = 3
_SLOW_ANCHORAGE_DEPARTURE_PROGRESS_M = 40.0
_FACILITY_WINDOW = timedelta(minutes=10)
_SLOW_FACILITY_PROGRESS_M = 15.0
_OUTER_DEPARTURE_MIN_DISTANCE_M = 300.0
_OUTER_DEPARTURE_PROGRESS_M = 50.0
_OUTER_DEPARTURE_CROSSING_WINDOW = timedelta(minutes=15)
_OUTER_DEPARTURE_CONFIRMATION_WINDOW = timedelta(minutes=10)
# A ship drifting or swinging at anchor outside is not leaving port: a re-armed candidate and the
# confirmation need way on, and a departure never confirmed stops waiting after a few hours.
_OUTER_DEPARTURE_MIN_SPEED_KN = 2.0
_OUTER_DEPARTURE_PENDING_MAX = timedelta(hours=6)


@dataclass(frozen=True)
class Observation:
    observed_at: datetime | None
    lat: float
    lon: float
    speed_knots: float | None = None
    area: Area = Area.OPEN_WATER
    area_id: str | None = None
    length_m: float | None = None
    outside_managed_distance_m: float | None = None  # Zero inside the monitored area.
    course_degrees: float | None = None

    @property
    def position(self) -> Position:
        return self.lat, self.lon


@dataclass(frozen=True)
class MotionEvent:
    kind: EventKind
    observed_at: datetime
    area_id: str | None = None
    reason: str | None = None
    outward_start: tuple[datetime, float, int] | None = None


@dataclass(frozen=True)
class _AnchorageDepartureEvidence:
    first_at: datetime
    first_distance_m: float
    last_distance_m: float
    reports: int
    fast_start_distance_m: float | None
    in_fairway: bool


@dataclass(frozen=True)
class _FacilityProgress:
    first_at: datetime
    first_distance: float
    last_distance: float
    reports: int
    fast_start: float | None


@dataclass(frozen=True)
class _Candidate:
    phase: MotionPhase
    position: Position
    area_id: str | None = None
    quiet: bool = False
    anchorage_departure: _AnchorageDepartureEvidence | None = None
    facility: _FacilityProgress | None = None
    buoy_length_m: float | None = None


@dataclass(frozen=True)
class _OuterDepartureEvidence:
    last_distance_m: float
    inside_at: datetime | None = None
    outside: tuple[datetime, float] | None = None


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
    outer_departure_pending: bool = False
    _outer_departure: _OuterDepartureEvidence | None = None
    outer_departure_since: datetime | None = None
    # A berth or anchorage stop the ship held when its signal was lost; its spot stays in reference_position.
    held_before_loss: MotionPhase | None = None
    buoy_radius_m: float | None = None
    # Used only to choose the alert category for the next confirmed stop.
    departure_anchorage: str | None = None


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


def restored_buoy_label(state: MotionState) -> str | None:
    # Old checkpoints transposed the two names. Never relabel an unrelated stop.
    if state.reference_position and state.area_id in BY_LABEL and state.area_id.startswith("S.OIL"):
        for buoy in OIL_BUOYS:
            if buoy.name.startswith("S.OIL") and _distance_m(state.reference_position, buoy.center) <= buoy.radius_m:
                return buoy.label
    return state.area_id


def _buoy_range(area_id: str | None, reference: Position, length_m: float | None) -> float | None:
    buoy = BY_LABEL.get(area_id)
    if buoy is None:
        return None
    # Bow mooring with antenna near the stern. Keep a margin beyond the initial observation.
    length = length_m if length_m and 0 < length_m <= 450 else 0
    return max(buoy.radius_m, length + 100, _distance_m(buoy.center, reference) + 30)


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
            center = _centre(candidate.position, report.position)
            next_state = MotionState(
                phase=stop,
                last_observed_at=state.last_observed_at,
                reference_position=center,
                area_id=report.area_id,
                anchorage_radius_m=_anchorage_radius(report.length_m),
                buoy_radius_m=_buoy_range(report.area_id, center, report.length_m or candidate.buoy_length_m),
            )
            kind = EventKind.BERTHED if stop is MotionPhase.BERTHED else EventKind.ANCHORED
            events = () if candidate.quiet else (MotionEvent(kind, state.last_observed_at, report.area_id),)
            return next_state, events
        length = report.length_m if report.area_id in BY_LABEL else None
        return replace(state, _candidate=_Candidate(
            stop, report.position, report.area_id, quiet_stop, buoy_length_m=length,
        )), ()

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


def _check_anchorage_departure(
    state: MotionState, report: Observation, distance: float,
) -> tuple[MotionState, bool]:
    speed = report.speed_knots
    if speed is None or not isfinite(speed) or speed <= 0:
        return replace(state, _candidate=None), False

    at = state.last_observed_at
    fast_start_distance_m = distance if speed > _STOPPED_MAX_KNOTS else None
    in_fairway = report.area is Area.FAIRWAY
    previous = state._candidate.anchorage_departure if state._candidate is not None else None
    evidence = _AnchorageDepartureEvidence(at, distance, distance, 1, fast_start_distance_m, in_fairway)
    if previous is not None and at - previous.first_at <= _ANCHORAGE_DEPARTURE_MAX_AGE:
        progress = distance - previous.last_distance_m
        if progress > _DISTANCE_EPSILON_M:
            # Measure how much farther the ship is from its confirmed anchorage position.
            fast_departure = False
            if fast_start_distance_m is not None and previous.fast_start_distance_m is not None:
                fast_start_distance_m = previous.fast_start_distance_m
                fast_departure = distance - fast_start_distance_m >= _OUTWARD_CONFIRMATION_M - _DISTANCE_EPSILON_M
            fairway_departure = (
                in_fairway and previous.in_fairway and progress >= _POSITION_NOISE_M - _DISTANCE_EPSILON_M
            )
            slow_departure = (
                previous.reports + 1 >= _SLOW_ANCHORAGE_DEPARTURE_REPORTS
                and distance - previous.first_distance_m >= _SLOW_ANCHORAGE_DEPARTURE_PROGRESS_M - _DISTANCE_EPSILON_M
            )
            if fast_departure or fairway_departure or slow_departure:
                return state, True
            evidence = replace(
                previous, last_distance_m=distance, reports=previous.reports + 1,
                fast_start_distance_m=fast_start_distance_m, in_fairway=in_fairway,
            )
    candidate = _Candidate(MotionPhase.APPROACH, report.position, anchorage_departure=evidence)
    return replace(state, _candidate=candidate), False


def _confirm_held_departure(
    state: MotionState, report: Observation, reference: Position, reason: str | None = None,
) -> tuple[MotionState, tuple[MotionEvent, ...]]:
    berth = state.phase is MotionPhase.BERTHED
    progress = state._candidate.facility if state._candidate else None
    event = MotionEvent(
        EventKind.DEPARTURE if berth else EventKind.ANCHORAGE_DEPARTURE,
        state.last_observed_at,
        state.area_id,
        reason,
        (progress.first_at, progress.first_distance, progress.reports + 1) if progress else None,
    )
    departed = MotionState(
        MotionPhase.DEPARTING if berth else MotionPhase.APPROACH,
        state.last_observed_at,
        reference_position=reference,
        area_id=state.area_id,
        anchorage_radius_m=state.anchorage_radius_m,
    )
    # This report can start a fairway candidate. It cannot confirm a second event.
    next_state, _ = _advance_unheld(departed, report)
    return next_state, (event,)


def _facility_progress(
    state: MotionState, report: Observation, reference: Position, distance: float,
) -> tuple[MotionState, tuple[MotionEvent, ...]]:
    speed = report.speed_knots
    if speed is None or not isfinite(speed) or speed <= 0:
        return replace(state, _candidate=None), ()
    at = state.last_observed_at
    fast = distance if speed > _STOPPED_MAX_KNOTS else None
    evidence = _FacilityProgress(at, distance, distance, 1, fast)
    facility = "buoy" if state.area_id in BY_LABEL else "berth"
    prev = state._candidate.facility if state._candidate else None
    if prev and at - prev.first_at <= _FACILITY_WINDOW and distance > prev.last_distance + _DISTANCE_EPSILON_M:
        if fast is not None and prev.fast_start is not None:
            fast = prev.fast_start
            if distance - fast >= _OUTWARD_CONFIRMATION_M - _DISTANCE_EPSILON_M:
                return _confirm_held_departure(state, report, reference, f"{facility}_fast_outward")
        if prev.reports >= 2 and distance - prev.first_distance >= _SLOW_FACILITY_PROGRESS_M - _DISTANCE_EPSILON_M:
            return _confirm_held_departure(state, report, reference, f"{facility}_slow_outward")
        evidence = replace(prev, last_distance=distance, reports=prev.reports + 1, fast_start=fast)
    candidate = _Candidate(MotionPhase.DEPARTING, report.position, facility=evidence)
    return replace(state, _candidate=candidate), ()


def _advance_held(
    state: MotionState, report: Observation, reference: Position,
) -> tuple[MotionState, tuple[MotionEvent, ...]]:
    berth = state.phase is MotionPhase.BERTHED
    buoy = BY_LABEL.get(state.area_id) if berth else None
    if buoy:
        # Use the held buoy even after the vessel leaves its chart area.
        # A missing length on a later fix must never shrink the swing area.
        radius = max(state.buoy_radius_m or 0, _buoy_range(state.area_id, reference, report.length_m))
        if radius != state.buoy_radius_m:
            # A candidate inside the enlarged circle cannot count as outward progress.
            state = replace(state, buoy_radius_m=radius, _candidate=None)
        radial = _distance_m(buoy.center, report.position)
        if radial <= radius:
            return replace(state, _candidate=None), ()
        return _facility_progress(state, report, reference, radial)
    distance = _distance_m(reference, report.position)
    outside = (
        distance >= _BERTH_RADIUS_M - _DISTANCE_EPSILON_M
        if berth
        else distance > state.anchorage_radius_m + _DISTANCE_EPSILON_M
    )
    if not outside:
        return replace(state, _candidate=None), ()

    if not berth:
        checked, confirmed = _check_anchorage_departure(state, report, distance)
        return _confirm_held_departure(checked, report, reference) if confirmed else (checked, ())

    if "T/S" not in (state.area_id or ""):
        return _facility_progress(state, report, reference, distance)

    # Preserve the original two-fix rule for T/S, including lateral departures.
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
            return _confirm_held_departure(state, report, reference)
        if progress >= -_DISTANCE_EPSILON_M:
            # Preserve the first outside fix so small, genuine progress accumulates.
            return state, ()
    return replace(state, _candidate=_Candidate(MotionPhase.DEPARTING, report.position)), ()


def _advance_outer_departure(
    previous: MotionState, state: MotionState, report: Observation, events: tuple[MotionEvent, ...],
    on_evidence_dropped: Callable[[str], None] | None,
) -> tuple[MotionState, tuple[MotionEvent, ...]]:
    departed = any(event.kind in (EventKind.DEPARTURE, EventKind.ANCHORAGE_DEPARTURE) for event in events)
    if not departed and not previous.outer_departure_pending:
        return state, events
    closed = {"outer_departure_pending": False, "_outer_departure": None, "outer_departure_since": None,
              "departure_anchorage": None}
    if state.phase in (MotionPhase.BERTHED, MotionPhase.ANCHORED):
        dropped = previous._outer_departure
        if dropped is not None and dropped.outside is not None and on_evidence_dropped is not None:
            on_evidence_dropped("confirmed_stop")
        return replace(state, **closed), events

    at = state.last_observed_at
    # A restored pending flag has no start time: count from the first fix after the restart.
    since = at if departed else (previous.outer_departure_since or at)
    if not departed and at - since > _OUTER_DEPARTURE_PENDING_MAX:
        if on_evidence_dropped is not None:
            on_evidence_dropped("pending_expired")
        return replace(state, **closed), events

    # The voyage remains open through a fairway phase change, until a stop or a confirmed exit.
    evidence = None if departed else previous._outer_departure
    distance = report.outside_managed_distance_m
    origin = next((e.area_id for e in events if e.kind is EventKind.ANCHORAGE_DEPARTURE), None)
    pending = {"outer_departure_pending": True, "outer_departure_since": since,
               "departure_anchorage": origin if departed else previous.departure_anchorage}
    if distance is None or not isfinite(distance) or distance < 0:
        return replace(state, _outer_departure=evidence, **pending), events
    under_way = report.speed_knots is not None and report.speed_knots >= _OUTER_DEPARTURE_MIN_SPEED_KN

    inside_at = evidence.inside_at if evidence is not None else None
    outside = evidence.outside if evidence is not None else None
    drop_reason = None
    if distance == 0:
        if outside is not None:
            drop_reason = "returned_inside"
        inside_at = at
        outside = None
    elif outside is not None:
        first_at, first_distance = outside
        if at - first_at > _OUTER_DEPARTURE_CONFIRMATION_WINDOW:
            drop_reason = "confirmation_window_expired"
            inside_at = None
            outside = None
        elif under_way and distance - first_distance >= _OUTER_DEPARTURE_PROGRESS_M - _DISTANCE_EPSILON_M:
            event = MotionEvent(EventKind.OUTER_DEPARTURE, at)
            return replace(state, **closed), (*events, event)
    elif inside_at is not None and at - inside_at > _OUTER_DEPARTURE_CROSSING_WINDOW:
        drop_reason = "inside_window_expired"
        inside_at = None

    # After a gap, an increase from the last valid distance can start a new candidate. It needs
    # another fresh observation to confirm 50 m of travel from this point.
    moving_outward = (
        under_way and evidence is not None and distance - evidence.last_distance_m > _DISTANCE_EPSILON_M
    )
    if outside is None and distance >= _OUTER_DEPARTURE_MIN_DISTANCE_M - _DISTANCE_EPSILON_M:
        if inside_at is not None or moving_outward:
            outside = (at, distance)
    if drop_reason is not None and on_evidence_dropped is not None:
        on_evidence_dropped(drop_reason)
    evidence = _OuterDepartureEvidence(distance, inside_at, outside)
    return replace(state, _outer_departure=evidence, **pending), events


def advance_motion(
    state: MotionState | None, report: Observation, *, baseline: bool = False,
    on_outer_evidence_dropped: Callable[[str], None] | None = None,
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

    if (
        state is not None and state.phase is MotionPhase.SIGNAL_LOST
        and state.held_before_loss is not None and state.reference_position is not None
        and _stop_phase(report) is state.held_before_loss and report.area_id == state.area_id
    ):
        radius = _BERTH_RADIUS_M if state.held_before_loss is MotionPhase.BERTHED else state.anchorage_radius_m
        if state.area_id in BY_LABEL or _distance_m(state.reference_position, report.position) <= radius + _DISTANCE_EPSILON_M:
            # Still stopped at the same spot: the signal came back, the ship did not arrive again.
            resumed = MotionState(
                state.held_before_loss, observed_at, reference_position=state.reference_position,
                area_id=state.area_id, anchorage_radius_m=state.anchorage_radius_m, buoy_radius_m=state.buoy_radius_m,
            )
            return resumed, ()

    if state is None or state.phase is MotionPhase.SIGNAL_LOST:
        initial = MotionState(MotionPhase.APPROACH, observed_at)
        next_state, _ = _advance_unheld(initial, report, quiet_stop=baseline)
        events = () if baseline else (MotionEvent(EventKind.OUTER_ARRIVAL, observed_at),)
        return next_state, events

    updated = replace(state, last_observed_at=observed_at, missing_since=None)
    if updated.phase in (MotionPhase.BERTHED, MotionPhase.ANCHORED) and updated.reference_position is not None:
        next_state, events = _advance_held(updated, report, updated.reference_position)
    else:
        next_state, events = _advance_unheld(updated, report)
    return _advance_outer_departure(state, next_state, report, events, on_outer_evidence_dropped)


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
        lost = MotionState(
            MotionPhase.SIGNAL_LOST, state.last_observed_at,
            missing_since=since, signal_lost_at=when,
        )
        if state.phase in (MotionPhase.BERTHED, MotionPhase.ANCHORED) and state.reference_position is not None:
            # A ship can sit at anchor with its AIS silent for days. Remember where it was.
            lost = replace(
                lost, reference_position=state.reference_position, area_id=state.area_id,
                anchorage_radius_m=state.anchorage_radius_m, held_before_loss=state.phase, buoy_radius_m=state.buoy_radius_m,
            )
        return lost
    return replace(state, missing_since=since, _candidate=None)
