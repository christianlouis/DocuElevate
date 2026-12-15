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
    def test_default_on_policy(self, db_session, family):
        db_session.add(UserProfile(user_id="julia", ai_processing_enabled=False))
        db_session.commit()
        # Recipient unknown: default_on follows the Tribe default (on).
        assert source_decision(family["scanner"], db=db_session) is True
        assert ai_enabled_for_file(family["scan"], db=db_session) is True

    def test_all_consent_needs_every_member(self, db_session, family):
        _set(db_session, "fam", tribe_source_ai_policy="all_consent")
        assert ai_enabled_for_file(family["scan"], db=db_session) is True
        db_session.add(UserProfile(user_id="julia", ai_processing_enabled=False))
        db_session.commit()
        assert ai_enabled_for_file(family["scan"], db=db_session) is False
        # Christian's own source is not a Tribe source and follows his own choice.
        assert ai_enabled_for_file(family["own"], db=db_session) is True

    def test_source_switch_beats_tribe_policy(self, db_session, family):
        source = db_session.get(UserIntegration, family["scanner"])
        source.config = json.dumps({"scope": "tribe", "tribe_id": "fam", "ai_processing": False})
        db_session.commit()
        assert source_decision(family["scanner"], db=db_session) is False

    def test_owner_opt_out_does_not_stop_tribe_source(self, db_session, family):
        db_session.add(UserProfile(user_id="christian", ai_processing_enabled=False))
        db_session.commit()
        assert ai_enabled_for_file(family["scan"], db=db_session) is True
        assert ai_enabled_for_file(family["own"], db=db_session) is False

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
