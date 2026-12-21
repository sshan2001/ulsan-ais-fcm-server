"""One read per collection on startup, then write through changed devices only.

The caller serializes changes with watch_lock. Never turn a temporary read
failure into an empty registration set, or acknowledge an uncommitted change.
"""
from copy import deepcopy


class RegistrationUnavailable(RuntimeError):
    pass


def _persist(call, *args):
    try:
        return call(*args)
    except Exception as exc:
        # An SDK exception can contain a token or a full document path.
        print(f"Registration storage unavailable ({type(exc).__name__})")
        raise RegistrationUnavailable("registration storage unavailable") from None


def _settings(record):
    if record is None:
        return None
    return {key: value for key, value in record.items()
            if key not in ("updatedAt", "source", "lastSeenAt")}


class DeviceRegistry:
    def __init__(self, connect):
        self._connect = connect
        self._store = None
        self._watch = None
        self._tokens = None
        self.restored_ships = frozenset()

    def _backend(self):
        if self._store is None:
            self._store = _persist(self._connect)
        return self._store

    def watch(self):
        store = self._backend()
        if store is None:
            return None  # local development without Firebase
        if self._watch is None:
            self._watch = _persist(store.load_watch)
            self.restored_ships = frozenset(
                name for record in self._watch.values() for name in record.get("ships", [])
            )
        return deepcopy(self._watch)

    def load_pilot(self):
        store = self._backend()
        return _persist(store.load_pilot) if store else None

    def save_pilot(self, snapshot):
        store = self._backend()
        if store:
            _persist(store.save_pilot, snapshot)

    def tokens(self):
        store = self._backend()
        if store is None:
            return None
        if self._tokens is None:
            self._tokens = {item["token"]: item for item in _persist(store.load_tokens)}
        return deepcopy(list(self._tokens.values()))

    def put_watch(self, token, record):
        if self._watch is None:
            return False
        if _settings(self._watch.get(token)) != _settings(record):
            _persist(self._store.save_watch, token, record)
            if record is None:
                self._watch.pop(token, None)
            else:
                self._watch[token] = deepcopy(record)
        return True

    def put_token(self, token, record):
        if self._tokens is None:
            return False
        previous = self._tokens.get(token)
        if (_settings(previous) != _settings(record) or
                (previous or {}).get("lastSeenAt", "")[:10] != record["lastSeenAt"][:10]):
            _persist(self._store.save_token, token, record)
            self._tokens[token] = deepcopy(record)
        return True
