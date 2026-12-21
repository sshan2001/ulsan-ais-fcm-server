"""Store device registrations with the same shapes as the server's local files."""

from collections.abc import Iterator
from copy import deepcopy
from hashlib import sha256

from notification_policy import InvalidNotificationSettings, MISSING_EVENTS, parse_notification_settings


_WATCH_COLLECTION = "watch_registrations_v1"
_PUSH_COLLECTION = "push_registrations_v1"
_RPC_TIMEOUT = 2.0


def _valid_token(token: object) -> bool:
    return isinstance(token, str) and bool(token) and token == token.strip()


def _require_token(token: str) -> None:
    if not _valid_token(token):
        raise ValueError("Invalid device registration token")


def _document_id(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _ship_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(ship, str) for ship in value)


def _valid_watch(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    try:
        parse_notification_settings(record)
    except InvalidNotificationSettings:
        return False
    seen = record.get("missingNotices", {})
    return (
        isinstance(seen, dict)
        and all(isinstance(events, dict) and all(
            kind in MISSING_EVENTS and isinstance(stamp, str) for kind, stamp in events.items()
        ) for events in seen.values())
        and _ship_list(record.get("ships"))
        and _ship_list(record.get("notificationOffShips", []))
        and ("pilotAlertSettings" not in record or isinstance(record["pilotAlertSettings"], dict))
    )


def _require_watch(record: dict) -> None:
    if not _valid_watch(record):
        raise ValueError("Invalid device watch settings")


def _without_token(record: dict) -> dict:
    return {key: value for key, value in record.items() if key != "token"}


class MemoryRegistrationStore:
    def __init__(self) -> None:
        self._pilot = None
        self._watch: dict[str, dict] = {}
        self._tokens: dict[str, dict] = {}

    def load_pilot(self):
        return deepcopy(self._pilot)

    def save_pilot(self, snapshot):
        self._pilot = deepcopy(snapshot)

    def load_watch(self) -> dict[str, dict]:
        return deepcopy(self._watch)

    def load_tokens(self) -> list[dict]:
        return deepcopy(list(self._tokens.values()))

    def save_watch(self, token: str, record: dict | None) -> None:
        _require_token(token)
        if record is None:
            self._watch.pop(token, None)
        else:
            _require_watch(record)
            self._watch[token] = deepcopy(_without_token(record))

    def save_token(self, token: str, record: dict | None) -> None:
        _require_token(token)
        if record is None:
            self._tokens.pop(token, None)
        else:
            self._tokens[token] = deepcopy({**record, "token": token})


class FirestoreRegistrationStore:
    def __init__(self, client) -> None:
        self._client = client

    def _pilot_document(self):
        return self._client.collection("pilot_checkpoint_v1").document("latest")

    def load_pilot(self):
        return self._pilot_document().get(retry=None, timeout=_RPC_TIMEOUT).to_dict()

    def save_pilot(self, snapshot):
        self._pilot_document().set(snapshot, retry=None, timeout=_RPC_TIMEOUT)

    def _documents(self, collection_name: str) -> Iterator[tuple[str, dict]]:
        collection = self._client.collection(collection_name)
        for snapshot in collection.stream(retry=None, timeout=_RPC_TIMEOUT):
            record = snapshot.to_dict()
            if not isinstance(record, dict):
                continue
            token = record.get("token")
            if _valid_token(token) and snapshot.id == _document_id(token):
                yield token, record

    def load_watch(self) -> dict[str, dict]:
        return {
            token: _without_token(record)
            for token, record in self._documents(_WATCH_COLLECTION)
            if _valid_watch(record)
        }

    def load_tokens(self) -> list[dict]:
        return [record for _, record in self._documents(_PUSH_COLLECTION)]

    def _save(self, collection_name: str, token: str, record: dict | None) -> None:
        _require_token(token)
        document = self._client.collection(collection_name).document(_document_id(token))
        if record is None:
            document.delete(retry=None, timeout=_RPC_TIMEOUT)
        else:
            # The server needs the original token to send push notifications.
            document.set({**record, "token": token}, retry=None, timeout=_RPC_TIMEOUT)

    def save_watch(self, token: str, record: dict | None) -> None:
        if record is not None:
            _require_watch(record)
        self._save(_WATCH_COLLECTION, token, record)

    def save_token(self, token: str, record: dict | None) -> None:
        self._save(_PUSH_COLLECTION, token, record)
