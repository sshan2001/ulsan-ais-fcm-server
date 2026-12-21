import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pilot_alerts_v2 import PilotAlertTracker, pilot_message

with tempfile.TemporaryDirectory() as import_dir, patch.dict(os.environ, {"DATA_DIR": import_dir}):
    import app as server


def forecast(status="처리중", time="09:15", day="오늘", destination="SOILA2"):
    return {
        "shipName": "SAMPLE STAR", "dayLabel": day, "time": time, "status": status,
        "from": "P/S", "to": destination, "callSign": "", "loa": "", "remarks": "",
    }


def test_pilot_labels_distinguish_oil_buoys_and_pier_eight():
    for n in (1, 2):
        message = pilot_message(forecast(destination=f"SOIL-BY NO.{n}"))
        assert "[외항]" in message and f"S-Oil {n}번 부이" in message
        assert "접안 예상" not in message
        assert f"울산본항 8-{n}부두" in pilot_message(forecast(destination=f"P#8{n}"))


def watch_settings(*, enabled=True, notify_new=True, disabled=(), ship="SAMPLE STAR", mute=False):
    return {
        "ships": [ship],
        "notificationOffShips": [ship] if mute else [],
        "pilotAlertSettings": {
            "enabled": enabled, "notifyNew": notify_new, "disabledStatuses": list(disabled),
        },
    }


class PilotAlertTrackerTest(unittest.TestCase):
    def test_first_scan_is_baseline_and_normalized_changes_emit_once(self):
        tracker = PilotAlertTracker()
        watch = {"new-app": watch_settings()}
        self.assertEqual(tracker.observe([forecast("PROCESSING")], "2026-11-29T00:00:00Z", watch), [])
        events = tracker.observe([forecast("P.O.B", "9:20")], "2026-11-29T00:01:00Z", watch)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].tokens, ["new-app"])
        self.assertEqual(events[0].body, "[온산] SAMPLE STAR · P.O.B · 도선 9:20 → S-Oil부두 2번석 접안 예상 10:20")
        self.assertEqual(tracker.observe([forecast("POB", "09:20")], "2026-11-29T00:02:00Z", watch), [])
        self.assertEqual(tracker.observe([forecast("POB", "09:21")], "2026-11-29T00:03:00Z", watch)[0].tokens, ["new-app"])
        self.assertEqual(tracker.observe([forecast("PROCESSING")], "2026-11-29T00:00:45Z", watch), [])

    def test_watch_name_matches_forecast_name_like_3_2_2(self):
        # 3.2.2 병합 규칙: 정확히 같은 이름 우선, 없으면 둘 다 5글자 이상일 때 한쪽이 다른 쪽을 포함.
        tracker = PilotAlertTracker()
        watch = {"phone": watch_settings(ship="SAMPLE STAR II")}
        tracker.observe([forecast("PROCESSING")], "2026-11-29T00:00:00Z", watch)
        events = tracker.observe([forecast("P.O.B")], "2026-11-29T00:01:00Z", watch)
        self.assertEqual([event.tokens for event in events], [["phone"]])
        # 짧은 이름(5글자 미만)은 포함 관계로 잡지 않는다.
        short = PilotAlertTracker()
        short_watch = {"phone": watch_settings(ship="STAR")}
        short.observe([forecast("PROCESSING")], "2026-11-29T00:00:00Z", short_watch)
        self.assertEqual(short.observe([forecast("P.O.B")], "2026-11-29T00:01:00Z", short_watch), [])

    def test_kst_date_rollover_does_not_repeat_the_same_forecast(self):
        tracker = PilotAlertTracker()
        watch = {"phone": watch_settings()}
        tracker.observe([forecast(day="내일")], "2026-11-28T14:59:00Z", watch)
        self.assertEqual(tracker.observe([forecast(day="오늘")], "2026-11-28T15:01:00Z", watch), [])
        event = tracker.observe([forecast(day="내일")], "2026-11-28T15:02:00Z", watch)[0]
        self.assertEqual(event.tokens, ["phone"])
        self.assertIn("(내일)", event.body)

    def test_per_phone_and_ship_switches_and_legacy_clients(self):
        tracker = PilotAlertTracker()
        watch = {
            "send": watch_settings(),
            "muted": watch_settings(mute=True),
            "disabled": watch_settings(enabled=False),
            "disabled-status": watch_settings(disabled=["pob"]),
            "different-ship": watch_settings(ship="DIFFERENT SHIP"),
            "legacy-client": {"ships": ["SAMPLE STAR"]},
        }
        tracker.observe([forecast("PROCESSING")], "2026-11-29T00:00:00Z", watch)
        watch["newly-registered"] = watch_settings()
        event = tracker.observe([forecast("P.O.B")], "2026-11-29T00:01:00Z", watch)[0]
        self.assertEqual(event.tokens, ["send"])
        self.assertEqual(tracker.observe([], "2026-11-29T00:02:00Z", watch), [])
        self.assertEqual(tracker.observe([forecast("POB")], "2026-11-29T00:03:00Z", watch), [])

    def test_new_forecast_respects_notify_new_after_empty_baseline(self):
        tracker = PilotAlertTracker()
        watch = {"send": watch_settings(), "changes-only": watch_settings(notify_new=False)}
        tracker.observe([], "2026-11-29T00:00:00Z", watch)
        event = tracker.observe([forecast("P.O.B")], "2026-11-29T00:01:00Z", watch)[0]
        self.assertEqual(event.tokens, ["send"])
        self.assertEqual(tracker.observe([forecast("P.O.B")], "2026-11-29T00:02:00Z", watch), [])

    def test_message_uses_task5_known_and_unknown_berths(self):
        self.assertEqual(
            pilot_message(forecast("P.O.B", "23:30", destination="SP#9(UTK)")),
            "[신항] SAMPLE STAR · P.O.B · 도선 23:30 → UTK 신항부두 접안 예상 00:30",
        )
        self.assertEqual(
            pilot_message(forecast("Dense fog", "-", destination="M-2")),
            "[외항] SAMPLE STAR · DENSE FOG · 도선 시각 미정 → M2 묘박지",
        )
        self.assertEqual(
            pilot_message(forecast("Cancelled", "09:15", destination="NEW FACILITY")),
            "[기타] SAMPLE STAR · Cancelled · 도선 09:15 → NEW FACILITY",
        )
        self.assertEqual(
            pilot_message(forecast("P.O.B", "09:15", destination="UTK")),
            "[기타] SAMPLE STAR · P.O.B · 도선 09:15 → UTK",
        )


