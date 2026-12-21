from copy import deepcopy
from dataclasses import dataclass
import re

import pytest

from registration_storage import FirestoreRegistrationStore, MemoryRegistrationStore


FIRST_DEVICE = "fixture/device-registration-a"
SECOND_DEVICE = "fixture/device-registration-b"
WATCH_COLLECTION = "watch_registrations_v1"
PUSH_COLLECTION = "push_registrations_v1"
WATCH = {
    "ships": ["SAMPLE STAR", "SAMPLE WAVE"],
    "notificationOffShips": ["SAMPLE WAVE"],
    "pilotAlertSettings": {"enabled": True, "notifyNew": False, "disabledStatuses": ["none"]},
    "updatedAt": "2026-12-20T23:00:00+00:00",
    "source": "fixture",
}
PUSH = {
    "token": FIRST_DEVICE,
    "app": "fixture",
    "platform": "android",
    "version": "3.4.1",
    "createdAt": "2026-12-20T23:00:00+00:00",
    "lastSeenAt": "2026-12-20T23:01:00+00:00",
}


@dataclass(frozen=True)
class FakeSnapshot:
    id: str
    value: dict | None

    def to_dict(self):
        return deepcopy(self.value)


class FakeCollection:
    def __init__(self, client, name):
        self.client = client
        self.documents = client.collections.setdefault(name, {})

    def stream(self, *, retry, timeout):
        for key, value in self.documents.items():
            yield FakeSnapshot(key, value)
        if self.client.fail_stream:
            raise OSError("simulated read failure")

    def document(self, key):
        collection = self

        class Document:
            def get(self, *, retry, timeout):
                return FakeSnapshot(key, collection.documents.get(key))

            def set(self, data, *, retry, timeout):
                if collection.client.fail_write:
                    raise OSError("simulated write failure")
                collection.documents[key] = deepcopy(data)

            def delete(self, *, retry, timeout):
                if collection.client.fail_write:
                    raise OSError("simulated delete failure")
                collection.documents.pop(key, None)

        return Document()


class FakeFirestore:
    def __init__(self):
        self.collections = {}
        self.fail_stream = False
        self.fail_write = False

    def collection(self, name):
        return FakeCollection(self, name)


@pytest.fixture(params=["memory", "firestore"])
def store(request):
    if request.param == "memory":
        return MemoryRegistrationStore()
    return FirestoreRegistrationStore(FakeFirestore())


@pytest.mark.parametrize("damaged", [
    {"notificationSettings": {"enabled": "false"}},
    {"missingNotices": {"SHIP": "2026-01-01"}},
])
def test_damaged_notification_settings_do_not_enable_push(store, damaged):
    with pytest.raises(ValueError):
        store.save_watch(FIRST_DEVICE, {**WATCH, **damaged})
    assert not store.load_watch()


def test_pilot_snapshot_stored_as_plain_lists_and_reads_back_after_restart():
    client = FakeFirestore()
    store = FirestoreRegistrationStore(client)
    assert store.load_pilot() is None
    snapshot = {"at": "2026-12-21T04:00:00+00:00", "subscriptions": ["key"],
                "forecasts": {"SEA": ["P.O.B", "16:00", "2026-12-21"]}}
    store.save_pilot(snapshot)
    assert FirestoreRegistrationStore(client).load_pilot() == snapshot


def test_device_settings_and_push_registration_round_trip_across_store_instances():
    client = FakeFirestore()
    store = FirestoreRegistrationStore(client)
    assert store.load_watch() == {}
    assert store.load_tokens() == []
    store.save_watch(FIRST_DEVICE, WATCH)
    store.save_token(FIRST_DEVICE, PUSH)

    restored = FirestoreRegistrationStore(client)
    assert restored.load_watch() == {FIRST_DEVICE: WATCH}
    assert restored.load_tokens() == [PUSH]
    assert set(client.collections) == {WATCH_COLLECTION, PUSH_COLLECTION}
    for documents in client.collections.values():
        key, = documents
        assert re.fullmatch(r"[0-9a-f]{64}", key)
        assert FIRST_DEVICE not in key


