import importlib
import os
import tempfile
import unittest
from unittest.mock import Mock, patch


with tempfile.TemporaryDirectory() as data_dir, patch.dict(
    os.environ,
    {"AUTO_CHECK_ENABLED": "false", "DATA_DIR": data_dir},
):
    service = importlib.import_module("app")


SAMPLE_AIS = [
    {
        "aisVsslNm": "STENA TEST",
        "aisMmsi": "900000103",
        "lat": 35.48,
        "lot": 129.37,
        "positionTime": "2026-11-29T11:05:00+09:00",
    },
    {
        "aisVsslNm": "ANOTHER SHIP",
        "aisMmsi": "900000104",
        "lat": 35.46,
        "lot": 129.36,
        "lastUpdated": "2026-11-29T11:05:00+09:00",
    },
]
NOW = "2026-11-29T02:05:30+00:00"
LATER = "2026-11-29T02:06:30+00:00"
KEY = {"X-API-Key": "local-test-key"}


def pilot_html(ship_name="STENA TEST"):
    columns = [""] * 20
    columns[0], columns[1], columns[3], columns[4] = "1", "P.O.B", "11:00", ship_name
    columns[10], columns[11], columns[19] = "P/S", "SOIL#2", "Oil &amp; gas"
    return "<table><tr>" + "".join(f"<td>{cell}</td>" for cell in columns) + "</tr></table>"


def remote_response(html):
    response = Mock()
    response.content = html.encode("utf-8")
    return response