class PilotAlertApiTest(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            server,
            SERVER_API_KEY="test-key",
            WATCH_FILE=data / "watch.json",
            EVENT_FILE=data / "events.json",
            AIS_ALERT_FILE=data / "ais-alert.json",
            AIS_SHIP_STATE_FILE=data / "ais-state.json",
            AIS_BASELINE_FILE=data / "ais-baseline.json",
            pilot_alert_tracker=PilotAlertTracker(),
        ))
        self.enterContext(patch.object(server, "init_firebase"))
        self.enterContext(patch.object(server, "ensure_auto_checker_running"))
        self.fcm = self.enterContext(patch.object(server, "send_fcm_to_tokens", return_value={"success": 1}))
        self.client = server.app.test_client()
        self.headers = {"X-API-Key": "test-key"}

    def post(self, path, data):
        return self.client.post(path, headers=self.headers, json=data)

    def test_policy_requires_api_key_existing_watch_and_valid_values(self):
        data = {"token": "phone", "enabled": True, "notifyNew": False, "disabledStatuses": ["badWeather"]}
        self.assertEqual(self.client.post("/v2/pilot-alert-settings", json=data).status_code, 401)
        self.assertEqual(self.post("/v2/pilot-alert-settings", data).status_code, 404)
        self.post("/register-watch", {"token": "phone", "ships": ["SAMPLE STAR"]})
        self.assertEqual(self.post("/v2/pilot-alert-settings", {**data, "enabled": "false"}).status_code, 400)
        self.assertEqual(self.post("/v2/pilot-alert-settings", {**data, "disabledStatuses": ["bogus"]}).status_code, 400)
        self.assertEqual(self.post("/v2/pilot-alert-settings", data).json, {"ok": True})

    def test_policy_survives_legacy_re_registration_and_ship_settings(self):
        registration = {"token": "phone", "ships": ["SAMPLE STAR", "OTHER SHIP"]}
        self.post("/register-watch", registration)
        policy = {"enabled": False, "notifyNew": True, "disabledStatuses": ["urgent"]}
        self.post("/v2/pilot-alert-settings", {"token": "phone", **policy})
        for path in ("/register-watch", "/my-watch", "/unregister-watch"):
            self.assertEqual(self.post(path, registration).status_code, 200)
        self.post("/set-ship-notification", {"token": "phone", "shipName": "SAMPLE STAR", "enabled": False})
        record = server.read_json(server.WATCH_FILE, {})["phone"]
        self.assertEqual(record["pilotAlertSettings"], policy)
        self.assertEqual(record["notificationOffShips"], ["SAMPLE STAR"])

    def test_changes_send_via_existing_fcm_hook_and_enter_existing_history(self):
        server.write_json(server.WATCH_FILE, {"phone": watch_settings()})
        server.record_pilot_alert_changes([forecast("PROCESSING")], "2026-11-29T00:00:00Z")
        self.fcm.assert_not_called()
        fetched_at = "2026-11-29T00:01:00Z"
        server.record_pilot_alert_changes([forecast("P.O.B")], fetched_at)
        server.record_pilot_alert_changes([forecast("POB")], "2026-11-29T00:02:00Z")
        self.fcm.assert_called_once()
        tokens, title, body, data = self.fcm.call_args.args
        self.assertEqual(tokens, ["phone"])
        self.assertEqual(title, "도선예보 변경")
        self.assertEqual(body, pilot_message(forecast("P.O.B")))
        self.assertEqual(data["eventType"], "pilot_forecast_changed")
        # 도선 알림 기록은 받은 기기(토큰)로 조회할 때만 보인다.
        record = self.client.get("/alert-history", headers={**self.headers, "X-Device-Token": "phone"}).json["recentHistory"][0]
        self.assertNotIn("recipientTokens", record)
        self.assertEqual(record["type"], "pilot_forecast_changed")
        self.assertEqual(record["body"], body)
        self.assertEqual(record["eventTime"], fetched_at)


if __name__ == "__main__":
    unittest.main()
