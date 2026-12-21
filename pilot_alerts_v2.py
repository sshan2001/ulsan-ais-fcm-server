"""Change detection and message format shared by the Task 6 pilot feed."""

import re
from hashlib import sha256
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock


_KST = timezone(timedelta(hours=9))
_STATUS_NAMES = {
    "badWeather": "BAD WEATHER",
    "denseFog": "DENSE FOG",
    "reConfirm": "RE-CONFIRM",
    "processing": "PROCESSING",
    "pob": "P.O.B",
    "urgent": "URGENT",
}


def validated_pilot_settings(value):
    if not isinstance(value, dict):
        return None
    enabled = value.get("enabled")
    notify_new = value.get("notifyNew")
    disabled = value.get("disabledStatuses")
    if not isinstance(enabled, bool) or not isinstance(notify_new, bool):
        return None
    if not isinstance(disabled, list) or any(
        not isinstance(status, str) or (status not in _STATUS_NAMES and status != "none")
        for status in disabled
    ):
        return None
    return {"enabled": enabled, "notifyNew": notify_new, "disabledStatuses": list(dict.fromkeys(disabled))}


def _text(row, key):
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def _pilot_status(raw):
    upper = raw.upper()
    if "P.O.B" in upper or upper == "POB":
        kind = "pob"
    elif "PROCESS" in upper:
        kind = "processing"
    elif "DENSE" in upper or "FOG" in upper:
        kind = "denseFog"
    elif "BAD" in upper or "WEATHER" in upper:
        kind = "badWeather"
    elif any(alias in upper for alias in ("RE-CONFIRM", "RECONFIRM", "RE CONFIRM")):
        kind = "reConfirm"
    elif "URGENT" in upper:
        kind = "urgent"
    else:
        kind = "none"
    return kind, _STATUS_NAMES.get(kind, raw or "도선예정")


# The display names and berth aliases follow mobile-app's Task 5 berth mapping.
_BERTHS = {
    "YMP": ("본항", "염포부두"),
    "UTT": ("본항", "UTT부두"),
    "SK": ("본항", "SK부두"),
    "LPG": ("본항", "가스부두"),
    "COAL": ("본항", "석탄부두"),
    "HCP": ("본항", "현대자동차부두"),
    "HMD": ("본항", "현대미포부두"),
    "YDP": ("본항", "용잠부두"),
    "YJ": ("본항", "용잠부두"),
    "GRAIN": ("본항", "양곡부두"),
    "YG": ("본항", "양곡부두"),
    "AUTO": ("본항", "자동차부두"),
    "CAR": ("본항", "자동차부두"),
    "OTK": ("온산", "OTK부두"),
    "OTK1": ("온산", "OTK1부두"),
    "OTK2": ("온산", "OTK2부두"),
    "SOIL": ("온산", "S-Oil부두"),
    "SOILA": ("온산", "S-Oil부두"),
    "SOILF": ("온산", "S-Oil부두"),
    "S-OIL": ("온산", "S-Oil부두"),
    "S.OIL": ("온산", "S-Oil부두"),
    "JSTT": ("온산", "정일스톨트부두"),
    "JST": ("온산", "정일스톨트부두"),
    "OP": ("온산", "온산부두"),
    "OS": ("온산", "온산부두"),
    "ONSAN": ("온산", "온산부두"),
    "DHP": ("온산", "대한유화부두"),
    "DAEHAN": ("온산", "대한유화부두"),
    "DP": ("온산", "달포부두"),
    "UNCT": ("신항", "신항컨부두"),
    "KET": ("신항", "KET부두"),
    "SP": ("신항", "남신항부두"),
    "YY": ("신항", "용연부두"),
    "LS": ("신항", "LS MNM 신항부두"),
    "LSMNM": ("신항", "LS MNM 신항부두"),
    "KCTC": ("신항", "대한통운신항부두"),
    "CJ": ("신항", "대한통운신항부두"),
    "MIPO": ("미포", "미포부두"),
    "MP": ("미포", "미포부두"),
}
_REGIONAL_BERTH = re.compile(r"[A-Z]+(?:[-.][A-Z]+)*(?:[1-9]\d*)?(?:#[1-9]\d*(?:-[1-9]\d*)?)?")
_DASHES = str.maketrans({"－": "-", "–": "-", "—": "-"})
_BUOYS = {"SKB": "SK 부이", "SK-B": "SK 부이", "SOIL-BY": "S-Oil 부이"}
_PILOT_POINTS = {"P/S", "PS", "P.S", "P.S."}
_NUMBERED_AIS_BERTHS = (
    (re.compile(r"P#8([12])"), "울산본항 8-{}부두"),
    (re.compile(r"P#([1-9])"), "울산본항 {}부두"),
    (re.compile(r"SK#?([1-8])"), "울산본항 SK{}부두"),
    (re.compile(r"OTK#?([12])"), "온산항 OTK{}부두"),
    (re.compile(r"S[.-]?OIL#?([1-4])"), "온산항 S-Oil {}부두"),
    (re.compile(r"(?:OP|OS|ONSAN)#?([1-4])"), "온산항 온산{}부두"),
)
# The AIS chart may represent fewer berths than the pilot board. Use exact zone
# names for learning and leave aggregate terminal codes unpaired.
_NAMED_AIS_BERTHS = {
    ("본항", "염포부두"): "울산본항 염포부두",
    ("본항", "UTT부두"): "울산본항 UTT부두",
    ("본항", "가스부두"): "울산본항 가스부두",
    ("본항", "석탄부두"): "울산본항 석탄부두",
    ("본항", "양곡부두"): "울산본항 양곡부두",
    ("본항", "자동차부두"): "울산본항 자동차부두",
    ("본항", "현대자동차부두"): "울산본항 자동차부두",
    ("온산", "대한유화부두"): "온산항 대한유화부두",
    ("온산", "달포부두"): "온산항 달포부두",
    ("신항", "신항컨부두"): "울산신항 신항컨부두",
    ("신항", "용연부두"): "울산신항 용연부두",
    ("신항", "LS MNM 신항부두"): "울산신항 LS MNM 신항부두",
    ("신항", "UTK 신항부두"): "울산신항 UTK 신항부두",
    ("신항", "대한통운신항부두"): "울산신항 대한통운신항부두",
    ("미포", "미포부두"): "미포항 미포부두",
}


