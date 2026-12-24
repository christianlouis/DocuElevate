"""The helpers of the restore drill: recovery point (#1663) and isolation of the manifests (#1664)."""

import importlib.util
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from app.config import settings

DRILL = Path(__file__).parent.parent / "examples" / "restore-drill"
TEST_NAMESPACE, PRODUCTION = "docuelevate-restore-test", "docuelevate-prod"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"drill_{name}", DRILL / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recovery_point = _load("recovery_point")
check_manifests = _load("check_manifests")


def _wal(number: int, time: str) -> str:
    return f"pg/wals/0000000A00000001/0000000A00000001{number:08X}.gz 100 {time}"


@pytest.fixture()
def evidence() -> dict[str, Any]:
    """A file upload from 03:00 to 04:00 and a base backup from 02:00 with WAL files until 03:05."""
    labels = {"velero.io/backup-name": "nightly"}
    return {
        "backup": {
            "metadata": {"name": "nightly"},
            "status": {
                "phase": "PartiallyFailed",
                "errors": 31,
                "expiration": (datetime.now(UTC) + timedelta(days=9)).isoformat(),
            },
        },
        "volume-backups": {
            "items": [
                {
                    "metadata": {"labels": labels},
                    "spec": {"pod": {"namespace": PRODUCTION}, "volume": "workdir"},
                    "status": {
                        "phase": "Completed",
                        "snapshotID": "abc",
                        "progress": {"bytesDone": 10, "totalBytes": 10},
                        "startTimestamp": "2026-12-22T03:00:00Z",
                        "completionTimestamp": "2026-12-22T04:00:00Z",
                    },
                },
                {
                    "metadata": {"labels": labels},
                    "spec": {"pod": {"namespace": "other"}, "volume": "workdir"},
                    "status": {"phase": "Failed"},
                },
            ]
        },
        "file-list": "drwxr-xr-x 0 2026-12-22 original/\n-rw-r--r-- 10 2026-12-22 original/1.pdf\n",
        "base-backups": {
            "items": [
                {
                    "spec": {"cluster": {"name": "pg"}},
                    "status": {
                        "phase": "completed",
                        "backupId": "20261222T020000",
                        "beginWal": "0000000A00000001000000FE",
                        "startedAt": "2026-12-22T02:00:00Z",
                        "stoppedAt": "2026-12-22T02:10:00Z",
                    },
                }
            ]
        },
        "cluster": {
            "metadata": {"name": "pg"},
            "status": {"firstRecoverabilityPoint": "2026-11-22T02:00:00Z"},
        },
        "storage-list": "\n".join(
            [
                "pg/base/20261222T020000/data.tar.gz 500 2026-12-22T02:10:00+00:00",
                _wal(0xFE, "2026-12-22T02:01:00+00:00"),
                _wal(0xFF, "2026-12-22T02:30:00+00:00"),
                "pg/wals/0000000B00000002/0000000B0000000200000000.gz 100 2026-12-22T03:05:00+00:00",
                "0 bytes in 1 s",
            ]
        ),
    }


