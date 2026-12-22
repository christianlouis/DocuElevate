"""Tests for the per-source AI switch (``"ai_processing": false`` on a source integration)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from app.models import FileRecord, UserIntegration, UserProfile
from app.utils import ai_consent
from app.utils.ai_consent import (
    ai_enabled_file_condition,
    ai_enabled_for_file,
    blocked_for_task,
    source_allows_ai,
    sources_without_ai,
)


def _source(owner: str, name: str, config: dict | str | None) -> UserIntegration:
    raw = config if isinstance(config, str) or config is None else json.dumps(config)
    return UserIntegration(owner_id=owner, direction="SOURCE", integration_type="IMAP", name=name, config=raw)


@pytest.fixture
def setup(db_session):
    """One account with AI on, a scanner source with AI off and a normal source."""
    db_session.add(UserProfile(user_id="christian@example.com", ai_processing_enabled=True))
    scanner = _source("christian@example.com", "Family scanner", {"host": "imap.example.com", "ai_processing": False})
    normal = _source("christian@example.com", "Work mail", {"host": "imap.example.com"})
    explicit_on = _source("christian@example.com", "Other", {"ai_processing": True})
    db_session.add_all([scanner, normal, explicit_on])
    db_session.commit()
    files = {
        "scanner": FileRecord(
            filehash="s",
            local_filename="/tmp/s.pdf",
            file_size=1,
            owner_id="christian@example.com",
            source_integration_id=scanner.id,
            ocr_text="x",
        ),
        "normal": FileRecord(
            filehash="n",
            local_filename="/tmp/n.pdf",
            file_size=1,
            owner_id="christian@example.com",
            source_integration_id=normal.id,
            ocr_text="x",
        ),
        "upload": FileRecord(
            filehash="u", local_filename="/tmp/u.pdf", file_size=1, owner_id="christian@example.com", ocr_text="x"
        ),
    }
    db_session.add_all(files.values())
    db_session.commit()
    return {
        "scanner": scanner.id,
        "normal": normal.id,
        "explicit_on": explicit_on.id,
        **{f"file_{k}": v.id for k, v in files.items()},
    }


class _session_ctx:
    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *exc):
        return False


def _task(run):
    task = MagicMock()
    task.run = run
    task.name = "test.task"
    return task


@pytest.mark.unit
class TestSourceLookup:
    def test_source_switch(self, db_session, setup):
        assert source_allows_ai(setup["scanner"], db=db_session) is False
        assert source_allows_ai(setup["normal"], db=db_session) is True
        assert source_allows_ai(setup["explicit_on"], db=db_session) is True
        assert source_allows_ai(None, db=db_session) is True
        assert source_allows_ai(999999, db=db_session) is True

    def test_broken_config_fails_closed(self, db_session):
        broken = _source("x@example.com", "Broken", "{not json")
        db_session.add(broken)
        db_session.commit()
        assert source_allows_ai(broken.id, db=db_session) is False
        assert broken.id in sources_without_ai(db_session)

    def test_lookup_error_fails_closed(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db down")
        assert source_allows_ai(1, db=db) is False

    def test_file_follows_source_even_if_owner_allows(self, db_session, setup):
        assert ai_enabled_for_file(setup["file_scanner"], db=db_session) is False
        assert ai_enabled_for_file(setup["file_normal"], db=db_session) is True
        assert ai_enabled_for_file(setup["file_upload"], db=db_session) is True

    def test_condition_matches_lookup(self, db_session, setup):
        allowed = {row[0] for row in db_session.query(FileRecord.id).filter(ai_enabled_file_condition(db_session))}
        assert allowed == {setup["file_normal"], setup["file_upload"]}

    def test_condition_fails_closed(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db down")
        assert str(ai_enabled_file_condition(db)) == "false"


@pytest.mark.unit
class TestGuard:
    def test_source_argument_blocks(self, db_session, setup):
        def run(path, owner_id=None, source_integration_id=None):
            return None

        with patch("app.database.SessionLocal", return_value=_session_ctx(db_session)):
            assert (
                blocked_for_task(
                    _task(run), ("p",), {"owner_id": "christian@example.com", "source_integration_id": setup["scanner"]}
                )
                is True
            )
            assert (
                blocked_for_task(
                    _task(run), ("p",), {"owner_id": "christian@example.com", "source_integration_id": setup["normal"]}
                )
                is False
            )

    def test_file_argument_uses_file_source(self, db_session, setup):
        def run(file_id):
            return None

        with patch("app.database.SessionLocal", return_value=_session_ctx(db_session)):
            assert blocked_for_task(_task(run), (setup["file_scanner"],), {}) is True
            assert blocked_for_task(_task(run), (setup["file_normal"],), {}) is False

    def test_prerun_blocks_for_source(self):
        task = _task(lambda path, source_integration_id=None: None)
        with (
            patch.object(ai_consent, "task_owner", return_value=(False, None)),
            patch.object(ai_consent, "source_decision", return_value=False),
        ):
            ai_consent._on_task_prerun(task_id="src1", task=task, args=("p",), kwargs={"source_integration_id": 3})
        assert ai_consent.ai_blocked()
        ai_consent._on_task_postrun(task_id="src1")
        assert not ai_consent.ai_blocked()


@pytest.mark.unit
class TestSplitUsesSource:
    def test_analyse_file_checks_source(self, tmp_path):
        from app.tasks import document_split

        record = FileRecord(id=9, filehash="h", file_size=1, owner_id="o", source_integration_id=4, tribe_id="t1")
        with (
            patch.object(document_split, "source_pdf_path", return_value=str(tmp_path / "x.pdf")),
            patch.object(document_split, "ai_allowed_for", return_value=False) as check,
            patch.object(document_split, "analyse_pdf", return_value={"status": "single"}) as analyse,
        ):
            document_split.analyse_file(record)
        check.assert_called_once_with("o", 4, "t1")
        assert analyse.call_args.kwargs["owner_allows_ai"] is False


@pytest.mark.unit
class TestIntegrationApiValidation:
    def test_rejects_non_boolean(self):
        from fastapi import HTTPException

        from app.api.integrations import _validate_ai_processing_config

        _validate_ai_processing_config({"ai_processing": False})
        _validate_ai_processing_config({"host": "x"})
        _validate_ai_processing_config(None)
        with pytest.raises(HTTPException):
            _validate_ai_processing_config({"ai_processing": "no"})

    def test_training_switch_must_be_boolean(self):
        from fastapi import HTTPException

        from app.api.integrations import _validate_ai_processing_config

        _validate_ai_processing_config({"ai_training": False})
        with pytest.raises(HTTPException, match="ai_training must be boolean"):
            _validate_ai_processing_config({"ai_training": "no"})
