"""Tests for the per-account AI switch (app.utils.ai_consent)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.models import FileRecord, UserProfile
from app.utils import ai_consent
from app.utils.ai_consent import (
    AIProcessingDisabledError,
    ai_blocked,
    ai_blocked_scope,
    ai_enabled_file_condition,
    ai_enabled_for_file,
    ai_enabled_for_owner,
    blocked_for_task,
    ensure_ai_allowed,
)


@pytest.fixture
def owners(db_session):
    """Three accounts: AI off, AI on, and no choice (follows the default)."""
    db_session.add_all(
        [
            UserProfile(user_id="off@example.com", ai_processing_enabled=False),
            UserProfile(user_id="on@example.com", ai_processing_enabled=True),
            UserProfile(user_id="default@example.com"),
        ]
    )
    files = [
        FileRecord(filehash="a", local_filename="/tmp/a.pdf", file_size=1, owner_id="off@example.com", ocr_text="x"),
        FileRecord(filehash="b", local_filename="/tmp/b.pdf", file_size=1, owner_id="on@example.com", ocr_text="x"),
        FileRecord(
            filehash="c", local_filename="/tmp/c.pdf", file_size=1, owner_id="default@example.com", ocr_text="x"
        ),
        FileRecord(filehash="d", local_filename="/tmp/d.pdf", file_size=1, owner_id=None, ocr_text="x"),
        FileRecord(
            filehash="e", local_filename="/tmp/e.pdf", file_size=1, owner_id="no-profile@example.com", ocr_text="x"
        ),
    ]
    db_session.add_all(files)
    db_session.commit()
    return {f.filehash: f.id for f in files}


@pytest.mark.unit
class TestOwnerLookup:
    def test_explicit_choices_win(self, db_session, owners):
        assert ai_enabled_for_owner("off@example.com", db=db_session) is False
        assert ai_enabled_for_owner("on@example.com", db=db_session) is True

    def test_no_choice_follows_default(self, db_session, owners):
        with patch.object(ai_consent.settings, "ai_processing_default_enabled", True):
            assert ai_enabled_for_owner("default@example.com", db=db_session) is True
            assert ai_enabled_for_owner("no-profile@example.com", db=db_session) is True
            assert ai_enabled_for_owner(None, db=db_session) is True
        with patch.object(ai_consent.settings, "ai_processing_default_enabled", False):
            assert ai_enabled_for_owner("default@example.com", db=db_session) is False
            assert ai_enabled_for_owner(None, db=db_session) is False
            assert ai_enabled_for_owner("on@example.com", db=db_session) is True

    def test_lookup_error_fails_closed(self):
        broken = MagicMock()
        broken.query.side_effect = RuntimeError("db down")
        assert ai_enabled_for_owner("someone", db=broken) is False
        assert ai_enabled_for_file(1, db=broken) is False

    def test_file_lookup(self, db_session, owners):
        assert ai_enabled_for_file(owners["a"], db=db_session) is False
        assert ai_enabled_for_file(owners["b"], db=db_session) is True

    @pytest.mark.parametrize("default", [True, False])
    def test_file_condition_matches_lookup(self, db_session, owners, default):
        with patch.object(ai_consent.settings, "ai_processing_default_enabled", default):
            allowed = {row[0] for row in db_session.query(FileRecord.id).filter(ai_enabled_file_condition(db_session))}
            expected = {fid for fid in owners.values() if ai_enabled_for_file(fid, db=db_session)}
        assert allowed == expected
        assert owners["a"] not in allowed
        assert owners["b"] in allowed


@pytest.mark.unit
class TestScope:
    def test_scope_blocks_and_resets(self):
        assert not ai_blocked()
        ensure_ai_allowed()
        with ai_blocked_scope():
            assert ai_blocked()
            with pytest.raises(AIProcessingDisabledError):
                ensure_ai_allowed("test")
        assert not ai_blocked()
        ensure_ai_allowed()

    def test_ai_provider_refuses_inside_scope(self):
        from app.utils.ai_provider import OpenAIProvider

        with patch("openai.OpenAI") as client_cls:
            provider = OpenAIProvider(api_key="sk-test")
        with ai_blocked_scope(), pytest.raises(AIProcessingDisabledError):
            provider.chat_completion([{"role": "user", "content": "secret page text"}], model="m")
        client_cls.return_value.chat.completions.create.assert_not_called()

    def test_embeddings_refused_inside_scope(self):
        from app.utils.similarity import generate_embeddings

        with ai_blocked_scope(), patch("app.utils.similarity._get_embedding_client") as client:
            with pytest.raises(AIProcessingDisabledError):
                generate_embeddings(["secret"])
            client.assert_not_called()

    def test_cloud_ocr_dropped_and_merge_without_ai(self):
        from app.utils.ocr_provider import OCRResult, get_ocr_providers, merge_ocr_results

        with patch("app.utils.ocr_provider.settings") as s:
            s.ocr_providers = "azure,tesseract"
            s.ocr_merge_strategy = "ai_merge"
            with ai_blocked_scope():
                names = [p.name for p in get_ocr_providers()]
                results = [OCRResult(provider="a", text="short"), OCRResult(provider="b", text="the longer text")]
                with patch("app.utils.ai_provider.get_ai_provider") as get_provider:
                    text, _, _ = merge_ocr_results(results, "f.pdf")
                    get_provider.assert_not_called()
        assert names == ["tesseract"]
        assert text == "the longer text"

    def test_text_quality_skips_ai(self):
        from app.utils.text_quality import TextSource, check_text_quality

        with ai_blocked_scope(), patch("app.utils.text_quality.get_ai_provider") as get_provider:
            result = check_text_quality("some ocr text", TextSource.OCR_PREVIOUS)
        get_provider.assert_not_called()
        assert result.is_good_quality


def _task(fn):
    task = MagicMock()
    task.run = fn
    task.name = "t"
    return task


@pytest.mark.unit
class TestCeleryGuard:
    def test_reads_positional_and_keyword_arguments(self, db_session, owners):
        def run(filename, cleaned_text, file_id=None):
            return None

        with patch("app.database.SessionLocal", return_value=_session_ctx(db_session)):
            assert blocked_for_task(_task(run), ("f", "t", owners["a"]), {}) is True
        with patch("app.database.SessionLocal", return_value=_session_ctx(db_session)):
            assert blocked_for_task(_task(run), ("f", "t"), {"file_id": owners["b"]}) is False

    def test_owner_id_argument(self, db_session, owners):
        def run(after_id=0, owner_id=None):
            return None

        with patch("app.database.SessionLocal", return_value=_session_ctx(db_session)):
            assert blocked_for_task(_task(run), (), {"owner_id": "off@example.com"}) is True

    def test_task_without_file_or_owner_is_not_blocked(self):
        def run(job_id):
            return None

        assert blocked_for_task(_task(run), ("x",), {}) is False

    def test_prerun_and_postrun_set_and_reset(self):
        task = _task(lambda file_id: None)
        with (
            patch.object(ai_consent, "task_owner", return_value=(True, "off@example.com")),
            patch.object(ai_consent, "ai_enabled_for_owner", return_value=False),
        ):
            ai_consent._on_task_prerun(task_id="t1", task=task, args=(5,), kwargs={})
        assert ai_blocked()
        ai_consent._on_task_postrun(task_id="t1")
        assert not ai_blocked()

    def test_prerun_fails_closed(self):
        task = _task(lambda file_id: None)
        with patch.object(ai_consent, "task_owner", side_effect=RuntimeError("boom")):
            ai_consent._on_task_prerun(task_id="t2", task=task, args=(5,), kwargs={})
        assert ai_blocked()
        ai_consent._on_task_postrun(task_id="t2")
        assert not ai_blocked()

    def test_guard_is_installed_on_the_app(self):
        from celery.signals import task_prerun

        import app.celery_app  # noqa: F401

        assert any("docuelevate_ai_guard_prerun" in str(key) for key, *_ in task_prerun.receivers)


class _session_ctx:
    """Make a test session usable as ``with SessionLocal() as db``."""

    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *exc):
        return False


@pytest.mark.unit
class TestSplitDryRun:
    def test_ai_skipped_for_owner_with_ai_off(self, tmp_path):
        from app.tasks import document_split

        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        record = FileRecord(id=7, filehash="h", file_size=1, processed_file_path=str(tmp_path / "x.pdf"))
        pages = ["Seite 1 Brief A\nSehr geehrte Damen", "Seite 1 Brief B\nSehr geehrte Damen"]
        proposal = MagicMock(is_split=True, needs_review=False, parts=[])
        with (
            patch.object(document_split, "extract_page_texts", return_value=pages),
            patch.object(document_split, "propose_split", return_value=proposal),
            patch.object(document_split, "_rule_values", return_value={"status": "proposed"}),
            patch.object(document_split, "ai_split") as ai_split,
        ):
            values = document_split.analyse_file(record, use_ai=True, owner_allows_ai=False)
        ai_split.assert_not_called()
        assert values["detail"] == "ai_disabled_for_account"


@pytest.mark.unit
class TestMetadataTask:
    def test_metadata_skipped_without_ai_call(self):
        from app.tasks import extract_metadata_with_gpt as mod

        with (
            patch.object(mod, "ai_enabled_for_file", return_value=False),
            patch.object(mod, "get_ai_provider") as get_provider,
            patch.object(mod, "embed_metadata_into_pdf") as embed,
            patch.object(mod, "log_task_progress"),
        ):
            result = mod.extract_metadata_with_gpt.run("f.pdf", "secret text", 3)
        get_provider.assert_not_called()
        embed.delay.assert_called_once_with("f.pdf", "secret text", {}, 3)
        assert result["skipped"] is True


@pytest.mark.unit
class TestProfileAndAdminApi:
    @pytest.mark.asyncio
    async def test_user_turns_ai_off_and_on(self, db_session):
        from app.api.profile import ProfileUpdateRequest, get_profile, update_profile

        req = MagicMock()
        req.session = {"user": {"preferred_username": "erin", "email": "erin@example.com"}}
        result = await get_profile(req, db_session)
        assert result.ai_processing_enabled is True
        assert result.ai_processing_choice is None

        result = await update_profile(ProfileUpdateRequest(ai_processing_enabled=False), req, MagicMock(), db_session)
        assert result.ai_processing_enabled is False
        assert ai_enabled_for_owner("erin", db=db_session) is False

        # Saving other fields leaves the choice alone.
        result = await update_profile(ProfileUpdateRequest(display_name="Erin"), req, MagicMock(), db_session)
        assert result.ai_processing_choice is False

        result = await update_profile(ProfileUpdateRequest(ai_processing_enabled=True), req, MagicMock(), db_session)
        assert result.ai_processing_enabled is True

    def test_admin_upsert_keeps_choice_unless_sent(self, db_session):
        from app.api.admin_users import UserProfileUpsert, upsert_user_profile

        db_session.add(UserProfile(user_id="frank", ai_processing_enabled=False))
        db_session.commit()
        upsert_user_profile("frank", UserProfileUpsert(display_name="Frank"), db_session, None)
        assert ai_enabled_for_owner("frank", db=db_session) is False
        result = upsert_user_profile("frank", UserProfileUpsert(ai_processing_enabled=True), db_session, None)
        assert result["ai_processing_enabled"] is True

    def test_request_guard(self, db_session):
        from fastapi import HTTPException

        from app.utils.ai_consent import require_ai_for_request

        db_session.add(UserProfile(user_id="gina", ai_processing_enabled=False))
        db_session.commit()
        req = MagicMock()
        req.session = {"user": {"sub": "gina"}}
        req.state = MagicMock(spec=[])
        with patch("app.utils.user_scope.get_current_owner_id", return_value="gina"):
            with pytest.raises(HTTPException) as exc:
                require_ai_for_request(req, db_session)
        assert exc.value.status_code == 403
        with patch("app.utils.user_scope.get_current_owner_id", return_value="other"):
            require_ai_for_request(req, db_session)

    def test_knowledge_results_drop_owners_with_ai_off(self, db_session, owners):
        from app.api.knowledge import _results_allowing_ai

        results = [{"document_id": owners["a"]}, {"document_id": owners["b"]}, {"document_id": None}]
        kept = _results_allowing_ai(db_session, results)
        assert [r["document_id"] for r in kept] == [owners["b"]]