@pytest.fixture()
def judge(evidence: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Callable[..., Any]:
    def run(*extra: str, documents: int = 5) -> tuple[int, dict[str, Any]]:
        arguments = ["--namespace", PRODUCTION, "--documents", str(documents), *extra]
        for name, value in evidence.items():
            path = tmp_path / name
            path.write_text(value if isinstance(value, str) else json.dumps(value), "utf-8")
            arguments += [f"--{name}", str(path)]
        code = recovery_point.main(arguments)
        return code, json.loads(capsys.readouterr().out)

    return run


@pytest.mark.unit
def test_matching_backups_are_usable_although_the_nightly_run_partly_failed(judge: Callable[..., Any]) -> None:
    code, record = judge()
    assert (code, record["usable"], record["problems"], record["notes"]) == (0, True, [], [])
    assert record["target"] == "2026-12-22T03:00:00+00:00"
    assert record["files"]["files_listed"] == 1
    assert record["files"]["backup_errors"] == 31
    # Three files, across the end of a log and a failover to a new timeline.
    assert record["database"]["wal_files"] == 3


@pytest.mark.unit
def test_a_later_target_is_usable_with_a_note(judge: Callable[..., Any]) -> None:
    code, record = judge("--target", "2026-12-22T03:04:00+00:00")
    assert code == 0
    assert "can lack their file" in record["notes"][0]


def _volume(evidence: dict[str, Any]) -> dict[str, Any]:
    return evidence["volume-backups"]["items"][0]["status"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda e: e["volume-backups"]["items"].pop(0), "was not saved in nightly: no entry"),
        (lambda e: _volume(e).update(phase="Failed"), "was not saved in nightly: Failed"),
        (lambda e: _volume(e).pop("snapshotID"), "was not saved"),
        (lambda e: _volume(e)["progress"].update(bytesDone=4), "empty or incomplete"),
        (lambda e: e["backup"]["status"].update(expiration="2026-12-22T05:00:00Z"), "expired"),
        (
            lambda e: e.update({"file-list": "drwxr-xr-x 0 2026-12-22 original/\n"}),
            "file list of the snapshot is empty",
        ),
        (lambda e: e["base-backups"]["items"][0]["status"].update(phase="failed"), "no finished base backup"),
        (lambda e: e["base-backups"]["items"][0]["status"].update(stoppedAt="2026-12-22T03:30:00Z"), "older than"),
        (lambda e: e["cluster"]["status"].update(firstRecoverabilityPoint="2026-12-22T03:01:00Z"), "retention"),
        (lambda e: e.update({"storage-list": e["storage-list"].replace("/base/", "/old/")}), "not in the storage"),
        (lambda e: e.update({"storage-list": e["storage-list"].replace("000000FF.gz", "000000FF.partial 1")}), "1 WAL"),
        (lambda e: e.update({"storage-list": e["storage-list"].replace("T03:05", "T02:55")}), "cannot be reached"),
    ],
)
def test_missing_expired_or_unproven_parts_are_rejected(
    evidence: dict[str, Any], judge: Callable[..., Any], change: Callable[[dict[str, Any]], Any], reason: str
) -> None:
    change(evidence)
    code, record = judge()
    assert (code, record["usable"]) == (1, False)
    assert any(reason in problem for problem in record["problems"]), record["problems"]


@pytest.mark.unit
def test_the_independent_count_is_required(judge: Callable[..., Any]) -> None:
    assert judge(documents=0)[0] == 1


def _pod(**spec: Any) -> dict[str, Any]:
    return {
        "kind": "Pod",
        "metadata": {"name": "p", "namespace": TEST_NAMESPACE},
        "spec": {"automountServiceAccountToken": False, "containers": [{"name": "c"}], **spec},
    }


def _claim(**spec: Any) -> dict[str, Any]:
    return {"kind": "PersistentVolumeClaim", "metadata": {"name": "new", "namespace": TEST_NAMESPACE}, "spec": spec}


def _restore(**spec: Any) -> dict[str, Any]:
    default = {
        "includedNamespaces": [PRODUCTION],
        "namespaceMapping": {PRODUCTION: TEST_NAMESPACE},
        "includedResources": ["secrets"],
        "includeClusterResources": False,
        "existingResourcePolicy": "none",
    }
    return {"kind": "Restore", "metadata": {"name": "r", "namespace": "velero"}, "spec": {**default, **spec}}


CLAIM_VOLUME = {"volumes": [{"name": "d", "persistentVolumeClaim": {"claimName": "new"}}]}


@pytest.mark.unit
def test_the_shipped_manifests_stay_inside_the_test_namespace(capsys: pytest.CaptureFixture[str]) -> None:
    files = [str(path) for path in sorted(DRILL.glob("*.yaml"))]
    assert files
    assert check_manifests.main([TEST_NAMESPACE, PRODUCTION, *files]) == 0, capsys.readouterr().out


