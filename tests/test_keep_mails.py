"""Whole mails that DocuElevate keeps from a collected mailbox (#2118)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.models import DocumentIntake, FileRecord, InboundMail, InboundMailFile, MailStamp
from app.services import inbound_mail
from app.services.document_history import history_of
from app.utils import arrival_stamp
from tests.test_mailbox_collect import (  # noqa: F401 - fixtures
    _OWNER,
    _SINCE,
    FakeMailbox,
    _account,
    _mail,
    _poll,
    api,
    engine,
    mailbox,
    session,
)

_PDF = b"%PDF-1.4 one"


@pytest.fixture()
def pipeline(engine, tmp_path, monkeypatch):  # noqa: F811
    """The real intake on the test database; only the work on the document itself is left out."""
    from app.config import settings
    from app.tasks import imap_intake

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(imap_intake, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(imap_intake.process_imap_intake, "apply_async", MagicMock())
    for name in ("process_document", "convert_to_pdf"):
        task = MagicMock()
        task.apply.return_value.result = {"status": "ok"}
        monkeypatch.setattr(imap_intake, name, task)
    return imap_intake


class _HandedOver(list):
    """Takes the place of the list the poller fills, and passes everything on."""

    def __init__(self, prepare):
        super().__init__()
        self.prepare = prepare

    def append(self, kwargs):
        self.prepare(**kwargs)


def _collect(engine, session, box, pipeline):  # noqa: F811
    """Read the mailbox and take in what it brought."""
    _poll(engine, box, _HandedOver(pipeline.prepare_imap_attachment))
    for (intake,) in session.query(DocumentIntake.id).filter(DocumentIntake.state != "completed").all():
        assert pipeline.process_imap_intake.apply(args=[intake]).result["status"] == "completed"
    session.expire_all()


def _stored(tmp_path):
    folder = tmp_path / "inbound-mail"
    return sorted(folder.iterdir()) if folder.exists() else []


@pytest.mark.unit
class TestKeeping:
    def test_off_nothing_but_the_attachments_is_stored(self, session, engine, mailbox, pipeline, tmp_path):  # noqa: F811
        _account(session, is_active=True, collect_since=_SINCE)
        _collect(engine, session, mailbox, pipeline)
        assert session.query(FileRecord).count() == 3
        assert session.query(InboundMail).count() == 0
        assert _stored(tmp_path) == []

    def test_on_only_mails_with_a_document_are_kept_and_named(self, session, engine, mailbox, pipeline, tmp_path):  # noqa: F811
        _account(session, is_active=True, collect_since=_SINCE, keep_mails=True)
        _collect(engine, session, mailbox, pipeline)
        mails = session.query(InboundMail).order_by(InboundMail.id).all()
        assert [mail.sender for mail in mails] == ["shop@example.net", "firma@example.net", "b@example.net"]
        assert {mail.state for mail in mails} == {"done"}
        assert len(_stored(tmp_path)) == 3
        assert inbound_mail.raw_file(mails[0]).read_bytes() == mailbox.mails[2]

        record = session.query(FileRecord).filter_by(original_filename="Rechnung.pdf").one()
        found = inbound_mail.mail_of_document(session, record.id, _OWNER)
        assert found is not None and found.id == mails[0].id
        assert "shop@example.net" in json.dumps(history_of(session, record, _OWNER, "en", can_edit=True), default=str)
        assert inbound_mail.mail_of_document(session, record.id, "someone@example.net") is None

    def test_the_mail_waits_for_its_time_stamp(self, session, engine, mailbox, pipeline):  # noqa: F811
        _account(session, is_active=True, collect_since=_SINCE, keep_mails=True)
        _collect(engine, session, mailbox, pipeline)
        since = datetime.now(timezone.utc) - timedelta(days=1)
        assert len(session.execute(arrival_stamp._mails_waiting(since)).all()) == 3

    def test_only_the_owner_of_the_mailbox_reads_the_mail(self, session, engine, mailbox, pipeline):  # noqa: F811
        """A document that now belongs to somebody else does not take the private mail along."""
        _account(session, is_active=True, collect_since=_SINCE, keep_mails=True)
        _collect(engine, session, mailbox, pipeline)
        record = session.query(FileRecord).filter_by(original_filename="Rechnung.pdf").one()
        record.owner_id = "julia@example.net"
        session.commit()
        assert inbound_mail.mail_of_document(session, record.id, "julia@example.net") is None
        assert "shop@example.net" not in json.dumps(
            history_of(session, record, "julia@example.net", "en", can_edit=True), default=str
        )

    def test_a_repeated_message_id_does_not_name_the_wrong_mail(self, session, engine, pipeline):  # noqa: F811
        box = FakeMailbox(
            {
                1: _mail("a@example.net", ("a.pdf", "application/pdf", _PDF)),
                2: _mail("a@example.net", ("b.pdf", "application/pdf", _PDF + b"2")),
            }
        )
        _account(session, is_active=True, collect_since=_SINCE, keep_mails=True)
        _collect(engine, session, box, pipeline)
        assert session.query(InboundMail).count() == 2
        assert {row.mail_id for row in session.query(InboundMailFile)} == {1, 2}

    def test_reading_a_mail_twice_keeps_it_once(self, session, tmp_path, monkeypatch):  # noqa: F811
        from app.config import settings

        monkeypatch.setattr(settings, "workdir", str(tmp_path))
        raw = _mail("a@example.net", ("a.pdf", "application/pdf", _PDF))
        first = inbound_mail.keep_collected(session, _OWNER, raw)
        assert inbound_mail.keep_collected(session, _OWNER, raw) == first
        assert inbound_mail.keep_collected(session, "other@example.net", raw) != first
        assert len(_stored(tmp_path)) == 2

    def test_a_kept_mail_without_a_document_goes_after_a_while(self, session, tmp_path, monkeypatch):  # noqa: F811
        from app.config import settings

        monkeypatch.setattr(settings, "workdir", str(tmp_path))
        mail = session.get(InboundMail, inbound_mail.keep_collected(session, _OWNER, _mail("a@example.net")))
        inbound_mail.sweep(session)
        assert len(_stored(tmp_path)) == 1
        mail.received_at = datetime.now(timezone.utc) - timedelta(days=inbound_mail.KEEP_DAYS + 1)
        session.commit()
        inbound_mail.sweep(session)
        assert _stored(tmp_path) == [] and session.query(InboundMail).count() == 0


@pytest.mark.unit
def test_the_last_document_takes_the_mail_along(session, engine, pipeline):  # noqa: F811
    box = FakeMailbox(
        {1: _mail("a@example.net", ("a.pdf", "application/pdf", _PDF), ("b.pdf", "application/pdf", _PDF + b"2"))}
    )
    _account(session, is_active=True, collect_since=_SINCE, keep_mails=True)
    _collect(engine, session, box, pipeline)
    first, second = [row.id for row in session.query(FileRecord).order_by(FileRecord.id)]
    session.add(
        MailStamp(
            mail_id=1,
            sha256="0" * 64,
            token=b"x",
            stamped_at=datetime.now(timezone.utc),
            authority="x",
            issuer_state="granted",
        )
    )
    session.commit()

    assert inbound_mail.drop_originals_of_files(session, [first], keep_for_others=True) == []
    session.commit()
    assert inbound_mail.mail_of_document(session, second, _OWNER) is not None

    paths = inbound_mail.drop_originals_of_files(session, [second], keep_for_others=True)
    session.commit()
    assert len(paths) == 1
    for model in (InboundMail, InboundMailFile, MailStamp):
        assert session.query(model).count() == 0


@pytest.mark.unit
def test_the_download_in_steps_knows_the_switch(session):  # noqa: F811
    from app.imap_pipeline_download import _account_from_ref

    account = _account(session, is_active=True, collect_since=_SINCE, keep_mails=True)
    with patch("app.imap_pipeline_download._user_account_secret", return_value="x"):
        assert _account_from_ref(session, f"user_{_OWNER}_{account.id}")["keep_mails"] is True
        account.keep_mails = False
        session.commit()
        assert _account_from_ref(session, f"user_{_OWNER}_{account.id}")["keep_mails"] is False


@pytest.mark.integration
def test_the_switch_belongs_to_the_owner_of_the_mailbox(api, session):  # noqa: F811
    account = _account(session)
    url = f"/api/imap-accounts/{account.id}"
    assert api.client.get(url).json()["keep_mails"] is False
    assert api.client.put(url, json={"keep_mails": True}).json()["keep_mails"] is True
    assert api.client.put(url, json={"name": "Neu"}).json()["keep_mails"] is True
    api.owner = "other@example.net"
    assert api.client.put(url, json={"keep_mails": False}).status_code == 404
    session.expire_all()
    assert account.keep_mails is True
