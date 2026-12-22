"""Rules per destination for kinds of documents (#1605): matching, worker, API, form and display."""

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import FileProcessingStep, FileRecord, IntegrationDirection, IntegrationType, UserIntegration
from app.utils.delivery_status import summarize_steps
from app.utils.destination_rules import (
    GROUPS,
    INVALID,
    LEVEL_KEY,
    MAX_TYPES,
    NOT_LISTED,
    RULE_KEY,
    DocumentRuleError,
    blocking_rule,
    clean_rule,
    describe_skip,
    document_groups,
    frequent_types,
    skip_message,
)
from app.utils.tribe_scope import ensure_document_scope

BLOCK_HEALTH = {"mode": "block", "groups": ["health"], "types": []}


def _record(**metadata) -> FileRecord:
    return FileRecord(ai_metadata=json.dumps(metadata) if metadata else None)


def _file(db: Session, tmp_path, owner: str = "alice", **metadata) -> FileRecord:
    path = tmp_path / f"{owner}-{db.query(FileRecord).count()}.pdf"
    path.write_bytes(b"%PDF-1.4 test")
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{path.name}",
        tenant_id=tenant,
        tribe_id=tribe,
        original_filename="scan.pdf",
        local_filename=str(path),
        processed_file_path=str(path),
        owner_id=owner,
        file_size=path.stat().st_size,
        ai_metadata=json.dumps(metadata) if metadata else None,
    )
    db.add(record)
    db.commit()
    return record


def _destination(db: Session, rule=None, owner: str = "alice", **config) -> UserIntegration:
    if rule is not None:
        config[RULE_KEY] = rule
    row = UserIntegration(
        owner_id=owner,
        direction=IntegrationDirection.DESTINATION,
        integration_type=IntegrationType.DROPBOX,
        name="Dropbox",
        config=json.dumps({"folder": "/Archiv", **config}),
        credentials=json.dumps({}),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


# --- matching ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metadata", "group"),
    [
        ({"document_type": "Laborbefund"}, "health"),
        ({"document_type": "Invoice", "absender": "Praxis Dr. Muster"}, "health"),
        ({"document_type": "Invoice", "summary": "Rechnung für Physiotherapie"}, "health"),
        ({"document_type": "Letter", "absender": "Psychotherapeutische Ambulanz"}, "health"),
        ({"document_type": "Invoice"}, "invoices"),
        ({"kommunikationsart": "Quittung"}, "invoices"),
        ({"document_type": "Account Statement"}, "bank"),
        ({"document_type": "Lease Agreement"}, "contracts"),
        ({"document_type": "Gehaltsabrechnung"}, "income_tax"),
        ({"kommunikationsart": "Behoerdlicher_Brief"}, "official"),
        ({"document_type": "Boarding Pass"}, "travel"),
        ({"kommunikationsart": "Werbung"}, "advertising"),
        ({"document_type": "Information", "kommunikationsart": "Sonstiges"}, "unclear"),
        ({"document_type": "Unknown"}, "unclear"),
        ({}, "unclear"),
    ],
)
def test_groups(metadata: dict, group: str) -> None:
    assert group in document_groups(_record(**metadata))


def test_clear_type_outside_the_groups_is_in_none() -> None:
    assert document_groups(_record(document_type="Recipe", kommunikationsart="Sonstiges")) == set()


def test_no_rule_lets_everything_through() -> None:
    record = _record(document_type="Laborbefund")
    for config in ({}, {RULE_KEY: None}, {RULE_KEY: {"mode": "block", "groups": [], "types": []}}, None):
        assert blocking_rule(config, record) is None


def test_block_and_allow() -> None:
    bill = _record(document_type="Invoice", absender="Praxis Dr. Muster")
    ticket = _record(document_type="Ticket")
    assert blocking_rule({RULE_KEY: BLOCK_HEALTH}, bill) == "health"
    assert blocking_rule({RULE_KEY: BLOCK_HEALTH}, ticket) is None
    allow = {RULE_KEY: {"mode": "allow", "groups": ["invoices"], "types": []}}
    assert blocking_rule(allow, bill) is None
    assert blocking_rule(allow, ticket) == NOT_LISTED
    assert blocking_rule(allow, None) == NOT_LISTED


