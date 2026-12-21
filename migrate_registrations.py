"""Copy the running server's local registrations without replacing existing settings."""

import json
import os
from pathlib import Path
import sys

from google.api_core.exceptions import AlreadyExists

from registration_storage import (
    _PUSH_COLLECTION,
    _RPC_TIMEOUT,
    _WATCH_COLLECTION,
    _document_id,
    _valid_token,
    _valid_watch,
)


_DEFAULT_DATA_DIR = "/tmp/ulsan_fcm_server"
_USAGE = "Usage: python -B migrate_registrations.py [--dry-run | --apply]"


class MigrationInputError(ValueError):
    pass


def _unique_mapping(pairs: list[tuple[str, object]]) -> dict:
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("Duplicate JSON object key")
    return mapping


def _read_json(path: Path, *, if_missing: list | None = None):
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if if_missing is not None:
            return if_missing
        raise MigrationInputError(f"{path.name} is missing.") from None
    except (OSError, UnicodeError):
        raise MigrationInputError(f"Could not read {path.name}.") from None
    try:
        return json.loads(text, object_pairs_hook=_unique_mapping)
    except ValueError:
        raise MigrationInputError(f"{path.name} does not contain valid registration JSON.") from None


def _read_source(data_dir: Path) -> tuple[dict[str, dict], dict[str, dict]]:
    watch = _read_json(data_dir / "watchlist.json")
    if not isinstance(watch, dict) or any(
        not _valid_token(token) or not _valid_watch(record) for token, record in watch.items()
    ):
        raise MigrationInputError("watchlist.json contains invalid device settings.")

    tokens = _read_json(data_dir / "tokens.json", if_missing=[])
    if not isinstance(tokens, list):
        raise MigrationInputError("tokens.json must contain a list of device registrations.")
    by_token = {}
    for record in tokens:
        token = record.get("token") if isinstance(record, dict) else None
        if not _valid_token(token) or token in by_token:
            raise MigrationInputError("tokens.json contains an invalid or repeated device registration.")
        by_token[token] = record
    return watch, by_token


def _connect_firestore():
    import firebase_admin
    from firebase_admin import credentials, firestore

    json_credentials = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    credential_file = os.environ.get("FIREBASE_SERVICE_ACCOUNT_FILE", "").strip()
    if not json_credentials and not credential_file:
        raise RuntimeError("Firebase server credentials unavailable")
    account = json.loads(json_credentials) if json_credentials else credential_file
    app = firebase_admin.initialize_app(credentials.Certificate(account), name="registration-migration")
    return firestore.client(app=app)


def _copy_document(collection, token: str, record: dict) -> str:
    expected = {**record, "token": token}
    try:
        document = collection.document(_document_id(token))
        created = False
        try:
            document.create(expected, retry=None, timeout=_RPC_TIMEOUT)
            created = True
        except AlreadyExists:
            pass
        stored = document.get(retry=None, timeout=_RPC_TIMEOUT).to_dict()
    except Exception:
        # Exceptions from the Admin SDK can include full document data.
        return "failed"
    if stored == expected:
        return "created" if created else "matching"
    return "failed" if created or stored is None else "conflicts"


def _copy_collection(client, name: str, records: dict[str, dict]) -> dict[str, int]:
    counts = {"created": 0, "matching": 0, "conflicts": 0, "failed": 0}
    if not records:
        return counts
    try:
        collection = client.collection(name)
    except Exception:
        counts["failed"] = len(records)
        return counts
    for token, record in records.items():
        counts[_copy_document(collection, token, record)] += 1
    return counts


def _compare_collection(client, name: str, records: dict[str, dict]) -> dict[str, int | None]:
    expected = {_document_id(token): {**record, "token": token} for token, record in records.items()}
    remote_only = 0
    different = 0
    try:
        documents = client.collection(name).stream(retry=None, timeout=_RPC_TIMEOUT)
        for snapshot in documents:
            expected_record = expected.pop(snapshot.id, None)
            if expected_record is None:
                remote_only += 1
            elif snapshot.to_dict() != expected_record:
                different += 1
    except Exception:
        # A partial result cannot prove the absence of missing or extra registrations.
        return {"remoteOnly": None, "missing": None, "different": None, "readFailed": 1}
    return {"remoteOnly": remote_only, "missing": len(expected), "different": different, "readFailed": 0}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args in (["-h"], ["--help"]):
        print(_USAGE)
        return 0
    if args not in ([], ["--dry-run"], ["--apply"]):
        print(_USAGE, file=sys.stderr)
        return 2

    data_dir = Path(os.environ.get("DATA_DIR", _DEFAULT_DATA_DIR))
    try:
        source = _read_source(data_dir)
    except MigrationInputError as exc:
        print(exc, file=sys.stderr)
        return 2
    watch, tokens = source
    sizes = {"watch": len(watch), "tokens": len(tokens)}

    if args != ["--apply"]:
        print(json.dumps({"mode": "dry-run", "source": sizes}))
        return 0

    try:
        client = _connect_firestore()
    except Exception:
        print("Could not initialize the server's Firebase Admin connection.", file=sys.stderr)
        return 1
    watch_counts = _copy_collection(client, _WATCH_COLLECTION, watch)
    token_counts = _copy_collection(client, _PUSH_COLLECTION, tokens)
    verification = {
        "watch": _compare_collection(client, _WATCH_COLLECTION, watch),
        "tokens": _compare_collection(client, _PUSH_COLLECTION, tokens),
    }
    try:
        source_changed = _read_source(data_dir) != source
    except MigrationInputError:
        source_changed = True
    print(json.dumps({
        "mode": "apply", "source": sizes, "watch": watch_counts,
        "tokens": token_counts, "verification": verification, "sourceChanged": source_changed,
    }))

    copy_failed = any(counts["conflicts"] or counts["failed"] for counts in (watch_counts, token_counts))
    verification_failed = any(any(counts.values()) for counts in verification.values())
    return 1 if source_changed or copy_failed or verification_failed else 0


if __name__ == "__main__":
    sys.exit(main())
