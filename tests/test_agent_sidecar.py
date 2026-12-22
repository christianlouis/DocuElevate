"""Agent-readable companion files next to delivered PDFs (#1578)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from app.models import FileProcessingStep, FileRecord, TaxItem, UserIntegration
from app.utils.agent_sidecar import (
    TaxSummary,
    index_month,
    index_root,
    render_month_index,
    render_sidecar,
    sidecar_enabled,
    sidecar_name,
)

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
OWNER = "christian"


def _meta(**extra):
    data = {
        "filename": "2026-11-03_Stromrechnung",
        "title": 'Rechnung: "Strom" & Gas #11 | Abschlag',
        "correspondent": "Stadtwerke",
        "absender": "Stadtwerke GmbH",
        "empfaenger": "Christian",
        "document_type": "Invoice",
        "tags": ["Strom", "Energie"],
        "monetary_amounts": ["84,50 EUR"],
        "summary": "Abschlagsrechnung für Strom.\nFällig am 15. November.",
    }
    data.update(extra)
    return json.dumps(data, ensure_ascii=False)


def _record(**extra):
    values = {
        "id": 7,
        "ai_metadata": _meta(),
        "is_private": False,
        "protection_level": "C",
        "original_filename": "../../scan 001.pdf",
        "created_at": datetime(2026, 11, 5, tzinfo=timezone.utc),
    }
    values.update(extra)
    return SimpleNamespace(**values)


def _header(text: str) -> dict:
    assert text.startswith("---\n")
    head = text.split("---\n", 2)[1]
    return yaml.safe_load(head)


class TestRenderSidecar:
    def test_level_c_has_header_and_description(self):
        text = render_sidecar(_record(), base_url="https://docs.example", now=NOW)
        assert text == (
            "---\n"
            "format: 1\n"
            "docuelevate_id: 7\n"
            'titel: "Rechnung: \\"Strom\\" & Gas #11 | Abschlag"\n'
            'datum: "2026-11-03"\n'
            'absender: "Stadtwerke"\n'
            'empfaenger: "Christian"\n'
            'typ: "Invoice"\n'
            'betrag: "84,50 EUR"\n'
            'waehrung: "EUR"\n'
            'schutzstufe: "C"\n'
            "steuer: null\n"
            "projekt: null\n"
            'tags: ["Strom", "Energie"]\n'
            'original: "scan 001.pdf"\n'
            'link: "https://docs.example/files/7"\n'
            'aktualisiert: "2026-12-21T09:00:00+00:00"\n'
            "---\n\n"
            '# Rechnung: "Strom" & Gas #11 | Abschlag\n\n'
            "Abschlagsrechnung für Strom.\nFällig am 15. November.\n"
        )

    def test_yaml_is_valid_and_special_characters_survive(self):
        record = _record(ai_metadata=_meta(title="a: b\n- c #d 'e' \"f\" {g} [h] ü"))
        header = _header(render_sidecar(record, base_url="", now=NOW))
        assert header["titel"] == "a: b\n- c #d 'e' \"f\" {g} [h] ü"
        assert header["link"] is None
        assert header["tags"] == ["Strom", "Energie"]

    def test_private_document_gets_header_only(self):
        text = render_sidecar(_record(is_private=True), base_url="https://x", now=NOW)
        header = _header(text)
        assert header["schutzstufe"] == "C"
        assert "Abschlagsrechnung" not in text
        assert header["titel"].startswith("Rechnung")

    def test_tax_entry_is_in_the_header(self):
        tax = TaxSummary(2026, "household_services", "confirmed")
        header = _header(render_sidecar(_record(), base_url="", tax=tax, now=NOW))
        assert header["steuer"] == {
            "jahr": 2026,
            "kategorie": "household_services",
            "zweck": None,
            "anteil": None,
            "status": "confirmed",
        }

    def test_unknown_values_become_null(self):
        record = _record(ai_metadata=json.dumps({"absender": "Unknown", "filename": "Brief", "monetary_amounts": []}))
        header = _header(render_sidecar(record, base_url="", now=NOW))
        assert header["absender"] is None
        assert header["datum"] is None
        assert header["betrag"] is None


class TestNamesAndIndex:
    def test_sidecar_name_is_sanitised(self):
        assert sidecar_name("/work/processed/2026-11-03_Strom.pdf") == "2026-11-03_Strom.md"
        assert "/" not in sidecar_name("../../etc/passwd.pdf")
        assert sidecar_name("").endswith(".md")

    def test_index_month_prefers_document_date(self):
        assert index_month(_record()) == (2026, 11)
        undated = _record(ai_metadata=json.dumps({"filename": "Brief"}), created_at=datetime(2025, 2, 1))
        assert index_month(undated) == (2025, 2)

    def test_index_root_stops_at_first_placeholder(self):
        assert index_root("/Posteingang/{Eingangsjahr}ff/{Monat}") == "/Posteingang"
        assert index_root("/Archiv/") == "/Archiv"
        assert index_root(None) == ""

    def test_month_index_table(self):
        later = _record(id=8, ai_metadata=_meta(filename="2026-11-20_Miete", title="Miete | Dezember"))
        text = render_month_index(2026, 11, [(later, "Miete.pdf", None), (_record(), "Strom.pdf", None)])
        lines = text.splitlines()
        assert lines[0] == "# Dokumente 2026-11"
        assert lines[4].startswith("| 2026-11-03 |")
        assert "Miete \\| Dezember" in lines[5]
        assert lines[5].endswith("| Miete.pdf |")

    def test_switch(self):
        assert sidecar_enabled({"agent_sidecar": True})
        assert not sidecar_enabled({"agent_sidecar": "yes"})
        assert not sidecar_enabled({})
        assert not sidecar_enabled(None)


# ---------------------------------------------------------------------------
# Delivery task
# ---------------------------------------------------------------------------


def _destination(db, itype: str, config: dict, owner: str = OWNER) -> UserIntegration:
    integration = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type=itype,
        name=itype.title(),
        config=json.dumps(config),
        is_active=True,
    )
    db.add(integration)
    db.commit()
    return integration


def _delivered(db, integration: UserIntegration, **extra) -> FileRecord:
    values = {
        "owner_id": OWNER,
        "filehash": f"h{extra.get('local_filename', 'a')}",
        "local_filename": "/work/tmp/a.pdf",
        "processed_file_path": "/work/processed/2026-11-03_Stromrechnung.pdf",
        "original_filename": "scan.pdf",
        "file_size": 10,
        "ai_metadata": _meta(),
    }
    values.update(extra)
    record = FileRecord(**values)
    db.add(record)
    db.commit()
    db.add(
        FileProcessingStep(
            file_id=record.id, step_name=f"upload_to_user_integration_{integration.id}", status="success"
        )
    )
    db.commit()
    return record


@pytest.fixture
def task(monkeypatch):
    from app import database
    from app.tasks import agent_sidecar as module

    monkeypatch.setattr(module, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(module, "log_task_progress", MagicMock())
    monkeypatch.setattr(module, "find_blocked_integration_host", lambda itype, cfg: None)
    return module


class TestDeliverTask:
    def test_dropbox_gets_sidecar_and_month_index(self, db_session, task):
        integration = _destination(db_session, "DROPBOX", {"folder": "/Archiv/{Eingangsjahr}", "agent_sidecar": True})
        record = _delivered(db_session, integration)
        db_session.add(TaxItem(file_id=record.id, owner_id=OWNER, tax_year=2026, category="other", status="confirmed"))
        db_session.commit()
        uploads: dict[str, str] = {}
        client = MagicMock()
        client.files_upload.side_effect = lambda data, path, mode: uploads.__setitem__(path, data.decode())
        with (
            patch("dropbox.Dropbox", return_value=client),
            patch(
                "app.tasks.upload_to_user_integration.resolve_dropbox_oauth_credentials",
                return_value=("k", "s", "r"),
            ),
        ):
            result = task.deliver_agent_sidecar.run(record.id, integration.id, "2026-11-03_Stromrechnung.pdf")
        assert result["status"] == "Completed"
        year = record.created_at.year
        sidecar = uploads[f"/Archiv/{year}/2026-11-03_Stromrechnung.md"]
        assert _header(sidecar)["steuer"]["kategorie"] == "other"
        assert "/Archiv/_index/2026-11.md" in uploads
        assert "| 2026-11-03_Stromrechnung.pdf |" in uploads["/Archiv/_index/2026-11.md"]

    def test_webdav_upload(self, db_session, task):
        integration = _destination(
            db_session, "WEBDAV", {"url": "https://dav.example/remote", "folder": "Docs", "agent_sidecar": True}
        )
        record = _delivered(db_session, integration)
        with patch("requests.put", return_value=MagicMock(status_code=201)) as put:
            result = task.deliver_agent_sidecar.run(record.id, integration.id, "2026-11-03_Stromrechnung.pdf")
        assert result["status"] == "Completed"
        targets = [call.args[0] for call in put.call_args_list]
        assert targets == [
            "https://dav.example/remote/Docs/2026-11-03_Stromrechnung.md",
            "https://dav.example/remote/Docs/_index/2026-11.md",
        ]

    def test_nextcloud_uses_webdav(self, db_session, task):
        integration = _destination(
            db_session, "NEXTCLOUD", {"url": "https://cloud.example/dav", "folder": "", "agent_sidecar": True}
        )
        record = _delivered(db_session, integration)
        with patch("requests.put", return_value=MagicMock(status_code=201)) as put:
            task.deliver_agent_sidecar.run(record.id, integration.id, None, index=False)
        assert [c.args[0] for c in put.call_args_list] == ["https://cloud.example/dav/2026-11-03_Stromrechnung.md"]

    def test_switch_off_or_undecided_skips(self, db_session, task):
        off = _destination(db_session, "WEBDAV", {"url": "https://dav.example", "agent_sidecar": False})
        undecided = _destination(db_session, "WEBDAV", {"url": "https://dav.example"})
        record = _delivered(db_session, off)
        with patch("requests.put") as put:
            assert task.deliver_agent_sidecar.run(record.id, off.id)["status"] == "Skipped"
            assert task.deliver_agent_sidecar.run(record.id, undecided.id)["status"] == "Skipped"
        put.assert_not_called()

    def test_other_owners_document_is_skipped(self, db_session, task):
        integration = _destination(db_session, "WEBDAV", {"url": "https://dav.example", "agent_sidecar": True})
        record = _delivered(db_session, integration, owner_id="someone-else")
        with patch("requests.put") as put:
            assert task.deliver_agent_sidecar.run(record.id, integration.id)["status"] == "Skipped"
        put.assert_not_called()

    def test_upload_error_does_not_raise(self, db_session, task):
        integration = _destination(db_session, "WEBDAV", {"url": "https://dav.example", "agent_sidecar": True})
        record = _delivered(db_session, integration)
        with patch("requests.put", return_value=MagicMock(status_code=500, text="boom")):
            assert task.deliver_agent_sidecar.run(record.id, integration.id)["status"] == "Failed"

    def test_refresh_queues_only_enabled_destinations(self, db_session, task):
        on = _destination(db_session, "WEBDAV", {"url": "https://dav.example", "agent_sidecar": True})
        off = _destination(db_session, "WEBDAV", {"url": "https://dav.example", "agent_sidecar": False})
        record = _delivered(db_session, on)
        db_session.add(
            FileProcessingStep(file_id=record.id, step_name=f"upload_to_user_integration_{off.id}", status="success")
        )
        db_session.commit()
        with patch.object(task.deliver_agent_sidecar, "apply_async") as queued:
            assert task.queue_sidecar_refresh(record.id, db_session) == 1
        assert queued.call_args.args[0] == (record.id, on.id)

    def test_refresh_never_raises(self, task):
        broken = MagicMock()
        broken.query.side_effect = RuntimeError("db down")
        assert task.queue_sidecar_refresh(1, broken) == 0


class TestUploadHook:
    def test_pdf_delivery_queues_sidecar_when_on(self):
        from app.tasks import upload_to_user_integration as module

        with patch("app.tasks.agent_sidecar.deliver_agent_sidecar.delay") as delay:
            module._queue_sidecar("t", 5, 9, "a.pdf")
        delay.assert_called_once_with(5, 9, "a.pdf")

    def test_queue_failure_is_swallowed(self):
        from app.tasks import upload_to_user_integration as module

        with patch("app.tasks.agent_sidecar.deliver_agent_sidecar.delay", side_effect=RuntimeError("no broker")):
            module._queue_sidecar("t", 5, 9, "a.pdf")
