import json
from hashlib import sha256
from types import SimpleNamespace

from google.api_core.exceptions import AlreadyExists
import pytest

from migrate_registrations import main


DEVICE_A = "fixture/registration-a"
DEVICE_B = "fixture/registration-b"
SHIP = "FIXTURE HARBOR STAR"
WATCH = {"ships": [SHIP], "notificationOffShips": [SHIP], "pilotAlertSettings": {"enabled": False}}
TOKEN = {"token": DEVICE_A, "platform": "android"}
WATCH_COLLECTION = "watch_registrations_v1"
PUSH_COLLECTION = "push_registrations_v1"


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def document_key(token):
    return sha256(token.encode("utf-8")).hexdigest()


class FakeDocument:
    def __init__(self, client, name, key):
        self.client = client
        self.name = name
        self.key = key
        self.documents = client.documents.setdefault(name, {})

    def create(self, value, *, retry, timeout):
        if self.key in self.documents:
            raise AlreadyExists(f"fixture message including {DEVICE_A} and {SHIP}")
        self.client.create_count += 1
        if self.name == self.client.fail_write_in:
            raise PermissionError(f"fixture message including {DEVICE_A} and {SHIP}")
        self.documents[self.key] = value
        if self.client.on_create:
            self.client.on_create()

    def get(self, *, retry, timeout):
        class Snapshot:
            def to_dict(snapshot):
                if self.name == self.client.fail_verify_in:
                    return None
                return self.documents.get(self.key)

        return Snapshot()


class FakeFirestore:
    def __init__(self):
        self.documents = {}
        self.create_count = 0
        self.fail_write_in = None
        self.fail_verify_in = None
        self.fail_stream_in = None
        self.on_create = None

    def collection(self, name):
        class Collection:
            def document(collection, key):
                return FakeDocument(self, name, key)

            def stream(collection, *, retry, timeout):
                for key, value in self.documents.get(name, {}).items():
                    yield SimpleNamespace(id=key, to_dict=lambda value=value: value)
                if name == self.fail_stream_in:
                    raise PermissionError(f"fixture message including {DEVICE_A} and {SHIP}")

        return Collection()


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    write_json(tmp_path / "watchlist.json", {DEVICE_A: WATCH})
    write_json(tmp_path / "tokens.json", [TOKEN])
    return tmp_path


@pytest.fixture
def firestore(monkeypatch):
    result = FakeFirestore()
    monkeypatch.setattr("migrate_registrations._connect_firestore", lambda: result)
    return result


def reported(capsys):
    output = capsys.readouterr()
    assert DEVICE_A not in output.out + output.err
    assert DEVICE_B not in output.out + output.err
    assert SHIP not in output.out + output.err
    return json.loads(output.out)


def test_default_dry_run_does_not_connect_or_write(source, capsys, monkeypatch):
    def denied():
        pytest.fail("dry run attempted a Firestore connection")

    monkeypatch.setattr("migrate_registrations._connect_firestore", denied)
    before = {item.name: item.read_bytes() for item in source.iterdir()}
    assert main([]) == 0
    assert reported(capsys) == {"mode": "dry-run", "source": {"watch": 1, "tokens": 1}}
    assert {item.name: item.read_bytes() for item in source.iterdir()} == before


def test_apply_creates_verified_documents_and_can_be_repeated(source, capsys, firestore):
    assert main(["--apply"]) == 0
    summary = reported(capsys)
    assert summary["watch"]["created"] == summary["tokens"]["created"] == 1
    assert all(not any(result.values()) for result in summary["verification"].values())
    assert firestore.documents == {
        WATCH_COLLECTION: {document_key(DEVICE_A): {**WATCH, "token": DEVICE_A}},
        PUSH_COLLECTION: {document_key(DEVICE_A): TOKEN},
    }

    assert main(["--apply"]) == 0
    repeated = reported(capsys)
    assert repeated["watch"]["created"] == repeated["tokens"]["created"] == 0
    assert repeated["watch"]["matching"] == repeated["tokens"]["matching"] == 1
    assert firestore.create_count == 2


def test_apply_leaves_different_existing_settings_and_creates_other_device(source, capsys, firestore):
    newest = {"token": DEVICE_A, "ships": []}
    firestore.documents[WATCH_COLLECTION] = {document_key(DEVICE_A): newest}
    write_json(source / "watchlist.json", {DEVICE_A: WATCH, DEVICE_B: {"ships": []}})

    assert main(["--apply"]) == 1
    summary = reported(capsys)
    assert summary["watch"]["conflicts"] == 1
    assert summary["watch"]["created"] == 1
    assert firestore.documents[WATCH_COLLECTION] == {
        document_key(DEVICE_A): newest,
        document_key(DEVICE_B): {"token": DEVICE_B, "ships": []},
    }