def _pilot_place_code(raw: str) -> str:
    code = re.sub(r"\s+", "", raw.upper())
    return re.sub(r"NO\.?(?=\d+$)", "", code, count=1).translate(_DASHES)


def _destination(raw):
    code = _pilot_place_code(raw)
    if code in _PILOT_POINTS:
        return "외항", "도선점(P/S)", False
    if re.fullmatch(r"(?:M-?[1-7]|E-?[1-3])", code):
        return "외항", f"{code.replace('-', '')} 묘박지", False
    if code in _BUOYS:
        return "외항", _BUOYS[code], False
    if buoy := re.fullmatch(r"SOIL-BY#?([12])", code):
        return "외항", f"S-Oil {buoy[1]}번 부이", False
    if code in {"P#81", "P#82"}:
        return "본항", f"울산본항 8-{code[-1]}부두", True
    if code in {"SP#9", "SP#9(UTK)"}:
        return "신항", "UTK 신항부두", True
    utk = re.fullmatch(r"UTK#?([12])", code)
    if utk:
        return "온산", f"UTK부두 {utk[1]}번석", True
    match = re.fullmatch(r"([A-Z0-9.-]+)#([1-9]\d*(?:-[1-9]\d*)?)", code)
    base, number = match.groups() if match else (code, "")
    if base in _BERTHS:
        region, name = _BERTHS[base]
    elif re.fullmatch(r"SK\d+", base):
        region, name, number = "본항", f"{base}부두", ""
    elif base == "P" and number:
        region = "본항" if re.fullmatch(r"P#[1-9]\d*", code) else "기타"
        return region, f"울산본항 {number}번선석", True
    else:
        alias = re.fullmatch(r"([A-Z.-]+)(\d+)", base)
        if not alias or alias[1] not in _BERTHS:
            return "기타", raw or "-", False
        region, name = _BERTHS[alias[1]]
        number = alias[2]
    if not _REGIONAL_BERTH.fullmatch(code):
        region = "기타"
    return region, f"{name} {number}번석" if number else name, True


@dataclass(frozen=True)
class BerthDestination:
    key: str
    name: str
    region: str
    ais_name: str | None = None


def berthing_destination(raw: str) -> BerthDestination | None:
    if not isinstance(raw, str):
        return None
    region, name, is_berth = _destination(raw)
    if not is_berth or region == "기타":
        return None

    code = _pilot_place_code(raw)
    ais_name = _NAMED_AIS_BERTHS.get((region, name))
    for pattern, label in _NUMBERED_AIS_BERTHS:
        match = pattern.fullmatch(code)
        if match is not None:
            ais_name = label.format(match[1])
            break
    if ais_name is not None:
        name = ais_name
    key = f"{region}:{_pilot_place_code(name)}"
    return BerthDestination(key, name, region, ais_name)


def matches_ais_berth(destination: BerthDestination, actual_name: str) -> bool:
    if destination.ais_name == "울산본항 8부두" and actual_name in ("울산본항 8-1부두", "울산본항 8-2부두"):
        return True
    return (
        destination.ais_name is not None and isinstance(actual_name, str)
        and _pilot_place_code(destination.ais_name) == _pilot_place_code(actual_name)
    )


def is_inbound_origin(raw: str) -> bool:
    if not isinstance(raw, str):
        return False
    code = _pilot_place_code(raw)
    return (
        code in _PILOT_POINTS or code in {"도선점", "도선점(P/S)"}
        or re.fullmatch(r"(?:M[-#]?[1-7]|E[-#]?[1-3])(?:묘박지)?", code) is not None
        or re.fullmatch(r"(?:SK|S[.-]?OIL)(?:[-_]?(?:BUOY|BY|B)|부이)(?:[-_#]?[1-9]\d*)?(?:부이)?", code) is not None
    )