@pytest.mark.unit
def test_the_secret_restore_and_a_fresh_claim_are_accepted() -> None:
    documents = [_restore(), _claim(storageClassName="local"), _pod(**CLAIM_VOLUME)]
    assert check_manifests.check(documents, TEST_NAMESPACE, PRODUCTION) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "document",
    [
        {"kind": "Namespace", "metadata": {"name": PRODUCTION}},
        {"kind": "Service", "metadata": {"name": "s", "namespace": PRODUCTION}},
        {"kind": "Service", "metadata": {"name": "s"}},
        {"kind": "Deployment", "metadata": {"name": "d", "namespace": TEST_NAMESPACE}},
        {"kind": "ClusterRoleBinding", "metadata": {"name": "b"}},
        _pod(**CLAIM_VOLUME),
        _pod(volumes=[{"name": "d", "hostPath": {"path": "/"}}]),
        _pod(volumes=[{"name": "d", "nfs": {"server": "nas", "path": "/"}}]),
        _pod(hostNetwork=True),
        _pod(automountServiceAccountToken=True),
        _pod(containers=[{"name": "c", "securityContext": {"privileged": True}}]),
        _claim(volumeName="pvc-of-production"),
        _claim(dataSource={"kind": "PersistentVolumeClaim", "name": "workdir"}),
        _restore(namespaceMapping={}),
        _restore(includedResources=["secrets", "persistentvolumeclaims"]),
        _restore(includeClusterResources=None),
        _restore(existingResourcePolicy="update"),
    ],
)
def test_everything_that_reaches_outside_is_refused(document: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(document), "utf-8")
    assert check_manifests.main([TEST_NAMESPACE, PRODUCTION, str(path)]) == 1


@pytest.mark.unit
def test_production_as_target_and_empty_files_are_refused(tmp_path: Path) -> None:
    empty = tmp_path / "empty.yaml"
    empty.write_text("---\n", "utf-8")
    assert check_manifests.main([TEST_NAMESPACE, PRODUCTION, str(empty)]) == 1
    assert check_manifests.check([_pod()], PRODUCTION, PRODUCTION)


@pytest.fixture()
def vectors(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """The rebuild script on two documents, with a stand-in for Qdrant."""
    from app.models import FileRecord

    for number, summary in ((1, "a bill"), (2, "a letter")):
        db_session.add(
            FileRecord(
                owner_id="u",
                filehash=str(number),
                local_filename="x",
                file_size=1,
                ocr_text=f"text {number}",
                ai_metadata=json.dumps({"summary": summary}),
            )
        )
    db_session.commit()
    script = _load("rebuild_vector_index")
    logging.disable(logging.NOTSET)
    monkeypatch.setattr(script, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(script.settings, "database_url", "postgresql://u@drill-db:5432/d")
    monkeypatch.setattr(script.settings, "vector_index_url", "http://drill-qdrant:6333")
    monkeypatch.setattr(script.settings, "embedding_provider", "local")

    def run(answers: dict[str, int]) -> int:
        class Index:
            stored: list[int] = []

            def index_document(self, record: Any) -> int:
                self.stored = [*self.stored, record.id]
                return 1

            def search(self, question: str, *, limit: int, owner_id: str) -> list[dict[str, Any]]:
                assert owner_id == "u"
                return [{"payload": {"document_id": answers[question]}}]

            def status(self) -> dict[str, int]:
                return {"points_count": len(self.stored)}

        monkeypatch.setattr(script, "QdrantVectorIndex", Index)
        return script.main()

    return run


@pytest.mark.unit
def test_search_by_meaning_must_find_the_right_documents(
    vectors: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    assert vectors({"a bill": 1, "a letter": 2}) == 0
    output = capsys.readouterr().out
    assert "found by meaning: 2 of 2" in output and "USD" in output
    assert "a bill" not in output
    assert vectors({"a bill": 1, "a letter": 1}) == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("database_url", "postgresql://u@production:5432/d"),
        ("vector_index_url", "http://docuelevate-qdrant:6333"),
        ("embedding_provider", "api"),
    ],
)
def test_vectors_are_only_rebuilt_in_the_copy_and_without_a_service(
    vectors: Callable[..., int], monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setattr(settings, name, value)
    with pytest.raises(SystemExit):
        vectors({})
