"""Tests for the optional-feature switches (#1636–#1646).

The suite switches every optional feature on in ``conftest.py``; these tests switch
them off again with the ``features_off`` fixture to check what a fresh install does.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config import Settings, settings
from app.utils import features
from app.utils.features import feature_enabled, feature_switch, require_admin_unless_feature, require_feature

ALL_FEATURES = (
    "document_chat",
    "comments_annotations",
    "sharing",
    "saved_searches",
    "graphql",
    "user_pipelines",
    "tax_and_deadlines",
)


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("name", ALL_FEATURES)
def test_feature_is_off_on_a_fresh_install(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every optional feature defaults to off."""
    monkeypatch.delenv(f"FEATURE_{name.upper()}", raising=False)
    assert getattr(Settings(), f"feature_{name}") is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "attribute",
    ["webhook_enabled", "automation_hooks_enabled", "auto_translate_enabled", "notify_on_document_processed"],
)
def test_noisy_or_costly_switches_default_to_off(attribute: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Webhooks, automation hooks, auto translation and per-document notifications are off by default."""
    monkeypatch.delenv(attribute.upper(), raising=False)
    assert getattr(Settings(), attribute) is False


@pytest.mark.unit
def test_every_switch_has_settings_metadata() -> None:
    """Each new setting is described for the settings page."""
    from app.utils.settings_service import SETTING_METADATA

    for name in ALL_FEATURES:
        assert SETTING_METADATA[f"feature_{name}"]["type"] == "boolean"
    assert SETTING_METADATA["notify_on_document_processed"]["type"] == "boolean"


# ---------------------------------------------------------------------------
# Helpers in app/utils/features.py
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_feature_enabled_follows_the_setting(monkeypatch: pytest.MonkeyPatch, features_off) -> None:
    """``feature_enabled`` reads the setting at call time."""
    features_off("sharing")
    assert feature_enabled("sharing") is False
    assert feature_switch("sharing")() is False
    monkeypatch.setattr(settings, "feature_sharing", True)
    assert feature_enabled("sharing") is True
    assert feature_switch("sharing")() is True


@pytest.mark.unit
def test_unknown_feature_counts_as_off() -> None:
    """A typo in a feature name hides the feature instead of crashing."""
    assert feature_enabled("does_not_exist") is False


@pytest.mark.unit
def test_require_feature_raises_404_while_off(features_off) -> None:
    """The dependency answers 404 while the feature is off and passes while it is on."""
    dependency = require_feature("graphql")
    dependency()  # on (conftest)
    features_off("graphql")
    with pytest.raises(HTTPException) as excinfo:
        dependency()
    assert excinfo.value.status_code == 404


@pytest.mark.unit
def test_require_admin_unless_feature_lets_everyone_read(features_off) -> None:
    """Reading stays open while the feature is off."""
    features_off("user_pipelines")
    dependency = require_admin_unless_feature("user_pipelines")
    with patch("app.auth.require_admin") as require_admin:
        dependency(SimpleNamespace(method="GET"))
        require_admin.assert_not_called()


@pytest.mark.unit
def test_require_admin_unless_feature_needs_admin_for_writes(features_off) -> None:
    """Writes need an administrator while the feature is off."""
    features_off("user_pipelines")
    dependency = require_admin_unless_feature("user_pipelines")
    denied = HTTPException(status_code=403, detail="Admin access required")
    with patch("app.auth.require_admin", side_effect=denied):
        with pytest.raises(HTTPException) as excinfo:
            dependency(SimpleNamespace(method="POST"))
    assert excinfo.value.status_code == 403


@pytest.mark.unit
def test_require_admin_unless_feature_open_when_on() -> None:
    """With the feature on, every signed-in user may write (the routes' own checks still apply)."""
    dependency = require_admin_unless_feature("user_pipelines")
    with patch("app.auth.require_admin") as require_admin:
        dependency(SimpleNamespace(method="DELETE"))
        require_admin.assert_not_called()


@pytest.mark.unit
def test_feature_enabled_is_a_template_global() -> None:
    """Templates can ask ``feature_enabled(...)``."""
    from app.views.base import templates

    assert templates.env.globals["feature_enabled"] is features.feature_enabled


@pytest.mark.unit
def test_template_link_tracks_feature(features_off) -> None:
    """Re-render the same template after switching sharing off, including on error pages."""
    from app.main import _error_templates
    from app.views.base import templates

    source = '{% if feature_enabled("sharing") %}<a href="/account/shared-links">Links</a>{% endif %}'
    links = [env.from_string(source) for env in (templates.env, _error_templates.env)]
    assert all("/account/shared-links" in link.render() for link in links)
    features_off("sharing")
    assert all(link.render() == "" for link in links)


# ---------------------------------------------------------------------------
# Routes answer 404 while their feature is off
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize(
    ("feature", "method", "path"),
    [
        ("document_chat", "post", "/api/knowledge/chat"),
        ("document_chat", "get", "/api/knowledge/research/abc"),
        ("comments_annotations", "get", "/api/files/1/comments"),
        ("comments_annotations", "get", "/api/files/1/annotations"),
        ("comments_annotations", "get", "/files/1/annotations"),
        ("sharing", "get", "/api/files/1/shares"),
        ("sharing", "get", "/api/shared-links/"),
        ("sharing", "get", "/account/shared-links"),
        ("sharing", "get", "/share/some-token"),
        ("saved_searches", "get", "/api/saved-searches"),
        ("graphql", "get", "/graphql"),
        ("graphql", "post", "/graphql"),
        ("tax_and_deadlines", "get", "/tax"),
        ("tax_and_deadlines", "get", "/upcoming"),
        ("tax_and_deadlines", "get", "/account/calendar"),
        ("webhook_enabled", "get", "/api/webhooks/"),
        ("automation_hooks_enabled", "get", "/api/automation/hooks"),
        ("automation_hooks_enabled", "get", "/api/automation/events"),
        ("automation_hooks_enabled", "delete", "/api/automation/hooks/1"),
    ],
)
def test_route_is_gone_while_feature_is_off(client, features_off, feature: str, method: str, path: str) -> None:
    """A switched-off feature looks as if it did not exist."""
    features_off(feature)
    kwargs = {"json": {"message": "hi"}} if method == "post" else {}
    response = getattr(client, method)(path, follow_redirects=False, **kwargs)
    assert response.status_code == 404


@pytest.mark.integration
def test_knowledge_search_stays_available_without_document_chat(client, features_off) -> None:
    """DearConcierge and other agents use the knowledge search API; the chat switch must not hide it."""
    features_off("document_chat")
    response = client.post("/api/knowledge/search", json={"query": "invoice"})
    assert response.status_code != 404


@pytest.mark.integration
def test_tax_api_stays_available_without_tax_pages(client, features_off) -> None:
    """Only the pages are hidden; the tax and calendar APIs keep working (milestone "Belege und Steuer")."""
    features_off("tax_and_deadlines")
    for path in ("/api/tax-items", "/api/facts"):
        assert client.get(path).status_code != 404, path


@pytest.mark.integration
def test_inbound_pipeline_trigger_is_not_an_outgoing_webhook(client, features_off) -> None:
    """The inbound trigger route keeps working while outgoing webhooks are off."""
    features_off("webhook_enabled")
    response = client.post("/api/webhooks/inbound/pipelines/999999/trigger", json={"file_id": 1})
    # The route runs (and reports the unknown pipeline) instead of hiding behind the switch.
    assert response.json().get("detail") != "Not Found"


# ---------------------------------------------------------------------------
# Pages hide their links while a feature is off
# ---------------------------------------------------------------------------


@pytest.mark.integration
@patch.object(settings, "vector_index_enabled", True)
def test_search_page_hides_chat_and_saved_searches(client, features_off) -> None:
    """The chat tabs and the saved-search bar are hidden and the page does not call their APIs."""
    features_off("document_chat", "saved_searches")
    html = client.get("/search").text
    assert 'class="search-mode-tabs"' in html
    tabs = html.split('class="search-mode-tabs"', 1)[1].split(">", 1)[0]
    assert "hidden" in tabs
    bar = html.split('id="saved-searches-bar"', 1)[1].split(">", 1)[0]
    assert "hidden" in bar
    assert "const SAVED_SEARCHES_ON = false;" in html


@pytest.mark.integration
def test_file_list_does_not_request_disabled_saved_searches(client, features_off) -> None:
    """Keep normal filters available even when the saved-search menu is off."""
    features_off("saved_searches")
    response = client.get("/files")
    assert response.status_code == 200
    assert 'id="filterPanel"' in response.text
    assert 'id="savedSearches"' not in response.text
    assert "/api/saved-searches" not in response.text
    assert "loadSavedSearches()" not in response.text


@pytest.mark.integration
def test_search_hides_pipeline_editor_link(client, features_off) -> None:
    """Keep the editor link out of search results for non-admins while the switch is off."""
    features_off("user_pipelines")
    response = client.get("/search")
    assert response.status_code == 200
    assert "/pipelines?file_id=" not in response.text


@pytest.mark.integration
def test_search_page_shows_chat_when_on(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the features and the vector index on, nothing is hidden."""
    from app.config import settings

    monkeypatch.setattr(settings, "vector_index_enabled", True)
    html = client.get("/search").text
    tabs = html.split('class="search-mode-tabs"', 1)[1].split(">", 1)[0]
    assert "hidden" not in tabs
    assert "const SAVED_SEARCHES_ON = true;" in html


@pytest.mark.unit
def test_menus_hide_switched_off_features(features_off) -> None:
    """Setup hub and account menu drop the entries of switched-off features."""
    from app.views.account_nav import build_account_area_nav
    from app.views.main_nav import build_setup_nav

    features_off("sharing", "user_pipelines", "tax_and_deadlines")
    setup_paths = {item["path"] for group in build_setup_nav() for item in group["items"]}
    assert "/account/shared-links" not in setup_paths
    assert "/pipelines" not in setup_paths
    account_paths = {item["path"] for group in build_account_area_nav() for item in group["items"]}
    assert "/account/calendar" not in account_paths
    assert "/account/shared-links" not in account_paths


@pytest.mark.unit
def test_admin_menu_lists_pipelines_and_hides_webhooks_while_off(features_off) -> None:
    """Pipelines move to the admin area; the webhook page disappears with the webhook switch."""
    from app.views.admin_nav import build_admin_nav

    features_off("webhook_enabled")
    paths = {item["path"] for group in build_admin_nav() for item in group["items"]}
    assert "/pipelines" in paths
    assert "/admin/webhooks" not in paths


# ---------------------------------------------------------------------------
# Behaviour
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_webhook_events_are_not_delivered_while_off(features_off) -> None:
    """``dispatch_webhook_event`` queues nothing while webhooks are off."""
    from app.utils import webhook

    features_off("webhook_enabled")
    with (
        patch.object(webhook, "get_active_webhooks_for_event") as get_hooks,
        patch("app.tasks.webhook_tasks.deliver_webhook_task") as task,
        patch("app.utils.automation_hooks.dispatch_automation_hooks"),
    ):
        webhook.dispatch_webhook_event("document.processed", {"file_id": 1})
    get_hooks.assert_not_called()
    task.delay.assert_not_called()


@pytest.mark.unit
def test_queued_deliveries_recheck_switches(features_off) -> None:
    """Disabled delivery must also stop work already queued and preserve replay history."""
    from app.tasks import automation_tasks, webhook_tasks

    features_off("webhook_enabled", "automation_hooks_enabled")
    with (
        patch.object(webhook_tasks, "deliver_webhook_with_status") as send,
        patch.object(webhook_tasks, "_record_delivery_attempt") as record,
        patch.object(automation_tasks, "deliver_webhook") as automate,
    ):
        args = ("https://example.org/hook", {"event": "document.processed"})
        assert webhook_tasks.deliver_webhook_task.run(*args, delivery_id=12) == {"status": "skipped"}
        assert record.call_args.kwargs["status"] == "skipped"
        assert record.call_args.kwargs["delivery_id"] == 12
        assert automation_tasks.deliver_automation_hook_task.run(*args) == {"status": "skipped"}
    send.assert_not_called()
    automate.assert_not_called()


@pytest.mark.unit
def test_processed_document_creates_no_in_app_notification_by_default(features_off) -> None:
    """One notification per processed document is noise; failures still notify."""
    from app.utils import user_notification

    features_off("notify_on_document_processed")
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with (
        patch.object(user_notification, "create_in_app_notification") as create,
        patch.object(user_notification, "SessionLocal", return_value=db),
        patch("app.utils.push_notification.send_push_to_owner") as push,
    ):
        user_notification.notify_user_document_processed("owner", "a.pdf", file_id=1)
        create.assert_not_called()
        push.assert_not_called()
        user_notification.notify_user_document_failed("owner", "a.pdf", "boom", file_id=1)
        create.assert_called_once()
        push.assert_called_once()


@pytest.mark.unit
@pytest.mark.parametrize("channel", ["in_app", "email", "webhook", "push"])
def test_processed_notification_respects_explicit_opt_in(features_off, channel: str) -> None:
    """An event-specific preference enables only that recipient's chosen channel."""
    from app.utils import user_notification

    features_off("notify_on_document_processed")
    db = MagicMock()
    target_id = 1 if channel in ("email", "webhook") else None
    db.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(channel_type=channel, target_id=target_id)
    ]
    db.get.return_value = SimpleNamespace(is_active=True, config="{}", owner_id="owner")
    with (
        patch.object(user_notification, "create_in_app_notification") as create,
        patch.object(user_notification, "SessionLocal", return_value=db),
        patch.object(user_notification, "_send_email_notification") as email,
        patch.object(user_notification, "_send_webhook_notification") as webhook,
        patch("app.utils.push_notification.send_push_to_owner") as push,
    ):
        user_notification.notify_user_document_processed("owner", "a.pdf", file_id=1)
    assert create.called == (channel == "in_app")
    assert push.called == (channel == "push")
    assert email.called == (channel == "email")
    assert webhook.called == (channel == "webhook")


@pytest.mark.integration
def test_pipeline_page_redirects_non_admins_while_off(client, features_off) -> None:
    """Regular users are sent to the start page; the pipeline editor is an admin tool by default."""
    from app.views import pipelines

    features_off("user_pipelines")
    with patch.object(pipelines, "get_admin_user", return_value=None):
        response = client.get("/pipelines", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"
    with patch.object(pipelines, "get_admin_user", return_value={"is_admin": True}):
        assert client.get("/pipelines", follow_redirects=False).status_code == 200


@pytest.mark.integration
def test_webhook_admin_page_is_gone_while_off(client, features_off) -> None:
    """Even an administrator gets 404 on the webhook page while webhooks are off."""
    features_off("webhook_enabled")
    with patch("app.auth.get_current_user", return_value={"is_admin": True, "sub": "admin"}):
        response = client.get("/admin/webhooks", follow_redirects=False)
    assert response.status_code == 404
