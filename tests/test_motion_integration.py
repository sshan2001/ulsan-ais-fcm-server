from datetime import UTC, datetime, timedelta, timezone
import importlib
from math import cos, degrees, radians, sin
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from motion_judgment import MotionPhase


with tempfile.TemporaryDirectory() as data_dir, patch.dict(
    os.environ, {"AUTO_CHECK_ENABLED": "false", "DATA_DIR": data_dir},
):
    server = importlib.import_module("app")


SHIP_NAME = "SAMPLE STAR"
MMSI = "900000103"
KST = timezone(timedelta(hours=9))
FIRST_REPORT = datetime(2026, 11, 29, 12, 0, tzinfo=KST)
SERVER_TIME = datetime(2026, 11, 29, 3, 30, tzinfo=UTC)
BERTH_LAT = 35.531730
BERTH_LON = 129.373200
BERTH = "울산본항 1부두"
HEADERS = {"X-API-Key": "local-motion-test-key"}


class SampleClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return SERVER_TIME.replace(tzinfo=None) if tz is None else SERVER_TIME.astimezone(tz)


def sample_ais(minute, metres_north=0, *, speed=0):
    row = {
        "aisVsslNm": SHIP_NAME,
        "aisMmsi": MMSI,
        "lat": BERTH_LAT + degrees(metres_north / 6_371_000),
        "lot": BERTH_LON,
        "sog": speed,
        "oprtlStts": "정박" if speed == 0 else "이동중",
    }
    if minute is None:
        row["fetchedAt"] = SERVER_TIME.isoformat()
    else:
        row["updtTm"] = (FIRST_REPORT + timedelta(minutes=minute)).strftime("%Y-%m-%d %H:%M:%S")
    return row


def test_oil_buoy_numbers_match_the_pilot_board_and_moored_positions():
    for lat, lon, number in [
        (35.396700, 129.393100, 1),
        (35.398870, 129.395820, 1),
        (35.393592, 129.394135, 1),
        (35.407100, 129.395400, 2),
        (35.404003, 129.396735, 2),
        (35.403872, 129.394745, 2),
    ]:
        zone = server.resolve_zone_decision(lat, lon)
        assert zone["zoneType"] == "buoy"
        assert zone["selectedZone"] == f"S.OIL_B#{number} 부이"


def test_buoy_retains_valid_ship_length_when_some_ais_reports_lack_it():
    from mooring import BY_LABEL
    lat, lon = BY_LABEL["S.OIL_B#1 부이"].center
    for lengths, pilots in [
        ([370, 0, 0, 0, 0], []),
        ([0, 0, 370, 0, 0], []),
        ([0] * 5, [{"shipName": SHIP_NAME, "loa": "370"}]),
    ]:
        tracker = server.MotionTracker()
        departures = []
        for minute, distance in enumerate([390, 390, 425, 435, 444, 475, 485, 495, 510]):
            row = {**sample_ais(minute, speed=0 if minute < 2 else 0.2),
                   "lat": lat + degrees(distance / 6_371_000), "lot": lon,
                   "aisVsslLen": lengths[minute] if minute < len(lengths) else 0}
            updates = tracker.observe([row], pilots, {"fake": {"ships": [SHIP_NAME]}}, SERVER_TIME,
                                      resolve_zone=server.resolve_zone_decision)
            if minute == 2:
                assert updates[0].state.buoy_radius_m == 470
            departures.extend(minute for update in updates for e in update.events if e.kind.value == "departure")
        assert departures == [7]


def test_portwise_quays_and_fairway_are_separate():
    for lat, lon, expected in [
        (35.515472225, 129.38605, "7부두"),
        (35.51340278, 129.3862, "8-1부두"),
        (35.511722225, 129.38621, "8-2부두"),
        (35.510486115, 129.38625, "9부두"),
        (35.51227778, 129.38618, "8부두"),
        (35.51116667, 129.38622, "8·9부두 인근"),
        (35.51452778, 129.38605, "7·8부두 인근"),
    ]:
        label = f"울산본항 {expected}"
        assert server.berth_zone_from_lat_lon(lat, lon) == label
        assert server.main_berth_zone_from_lat_lon(lat, lon) == label
        assert server.berth_debug_payload(lat, lon)["zone"] == label
        decision = server.resolve_zone_decision(lat, lon)
        assert decision["selectedZone"] == label
        assert decision["zoneType"] == ("nearby" if "인근" in expected else "berth")
    for lat, lon in [(35.5138, 129.3894), (35.5114, 129.3900), (35.5114, 129.3902),
                     (35.5140, 129.3915), (35.5100, 129.39085)]:
        assert server.resolve_zone_decision(lat, lon)["selectedZone"] == "제1항로"
        assert server.berth_zone_from_lat_lon(lat, lon) is None
    assert server.berth_zone_from_lat_lon(35.5114, 129.3867) is None
    assert server.berth_zone_from_lat_lon(35.5120, 129.3868) is None
    assert server.berth_zone_from_lat_lon(35.5095, 129.3862) == "울산본항 일반부두"