def test_absent_push_file_is_allowed(source, capsys, firestore):
    (source / "tokens.json").unlink()

    assert main(["--apply"]) == 0
    summary = reported(capsys)
    assert summary["source"] == {"watch": 1, "tokens": 0}
    assert summary["watch"]["created"] == 1
    assert firestore.create_count == 1


@pytest.mark.parametrize("filename", ["watchlist.json", "tokens.json"])
def test_invalid_source_aborts_before_writing_either_collection(source, capsys, firestore, filename):
    (source / filename).write_text(f"not JSON {DEVICE_A} {SHIP}", encoding="utf-8")
    assert main(["--apply"]) == 2
    result = capsys.readouterr()
    assert DEVICE_A not in result.out + result.err
    assert SHIP not in result.out + result.err
    assert firestore.create_count == 0


def test_duplicate_device_rows_abort_instead_of_choosing_a_winner(source, capsys, firestore):
    write_json(source / "tokens.json", [TOKEN, {**TOKEN, "platform": "different"}])
    assert main(["--apply"]) == 2
    result = capsys.readouterr()
    assert DEVICE_A not in result.out + result.err
    assert firestore.create_count == 0


def test_missing_watch_file_aborts_before_writing_push_devices(source, capsys, firestore):
    (source / "watchlist.json").unlink()
    assert main(["--apply"]) == 2
    assert firestore.create_count == 0


def test_apply_reports_write_and_readback_failures_without_exposing_values(source, capsys, firestore):
    firestore.fail_write_in = PUSH_COLLECTION
    firestore.fail_verify_in = WATCH_COLLECTION

    assert main(["--apply"]) == 1
    summary = reported(capsys)
    assert summary["watch"]["failed"] == summary["tokens"]["failed"] == 1
    assert summary["verification"]["tokens"]["missing"] == 1
    assert summary["watch"]["created"] == summary["tokens"]["created"] == 0
    assert document_key(DEVICE_A) in firestore.documents[WATCH_COLLECTION]

    firestore.fail_write_in = firestore.fail_verify_in = None
    assert main(["--apply"]) == 0
    recovered = reported(capsys)
    assert recovered["watch"]["matching"] == recovered["tokens"]["created"] == 1


def test_apply_reports_if_source_changed_during_migration(source, capsys, firestore):
    firestore.on_create = lambda: write_json(source / "watchlist.json", {DEVICE_A: {"ships": []}})

    assert main(["--apply"]) == 1
    summary = reported(capsys)
    assert summary["sourceChanged"] is True
    assert firestore.documents[WATCH_COLLECTION][document_key(DEVICE_A)]["ships"] == [SHIP]


def test_unknown_arguments_are_rejected_without_echoing_values(source, capsys, firestore):
    assert main([f"--apply={DEVICE_A}"]) == 2
    result = capsys.readouterr()
    assert DEVICE_A not in result.out + result.err
    assert firestore.create_count == 0


@pytest.mark.parametrize(
    "name, filename, empty, collection",
    [
        ("watch", "watchlist.json", {}, WATCH_COLLECTION),
        ("tokens", "tokens.json", [], PUSH_COLLECTION),
    ],
)
def test_rerun_detects_registrations_deleted_from_the_source(source, capsys, firestore, name, filename, empty, collection):
    assert main(["--apply"]) == 0
    reported(capsys)
    before = firestore.documents[collection].copy()
    write_json(source / filename, empty)

    assert main(["--apply"]) == 1
    check = reported(capsys)["verification"][name]
    assert check == {"remoteOnly": 1, "missing": 0, "different": 0, "readFailed": 0}
    assert firestore.documents[collection] == before
    assert firestore.create_count == 2


def test_apply_never_treats_an_incomplete_collection_read_as_a_match(source, capsys, firestore):
    firestore.fail_stream_in = WATCH_COLLECTION

    assert main(["--apply"]) == 1
    summary = reported(capsys)
    assert summary["watch"]["created"] == 1
    assert summary["verification"]["watch"] == {
        "remoteOnly": None, "missing": None, "different": None, "readFailed": 1,
    }
    assert summary["verification"]["tokens"]["readFailed"] == 0


def test_final_comparison_detects_a_document_changed_after_individual_readback(source, capsys, firestore):
    key = document_key(DEVICE_A)

    def change_watch_after_creating_push():
        if key in firestore.documents.get(PUSH_COLLECTION, {}):
            firestore.documents[WATCH_COLLECTION][key] = {"token": DEVICE_A, "ships": []}

    firestore.on_create = change_watch_after_creating_push
    assert main(["--apply"]) == 1
    summary = reported(capsys)
    assert summary["watch"]["created"] == 1
    assert summary["verification"]["watch"]["different"] == 1
    assert firestore.documents[WATCH_COLLECTION][key]["ships"] == []