def is_pob_status(raw: str) -> bool:
    return isinstance(raw, str) and re.fullmatch(r"P\s*\.?\s*O\s*\.?\s*B\.?", raw.strip().upper()) is not None


def _estimated_berth_time(clock):
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", clock)
    if not match:
        return ""
    hour, minute = (int(part) for part in match.groups())
    if hour >= 24 or minute >= 60:
        return ""
    return f" 접안 예상 {(hour + 1) % 24:02d}:{minute:02d}"


def pilot_message(row):
    region, place, is_berth = _destination(_text(row, "to"))
    _, status = _pilot_status(_text(row, "status"))
    ship = _text(row, "shipName")
    clock = _text(row, "time")
    day = _text(row, "dayLabel")
    if not clock or clock == "-":
        schedule = "도선 시각 미정"
    else:
        schedule = f"도선 {clock}" if not day or day == "오늘" else f"도선 {clock} ({day})"
    eta = _estimated_berth_time(clock) if is_berth else ""
    return f"[{region}] {ship} · {status} · {schedule} → {place}{eta}"


def _ship_key(value):
    return re.sub(r"[^A-Z0-9가-힣]", "", value.upper()) if isinstance(value, str) else ""


def _match_forecast(key, forecasts):
    """3.2.2 앱과 같은 규칙: 같은 이름 우선, 없으면 둘 다 5글자 이상일 때 한쪽이 다른 쪽을 포함."""
    row = forecasts.get(key)
    if row is not None or len(key) < 5:
        return row
    for other, candidate in forecasts.items():
        if len(other) >= 5 and (other in key or key in other):
            return candidate
    return None


def _schedule_key(row, checked_at):
    _, status = _pilot_status(_text(row, "status"))
    clock = _text(row, "time")
    day = _text(row, "dayLabel")
    if day in {"오늘", "내일"}:
        date = checked_at.astimezone(_KST).date() + timedelta(days=day == "내일")
        day = date.isoformat()
    return (status.upper(), clock.zfill(5) if clock and clock != "-" else "", day)


@dataclass
class PilotAlert:
    tokens: list[str]
    ship_name: str
    body: str
    urgent: bool = False


class PilotAlertTracker:
    """Compare complete snapshots, warming new subscriptions before sending."""

    def __init__(self):
        self._lock = Lock()
        self._checked_at = None
        self._previous = {}
        self._subscriptions = set()

    @staticmethod
    def _subscription(token, key):
        return sha256(f"{token}\0{key}".encode("utf-8")).hexdigest()

    def observe(self, rows, fetched_at, watch, *, storage=None):
        checked_at = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        if checked_at.tzinfo is None:
            raise ValueError("pilot snapshot timestamp requires a timezone")

        forecasts = {}
        for row in rows:
            key = _ship_key(row.get("shipName"))
            if key:
                forecasts.setdefault(key, row)

        recipients = {}
        subscriptions = set()
        for token, record in watch.items():
            if not isinstance(record, dict):
                continue
            settings = validated_pilot_settings(record.get("pilotAlertSettings"))
            ships = record.get("ships")
            if settings is None or not isinstance(ships, list):
                continue
            excluded = record.get("notificationOffShips", [])
            muted = {_ship_key(name) for name in excluded} if isinstance(excluded, list) else set()
            for key in dict.fromkeys(_ship_key(name) for name in ships):
                if not key:
                    continue
                subscriptions.add(self._subscription(token, key))
                tokens = recipients.setdefault(key, {})
                if settings["enabled"] and key not in muted:
                    tokens[token] = settings

        with self._lock:
            if self._checked_at is None and storage is not None:
                saved = storage.load_pilot()
                if saved:
                    self._checked_at = datetime.fromisoformat(saved["at"])
                    self._previous = {k: tuple(v) if v else None for k, v in saved["forecasts"].items()}
                    self._subscriptions = set(saved["subscriptions"])
            if self._checked_at is not None and checked_at <= self._checked_at:
                return []
            events = []
            next_snapshot = {}
            for key, candidates in recipients.items():
                previous = self._previous.get(key)
                row = _match_forecast(key, forecasts)
                # Absence in a later snapshot does not erase already-seen forecasts.
                current = _schedule_key(row, checked_at) if row is not None else previous
                next_snapshot[key] = current
                if row is None or current == previous:
                    continue

                kind, _ = _pilot_status(_text(row, "status"))
                targets = [
                    token for token, settings in candidates.items()
                    if self._subscription(token, key) in self._subscriptions
                    and (previous is not None or settings["notifyNew"])
                    and kind not in settings["disabledStatuses"]
                ]
                if targets:
                    events.append(PilotAlert(targets, _text(row, "shipName"), pilot_message(row), kind == "urgent"))

            # Reserve each changed forecast before delivery. Routine polls cost no writes.
            if storage is not None and (next_snapshot != self._previous or subscriptions != self._subscriptions):
                storage.save_pilot({
                    "at": checked_at.isoformat(),
                    "forecasts": {k: list(v) if v else None for k, v in next_snapshot.items()},
                    "subscriptions": sorted(subscriptions),
                })
            self._checked_at = checked_at
            self._previous = next_snapshot
            self._subscriptions = subscriptions
            return events
