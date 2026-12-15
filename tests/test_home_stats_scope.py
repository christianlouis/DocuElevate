"""The home page statistics must only count the signed-in user's own documents."""

from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from app.models import FileRecord
from app.utils.tribe_scope import ensure_document_scope


def _add_files(db_session, owner: str, count: int) -> None:
    tenant_id, tribe_id = ensure_document_scope(db_session, owner)
    for i in range(count):
        db_session.add(
            FileRecord(
                filehash=f"{owner}-{i}",
                local_filename=f"/tmp/{owner}-{i}.pdf",
                file_size=1,
                owner_id=owner,
                tenant_id=tenant_id,
                tribe_id=tribe_id,
                is_private=False,
            )
        )
    db_session.commit()


async def _render_index(db_session, user: dict) -> dict:
    """Call the home view for *user* and return the template context."""
    from app.views.general import serve_index

    request = MagicMock()
    request.session = {"user": user}
    with (
        patch.object(settings, "multi_user_enabled", True),
        patch("app.views.general.templates") as mock_templates,
        patch("app.views.general.get_provider_status", return_value={}),
        patch("app.views.general.validate_storage_configs", return_value={}),
        patch("app.utils.settings_service.get_setting_from_db", return_value="1"),
        patch("app.auth.get_current_user", return_value=user),
        patch("app.utils.user_scope.get_current_owner_id", return_value=user["preferred_username"]),
        patch("app.views.general.get_current_owner_id", return_value=user["preferred_username"]),
    ):
        mock_templates.TemplateResponse = MagicMock(return_value="response")
        await serve_index(request, db_session)
        return mock_templates.TemplateResponse.call_args[0][1]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_user_sees_only_own_file_counts(db_session):
    _add_files(db_session, "alice", 2)
    _add_files(db_session, "bob", 5)

    context = await _render_index(db_session, {"preferred_username": "alice", "is_admin": False})

    assert context["stats"]["processed_files"] == 2
    assert context["stats"]["files_month"] == 2
    assert context["platform_stats"] is None
    assert context["is_admin"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_admin_gets_instance_numbers_separately(db_session):
    _add_files(db_session, "alice", 2)
    _add_files(db_session, "bob", 5)

    context = await _render_index(db_session, {"preferred_username": "alice", "is_admin": True})

    assert context["stats"]["processed_files"] == 2
    assert context["platform_stats"]["processed_files"] == 7
    assert context["platform_stats"]["unique_users"] == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_admin_flag_in_cookie_alone_is_not_enough(db_session):
    """A session cookie that claims admin does not unlock instance numbers once the session is revoked."""
    from app.views.general import serve_index

    _add_files(db_session, "bob", 3)
    request = MagicMock()
    request.session = {"user": {"preferred_username": "mallory", "is_admin": True}}
    with (
        patch.object(settings, "multi_user_enabled", True),
        patch("app.views.general.templates") as mock_templates,
        patch("app.views.general.get_provider_status", return_value={}),
        patch("app.views.general.validate_storage_configs", return_value={}),
        patch("app.utils.settings_service.get_setting_from_db", return_value="1"),
        patch("app.auth.get_current_user", return_value=None),
        patch("app.utils.user_scope.get_current_owner_id", return_value=None),
        patch("app.views.general.get_current_owner_id", return_value=None),
    ):
        mock_templates.TemplateResponse = MagicMock(return_value="response")
        await serve_index(request, db_session)
        context = mock_templates.TemplateResponse.call_args[0][1]

    assert context["is_admin"] is False
    assert context["platform_stats"] is None
    assert context["stats"]["processed_files"] == 0
