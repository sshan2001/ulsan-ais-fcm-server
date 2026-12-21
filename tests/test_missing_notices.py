"""Pure notification proposals: no app, I/O, delivery, or durable deduplication."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from missing_notices import missing_notices
from motion_integration import MotionCheckpoint
from motion_judgment import MotionPhase, MotionState


NOW = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)  # 13:30 Korean time.
SHIP = "SAMPLE STAR"
OTHER_AIS = [{"aisVsslNm": "UNRELATED SHIP", "updtTm": "2026-12-21 13:30:00"}]


def pilot(*, clock="13:00", day="오늘", origin="P/S", destination="P#9", **extra):
    return {
        "shipName": SHIP, "dayLabel": day, "time": clock, "status": "PROCESSING",
        "from": origin, "to": destination, **extra,
    }


def portmis(*, arrival="2026-12-21 12:50:00", movement="입항", **extra):
    return {"shipName": SHIP, "movementType": movement, "arrivalTime": arrival, **extra}


def loss(*, since=None, phase=MotionPhase.SIGNAL_LOST, lost_at=NOW, names=(SHIP,)):
    since = NOW - timedelta(hours=24) if since is None else since
    return MotionCheckpoint(
        "900000321",
        MotionState(phase, since - timedelta(minutes=1), missing_since=since, signal_lost_at=lost_at),
        names, (),
    )


def notices(*, ships=(SHIP,), ais=OTHER_AIS, pilots=(), portmis_rows=(), losses=(), now=NOW):
    return missing_notices(ships, ais, pilots, portmis_rows, losses, now)


def test_recent_inbound_pilot_proposes_one_notice_at_the_schedule_time():
    [notice] = notices(pilots=[pilot()])
    assert notice["shipName"] == SHIP
    assert notice["eventType"] == "scheduled_missing_ais"
    assert notice["eventTime"] == "2026-12-21T04:00:00+00:00"
    assert set(notice) == {"shipName", "eventType", "eventTime", "title", "body"}
    assert "AIS" in notice["title"]
    assert SHIP in notice["body"] and "도선" in notice["body"] and "13:00" in notice["body"]


def test_portmis_arrival_is_used_without_an_inbound_pilot_schedule():
    [notice] = notices(portmis_rows=[portmis()])
    assert notice["eventType"] == "scheduled_missing_ais"
    assert notice["eventTime"] == "2026-12-21T03:50:00+00:00"
    assert "Port-MIS" in notice["body"]


@pytest.mark.parametrize("clock, expected_count", [("12:29", 0), ("12:30", 1), ("13:30", 1), ("13:31", 0)])
def test_recent_hour_window_includes_exactly_due_and_one_hour_boundary(clock, expected_count):
    assert len(notices(pilots=[pilot(clock=clock)])) == expected_count


def test_pilot_precedence_deduplicates_portmis_and_repeated_source_rows():
    found = notices(ships=[SHIP, "sample star"], pilots=[pilot(), pilot()], portmis_rows=[portmis(), portmis()])
    assert len(found) == 1
    assert found[0]["eventTime"] == "2026-12-21T04:00:00+00:00"
    assert found[0]["shipName"] == SHIP


@pytest.mark.parametrize("clock, day", [("14:00", "오늘"), ("13:00", "내일"), ("11:00", "오늘")])
def test_authoritative_pilot_time_prevents_an_outdated_portmis_false_alarm(clock, day):
    assert notices(pilots=[pilot(clock=clock, day=day)], portmis_rows=[portmis()]) == []


@pytest.mark.parametrize("origin, destination", [("P#9", "P/S"), ("P#9", "P#8"), ("", "P#9"), ("P/S", "")])
def test_outbound_or_unclear_pilot_movement_does_not_imply_an_arrival(origin, destination):
    assert notices(pilots=[pilot(origin=origin, destination=destination)]) == []


@pytest.mark.parametrize("origin, destination", [("M-2", "P#9"), ("E2", "P#9"), ("P/S", "E-2"), ("P/S", "SOIL-BY NO.2")])
def test_inbound_forecasts_allow_known_anchorage_and_buoy_movements(origin, destination):
    assert len(notices(pilots=[pilot(origin=origin, destination=destination)])) == 1


@pytest.mark.parametrize("movement", ["출항", "", "이동"])
def test_portmis_departure_and_unknown_movement_do_not_imply_an_arrival(movement):
    assert notices(portmis_rows=[portmis(movement=movement)]) == []


@pytest.mark.parametrize("clock, day", [("-", "오늘"), ("25:00", "오늘"), ("13:00", ""), ("13:00", "unknown")])
def test_bad_pilot_schedule_is_ignored_and_valid_portmis_can_be_used(clock, day):
    [notice] = notices(pilots=[pilot(clock=clock, day=day)], portmis_rows=[portmis()])
    assert notice["eventTime"] == "2026-12-21T03:50:00+00:00"


@pytest.mark.parametrize("arrival", ["", "not-a-date", "2026-12-21", "2026-12-21 25:00:00", "2026-12-20 13:00:00"])
def test_bad_old_or_date_only_portmis_time_cannot_trigger_a_notice(arrival):
    assert notices(portmis_rows=[portmis(arrival=arrival)]) == []


def test_names_match_whitespace_and_punctuation_but_do_not_match_a_different_longer_ship():
    assert notices(ais=[{"aisVsslNm": "sample-star"}], pilots=[pilot()]) == []
    assert notices(ships=["  Sample Star  "], pilots=[pilot(shipName="SAMPLESTAR")])[0]["shipName"] == "  Sample Star  "
    assert notices(pilots=[pilot(shipName="SAMPLE STAR II")]) == []
    assert len(notices(ais=[{"aisVsslNm": "SAMPLE STAR II"}], pilots=[pilot()])) == 1


@pytest.mark.parametrize("field", ["aisVsslNm", "vsslNm", "shipName", "name", "vslNm", "vesselName", "vsl_eng_nm"])
def test_visible_ais_name_alias_suppresses_both_notice_kinds(field):
    assert notices(ais=[{field: SHIP}], pilots=[pilot()], losses=[loss()]) == []


@pytest.mark.parametrize("ais", [[], [None], [{}], [{"aisVsslNm": ""}]])
def test_empty_or_unusable_ais_feed_never_invents_missing_vessels(ais):
    assert notices(ais=ais, pilots=[pilot()], portmis_rows=[portmis()], losses=[loss()]) == []


def test_only_selected_ships_produce_notices_and_empty_data_is_safe():
    assert notices(ships=[], pilots=[pilot()], losses=[loss()]) == []
    assert notices(ships=["DIFFERENT SHIP"], pilots=[pilot()], losses=[loss()]) == []
    assert notices(pilots=[None, {}], portmis_rows=[None, {}]) == []


def test_explicit_pilot_date_and_portmis_timezone_are_converted_to_utc():
    assert notices(pilots=[pilot(day="2026-12-21")])[0]["eventTime"] == "2026-12-21T04:00:00+00:00"
    assert notices(portmis_rows=[portmis(arrival="2026-12-21T12:50:00+09:00")])[0]["eventTime"] == "2026-12-21T03:50:00+00:00"


def test_new_24_hour_loss_proposes_one_stable_event_from_the_checkpoint():
    [notice] = notices(losses=[loss(), loss()])
    assert notice["shipName"] == SHIP
    assert notice["eventType"] == "long_no_signal"
    assert notice["eventTime"] == NOW.isoformat()
    assert "24시간" in notice["body"] and SHIP in notice["body"]
    assert "미수신" in notice["title"]
    assert notices(losses=[]) == []  # No new checkpoint means no repeated event.
    assert notices(losses=[loss()], now=NOW + timedelta(minutes=5))[0]["eventTime"] == notice["eventTime"]


@pytest.mark.parametrize("phase", [MotionPhase.BERTHED, MotionPhase.ANCHORED, MotionPhase.APPROACH])
def test_other_motion_phases_cannot_create_a_long_signal_loss(phase):
    assert notices(losses=[loss(phase=phase)]) == []


def test_loss_must_have_reached_24_hours_and_not_be_from_a_future_check():
    assert notices(losses=[loss(since=NOW - timedelta(hours=24) + timedelta(seconds=1))]) == []
    assert notices(losses=[loss(lost_at=NOW + timedelta(seconds=1))]) == []
    checkpoint = loss()
    missing_start = replace(checkpoint, state=replace(checkpoint.state, missing_since=None))
    missing_check = replace(checkpoint, state=replace(checkpoint.state, signal_lost_at=None))
    assert notices(losses=[missing_start, missing_check]) == []


@pytest.mark.parametrize("now", [datetime(2026, 12, 21, 4, 30), None, "2026-12-21T04:30:00Z"])
def test_unknown_or_naive_current_time_is_safe(now):
    assert notices(pilots=[pilot()], losses=[loss()], now=now) == []
