"""Pair confirmed pilot board changes with AIS berthing and estimate duration."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from math import isfinite
import re
from statistics import median
from typing import Iterable

from motion_integration import MotionUpdate
from motion_judgment import Area, MotionPhase
from motion_storage import BerthingTrip
from pilot_alerts_v2 import BerthDestination, berthing_destination, is_inbound_origin, is_pob_status, matches_ais_berth


_KST = timezone(timedelta(hours=9))
_MIN_TRIP = timedelta(minutes=10)
_MAX_TRIP = timedelta(hours=4)
_COLLECTION_GRACE = timedelta(minutes=5)
_RECENT = timedelta(days=90)
_MIN_SAMPLES = 5
_DEFAULT_MINUTES = 60
_MAX_RESCHEDULE = timedelta(hours=2)


def _value(row: dict, key: str) -> str:
    return str(row.get(key) or "").strip()


def _key(value: str) -> str:
    return "".join(character for character in value.upper() if character.isalnum())


def _mmsi(row: dict) -> str:
    for field in ("aisMmsi", "mmsi", "MMSI", "mmsiNo"):
        value = _value(row, field)
        if re.fullmatch(r"[0-9]{9}", value) and value != "000000000":
            return value
    return ""


def _length(value: str) -> float | None:
    match = re.fullmatch(r"([0-9]+(?:[.,][0-9]+)?)\s*(?:m|미터)?", value, re.IGNORECASE)
    if match:
        length = float(match[1].replace(",", "."))
        if isfinite(length) and length > 0:
            return length
    return None


@dataclass(frozen=True)
class _Forecast:
    row: dict
    destination: BerthDestination
    group: tuple[str, str, str, str]
    scheduled_day: date
    scheduled_at: datetime | None
    pob: bool

    @classmethod
    def parse(cls, row: dict, fetched_at: datetime) -> "_Forecast | None":
        origin = _value(row, "from")
        destination = berthing_destination(_value(row, "to"))
        name, mmsi, sign = _key(_value(row, "shipName")), _mmsi(row), _key(_value(row, "callSign"))
        day_label = _value(row, "dayLabel")
        if not destination or not is_inbound_origin(origin) or not (name or mmsi) or day_label not in {"오늘", "내일"}:
            return None
        day = fetched_at.astimezone(_KST).date() + timedelta(days=day_label == "내일")
        clock = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", _value(row, "time"))
        scheduled_at = None
        if clock:
            hours, minutes = int(clock[1]), int(clock[2])
            if hours < 24 and minutes < 60:
                scheduled_at = datetime.combine(day, time(hours, minutes, tzinfo=_KST))
        group = (mmsi, "" if mmsi else f"{name}/{sign}", _key(origin), destination.key)
        return cls(dict(row), destination, group, day, scheduled_at, is_pob_status(_value(row, "status")))


@dataclass
class _Voyage:
    forecast: _Forecast
    last_seen_at: datetime
    last_schedule: datetime | None
    pob_at: datetime | None = None
    trip_id: str | None = None
    closed: bool = False

    def observe(self, forecast: _Forecast, fetched_at: datetime) -> None:
        self.last_schedule = forecast.scheduled_at or self.last_schedule
        if forecast.pob and not self.forecast.pob and self.pob_at is None:
            self.pob_at = fetched_at
            # A unique clockless slot represents at most one sample for that route and day.
            slot = self.last_schedule.isoformat() if self.last_schedule else forecast.scheduled_day.isoformat()
            trip_key = (*forecast.group, slot)
            self.trip_id = sha256("\n".join(trip_key).encode()).hexdigest()
        self.forecast = forecast
        self.last_seen_at = fetched_at


class BerthingLearner:
    def __init__(self) -> None:
        self._last_forecast_at: datetime | None = None
        self._voyages: list[_Voyage] = []
        self._current: dict[tuple[str, str, str, str], list[_Voyage]] = {}
        self._trips: dict[str, BerthingTrip] = {}

    def observe_forecast(self, rows: Iterable[dict], fetched_at: datetime) -> None:
        """Observe only complete, chronologically increasing today/tomorrow snapshots."""
        if fetched_at.utcoffset() is None or (self._last_forecast_at and fetched_at <= self._last_forecast_at):
            return
        if self._last_forecast_at and fetched_at.astimezone(_KST).date() != self._last_forecast_at.astimezone(_KST).date():
            self._trips = {
                identity: trip for identity, trip in self._trips.items() if trip.berthed_at >= fetched_at - _RECENT
            }
        self._voyages = [voyage for voyage in self._voyages if fetched_at - voyage.last_seen_at <= timedelta(days=1)]
        by_slot = {(voyage.forecast.group, voyage.last_schedule): voyage for voyage in self._voyages}
        groups = defaultdict(list)
        for row in rows:
            forecast = _Forecast.parse(row, fetched_at)
            if forecast:
                groups[forecast.group].append(forecast)

        current = defaultdict(list)
        for group, forecasts in groups.items():
            previous = self._current.get(group, [])
            counts = defaultdict(int)
            for forecast in forecasts:
                counts[forecast.scheduled_at] += 1
            for forecast in forecasts:
                if counts[forecast.scheduled_at] > 1:
                    continue
                voyage = by_slot.get((group, forecast.scheduled_at)) if forecast.scheduled_at else None
                if voyage is None and len(forecasts) == len(previous) == 1:
                    candidate = previous[0]
                    if self._same_rescheduled_trip(candidate, forecast):
                        voyage = candidate
                if voyage is None:
                    voyage = _Voyage(forecast, fetched_at, forecast.scheduled_at)
                    self._voyages.append(voyage)
                else:
                    voyage.observe(forecast, fetched_at)
                current[group].append(voyage)
        self._current = dict(current)
        self._last_forecast_at = fetched_at

    @staticmethod
    def _same_rescheduled_trip(voyage: _Voyage, forecast: _Forecast) -> bool:
        if voyage.closed or forecast.scheduled_day != voyage.forecast.scheduled_day:
            return False
        return (
            voyage.last_schedule is None or forecast.scheduled_at is None
            or abs(forecast.scheduled_at - voyage.last_schedule) <= _MAX_RESCHEDULE
        )

    def pending_rows(self, now: datetime) -> list[dict]:
        # Use report time for acceptance. Collection may lag the last eligible report by a poll.
        return [voyage.forecast.row for voyage in self._voyages if self._pending(voyage, now, _COLLECTION_GRACE)]

    @staticmethod
    def _pending(voyage: _Voyage, now: datetime, grace: timedelta = timedelta()) -> bool:
        return not voyage.closed and voyage.pob_at is not None and timedelta() <= now - voyage.pob_at <= _MAX_TRIP + grace

    @staticmethod
    def _matches_vessel(voyage: _Voyage, update: MotionUpdate) -> bool:
        if update.pilot_rows is not None:
            return voyage.forecast.row in update.pilot_rows
        row = voyage.forecast.row
        if mmsi := _mmsi(row):
            return mmsi == update.mmsi
        names = {_key(name) for name in (*update.names, update.ship_name)}
        sign = _key(_value(row, "callSign"))
        return _key(_value(row, "shipName")) in names and (
            not sign or not update.call_signs or sign in {_key(value) for value in update.call_signs}
        )

    def observe_berthing(self, update: MotionUpdate) -> BerthingTrip | None:
        if (
            update.observation.area is not Area.BERTH or update.observation.observed_at is None
            or update.state.phase is not MotionPhase.BERTHED
            or (update.previous and update.previous.phase is MotionPhase.BERTHED)
        ):
            return None
        berthed_at = update.observation.observed_at
        actual = update.observation.area_id or ""
        candidates = [
            voyage for voyage in self._voyages
            if self._pending(voyage, berthed_at) and self._matches_vessel(voyage, update)
        ]
        for voyage in candidates:
            # The first confirmed stop closes the candidate, including an outlier or wrong berth.
            voyage.closed = True
        if len(candidates) != 1:
            return None
        voyage = candidates[0]
        destination = voyage.forecast.destination
        if (
            voyage.pob_at is None or voyage.trip_id is None or voyage.trip_id in self._trips
            or berthed_at - voyage.pob_at < _MIN_TRIP or not matches_ais_berth(destination, actual)
        ):
            return None
        row = voyage.forecast.row
        ais_length = update.observation.length_m
        trip = BerthingTrip(
            trip_id=voyage.trip_id, ship_name=update.ship_name, pob_at=voyage.pob_at, berthed_at=berthed_at,
            planned_berth=destination.name, actual_berth=actual, region=destination.region,
            loa_m=_length(_value(row, "loa")) or (ais_length if ais_length and isfinite(ais_length) and ais_length > 0 else None),
            berth_key=destination.key, planned_berth_code=_value(row, "to"),
        )
        self._trips[trip.trip_id] = trip
        return trip

    def add_trips(self, trips: Iterable[BerthingTrip]) -> None:
        for trip in trips:
            if not _MIN_TRIP <= trip.berthed_at - trip.pob_at <= _MAX_TRIP:
                continue
            destination = berthing_destination(trip.planned_berth_code or trip.planned_berth)
            if destination is not None:
                if destination.region != trip.region or not matches_ais_berth(destination, trip.actual_berth):
                    continue
            elif trip.planned_berth_code or not trip.actual_berth or _key(trip.planned_berth) != _key(trip.actual_berth):
                continue
            self._trips.setdefault(trip.trip_id, trip)

    def with_estimates(self, rows: Iterable[dict], fetched_at: datetime, now: datetime) -> list[dict]:
        berth_samples = defaultdict(list)
        region_samples = defaultdict(list)
        for trip in self._trips.values():
            if now - _RECENT <= trip.berthed_at <= now:
                minutes = (trip.berthed_at - trip.pob_at).total_seconds() / 60
                berth_samples[(trip.region, _key(trip.actual_berth))].append(minutes)
                region_samples[trip.region].append(minutes)
        berth_stats = {key: (median(values), len(values)) for key, values in berth_samples.items() if len(values) >= _MIN_SAMPLES}
        region_stats = {key: (median(values), len(values)) for key, values in region_samples.items() if len(values) >= _MIN_SAMPLES}

        result = []
        for row in rows:
            forecast = _Forecast.parse(row, fetched_at)
            if forecast is None:
                result.append(row)
                continue
            base = forecast.scheduled_at
            base_kind = "scheduledPilot"
            matching = [
                voyage for voyage in self._current.get(forecast.group, [])
                if voyage.forecast.scheduled_at == forecast.scheduled_at and voyage.forecast.scheduled_day == forecast.scheduled_day
            ]
            if forecast.pob and len(matching) == 1 and matching[0].pob_at is not None:
                base, base_kind = matching[0].pob_at, "observedPob"
            if base is None:
                result.append(row)
                continue
            place = forecast.destination
            if (by_berth := berth_stats.get((place.region, _key(place.ais_name or "")))) is not None:
                (minutes, count), basis, basis_name = by_berth, "berth", place.name
            elif (by_region := region_stats.get(place.region)) is not None:
                (minutes, count), basis, basis_name = by_region, "region", place.region
            else:
                minutes, basis, basis_name, count = _DEFAULT_MINUTES, "default", "기본 60분", 0
            result.append({**row, "berthingEstimate": {
                "estimatedAt": (base + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat(),
                "baseAt": base.astimezone(timezone.utc).isoformat(), "baseKind": base_kind,
                "durationMinutes": minutes, "basis": basis, "basisName": basis_name, "sampleCount": count,
            }})
        return result