def test_exact_type_ignores_case_and_underscores_only() -> None:
    config = {RULE_KEY: {"mode": "block", "groups": [], "types": ["privater brief"]}}
    assert blocking_rule(config, _record(kommunikationsart="Privater_Brief")) == "type privater brief"
    assert blocking_rule(config, _record(kommunikationsart="Privater Briefumschlag")) is None


@pytest.mark.parametrize("rule", ["health", [], {"mode": "off"}, {"mode": "block", "groups": ["nope"]}])
def test_damaged_rule_stops_the_delivery(rule) -> None:
    assert blocking_rule({RULE_KEY: rule}, _record(document_type="Ticket")) == INVALID


def test_clean_rule_normalises_and_limits() -> None:
    rule = clean_rule({"mode": "block", "groups": ["bank", "health", "bank"], "types": [" Lab  report ", "lab report"]})
    assert rule == {"mode": "block", "groups": ["health", "bank"], "types": ["Lab report"]}
    assert clean_rule({"mode": "allow", "types": ["  "]}) is None
    for bad in (
        {"mode": "block", "types": [f"t{i}" for i in range(MAX_TYPES + 1)]},
        {"mode": "block", "types": ["x" * 61]},
        {"mode": "block", "types": [1]},
        {"mode": "block", "extra": True},
    ):
        with pytest.raises(DocumentRuleError):
            clean_rule(bad)


@pytest.mark.parametrize(
    ("level", "limit", "reason"),
    [
        ("C", "C", None),
        ("B", "D1", None),
        ("D1", "C", "level D1"),
        ("E", "D2", "level E"),
        (None, "D2", None),
        (None, "D1", "level none"),
        ("B", "E", INVALID),
        ("B", "high", INVALID),
    ],
)
def test_level_limit(level: str | None, limit: str, reason: str | None) -> None:
    record = _record(document_type="Ticket")
    record.protection_level = level
    assert blocking_rule({LEVEL_KEY: limit}, record) == reason


def test_level_and_kind_both_apply() -> None:
    config = {LEVEL_KEY: "C", RULE_KEY: {"mode": "block", "groups": ["travel"], "types": []}}
    ticket, letter, salary = (_record(document_type=t) for t in ("Ticket", "Letter", "Letter"))
    ticket.protection_level, letter.protection_level, salary.protection_level = "B", "B", "D1"
    assert [blocking_rule(config, r) for r in (ticket, letter, salary)] == ["travel", None, "level D1"]


# --- worker -----------------------------------------------------------------------------------------------


@pytest.fixture
def deliver(db_session: Session):
    """Run the real upload task; returns (result, handler mock, progress mock)."""
    from app.tasks import upload_to_user_integration as module

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())

    def run(record: FileRecord, integration: UserIntegration, **kwargs):
        module.upload_to_user_integration.request.id = "test-task-id"
        with (
            patch.object(module, "SessionLocal", factory),
            patch.object(module, "decrypt_value", side_effect=lambda value: value),
            patch.object(module, "find_blocked_integration_host", return_value=None),
            patch.object(module, "record_destination_link"),
            patch.object(module, "_queue_sidecar") as sidecar,
            patch.object(module, "log_task_progress") as progress,
            patch.dict(module._UPLOAD_HANDLERS, {IntegrationType.DROPBOX: lambda *a: {"status": "Completed"}}),
        ):
            result = module.upload_to_user_integration.__wrapped__(
                file_path=record.local_filename, integration_id=integration.id, file_id=record.id, **kwargs
            )
        return result, sidecar, progress

    return run


def test_blocked_type_reaches_only_the_other_destination(db_session: Session, tmp_path, deliver) -> None:
    record = _file(db_session, tmp_path, document_type="Laborbefund")
    blocked, sidecar, progress = deliver(record, _destination(db_session, BLOCK_HEALTH, agent_sidecar=True))
    assert blocked == {"status": "Skipped", "reason": "rule"}
    sidecar.assert_not_called()
    assert progress.call_args.args[2:4] == ("skipped", "Skipped by rule: health")
    sent, sidecar, _progress = deliver(record, _destination(db_session, agent_sidecar=True))
    assert sent["status"] == "Completed"
    sidecar.assert_called_once()