def test_replace_and_delete_only_affect_requested_record(store):
    store.save_watch(FIRST_DEVICE, WATCH)
    store.save_watch(SECOND_DEVICE, {"ships": ["ANOTHER SHIP"]})
    store.save_token(FIRST_DEVICE, PUSH)
    store.save_token(SECOND_DEVICE, {"token": SECOND_DEVICE, "app": "second"})

    store.save_watch(FIRST_DEVICE, {"ships": ["SAMPLE STAR"], "notificationOffShips": []})
    store.save_token(FIRST_DEVICE, {"token": FIRST_DEVICE, "version": "3.4.2"})
    assert store.load_watch()[FIRST_DEVICE] == {"ships": ["SAMPLE STAR"], "notificationOffShips": []}
    assert next(row for row in store.load_tokens() if row["token"] == FIRST_DEVICE) == {
        "token": FIRST_DEVICE, "version": "3.4.2",
    }

    store.save_watch(FIRST_DEVICE, None)
    store.save_watch(FIRST_DEVICE, None)
    assert store.load_watch() == {SECOND_DEVICE: {"ships": ["ANOTHER SHIP"]}}
    assert {record["token"] for record in store.load_tokens()} == {FIRST_DEVICE, SECOND_DEVICE}
    store.save_token(SECOND_DEVICE, None)
    store.save_token(SECOND_DEVICE, None)
    assert store.load_tokens() == [{"token": FIRST_DEVICE, "version": "3.4.2"}]
    assert store.load_watch() == {SECOND_DEVICE: {"ships": ["ANOTHER SHIP"]}}


def test_firestore_skips_invalid_documents_without_losing_valid_devices():
    client = FakeFirestore()
    store = FirestoreRegistrationStore(client)
    store.save_watch(FIRST_DEVICE, WATCH)
    store.save_watch(SECOND_DEVICE, {"ships": ["ANOTHER SHIP"]})
    store.save_token(FIRST_DEVICE, PUSH)
    store.save_token(SECOND_DEVICE, {"token": SECOND_DEVICE, "app": "second"})
    watches = client.collections[WATCH_COLLECTION]
    pushes = client.collections[PUSH_COLLECTION]
    watch_first, watch_second = tuple(watches)
    _, push_second = tuple(pushes)
    watches[watch_second]["ships"] = "invalid-not-a-list"
    watches["invalid-missing-document"] = None
    watches["invalid-duplicate-id"] = deepcopy(watches[watch_first])
    pushes[push_second]["token"] = []
    pushes["invalid-missing-token"] = {"app": "fixture"}

    assert store.load_watch() == {FIRST_DEVICE: WATCH}
    assert store.load_tokens() == [PUSH]


def test_firestore_errors_propagate_and_do_not_discard_previous_data():
    client = FakeFirestore()
    store = FirestoreRegistrationStore(client)
    store.save_watch(FIRST_DEVICE, WATCH)
    store.save_token(FIRST_DEVICE, PUSH)
    client.fail_stream = True
    with pytest.raises(OSError, match="simulated read failure"):
        store.load_watch()
    with pytest.raises(OSError, match="simulated read failure"):
        store.load_tokens()
    client.fail_stream = False
    client.fail_write = True
    with pytest.raises(OSError, match="simulated write failure"):
        store.save_watch(FIRST_DEVICE, {"ships": []})
    with pytest.raises(OSError, match="simulated delete failure"):
        store.save_token(FIRST_DEVICE, None)
    assert store.load_watch() == {FIRST_DEVICE: WATCH}
    assert store.load_tokens() == [PUSH]


def test_store_keeps_copies_of_mutable_values(store):
    settings = deepcopy(WATCH)
    store.save_watch(FIRST_DEVICE, settings)
    settings["notificationOffShips"].append("DIFFERENT SHIP")
    restored = store.load_watch()
    restored[FIRST_DEVICE]["pilotAlertSettings"]["enabled"] = False
    assert store.load_watch() == {FIRST_DEVICE: WATCH}
