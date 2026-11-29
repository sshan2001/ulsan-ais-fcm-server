import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from html import unescape
from threading import Lock


@dataclass(frozen=True)
class V2Snapshot:
    items: tuple[dict, ...] = ()
    fetched_at: str | None = None
    failed_at: str | None = None

    def response(self, items=None):
        return {
            "items": self.items if items is None else items,
            "fetchedAt": self.fetched_at,
            "stale": self.failed_at is not None,
            "failedAt": self.failed_at,
        }


class V2FeedCache:
    def __init__(self):
        self._snapshot = V2Snapshot()
        self._lock = Lock()

    def publish(self, items, fetched_at):
        snapshot = V2Snapshot(tuple(items), fetched_at)
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    def fail(self, failed_at):
        with self._lock:
            self._snapshot = replace(self._snapshot, failed_at=failed_at)

    def snapshot(self):
        with self._lock:
            return self._snapshot


def ais_observed_at(item):
    for key in ("observedAt", "positionTime", "posTime", "aisTime", "gpsTime"):
        value = item.get(key)
        if not isinstance(value, str):
            continue
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            continue
    # 실제 울산항만공사 AIS는 updtTm = 'YYYY-MM-DD HH:MM:SS'(한국 시각, 시간대 표시 없음)만 준다.
    value = item.get("updtTm")
    if isinstance(value, str):
        try:
            parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
            return parsed.replace(tzinfo=_KST_ZONE).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return None


_KST_ZONE = timezone(timedelta(hours=9))


_HTML_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_HTML_CELL = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_HTML_TAG = re.compile(r"<[^>]+>")
_SCRIPT_STYLE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_PILOT_TIME = re.compile(r"\d{1,2}:\d{2}")
_EMPTY_PILOT_BOARD = re.compile(
    r"(?:(?:조회된|등록된) )?(?:자료|데이터|도선예보)(?:가|는) 없습니다\.?"
)
# https는 사이트 인증서가 www 주소와 맞지 않아 실패한다(운영 SSLError). 앱과 같이 http를 쓴다.
_PILOT_BASE = "http://www.ulsanpilot.co.kr"
_PILOT_ENDPOINTS = (
    ("오늘", "get_cz_or_assign_s.php"),
    ("내일", "get_cz_or_assign_s02.php"),
)


def _html_text(value):
    return " ".join(unescape(_HTML_TAG.sub(" ", value)).split())


def _parse_pilot_board(html, day_label):
    html = _SCRIPT_STYLE.sub("", html)
    items = []
    recognized_board = False
    for row in _HTML_ROW.findall(html):
        cells = [_html_text(cell) for cell in _HTML_CELL.findall(row)]
        if len(cells) == 1 and _EMPTY_PILOT_BOARD.fullmatch(cells[0]):
            recognized_board = True
            continue
        joined = " ".join(cells).upper()
        if "STATUS" in joined and ("SHIP'S NAME" in joined or "SHIP NAME" in joined):
            recognized_board = True
            continue
        # The provider's vessel table has 20 columns. Short rows also occur in
        # its pilot-duty and tide tables and should never become vessel records.
        if len(cells) < 20:
            continue
        number, clock, ship_name = cells[0], cells[3], cells[4]
        if not ship_name or ship_name == "-" or ship_name.isdecimal():
            continue
        if number and not number.isdecimal():
            continue
        if clock and clock != "-" and not _PILOT_TIME.fullmatch(clock):
            continue
        items.append({
            "dayLabel": day_label,
            "shipName": ship_name,
            "time": clock or "-",
            "status": cells[1] or "도선예정",
            "from": cells[10] or "-",
            "to": cells[11] or "-",
            "callSign": cells[6] or "-",
            "loa": cells[8] or "-",
            "remarks": cells[19],
        })
    if not items and not recognized_board:
        raise ValueError(f"Unrecognized pilot forecast board: {day_label}")
    return items


def fetch_pilot_forecast_rows(post, ship_key):
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": f"{_PILOT_BASE}/main/pilot_forecast.php",
        "Origin": _PILOT_BASE,
        "Accept": "text/html, */*; q=0.01",
    }
    data = {f"s_fg_status{number}": "" for number in range(1, 7)}
    items = {}
    for day_label, filename in _PILOT_ENDPOINTS:
        response = post(f"{_PILOT_BASE}/main/{filename}", data=data, headers=headers, timeout=15)
        response.raise_for_status()
        for row in _parse_pilot_board(response.content.decode("utf-8", errors="replace"), day_label):
            key = (day_label, ship_key(row["shipName"]), row["time"], row["from"], row["to"])
            items.setdefault(key, row)
    return list(items.values())