class V2FeedTests(unittest.TestCase):
    def setUp(self):
        self.client = service.app.test_client()
        self.enterContext(patch.object(service, "SERVER_API_KEY", KEY["X-API-Key"]))
        self.enterContext(patch.object(service, "init_firebase"))
        self.enterContext(patch.object(service, "ensure_auto_checker_running"))
        self.enterContext(patch.object(service, "firebase_ready", False))
        self.enterContext(patch.object(service, "v2_ais_cache", service.V2FeedCache()))
        self.enterContext(patch.object(service, "v2_pilot_cache", service.V2FeedCache()))
        self.enterContext(patch.object(service, "_next_v2_pilot_poll", 0.0))
        self.enterContext(patch.object(service, "PILOT_POLL_INTERVAL_SECONDS", 60))
        from ship_timeline import MemoryTimelineStore, ShipTimeline
        self.enterContext(patch.object(service, "ship_timeline", ShipTimeline(MemoryTimelineStore()), create=True))

    def get(self, path, **query):
        return self.client.get(path, headers=KEY, query_string=query)

    def test_routes_require_key_and_return_503_before_first_sample(self):
        for path in ("/v2/ais", "/v2/pilot-forecast"):
            self.assertEqual(self.client.get(path).status_code, 401)
            empty = self.get(path)
            self.assertEqual(empty.status_code, 503)
            self.assertIsNone(empty.json["fetchedAt"])
        legacy = self.get("/ais-state")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(set(legacy.json), {"ok", "stateCount", "state", "time"})

    def test_ais_cache_serves_tracked_names_and_search_without_upstream_requests(self):
        with patch.object(service, "fetch_upa_ais_list", return_value=SAMPLE_AIS) as fetch:
            with patch.object(service, "now_iso", return_value=NOW):
                service.collect_v2_ais()
            tracked = self.get("/v2/ais", ships="stena-test")
            self.assertEqual(tracked.status_code, 200)
            self.assertEqual(tracked.json["fetchedAt"], NOW)
            self.assertEqual(tracked.json["items"], [
                {**SAMPLE_AIS[0], "observedAt": "2026-11-29T02:05:00+00:00"}
            ])
            for query in ("900000104", "other ship"):
                result = self.get("/v2/ais", q=query).json["items"]
                self.assertEqual(result, [{**SAMPLE_AIS[1], "observedAt": None}])
            self.assertEqual(self.get("/v2/ais").json["items"], [])
            self.assertEqual(fetch.call_count, 1)

    def test_ais_failure_keeps_last_sample_separate_from_failed_at(self):
        with patch.object(service, "fetch_upa_ais_list", side_effect=[SAMPLE_AIS, OSError("offline"), []]):
            with patch.object(service, "now_iso", side_effect=[NOW, LATER, LATER]):
                service.collect_v2_ais()
                with self.assertRaises(OSError):
                    service.collect_v2_ais()
                stale = self.get("/v2/ais", q="STENA").json
                self.assertEqual(stale["fetchedAt"], NOW)
                self.assertEqual(stale["failedAt"], LATER)
                self.assertTrue(stale["stale"])
                self.assertEqual(len(stale["items"]), 1)
                service.collect_v2_ais()
        recovered = self.get("/v2/ais", q="STENA").json
        self.assertEqual(recovered, {"items": [], "stale": False, "fetchedAt": LATER, "failedAt": None})

    def test_ais_error_document_is_not_a_successful_empty_fetch(self):
        response = Mock()
        response.json.return_value = {"error": "upstream unavailable"}
        with patch.object(service.requests, "post", return_value=response):
            with self.assertRaises(ValueError):
                service.collect_v2_ais()
        self.assertEqual(self.get("/v2/ais", q="STENA").status_code, 503)

    def test_pilot_poll_combines_two_days_and_does_not_publish_partial_coverage(self):
        with patch.object(service, "record_pilot_alert_changes", create=True) as alert:
            with patch.object(service.requests, "post", side_effect=[
                remote_response(pilot_html()),
                remote_response(pilot_html("TOMORROW TEST")),
                remote_response(pilot_html("NEW VALUE")),
                remote_response("<html>invalid login response</html>"),
            ]) as post:
                with patch.object(service, "now_iso", side_effect=[NOW, LATER]):
                    service.collect_v2_pilot_if_due(monotonic_now=100.0)
                    service.collect_v2_pilot_if_due(monotonic_now=101.0)
                    fresh = self.get("/v2/pilot-forecast").json
                    self.assertEqual(len(post.call_args_list), 2)
                    self.assertEqual(post.call_args_list[1].args[0].rsplit("/", 1)[-1], "get_cz_or_assign_s02.php")
                    service.collect_v2_pilot_if_due(monotonic_now=1_000.0)
        self.assertEqual(fresh["fetchedAt"], NOW)
        self.assertEqual(fresh["items"][0], {
            "dayLabel": "오늘",
            "shipName": "STENA TEST",
            "time": "11:00",
            "status": "P.O.B",
            "from": "P/S",
            "to": "SOIL#2",
            "callSign": "-",
            "loa": "-",
            "remarks": "Oil & gas",
        })
        self.assertEqual(fresh["items"][1]["dayLabel"], "내일")
        self.assertEqual(self.get("/v2/pilot-forecast").json, {**fresh, "stale": True, "failedAt": LATER})
        alert.assert_called_once()

    def test_pilot_board_is_requested_over_http_like_the_app(self):
        # www.ulsanpilot.co.kr 의 HTTPS 인증서가 주소와 맞지 않아(실제 운영에서 SSLError) 앱처럼 http로 받는다.
        with patch.object(service, "record_pilot_alert_changes", create=True):
            with patch.object(service.requests, "post", side_effect=[
                remote_response(pilot_html()),
                remote_response(pilot_html("TOMORROW TEST")),
            ]) as post:
                service.collect_v2_pilot_if_due(monotonic_now=100.0)
        urls = [call.args[0] for call in post.call_args_list]
        self.assertEqual(urls, [
            "http://www.ulsanpilot.co.kr/main/get_cz_or_assign_s.php",
            "http://www.ulsanpilot.co.kr/main/get_cz_or_assign_s02.php",
        ])

    def test_explicit_empty_forecast_board_is_a_successful_snapshot(self):
        empty_board = "<tr><td colspan='20'>조회된 자료가 없습니다.</td></tr>"
        with patch.object(service.requests, "post", side_effect=[
            remote_response(empty_board),
            remote_response(pilot_html("TOMORROW TEST")),
        ]):
            with patch.object(service, "record_pilot_alert_changes", create=True) as alert:
                service.collect_v2_pilot_if_due(monotonic_now=100.0)
        forecast = self.get("/v2/pilot-forecast")
        self.assertEqual(forecast.status_code, 200)
        self.assertEqual([row["dayLabel"] for row in forecast.json["items"]], ["내일"])
        alert.assert_called_once()

    def test_unknown_or_invalid_ais_observation_time_remains_null(self):
        for raw in ("2026-11-29 11:00:00", "0001-01-01T00:00:00+09:00", "11:00"):
            self.assertIsNone(service.ais_observed_at({"positionTime": raw, "lastUpdated": NOW}))

    def test_alert_history_shows_pilot_alerts_only_to_their_recipients(self):
        # 도선 알림은 받은 기기에만 보이고, 기기 토큰은 응답에 절대 나오지 않는다.
        # 3.2.2 앱(토큰 없이 조회)에는 도선 알림 기록이 섞이지 않는다.
        history_dir = self.enterContext(tempfile.TemporaryDirectory())
        with patch.object(service, "EVENT_FILE", service.Path(history_dir) / "history-test.json"):
            service.write_json(service.EVENT_FILE, [])
            service.append_event_history([
                {"type": "pilot_forecast_changed", "shipName": "A SHIP", "body": "[온산] A SHIP · P.O.B",
                 "recipientTokens": ["phone-a"], "success": 1, "time": NOW},
                {"type": "check_ais_state_change", "time": NOW},
            ])
            legacy = self.client.get("/alert-history", headers=KEY).json
            phone_a = self.client.get("/alert-history", headers={**KEY, "X-Device-Token": "phone-a"}).json
            phone_b = self.client.get("/alert-history", headers={**KEY, "X-Device-Token": "phone-b"}).json
        self.assertEqual([e["type"] for e in legacy["recentHistory"]], ["check_ais_state_change"])
        self.assertEqual([e["type"] for e in phone_b["recentHistory"]], ["check_ais_state_change"])
        self.assertEqual([e["type"] for e in phone_a["recentHistory"]], ["pilot_forecast_changed", "check_ais_state_change"])
        for response in (legacy, phone_a, phone_b):
            self.assertNotIn("phone-a", str(response))

    def test_upa_update_time_is_korean_local_time(self):
        # 실제 UPA 응답은 updtTm = '2026-11-29 11:51:33' (한국 시각, 시간대 표시 없음).
        self.assertEqual(
            service.ais_observed_at({"updtTm": "2026-11-29 11:51:33"}),
            "2026-11-29T02:51:33+00:00",
        )
        self.assertIsNone(service.ais_observed_at({"updtTm": "-"}))
        self.assertIsNone(service.ais_observed_at({"updtTm": "2026-13-40 99:00:00"}))

    def test_auto_cycle_collects_even_without_firebase_and_reuses_the_ais_read(self):
        with patch.object(service, "fetch_upa_ais_list", return_value=SAMPLE_AIS) as fetch:
            with patch.object(service, "collect_v2_pilot_if_due") as collect_pilot:
                no_firebase = service.run_v2_auto_cycle()
                self.assertEqual(no_firebase["error"], "firebase not ready")
                self.assertEqual(self.get("/v2/ais", q="stena").status_code, 200)
                with patch.object(service, "perform_ais_check_once") as prior_alert:
                    service.run_v2_auto_cycle()
                    self.assertEqual(prior_alert.call_args.kwargs["ais_list"], SAMPLE_AIS)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(collect_pilot.call_count, 2)

    def test_ship_timeline_requires_key_and_ship(self):
        self.assertEqual(self.client.get("/v2/ship-timeline", query_string={"ship": "A"}).status_code, 401)
        missing = self.get("/v2/ship-timeline")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.json, {"ok": False, "error": "ship required"})

    def test_ship_timeline_returns_pilot_entries_for_spelling_variant(self):
        with patch.object(service, "record_pilot_alert_changes", create=True):
            with patch.object(service.requests, "post", side_effect=[
                remote_response(pilot_html("KEOYOUNG SUN 3")),
                remote_response(pilot_html("TOMORROW TEST")),
            ]):
                with patch.object(service, "now_iso", return_value=NOW):
                    service.collect_v2_pilot_if_due(monotonic_now=100.0)
        body = self.get("/v2/ship-timeline", ship="keoyoung sun3").json
        self.assertTrue(body["ok"])
        self.assertEqual(body["ship"], "keoyoung sun3")
        planned = [item for item in body["items"] if item["kind"] == "pilot_planned"]
        self.assertEqual(len(planned), 1)
        self.assertEqual((planned[0]["planned"], planned[0]["from"], planned[0]["to"]), ("11:00", "P/S", "SOIL#2"))
        self.assertEqual(planned[0]["at"], NOW)
        self.assertIn("pilot_pob", [item["kind"] for item in body["items"]])

    def test_ship_timeline_records_motion_events(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from motion_judgment import EventKind, MotionEvent

        observed = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)
        update = SimpleNamespace(ship_name="STENA TEST", events=(MotionEvent(EventKind.BERTHED, observed, "울산본항 4부두"),))
        with patch.object(service, "AIS_MOTION_MODE", "shadow"),                 patch.object(service.motion_tracker, "observe", return_value=[update]),                 patch.object(service, "_perform_legacy_ais_check_once", return_value={"ok": True}):
            service.perform_ais_check_once(source="auto", ais_list=SAMPLE_AIS)
        items = self.get("/v2/ship-timeline", ship="STENA TEST").json["items"]
        self.assertEqual([(i["kind"], i["place"]) for i in items], [("berthed", "울산본항 4부두")])

if __name__ == "__main__":
    unittest.main()
