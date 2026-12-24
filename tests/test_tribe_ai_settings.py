"""Tests for Tribe-level AI settings and Tribe sources (#1431)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models import FileRecord, Tenant, Tribe, TribeMembership, TribeSettings, UserIntegration, UserProfile
from app.utils import ai_consent
from app.utils.ai_consent import (
    ai_enabled_file_condition,
    ai_enabled_for_file,
    ai_enabled_for_owner,
    source_decision,
    tribe_ai_default,
)


@pytest.fixture
def family(db_session):
    """Two Tribes: the Krakau family (Christian admin, Julia member) and an unrelated Tribe."""
    db_session.add(Tenant(id="default", name="Default"))
    db_session.add_all(
        [Tribe(id="fam", tenant_id="default", name="Family"), Tribe(id="other", tenant_id="default", name="Other")]
    )
    db_session.add_all(
        [
            TribeMembership(tenant_id="default", tribe_id="fam", user_id="christian", role="admin"),
            TribeMembership(tenant_id="default", tribe_id="fam", user_id="julia", role="member"),
            TribeMembership(tenant_id="default", tribe_id="other", user_id="stranger", role="admin"),
        ]
    )
    scanner = UserIntegration(
        owner_id="christian",
        direction="SOURCE",
        integration_type="IMAP",
        name="Family scanner",
        config=json.dumps({"scope": "tribe", "tribe_id": "fam"}),
    )
    own = UserIntegration(
        owner_id="christian", direction="SOURCE", integration_type="IMAP", name="Work", config=json.dumps({})
    )
    db_session.add_all([scanner, own])
    db_session.commit()
    files = {
        "scan": FileRecord(
            filehash="s",
            local_filename="/tmp/s.pdf",
            file_size=1,
            owner_id="christian",
            source_integration_id=scanner.id,
        ),
        "own": FileRecord(
            filehash="o", local_filename="/tmp/o.pdf", file_size=1, owner_id="christian", source_integration_id=own.id
        ),
        "julia": FileRecord(filehash="j", local_filename="/tmp/j.pdf", file_size=1, owner_id="julia", tribe_id="fam"),
        "stranger": FileRecord(
            filehash="x", local_filename="/tmp/x.pdf", file_size=1, owner_id="stranger", tribe_id="other"
        ),
    }
    db_session.add_all(files.values())
    db_session.commit()
    return {"scanner": scanner.id, "own": own.id, **{k: v.id for k, v in files.items()}}


def _set(db, tribe_id, **values):
    row = db.get(TribeSettings, tribe_id) or TribeSettings(tribe_id=tribe_id)
    for key, value in values.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()


def _allowed_by_condition(db):
    return {row[0] for row in db.query(FileRecord.id).filter(ai_enabled_file_condition(db))}


def _allowed_by_lookup(db, ids):
    return {fid for fid in ids if ai_enabled_for_file(fid, db=db)}


@pytest.mark.unit
class TestOptOutDefaults:
    def test_everything_on_without_any_choice(self, db_session, family):
        ids = [family[k] for k in ("scan", "own", "julia", "stranger")]
        assert _allowed_by_lookup(db_session, ids) == set(ids)
        assert _allowed_by_condition(db_session) == set(ids)

    def test_tribe_default_off_applies_to_members_without_choice(self, db_session, family):
        _set(db_session, "fam", ai_default_enabled=False)
        assert tribe_ai_default("fam", db=db_session) is False
        assert ai_enabled_for_owner("julia", db=db_session, tribe_id="fam") is False
        assert ai_enabled_for_file(family["julia"], db=db_session) is False
        # Another Tribe is not affected (hard separation).
        assert ai_enabled_for_file(family["stranger"], db=db_session) is True

    def test_own_choice_beats_tribe_default(self, db_session, family):
        _set(db_session, "fam", ai_default_enabled=False)
        db_session.add(UserProfile(user_id="julia", ai_processing_enabled=True))
        db_session.commit()
        assert ai_enabled_for_file(family["julia"], db=db_session) is True


@pytest.mark.unit
class TestTribeSources:
    def test_default_on_waits_for_the_recipient_once_somebody_objected(self, db_session, family):
        assert source_decision(family["scanner"], db=db_session) is True
        db_session.add(UserProfile(user_id="julia", ai_processing_enabled=False))
        db_session.commit()
        assert source_decision(family["scanner"], db=db_session) is False
        assert ai_enabled_for_file(family["scan"], db=db_session) is False

    def test_all_consent_needs_a_known_recipient(self, db_session, family):
        _set(db_session, "fam", tribe_source_ai_policy="all_consent")
        assert ai_enabled_for_file(family["scan"], db=db_session) is False
        # Christian's own source is not a Tribe source and follows his own choice.
        assert ai_enabled_for_file(family["own"], db=db_session) is True

    def test_source_switch_beats_tribe_policy(self, db_session, family):
        source = db_session.get(UserIntegration, family["scanner"])
        source.config = json.dumps({"scope": "tribe", "tribe_id": "fam", "ai_processing": False})
        db_session.commit()
        assert source_decision(family["scanner"], db=db_session) is False

    @pytest.mark.parametrize("policy", ["default_on", "all_consent"])
    @pytest.mark.parametrize("julia", [None, True, False])
    @pytest.mark.parametrize("tribe_default", [None, True, False])
    def test_condition_matches_lookup(self, db_session, family, policy, julia, tribe_default):
        _set(db_session, "fam", tribe_source_ai_policy=policy, ai_default_enabled=tribe_default)
        if julia is not None:
            db_session.add(UserProfile(user_id="julia", ai_processing_enabled=julia))
            db_session.commit()
        ids = [family[k] for k in ("scan", "own", "julia", "stranger")]
        assert _allowed_by_condition(db_session) == _allowed_by_lookup(db_session, ids)

    def test_condition_matches_lookup_with_instance_default_off(self, db_session, family):
        _set(db_session, "fam", ai_default_enabled=True)
        with patch.object(ai_consent.settings, "ai_processing_default_enabled", False):
            ids = [family[k] for k in ("scan", "own", "julia", "stranger")]
            assert _allowed_by_condition(db_session) == _allowed_by_lookup(db_session, ids)
            assert ai_enabled_for_file(family["stranger"], db=db_session) is False
            assert ai_enabled_for_file(family["julia"], db=db_session) is True


@pytest.mark.unit
class TestSourceValidation:
    def test_only_tribe_admin_can_bind_a_source(self, db_session, family):
        from app.api.integrations import _validate_ai_processing_config

        _validate_ai_processing_config({"scope": "tribe", "tribe_id": "fam"}, db_session, "christian")
        with pytest.raises(HTTPException) as exc:
            _validate_ai_processing_config({"scope": "tribe", "tribe_id": "fam"}, db_session, "julia")
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException):
            _validate_ai_processing_config({"scope": "tribe", "tribe_id": "other"}, db_session, "christian")
        with pytest.raises(HTTPException):
            _validate_ai_processing_config({"scope": "tribe"}, db_session, "christian")
        with pytest.raises(HTTPException):
            _validate_ai_processing_config({"scope": "everyone"}, db_session, "christian")
        with pytest.raises(HTTPException):
            _validate_ai_processing_config({"scope": "user", "tribe_id": "fam"}, db_session, "christian")


def _request(user: str) -> MagicMock:
    request = MagicMock()
    request.session = {"user": {"sub": user}}
    request.state = MagicMock(api_token_user=None)
    return request


@pytest.mark.unit
class TestTribeSettingsApi:
    def test_admin_sets_and_member_reads(self, db_session, family):
        from app.api.tribes import TribeAISettingsUpdate, get_tribe_ai_settings, update_tribe_ai_settings

        with patch("app.api.tribes.get_current_owner_id", side_effect=lambda r: r.session["user"]["sub"]):
            result = update_tribe_ai_settings(
                _request("christian"),
                "fam",
                TribeAISettingsUpdate(ai_default_enabled=False, tribe_source_ai_policy="all_consent"),
                db_session,
            )
            assert result["ai_default_effective"] is False
            assert result["tribe_source_ai_policy"] == "all_consent"
            seen = get_tribe_ai_settings(_request("julia"), "fam", db_session)
            assert seen["ai_default_enabled"] is False

            with pytest.raises(HTTPException) as exc:
                update_tribe_ai_settings(
                    _request("julia"), "fam", TribeAISettingsUpdate(ai_default_enabled=True), db_session
                )
            assert exc.value.status_code == 403
            # Other Tribes can neither read nor change it.
            with pytest.raises(HTTPException) as exc:
                get_tribe_ai_settings(_request("stranger"), "fam", db_session)
            assert exc.value.status_code == 404

    def test_partial_update_keeps_other_field(self, db_session, family):
        from app.api.tribes import TribeAISettingsUpdate, update_tribe_ai_settings

        with patch("app.api.tribes.get_current_owner_id", side_effect=lambda r: r.session["user"]["sub"]):
            update_tribe_ai_settings(
                _request("christian"), "fam", TribeAISettingsUpdate(tribe_source_ai_policy="all_consent"), db_session
            )
            result = update_tribe_ai_settings(
                _request("christian"), "fam", TribeAISettingsUpdate(ai_default_enabled=False), db_session
            )
        assert result["tribe_source_ai_policy"] == "all_consent"
        assert result["ai_default_enabled"] is False


JULIA_LETTER = (
    "Muster Versicherung\n\nJulia Muster\nWeg 1\n12345 Stadt\n\nSehr geehrte Frau Muster, Ihr Beitrag steigt."
)
EMMA_LETTER = "Schule am Park\n\nEmma Muster\nWeg 1\n12345 Stadt\n\nLiebe Emma, der Ausflug ist am Montag."
OPEN_LETTER = "An alle Haushalte. Am Montag wird das Wasser abgestellt."


@pytest.fixture
def intake(db_session, family):
    """Three waiting letters of the family scanner: for Julia, for Emma and for nobody in particular."""
    db_session.add(TribeMembership(tenant_id="default", tribe_id="fam", user_id="emma", role="member"))
    db_session.add_all(
        [
            UserProfile(user_id="julia", display_name="Julia Muster"),
            UserProfile(user_id="emma", display_name="Emma Muster"),
        ]
    )
    records = {
        key: FileRecord(
            filehash=key,
            local_filename=f"/tmp/{key}.pdf",
            file_size=1,
            owner_id="christian",
            tribe_id="fam",
            source_integration_id=family["scanner"],
            tribe_intake=True,
            assignment_pending=True,
            is_private=True,
        )
        for key in ("to_julia", "to_emma", "to_nobody")
    }
    db_session.add_all(records.values())
    db_session.commit()
    return {key: record.id for key, record in records.items()}


def _objects(db, user_id):
    db.query(UserProfile).filter(UserProfile.user_id == user_id).update({UserProfile.ai_processing_enabled: False})
    db.commit()


def _check_all(db, intake):
    from app.utils.intake_people import check_people

    for key, text in (("to_julia", JULIA_LETTER), ("to_emma", EMMA_LETTER), ("to_nobody", OPEN_LETTER)):
        assert check_people(db, intake[key], [text]) is True
    db.commit()


def _allowed(db, intake):
    """Which letters may go to AI; the lookup and the SQL condition must agree."""
    by_lookup = _allowed_by_lookup(db, intake.values())
    assert _allowed_by_condition(db) & set(intake.values()) == by_lookup
    return {key for key, file_id in intake.items() if file_id in by_lookup}


@pytest.mark.unit
class TestRecipientsDecide:
    def test_nobody_objected_needs_no_check(self, db_session, intake):
        assert _allowed(db_session, intake) == {"to_julia", "to_emma", "to_nobody"}

    def test_before_the_check_an_objection_blocks_every_letter(self, db_session, intake):
        _objects(db_session, "julia")
        assert _allowed(db_session, intake) == set()

    def test_default_on_keeps_only_the_objecting_persons_letters_away(self, db_session, intake):
        _objects(db_session, "julia")
        _check_all(db_session, intake)
        assert _allowed(db_session, intake) == {"to_emma", "to_nobody"}

    def test_all_consent_keeps_unclear_letters_away(self, db_session, intake):
        _set(db_session, "fam", tribe_source_ai_policy="all_consent")
        assert _allowed(db_session, intake) == set()
        _check_all(db_session, intake)
        assert _allowed(db_session, intake) == {"to_julia", "to_emma"}
        _objects(db_session, "julia")
        assert _allowed(db_session, intake) == {"to_emma"}

    def test_tribe_default_off_needs_an_own_yes(self, db_session, intake):
        _set(db_session, "fam", ai_default_enabled=False)
        _check_all(db_session, intake)
        assert _allowed(db_session, intake) == set()
        db_session.query(UserProfile).filter(UserProfile.user_id == "emma").update({"ai_processing_enabled": True})
        db_session.commit()
        assert _allowed(db_session, intake) == {"to_emma"}

    def test_a_possible_recipient_can_object_too(self, db_session, intake):
        from app.utils.intake_people import check_people

        text = OPEN_LETTER + " " * 1500 + "Rückfragen von Julia Muster wurden beantwortet."
        check_people(db_session, intake["to_nobody"], [text])
        db_session.commit()
        assert "to_nobody" in _allowed(db_session, intake)
        _objects(db_session, "julia")
        assert "to_nobody" not in _allowed(db_session, intake)

    def test_joint_letter_needs_everybody(self, db_session, intake):
        from app.utils.intake_people import check_people

        check_people(db_session, intake["to_emma"], ["Julia Muster und Emma Muster\nWeg 1\nEinladung"])
        db_session.commit()
        assert "to_emma" in _allowed(db_session, intake)
        _objects(db_session, "julia")
        assert _allowed(db_session, intake) == set()

    def test_assigned_people_decide_instead_of_the_text(self, db_session, intake):
        from app.utils.tribe_inbox import assign

        _set(db_session, "fam", tribe_source_ai_policy="all_consent")
        _objects(db_session, "julia")
        for key, people in (("to_nobody", ["emma"]), ("to_emma", ["emma", "julia"]), ("to_julia", ["julia"])):
            record = db_session.get(FileRecord, intake[key])
            assign(db_session, record, audience="person", people=people, reason="tribe_assignment")
        db_session.commit()
        assert _allowed(db_session, intake) == {"to_nobody"}

    def test_the_source_switch_still_wins(self, db_session, family, intake):
        _check_all(db_session, intake)
        source = db_session.get(UserIntegration, family["scanner"])
        source.config = json.dumps({"scope": "tribe", "tribe_id": "fam", "ai_processing": False})
        db_session.commit()
        assert _allowed(db_session, intake) == set()

    def test_the_rule_outlives_a_deleted_source(self, db_session, family, intake):
        _set(db_session, "fam", tribe_source_ai_policy="all_consent")
        _check_all(db_session, intake)
        # Only the old document without intake mark needs the lock; the others keep their people.
        assert ai_consent.lock_files_of_source(family["scanner"], db_session) == 1
        for file_id in intake.values():
            db_session.get(FileRecord, file_id).source_integration_id = None
        db_session.commit()
        assert _allowed(db_session, intake) == {"to_julia", "to_emma"}

    def test_a_stack_is_unclear_and_keeps_everybody_named(self, db_session, intake):
        from app.models import IntakePerson
        from app.utils.intake_people import check_people

        stack = intake["to_nobody"]
        check_people(db_session, stack, [JULIA_LETTER, "Seite 2", EMMA_LETTER])
        db_session.commit()
        named = {row[0] for row in db_session.query(IntakePerson.user_id).filter(IntakePerson.file_id == stack)}
        assert named == {"julia", "emma"}
        assert db_session.get(FileRecord, stack).intake_people_state == "unclear"
        _objects(db_session, "julia")
        assert "to_nobody" not in _allowed(db_session, intake)

    def test_people_of_another_tribe_are_never_recognised(self, db_session, intake):
        from app.utils.intake_people import recognise

        db_session.add(UserProfile(user_id="stranger", display_name="Max Fremd"))
        db_session.commit()
        assert recognise(db_session, "fam", "Max Fremd\nWeg 9\nRechnung") == ("unclear", [])

    def test_other_documents_are_left_alone(self, db_session, family):
        from app.utils.intake_people import check_people

        assert check_people(db_session, family["own"], [JULIA_LETTER]) is False
        assert db_session.get(FileRecord, family["own"]).intake_people_state is None

    def test_quality_info_follows_the_recipients(self, db_session, intake):
        from app.utils.ai_quality import quality_info

        _objects(db_session, "julia")
        _check_all(db_session, intake)
        records = db_session.query(FileRecord).filter(FileRecord.id.in_(intake.values())).all()
        info = quality_info(db_session, records)
        assert {key for key, file_id in intake.items() if info[file_id]["ai_allowed"]} == {"to_emma", "to_nobody"}


@pytest.fixture
def worker(db_session, monkeypatch):
    """Let the code under test open its sessions on the test database."""
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))


@pytest.mark.unit
class TestTasksAskTheRecipients:
    def _metadata_run(self, file_id, text):
        """Run the metadata task inside the guard, as a worker does; return the number of AI calls."""
        from app.tasks import extract_metadata_with_gpt as module

        provider = MagicMock()

        def answer(**_kwargs):
            ai_consent.ensure_ai_allowed("test")
            return "{}"

        provider.chat_completion.side_effect = answer
        task = module.extract_metadata_with_gpt
        ai_consent._on_task_prerun(task_id="m1", task=task, args=("x.pdf", text, file_id), kwargs={})
        task.push_request(id="m1", retries=0, delivery_info={})
        try:
            with (
                patch.object(module, "repair_text", side_effect=lambda name, body, *_: (name, body)),
                patch.object(module, "log_task_progress"),
                patch.object(module, "_task_choice", return_value=("standard", None, None)),
                patch.object(module, "_metadata_for_embedding", return_value=None),
                patch.object(module, "is_ai_provider_configured", return_value=True),
                patch.object(module, "get_ai_provider", return_value=provider),
                patch.object(module, "topics_for_file_id", return_value=[]),
                patch.object(module, "filing_config_for_file_id", return_value=None),
                patch.object(module.known_names, "for_file_id", return_value=None),
                patch("app.utils.metadata_learning.prompt_section_for_file_id", return_value=""),
                patch("celery.current_task", task),
            ):
                task.run("x.pdf", text, file_id)
        finally:
            task.pop_request()
            ai_consent._on_task_postrun(task_id="m1")
        assert ai_consent.ai_blocked() is False
        return provider.chat_completion.call_count

    def test_metadata_only_for_people_who_allow_ai(self, db_session, intake, worker):
        _objects(db_session, "julia")
        assert self._metadata_run(intake["to_julia"], JULIA_LETTER) == 0
        assert self._metadata_run(intake["to_emma"], EMMA_LETTER) >= 1

    def test_all_consent_and_unclear_makes_no_call(self, db_session, intake, worker):
        _set(db_session, "fam", tribe_source_ai_policy="all_consent")
        assert self._metadata_run(intake["to_nobody"], OPEN_LETTER) == 0
        assert self._metadata_run(intake["to_julia"], JULIA_LETTER) >= 1

    @pytest.mark.parametrize("pages,calls", [([JULIA_LETTER, EMMA_LETTER], 0), ([EMMA_LETTER, OPEN_LETTER], 1)])
    def test_stack_check_asks_ai_only_without_an_objection(self, db_session, intake, worker, pages, calls):
        from app.tasks import document_split
        from app.utils.split_ai import AISplitResult

        _objects(db_session, "julia")
        seen = []

        def splitter(texts, _parts, **_kwargs):
            ai_consent.ensure_ai_allowed("test")
            seen.append(texts)
            return AISplitResult(parts=[(0, 0), (1, 1)], confidence=0.9)

        with (
            ai_consent.ai_blocked_scope(True),
            patch.object(document_split, "extract_page_texts", return_value=pages),
            patch.object(document_split, "find_separator_codes", return_value={}),
        ):
            values = document_split.analyse_pdf(
                "/tmp/x.pdf", use_ai=True, file_id=intake["to_nobody"], feedback="two letters", splitter=splitter
            )
        assert len(seen) == calls
        assert (values["detail"] == "ai_disabled_for_account") is (calls == 0)