def test_worker_checks_the_level(db_session: Session, tmp_path, deliver) -> None:
    record = _file(db_session, tmp_path, document_type="Letter")
    destination = _destination(db_session, **{LEVEL_KEY: "C"})
    result, _sidecar, progress = deliver(record, destination)
    assert result["status"] == "Skipped"
    assert progress.call_args.args[3] == "Skipped by rule: level none"
    record.protection_level = "C"
    db_session.commit()
    assert deliver(record, destination)[0]["status"] == "Completed"


def test_redelivery_and_paused_destination_do_not_bypass_the_rule(db_session: Session, tmp_path, deliver) -> None:
    from datetime import datetime, timezone

    record = _file(db_session, tmp_path, document_type="Laborbefund")
    destination = _destination(db_session, BLOCK_HEALTH)
    destination.paused_at, destination.paused_reason = datetime.now(timezone.utc), "quota"
    db_session.commit()
    assert deliver(record, destination)[0]["status"] == "Skipped"  # not "Deferred"
    assert deliver(record, destination, probe=True)[0]["status"] == "Skipped"


def test_recipient_copy_follows_the_recipients_own_rule(db_session: Session, tmp_path, deliver) -> None:
    record = _file(db_session, tmp_path, document_type="Laborbefund")
    with patch("app.utils.document_recipients.is_delivery_recipient", return_value=True):
        assert deliver(record, _destination(db_session, BLOCK_HEALTH, owner="bob"))[0]["status"] == "Skipped"
        assert deliver(record, _destination(db_session, owner="bob"))[0]["status"] == "Completed"


def test_skipped_delivery_counts_as_done() -> None:
    steps = [
        FileProcessingStep(step_name="send_to_all_destinations", status="success"),
        FileProcessingStep(step_name="upload_to_user_integration_1", status="skipped"),
        FileProcessingStep(step_name="upload_to_user_integration_2", status="success"),
    ]
    summary = summarize_steps(steps)
    assert (summary["status"], summary["delivery_status"]) == ("completed", "delivered")


def test_carveout_shows_the_skip() -> None:
    from app.models import CarveoutDelivery
    from app.utils.carveout_delivery import _state

    assert _state(CarveoutDelivery(status="queued"), FileProcessingStep(status="skipped")) == ("skipped", None)


# --- companion files --------------------------------------------------------------------------------------


def test_companion_file_and_month_index_leave_blocked_documents_out(db_session: Session, tmp_path) -> None:
    from app.tasks import agent_sidecar

    destination = _destination(db_session, BLOCK_HEALTH, agent_sidecar=True)
    health = _file(db_session, tmp_path, document_type="Laborbefund", title="Blutbild", filename="2026-03-01_a")
    other = _file(db_session, tmp_path, document_type="Ticket", title="Bahnfahrt", filename="2026-03-02_b")
    for record in (health, other):  # both arrived before the rule was set
        db_session.add(
            FileProcessingStep(
                file_id=record.id, step_name=f"upload_to_user_integration_{destination.id}", status="success"
            )
        )
    db_session.commit()
    config = json.loads(destination.config)
    text = agent_sidecar.build_month_index(db_session, destination.id, 2026, 3, config)
    assert "Bahnfahrt" in text and "Blutbild" not in text

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with (
        patch.object(agent_sidecar, "SessionLocal", factory),
        patch.object(agent_sidecar, "_upload_text") as upload,
    ):
        result = agent_sidecar.deliver_agent_sidecar.run(health.id, destination.id)
    assert result == {"status": "Skipped", "reason": "rule"}
    upload.assert_not_called()


# --- API, form and display --------------------------------------------------------------------------------