def test_repeated_slow_fairway_points_do_not_berth_at_pier_nine():
    tracker = server.MotionTracker()
    events = []
    for minute, lat in enumerate([35.5114, 35.51141, 35.51155, 35.5119, 35.5121]):
        row = {**sample_ais(minute, speed=0.1), "lat": lat, "lot": 129.3900}
        updates = tracker.observe([row], [], {"fake": {"ships": [SHIP_NAME]}}, SERVER_TIME,
                                  resolve_zone=server.resolve_zone_decision)
        events.extend(e.kind.value for update in updates for e in update.events)
    assert "berthed" not in events
    assert "departure" not in events
    assert events.count("fairway_entered") == 1


class MotionIntegrationTests(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            server,
            SERVER_API_KEY=HEADERS["X-API-Key"],
            WATCH_FILE=data / "watch.json",
            EVENT_FILE=data / "history.json",
            AIS_ALERT_FILE=data / "ais-alert.json",
            AIS_SHIP_STATE_FILE=data / "ais-state.json",
            AIS_BASELINE_FILE=data / "ais-baseline.json",
            PORTMIS_FILE=data / "portmis.json",
            SERVER_HEALTH_FILE=data / "server-health.json",
            datetime=SampleClock,
            firebase_ready=True,
            v2_ais_cache=server.V2FeedCache(),
            v2_pilot_cache=server.V2FeedCache(),
        ))
        self.enterContext(patch.object(server, "AIS_MOTION_MODE", "active", create=True))
        if hasattr(server, "motion_tracker"):
            self.enterContext(patch.object(server, "motion_tracker", type(server.motion_tracker)()))
        self.enterContext(patch.object(server, "motion_persistence", server.MotionPersistence()))
        self.enterContext(patch.object(server, "init_firebase"))
        self.enterContext(patch.object(server, "ensure_auto_checker_running"))
        self.enterContext(patch.object(server, "update_health_from_check_result"))
        self.fetch = self.enterContext(patch.object(server, "fetch_upa_ais_list"))
        self.pilot_fetch = self.enterContext(patch.object(server, "collect_v2_pilot_if_due"))
        self.fcm = self.enterContext(patch.object(
            server, "send_fcm_to_tokens", return_value={"ok": True, "success": 1, "errors": []},
        ))
        self.client = server.app.test_client()

    def register(self, token):
        response = self.client.post("/register-watch", headers=HEADERS, json={
            "token": token, "ships": [SHIP_NAME],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["ships"], [SHIP_NAME])
        self.assertTrue(response.json["registered"])

    def set_notification(self, token, enabled):
        response = self.client.post("/set-ship-notification", headers=HEADERS, json={
            "token": token, "shipName": SHIP_NAME, "enabled": enabled,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json["notificationEnabled"], enabled)
        self.assertEqual(response.json["notificationOffShips"], [] if enabled else [SHIP_NAME])

    def auto_report(self, row):
        self.fetch.return_value = [row]
        return server.run_v2_auto_cycle()

    def history(self, token=None):
        headers = HEADERS if token is None else {**HEADERS, "X-Device-Token": token}
        response = self.client.get("/alert-history", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json), {
            "ok", "historyCount", "recentHistory", "cooldownCount", "cooldownState",
            "cooldownMinutes", "time",
        })
        return response.json

    def timeline_items(self):
        response = self.client.get("/v2/ship-timeline", headers=HEADERS, query_string={"ship": SHIP_NAME})
        self.assertEqual(response.status_code, 200)
        return response.json["items"]

    def test_internal_evidence_survives_reberthing_without_leaking_to_app(self):
        from ship_timeline import MemoryTimelineStore
        store = MemoryTimelineStore()
        self.enterContext(patch.object(server, "ship_timeline", server.ShipTimeline(store)))
        self.register("phone-enabled")
        self.set_notification("phone-enabled", False)
        for minute, metres, speed in [(0, 0, 0), (1, 0, 0), (2, 22, 0.3), (3, 32, 0.4), (4, 45, 0.5)]:
            self.auto_report({**sample_ais(minute, metres, speed=speed), "cog": 12.5})
        first = store.load("SAMPLESTAR")[1]
        self.assertEqual(len(first), 1)
        evidence = first[0]["evidence"]
        self.assertEqual(evidence["reason"], "berth_slow_outward")
        self.assertEqual([fix["distanceM"] for fix in evidence["before"]], [22, 32])
        self.assertEqual(evidence["confirmed"]["course"], 12.5)
        self.assertEqual(evidence["confirmed"]["speed"], 0.5)
        self.assertEqual(evidence["confirmed"]["distanceM"], 45)
        self.assertNotIn("after", evidence)
        for minute, metres, speed in [(4, 47, 0.4), (5, 60, 0.4), (6, 1, 0), (7, 0, 0), (8, 0, 0)]:
            self.auto_report(sample_ais(minute, metres, speed=speed))
        self.fcm.assert_not_called()
        server.ship_timeline = server.ShipTimeline(store)
        visible = self.timeline_items()
        self.assertEqual([e["kind"] for e in visible], ["departure", "berthed"])
        self.assertNotIn("evidence", str(visible))
        from motion_judgment import MotionEvent, EventKind
        server.ship_timeline.record_motion(SHIP_NAME, [MotionEvent(EventKind.OUTER_DEPARTURE, SERVER_TIME)], SERVER_TIME)
        server.ship_timeline.flush(SERVER_TIME)
        saved = store.load("SAMPLESTAR")[1]
        self.assertEqual(saved[0]["evidence"]["after"]["distanceM"], 60)
        self.assertEqual(saved[1]["evidence"]["reason"], "berth_stopped")
        self.assertIn("after", saved[1]["evidence"])
        self.assertNotIn("phone-enabled", str(saved))
        self.assertNotIn("evidence", saved[-1])

    def test_slow_departure_keeps_first_candidate_outside_two_recent_fixes(self):
        from ship_timeline import MemoryTimelineStore
        store = MemoryTimelineStore()
        self.enterContext(patch.object(server, "ship_timeline", server.ShipTimeline(store)))
        self.register("phone-enabled")
        for minute, metres in enumerate([0, 0, 22, 25, 28, 32, 37, 45]):
            self.auto_report(sample_ais(minute, metres, speed=0 if minute < 2 else 0.2))
        self.fcm.assert_called_once()
        evidence = store.load("SAMPLESTAR")[1][0]["evidence"]
        self.assertEqual([fix["distanceM"] for fix in evidence["before"]], [28, 32])
        self.assertEqual(evidence["confirmed"]["distanceM"], 37)
        self.assertEqual(evidence["outwardStart"]["distanceM"], 22)
        self.assertEqual(evidence["outwardStart"]["at"], (FIRST_REPORT + timedelta(minutes=2)).astimezone(UTC).isoformat())
        self.assertEqual(evidence["outwardStart"]["reports"], 5)

    def test_ordinary_berth_jitter_then_one_confirmed_slow_departure(self):
        self.enterContext(patch.object(server, "ship_timeline", server.ShipTimeline()))
        self.register("phone-enabled")
        for i, metres in enumerate([0, 0, 22, 28, 29, 6, 0, 0, 22, 28, 29]):
            self.auto_report(sample_ais(i, metres))
        self.fcm.assert_not_called()
        self.assertEqual(self.timeline_items(), [])
        for minute, metres in [(11, 23), (12, 34), (12, 55), (13, 21), (14, 32)]:
            self.auto_report(sample_ais(minute, metres, speed=0.4))
        self.fcm.assert_not_called()
        for minute, metres in [(15, 43), (16, 55), (17, 68), (18, 80)]:
            self.auto_report(sample_ais(minute, metres, speed=0.4))
        self.fcm.assert_called_once()
        self.assertEqual(self.fcm.call_args.args[3]["eventType"], "departure_detected")
        self.assertEqual(self.history("phone-enabled")["historyCount"], 1)
        self.assertEqual([e["kind"] for e in self.timeline_items()], ["departure"])

    def test_buoy_rotation_and_one_slow_departure(self):
        self.enterContext(patch.object(server, "ship_timeline", server.ShipTimeline()))
        self.register("phone-enabled")
        lat, lon = 35.3967, 129.3931

        def report(minute, radius, angle, speed):
            row = sample_ais(minute, speed=speed)
            row.update(lat=lat + degrees(radius * cos(radians(angle)) / 6371000),
                       lot=lon + degrees(radius * sin(radians(angle)) / 6371000 / cos(radians(lat))),
                       loa=333)
            self.auto_report(row)

        report(0, 310, 0, 0)
        report(1, 310, 0, 0)
        for minute, angle in enumerate([4, 6, 2, 1, 12, 18, 3, 0], 2):
            report(minute, 310, angle, 0.2)
        for minute, distance in enumerate([385, 405, 420, 430, 410, 390], 10):
            report(minute, distance, 0, 0.3)
        self.fcm.assert_not_called()
        self.assertEqual(self.timeline_items(), [])
        for minute, distance in enumerate([440, 451, 465, 490, 525], 16):
            report(minute, distance, 0, 0.4)
        self.fcm.assert_called_once()
        self.assertEqual(self.fcm.call_args.args[3]["eventType"], "departure_detected")
        self.assertEqual(self.history("phone-enabled")["historyCount"], 1)
        self.assertEqual([(e["kind"], e["place"]) for e in self.timeline_items()],
                         [("departure", "S.OIL_B#1 부이")])

    def test_active_auto_cycle_records_one_departure_after_a_new_report_for_unmuted_device(self):
        self.register("phone-enabled")
        self.register("phone-muted")
        self.set_notification("phone-muted", False)
        self.auto_report(sample_ais(0))
        self.auto_report(sample_ais(1))
        self.auto_report(sample_ais(2, 22, speed=0.3))
        self.auto_report(sample_ais(2, 37, speed=0.5))
        self.auto_report(sample_ais(None, 37, speed=0.5))
        self.auto_report(sample_ais(2.5, 29, speed=0.4))
        self.fcm.assert_not_called()

        transition = self.auto_report(sample_ais(3, 37, speed=0.5))
        self.auto_report(sample_ais(4, 55, speed=0.5))
        self.auto_report(sample_ais(5, 80, speed=0.5))
        self.assertEqual(self.fetch.call_count, 9)
        self.assertEqual(self.pilot_fetch.call_count, 9)
        self.fcm.assert_called_once()
        targets, _, _, payload = self.fcm.call_args.args
        self.assertEqual(list(targets), ["phone-enabled"])
        self.assertEqual(payload["eventType"], "departure_detected")
        event_time = (FIRST_REPORT + timedelta(minutes=3)).astimezone(UTC).isoformat()
        self.assertEqual(payload["eventTime"], event_time)
        self.assertEqual(payload["sourceTime"], event_time)
        self.assertEqual(payload["sentAt"], SERVER_TIME.isoformat())
        self.assertEqual(transition["eventCount"], 1)

        for token in (None, "phone-enabled"):
            history = self.history(token)
            self.assertEqual(history["historyCount"], 1)
            entry = history["recentHistory"][0]
            self.assertEqual(entry["type"], "check_ais_state_change")
            self.assertEqual(len(entry["events"]), 1)
            # The installed app reads the envelope time, independent of the nested event.
            self.assertEqual(entry["time"], event_time)
            self.assertEqual(entry["events"][0]["eventType"], "departure_detected")
            self.assertEqual(entry["events"][0]["eventTime"], event_time)
            self.assertEqual(entry["events"][0]["sentAt"], SERVER_TIME.isoformat())
            movement = entry["events"][0]["motion"]
            self.assertEqual(movement["previousPhase"], MotionPhase.BERTHED.value)
            self.assertEqual(movement["phase"], MotionPhase.DEPARTING.value)
            self.assertEqual(movement["speed"], 0.5)
            self.assertAlmostEqual(movement["referenceDistanceM"], 37.0, places=1)
            self.assertNotIn("recipientTokens", str(entry))
            self.assertNotIn("phone-enabled", str(entry))
        self.assertEqual(self.history("phone-muted")["recentHistory"], [])

        ais = self.client.get("/ais-state", headers=HEADERS).json
        self.assertEqual(set(ais), {"ok", "stateCount", "state", "time"})
        self.assertEqual(ais["stateCount"], 1)
        self.assertEqual(ais["state"][SHIP_NAME]["shipName"], SHIP_NAME)
        self.assertEqual(ais["state"][SHIP_NAME]["mmsi"], MMSI)
        self.assertEqual(ais["state"][SHIP_NAME]["location"], BERTH)
        self.assertEqual(ais["state"][SHIP_NAME]["sourceTime"], (
            FIRST_REPORT + timedelta(minutes=5)
        ).astimezone(UTC).isoformat())

    def test_state_endpoint_uses_the_same_valid_coordinates_and_speed_as_the_judge(self):
        self.register("phone-enabled")
        row = {**sample_ais(0), "latitude": BERTH_LAT, "lat": "NaN", "sog": "inf", "speed": 0.1}
        self.auto_report(row)

        state = self.client.get("/ais-state", headers=HEADERS).json["state"][SHIP_NAME]
        self.assertEqual((state["lat"], state["lon"], state["speed"]), (BERTH_LAT, BERTH_LON, 0.1))
        self.assertEqual(state["mmsi"], MMSI)

    def test_low_speed_e2_position_fluctuation_does_not_record_departure_or_reanchoring(self):
        self.register("phone-enabled")
        anchorage = {"name": "E2", "coords": [
            (BERTH_LAT - 0.01, BERTH_LON - 0.01), (BERTH_LAT - 0.01, BERTH_LON + 0.01),
            (BERTH_LAT + 0.01, BERTH_LON + 0.01), (BERTH_LAT + 0.01, BERTH_LON - 0.01),
        ]}

        with patch.multiple(
            server, ship_timeline=server.ShipTimeline(), BUOY_AREAS=[], MAIN_BERTH_AREAS=[],
            OTHER_BERTH_AREAS=[], ANCHORAGE_AREAS=[anchorage], FAIRWAY_AREAS=[],
        ):
            # Synthetic boundary fluctuation, not a replay of the unavailable first PACIFIC GAS fix.
            observations = (
                (0, 0, 0), (1, 0, 0), (2, 251, 0.1), (3, 260.1, 0.1), (4, 264.2, 0.1),
                (12, 0, 0.1), (15, 1, 0.1),  # Nine and twelve minutes after the false departure.
                (16, 252, 0.1), (17, 264.2, 0.1), (26, 0, 0.1), (29, 1, 0.1),
            )
            results = [self.auto_report(sample_ais(minute, metres, speed=speed))
                       for minute, metres, speed in observations]

            self.assertEqual(sum(result["eventCount"] for result in results), 0)
            self.fcm.assert_not_called()
            self.assertEqual(self.history("phone-enabled")["recentHistory"], [])
            self.assertEqual(self.timeline_items(), [])
            state = server.motion_tracker.states[MMSI]
            self.assertEqual(state.phase, MotionPhase.ANCHORED)
            self.assertAlmostEqual(state.reference_position[0], BERTH_LAT)
            self.assertAlmostEqual(state.reference_position[1], BERTH_LON)

    def test_same_e2_slow_departure_requires_three_new_reports_and_forty_metres_of_progress(self):
        self.register("phone-enabled")
        anchorage = {"name": "E2", "coords": [
            (BERTH_LAT - 0.01, BERTH_LON - 0.01), (BERTH_LAT - 0.01, BERTH_LON + 0.01),
            (BERTH_LAT + 0.01, BERTH_LON + 0.01), (BERTH_LAT + 0.01, BERTH_LON - 0.01),
        ]}

        with patch.multiple(
            server, ship_timeline=server.ShipTimeline(), BUOY_AREAS=[], MAIN_BERTH_AREAS=[],
            OTHER_BERTH_AREAS=[], ANCHORAGE_AREAS=[anchorage], FAIRWAY_AREAS=[],
        ):
            for minute, metres, speed in ((0, 0, 0), (1, 0, 0), (2, 270, 0.4), (3, 290, 0.4)):
                self.assertEqual(self.auto_report(sample_ais(minute, metres, speed=speed))["eventCount"], 0)
            self.fcm.assert_not_called()
            self.assertEqual(self.history("phone-enabled")["recentHistory"], [])
            self.assertEqual(self.timeline_items(), [])

            confirmation = self.auto_report(sample_ais(4, 310, speed=0.5))
            self.auto_report(sample_ais(4, 335, speed=0.5))
            self.auto_report(sample_ais(5, 335, speed=0.5))
            self.assertEqual(confirmation["eventCount"], 1)
            self.fcm.assert_called_once()
            targets, _, _, payload = self.fcm.call_args.args
            self.assertEqual(list(targets), ["phone-enabled"])
            self.assertTrue(payload["eventType"].startswith("departure_detected:"))
            event_time = (FIRST_REPORT + timedelta(minutes=4)).astimezone(UTC).isoformat()
            self.assertEqual(payload["eventTime"], event_time)
            history = self.history("phone-enabled")
            self.assertEqual(history["historyCount"], 1)
            self.assertEqual(history["recentHistory"][0]["time"], event_time)
            self.assertEqual([item["kind"] for item in self.timeline_items()], ["anchorage_departure"])
            self.assertEqual(self.timeline_items()[0]["at"], event_time)
            self.assertEqual(server.motion_tracker.states[MMSI].phase, MotionPhase.APPROACH)

    def test_actual_t_s_berth_records_berthing_and_one_slow_departure(self):
        self.register("phone-enabled")
        latitude, longitude = 35.438750, 129.378110
        berth_name = "울산신항 신항남방파제 T/S부두"
        self.assertEqual(server.resolve_zone_decision(latitude, longitude)["zoneType"], "berth")
        self.assertEqual(server.resolve_zone_decision(latitude, longitude)["selectedZone"], berth_name)

        with patch.object(server, "ship_timeline", server.ShipTimeline()):
            for minute, metres, speed in (
                (0, 0, 2), (1, 0, 0), (2, 0, 0),
                (3, 8, 0.1), (4, 15, 0.1),
                (5, 22, 0.3), (6, 37, 0.5), (7, 55, 0.5),
            ):
                row = sample_ais(minute, speed=speed)
                row.update(lat=latitude + degrees(metres / 6_371_000), lot=longitude)
                self.auto_report(row)

            self.assertEqual(
                [call.args[3]["eventType"].split(":")[0] for call in self.fcm.call_args_list],
                ["berth_completed", "departure_detected"],
            )
            event_time = (FIRST_REPORT + timedelta(minutes=6)).astimezone(UTC).isoformat()
            self.assertEqual(self.fcm.call_args.args[3]["eventTime"], event_time)
            self.assertEqual(self.history("phone-enabled")["historyCount"], 2)
            self.assertCountEqual([item["kind"] for item in self.timeline_items()], ["berthed", "departure"])
            self.assertEqual(server.motion_tracker.states[MMSI].phase, MotionPhase.DEPARTING)

    def test_outer_departure_records_confirmation_in_ship_timeline_without_a_new_push(self):
        self.register("phone-enabled")
        berth = {"name": BERTH, "lat": BERTH_LAT, "lon": BERTH_LON, "radius_m": 100}

        def ship_timeline_items():
            response = self.client.get("/v2/ship-timeline", headers=HEADERS, query_string={"ship": SHIP_NAME})
            self.assertEqual(response.status_code, 200)
            return response.json["items"]

        with patch.multiple(
            server, ship_timeline=server.ShipTimeline(), BUOY_AREAS=[], MAIN_BERTH_AREAS=[berth],
            OTHER_BERTH_AREAS=[], ANCHORAGE_AREAS=[], FAIRWAY_AREAS=[], MANAGED_POINT_BUFFER_KM=1.5,
        ):
            for minute, metres, speed in ((0, 0, 0), (1, 0, 0), (2, 22, 0.3), (2.5, 29, 0.4), (3, 37, 0.5)):
                self.auto_report(sample_ais(minute, metres, speed=speed))
            self.assertEqual([item["kind"] for item in ship_timeline_items()], ["departure"])
            self.auto_report(sample_ais(10, 1590, speed=12))
            self.auto_report(sample_ais(12, 1850, speed=12))
            self.auto_report(sample_ais(13, 1910, speed=12))
            self.assertEqual([item["kind"] for item in ship_timeline_items()], ["departure"])

            confirmation = self.auto_report(sample_ais(14, 1970, speed=12))
            self.auto_report(sample_ais(14, 2200, speed=12))
            self.auto_report(sample_ais(15, 2450, speed=12))
            entries = ship_timeline_items()
            self.assertCountEqual([item["kind"] for item in entries], ["departure", "outer_departure"])
            observed = next(item for item in entries if item["kind"] == "outer_departure")
            self.assertEqual(observed["at"], (FIRST_REPORT + timedelta(minutes=14)).astimezone(UTC).isoformat())
            self.assertEqual(observed["source"], "ais")
            self.assertEqual(confirmation["eventCount"], 0)
            self.assertEqual([call.args[3]["eventType"] for call in self.fcm.call_args_list], ["departure_detected"])

    def test_outer_boundary_distance_uses_polygon_edges_buffers_and_union(self):
        north = BERTH_LAT
        south = north - 0.02
        polygon = {"name": "TEST AREA", "coords": [
            (south, BERTH_LON - 0.03), (south, BERTH_LON + 0.03),
            (north, BERTH_LON + 0.03), (north, BERTH_LON - 0.03),
        ]}
        outside_lat = north + degrees(2400 / 6_371_000)
        with patch.multiple(
            server, BUOY_AREAS=[], MAIN_BERTH_AREAS=[], OTHER_BERTH_AREAS=[],
            ANCHORAGE_AREAS=[polygon], FAIRWAY_AREAS=[], MANAGED_ANCHORAGE_BUFFER_KM=2.0,
        ):
            self.assertAlmostEqual(server._distance_outside_managed_area_m(outside_lat, BERTH_LON), 400, places=1)
            self.assertEqual(server._distance_outside_managed_area_m(north, BERTH_LON), 0)
            self.assertEqual(server._distance_outside_managed_area_m(south + 0.01, BERTH_LON), 0)
            buoy = {"name": "TEST BUOY", "lat": outside_lat, "lon": BERTH_LON, "radius_m": 100}
            with patch.object(server, "BUOY_AREAS", [buoy]):
                self.assertEqual(server._distance_outside_managed_area_m(outside_lat, BERTH_LON), 0)

    def test_anchorage_departure_can_confirm_outer_passage_in_the_timeline_without_an_extra_push(self):
        self.register("phone-enabled")
        anchorage = {"name": "E2", "coords": [
            (BERTH_LAT - 0.001, BERTH_LON - 0.001), (BERTH_LAT - 0.001, BERTH_LON + 0.001),
            (BERTH_LAT + 0.001, BERTH_LON + 0.001), (BERTH_LAT + 0.001, BERTH_LON - 0.001),
        ]}

        with patch.multiple(
            server, ship_timeline=server.ShipTimeline(), BUOY_AREAS=[], MAIN_BERTH_AREAS=[],
            OTHER_BERTH_AREAS=[], ANCHORAGE_AREAS=[anchorage], FAIRWAY_AREAS=[], MANAGED_ANCHORAGE_BUFFER_KM=0.5,
        ):
            for minute, metres, speed in ((0, 0, 0), (1, 0, 0), (2, 270, 6), (3, 290, 6), (4, 930, 12)):
                self.auto_report(sample_ais(minute, metres, speed=speed))
            pending = self.client.get("/v2/ship-timeline", headers=HEADERS, query_string={"ship": SHIP_NAME})
            self.assertEqual(pending.status_code, 200)
            self.assertEqual([item["kind"] for item in pending.json["items"]], ["anchorage_departure"])

            confirmation = self.auto_report(sample_ais(5, 990, speed=12))
            self.auto_report(sample_ais(6, 1100, speed=12))
            response = self.client.get("/v2/ship-timeline", headers=HEADERS, query_string={"ship": SHIP_NAME})
            self.assertEqual(response.status_code, 200)
            self.assertCountEqual([item["kind"] for item in response.json["items"]], ["anchorage_departure", "outer_departure"])
            observed = next(item for item in response.json["items"] if item["kind"] == "outer_departure")
            self.assertEqual(observed["at"], (FIRST_REPORT + timedelta(minutes=5)).astimezone(UTC).isoformat())
            self.assertEqual(confirmation["eventCount"], 0)
            self.fcm.assert_called_once()
            self.assertTrue(self.fcm.call_args.args[3]["eventType"].startswith("departure_detected:"))

    def test_health_identifies_the_server_version(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["version"], "3.2.7-mooring-departures")

    def test_turning_off_one_ship_leaves_the_other_ship_enabled_on_the_same_phone(self):
        other_ship = "SAMPLE WAVE"
        registered = self.client.post("/register-watch", headers=HEADERS, json={
            "token": "phone-one", "ships": [SHIP_NAME, other_ship],
        })
        self.assertEqual(registered.status_code, 200)
        self.set_notification("phone-one", False)

        for minute, metres, speed in ((0, 0, 0), (1, 0, 0), (2, 22, 0.3), (2.5, 29, 0.4), (3, 37, 0.5)):
            row = sample_ais(minute, metres, speed=speed)
            self.fetch.return_value = [row, {**row, "aisVsslNm": other_ship, "aisMmsi": "900000104"}]
            server.run_v2_auto_cycle()

        self.fcm.assert_called_once()
        self.assertEqual(self.fcm.call_args.args[3]["shipName"], other_ship)
        self.assertEqual(self.history("phone-one")["recentHistory"][0]["detectedShips"], [other_ship])

    def test_state_advances_while_muted_and_reenabling_does_not_replay_departure(self):
        self.register("phone-muted")
        self.set_notification("phone-muted", False)
        self.auto_report(sample_ais(0))
        self.auto_report(sample_ais(1))
        self.auto_report(sample_ais(2, 22, speed=0.3))
        self.auto_report(sample_ais(2.5, 29, speed=0.4))
        self.auto_report(sample_ais(3, 37, speed=0.5))
        self.set_notification("phone-muted", True)
        self.auto_report(sample_ais(4, 51, speed=0.5))
        self.fcm.assert_not_called()
        self.assertEqual(self.history("phone-muted")["recentHistory"], [])

        self.auto_report(sample_ais(5))
        self.auto_report(sample_ais(6))
        self.auto_report(sample_ais(7, 22, speed=0.3))
        self.auto_report(sample_ais(7.5, 29, speed=0.4))
        self.auto_report(sample_ais(8, 37, speed=0.5))
        self.assertEqual(
            [call.args[3]["eventType"].split(":")[0] for call in self.fcm.call_args_list],
            ["berth_completed", "departure_detected"],
        )

    def test_pilot_only_ship_advances_without_watch_or_firebase(self):
        server.v2_pilot_cache.publish(
            [{"shipName": "SAMPLE-STAR", "callSign": "-"}], SERVER_TIME.isoformat(),
        )
        with patch.object(server, "firebase_ready", False):
            self.auto_report(sample_ais(0))
            self.auto_report(sample_ais(1))
            self.assertEqual(server.motion_tracker.states[MMSI].phase, MotionPhase.BERTHED)
            self.auto_report(sample_ais(2, 22, speed=0.3))
            self.auto_report(sample_ais(2.5, 29, speed=0.4))
            self.auto_report(sample_ais(3, 37, speed=0.5))
            self.assertEqual(server.motion_tracker.states[MMSI].phase, MotionPhase.DEPARTING)
        self.assertEqual(self.fetch.call_count, 5)
        self.fcm.assert_not_called()
        self.assertEqual(self.history()["recentHistory"], [])

    def test_manual_force_does_not_resend_an_event_from_the_same_observation(self):
        self.register("phone-enabled")
        self.auto_report(sample_ais(0))
        self.auto_report(sample_ais(1))
        self.auto_report(sample_ais(2, 22, speed=0.3))
        self.auto_report(sample_ais(2.5, 29, speed=0.4))

        self.fetch.return_value = [sample_ais(3, 37, speed=0.5)]
        first = self.client.post("/check-ais-once", headers=HEADERS, json={"force": True})
        repeated = self.client.post("/check-ais-once", headers=HEADERS, json={"force": True})
        self.assertEqual((first.status_code, repeated.status_code), (200, 200))
        self.assertEqual((first.json["eventCount"], repeated.json["eventCount"]), (1, 0))
        self.fcm.assert_called_once()
        history = self.history("phone-enabled")["recentHistory"]
        self.assertEqual([row["type"] for row in history], ["check_ais_once_state_change"])

    def test_only_successful_recipients_see_the_event_in_device_history(self):
        self.register("phone-received")
        self.register("phone-fcm-error")
        self.auto_report(sample_ais(0))
        self.auto_report(sample_ais(1))
        self.auto_report(sample_ais(2, 22, speed=0.3))
        self.auto_report(sample_ais(2.5, 29, speed=0.4))

        def fake_send(tokens, *_):
            self.assertEqual(len(tokens), 1)
            if tokens[0] == "phone-fcm-error":
                return {"ok": True, "success": 0, "errors": ["synthetic failure"]}
            return {"ok": True, "success": 1, "errors": []}

        self.fcm.side_effect = fake_send
        self.auto_report(sample_ais(3, 37, speed=0.5))
        self.assertEqual(
            {call.args[0][0] for call in self.fcm.call_args_list},
            {"phone-received", "phone-fcm-error"},
        )
        self.assertEqual(self.history("phone-received")["historyCount"], 1)
        self.assertEqual(self.history("phone-fcm-error")["recentHistory"], [])
        self.assertEqual(self.history()["historyCount"], 1)

    def test_shadow_populates_new_states_with_only_legacy_push_dispatch(self):
        self.register("phone-enabled")
        old_event = {"eventType": "status_changed:LEGACY", "title": "old title", "body": "old body"}
        with patch.object(server, "AIS_MOTION_MODE", "shadow"):
            self.auto_report(sample_ais(0))
            with patch.object(server, "detect_ship_events", return_value=[old_event]) as legacy:
                self.auto_report(sample_ais(1))
        legacy.assert_called_once()
        self.fcm.assert_called_once()
        self.assertEqual(self.fcm.call_args.args[3]["eventType"], "status_changed:LEGACY")
        self.assertEqual(server.motion_tracker.states[MMSI].phase, MotionPhase.BERTHED)

    def test_port_mis_and_v2_reads_keep_existing_envelopes_in_active_mode(self):
        portmis_row = {"shipName": SHIP_NAME, "shipMatchKey": "SAMPLESTAR", "portName": "울산"}
        server.write_json(server.PORTMIS_FILE, {"items": [portmis_row]})
        server.v2_pilot_cache.publish([{"shipName": SHIP_NAME}], SERVER_TIME.isoformat())
        self.auto_report(sample_ais(0))
        v2_ais = self.client.get(f"/v2/ais?q={MMSI}", headers=HEADERS).json
        pilot = self.client.get("/v2/pilot-forecast", headers=HEADERS).json
        portmis = self.client.get(f"/portmis/weekly?ship={SHIP_NAME}", headers=HEADERS).json
        for response in (v2_ais, pilot):
            self.assertEqual(set(response), {"items", "fetchedAt", "stale", "failedAt"})
            self.assertEqual(len(response["items"]), 1)
        self.assertEqual(v2_ais["items"][0]["aisMmsi"], MMSI)
        self.assertEqual(pilot["items"][0]["shipName"], SHIP_NAME)
        self.assertTrue(portmis["available"])
        self.assertEqual(portmis["items"], [portmis_row])
        self.assertEqual(self.fetch.call_count, 1)
