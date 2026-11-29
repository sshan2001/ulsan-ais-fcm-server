import pytest

from pilot_alerts_v2 import (
    berthing_destination,
    is_inbound_origin,
    is_pob_status,
    matches_ais_berth,
)


def test_main_port_uses_the_numbered_pier_and_rejects_a_different_pier():
    expected = berthing_destination(" P#1 ")
    assert expected.region == "본항"
    assert expected.key != berthing_destination("P#2").key
    assert matches_ais_berth(expected, "울산본항 1부두")
    assert not matches_ais_berth(expected, "울산본항 2부두")
    assert not matches_ais_berth(expected, "울산항 항내/부두권")

    unmapped = berthing_destination("P#41")
    assert unmapped.region == "본항"
    assert not matches_ais_berth(unmapped, "울산본항 4부두")


def test_sk_number_aliases_use_the_actual_main_port_pier():
    expected = berthing_destination("SK#3")
    assert expected.region == "본항"
    assert expected.key == berthing_destination("sk no.3").key
    assert expected.key != berthing_destination("SK2").key
    assert matches_ais_berth(expected, "울산본항 SK3부두")
    assert not matches_ais_berth(expected, "울산본항 SK2부두")
    assert not matches_ais_berth(expected, "SK_B#3 부이")


def test_onsan_otk_numbered_piers_are_distinct_and_a_generic_code_cannot_learn():
    first = berthing_destination("OTK1")
    second = berthing_destination("OTK#2")
    facility = berthing_destination("OTK")
    assert first.region == second.region == facility.region == "온산"
    assert first.key == berthing_destination("OTK #1").key
    assert first.key != second.key
    assert matches_ais_berth(first, "온산항 OTK1부두")
    assert matches_ais_berth(second, "온산항 OTK2부두")
    assert not matches_ais_berth(first, "온산항 OTK2부두")
    assert not matches_ais_berth(facility, "온산항 OTK1부두")


def test_same_operator_at_different_ports_does_not_share_a_key_or_geofence():
    onsan = berthing_destination("UTK#1")
    new_port = berthing_destination("SP#9(UTK)")
    assert onsan.region == "온산"
    assert new_port.region == "신항"
    assert new_port.key == berthing_destination("SP#9").key
    assert onsan.key != new_port.key
    assert not matches_ais_berth(onsan, "울산신항 UTK 신항부두")
    assert not matches_ais_berth(onsan, "온산항 UTK부두")
    assert matches_ais_berth(new_port, "울산신항 UTK 신항부두")


def test_named_pier_aliases_point_to_the_same_known_chart_zone():
    expected = berthing_destination("DHP")
    assert expected.key == berthing_destination("DAEHAN").key
    assert matches_ais_berth(expected, "온산항 대한유화부두")
    assert not matches_ais_berth(expected, "온산항 달포부두")


@pytest.mark.parametrize("origin", ["P/S", "P.S.", "도선점(P/S)", "M-7", "E3 묘박지", "SK-B", "SK_B#3", "SOIL-BY", "S.OIL_B#1 부이"])
def test_known_pilot_points_anchorages_and_buoys_are_inbound_origins(origin):
    assert is_inbound_origin(origin)
    assert berthing_destination(origin) is None


@pytest.mark.parametrize("value", ["", "-", "M8", "E4", "SK#3", "P#1", "OTK1", "unknown facility"])
def test_pier_and_unknown_codes_do_not_qualify_as_inbound_origins(value):
    assert not is_inbound_origin(value)


@pytest.mark.parametrize("value", ["", "-", "M8", "E4", "unknown facility", "울산항 항내/부두권"])
def test_unknown_or_general_zones_cannot_get_a_berthing_destination(value):
    assert berthing_destination(value) is None


@pytest.mark.parametrize("status", ["P.O.B", "POB", " p.o.b. ", "P. O. B."])
def test_harmless_pob_formatting_variations_are_recognized(status):
    assert is_pob_status(status)


@pytest.mark.parametrize("status", ["", "PROCESSING", "NOT P.O.B", "P.O.B CANCELLED", "RE-CONFIRM P.O.B"])
def test_pob_forecast_comments_are_not_confirmed_boarding(status):
    assert not is_pob_status(status)