@pytest.fixture
def owner_client(client: TestClient):
    from app.api.integrations import _get_owner_id
    from app.main import app

    def _as(owner: str) -> TestClient:
        app.dependency_overrides[_get_owner_id] = lambda: owner
        return client

    yield _as
    app.dependency_overrides.pop(_get_owner_id, None)


def test_api_stores_a_clean_rule_and_drops_an_empty_one(owner_client, db_session: Session) -> None:
    client = owner_client("alice")
    body = {
        "direction": "DESTINATION",
        "integration_type": "DROPBOX",
        "name": "Dropbox",
        "config": {"folder": "/A", RULE_KEY: {"mode": "block", "groups": ["health"], "types": [" Menu "]}},
    }
    with patch("app.api.integrations._check_quota"):
        created = client.post("/api/integrations/", json=body)
    assert created.status_code in (200, 201), created.text
    assert created.json()["config"][RULE_KEY] == {"mode": "block", "groups": ["health"], "types": ["Menu"]}
    url = f"/api/integrations/{created.json()['id']}"
    empty = client.put(url, json={"config": {"folder": "/A", RULE_KEY: {"mode": "block"}}})
    assert RULE_KEY not in empty.json()["config"]
    assert client.put(url, json={"config": {RULE_KEY: {"mode": "block", "groups": ["nope"]}}}).status_code == 400
    assert owner_client("bob").put(url, json={"config": {RULE_KEY: BLOCK_HEALTH}}).status_code == 404


def test_api_checks_the_level_limit(owner_client, db_session: Session) -> None:
    client = owner_client("alice")
    url = f"/api/integrations/{_destination(db_session).id}"
    assert client.put(url, json={"config": {LEVEL_KEY: "C"}}).json()["config"] == {LEVEL_KEY: "C"}
    assert client.put(url, json={"config": {"folder": "/A", LEVEL_KEY: ""}}).json()["config"] == {"folder": "/A"}
    assert client.put(url, json={"config": {LEVEL_KEY: "E"}}).status_code == 400


def test_api_refuses_a_rule_on_a_source(owner_client) -> None:
    body = {"direction": "SOURCE", "integration_type": "WEBHOOK", "name": "Hook", "config": {RULE_KEY: BLOCK_HEALTH}}
    with patch("app.api.integrations._check_quota"):
        assert owner_client("alice").post("/api/integrations/", json=body).status_code == 400


def test_suggested_types_are_only_the_callers_own(owner_client, db_session: Session, tmp_path) -> None:
    for kind in ("Invoice", "invoice", "Menu", "unknown"):
        _file(db_session, tmp_path, document_type=kind)
    _file(db_session, tmp_path, owner="bob", document_type="Laborbefund")
    assert frequent_types(db_session, "alice") == ["invoice", "Menu"]
    data = owner_client("alice").get("/api/integrations/document-kinds").json()
    assert data == {"groups": list(GROUPS), "types": ["invoice", "Menu"]}


def test_skip_is_described_in_words() -> None:
    assert "Health" in (describe_skip(skip_message("health"), "en") or "")
    assert "Menu" in (describe_skip(skip_message("type Menu"), "en") or "")
    for reason in (*GROUPS, INVALID, NOT_LISTED, "level D1", "level none"):
        text = describe_skip(skip_message(reason), "en") or ""
        assert text.startswith("Skipped") and "integrations." not in text
    assert describe_skip("Skipped by rule: only confirmed tax receipts go to this receipt inbox", "en") is None
    assert describe_skip("Skipped upload to DROPBOX", "en") is None
    assert describe_skip(None, "en") is None


def test_file_view_shows_the_rule() -> None:
    from types import SimpleNamespace

    from app.views.files import _compute_processing_flow

    log = SimpleNamespace(
        step_name="upload_to_user_integration_7",
        status="skipped",
        message="Skipped by rule: health",
        timestamp=None,
        task_id="t",
        detail=None,
    )
    flow = _compute_processing_flow([log], locale="en")
    branch = next(b for stage in flow for b in stage.get("branches", []))
    assert branch["message"] == "Skipped by rule: Health does not go to this destination"
    assert branch["can_retry"] is False
