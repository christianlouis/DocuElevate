"""Which optional features people use, for the operator's decision what to switch off (#1933).

Almost every feature leaves a row that only a person's action creates, so existing tables are the source. What
DocuElevate or the AI creates by itself does not count. The few features without such a row have a counter per month
in ``feature_usage``: a number and the last day, never an account, a search text or a document.

A new optional feature needs an entry in :data:`FEATURES`; ``tests/test_feature_usage.py`` checks this.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, null, or_
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app import models as m
from app.config import settings
from app.utils.cache import cache_get, cache_set
from app.utils.token_scopes import SCAN

logger = logging.getLogger(__name__)

UNUSED_AFTER = dt.timedelta(days=90)
COUNTING = "counting"
"""Row the migration writes: from this day on the counters run on this installation."""
_CACHE_KEY = "admin:feature-usage"
_CACHE_SECONDS = 60
_ORDER = ("candidate", "used", "early", "keep", "off")


@dataclass(frozen=True)
class Trace:
    """Rows that prove a person used a feature: when, by whom, and which rows count.

    ``standing`` marks something a person set up once and that works from then on, such as a webhook. The feature is
    in use as long as such a row exists, however old it is.
    """

    when: Any
    owner: Any
    where: Any = None
    standing: bool = False


@dataclass(frozen=True)
class Feature:
    """One optional feature.

    Attributes:
        key: Name in the translations (``admin.feature_usage.name.<key>``) and of the counter.
        since: Month in which DocuElevate first offered it, as its first day or the exact day.
        traces: Existing tables that show its use. Empty means that it is counted with :func:`record_use`.
        switch: Setting that turns it on, if there is one.
        keep: Never a candidate, because not needing it is the normal case or others depend on it.
    """

    key: str
    since: dt.date
    traces: tuple[Trace, ...] = ()
    switch: str | None = None
    keep: bool = False


def _day(month: int, day: int = 1) -> dt.date:
    return dt.date(2026, month, day)


FEATURES: tuple[Feature, ...] = (
    Feature("questions", _day(12, 21), (Trace(m.AttentionItem.answered_at, m.AttentionItem.answered_by),)),
    Feature("phone_app", _day(3), (Trace(m.MobileDevice.last_seen_at, m.MobileDevice.owner_id),)),
    Feature("upload", _day(3), (Trace(m.UploadBatch.created_at, m.UploadBatch.owner_id),)),
    Feature("split", _day(12, 16), (Trace(m.DocumentSplitProposal.reviewed_at, m.DocumentSplitProposal.reviewed_by),)),
    Feature("merge", _day(12, 21), (Trace(m.DocumentMergeProposal.resolved_at, m.DocumentMergeProposal.resolved_by),)),
    Feature("separator_sheets", _day(12, 19), (Trace(m.SeparatorSheet.created_at, m.SeparatorSheet.created_by),)),
    Feature(
        "tax_folder",
        _day(12, 19),
        (
            Trace(
                m.TaxItem.updated_at,
                m.TaxItem.owner_id,
                or_(m.TaxItem.source == "user", and_(m.TaxItem.source == "ai", m.TaxItem.status != "suggested")),
            ),
        ),
        switch="feature_tax_and_deadlines",
    ),
    Feature("tax_export", _day(12, 20), (Trace(m.TaxExport.created_at, m.TaxExport.owner_id),)),
    Feature("binder", _day(12, 21), (Trace(m.BinderExport.created_at, m.BinderExport.owner_id),)),
    Feature("properties", _day(12, 21), (Trace(m.PropertyYearSetting.updated_at, m.PropertyYearSetting.owner_id),)),
    Feature(
        "receipt_months",
        _day(12, 21),
        (
            Trace(m.ReceiptMonth.updated_at, m.ReceiptMonth.owner_id),
            Trace(
                m.ReceiptReminder.updated_at,
                m.ReceiptReminder.owner_id,
                m.ReceiptReminder.enabled.is_(True),
                standing=True,
            ),
        ),
    ),
    Feature(
        "payments",
        _day(12, 22),
        (
            Trace(
                m.PaymentLink.updated_at,
                m.PaymentLink.owner_id,
                or_(m.PaymentLink.rule == "user", m.PaymentLink.status == "rejected"),
            ),
        ),
    ),
    Feature(
        "bank",
        _day(12, 21),
        (
            Trace(m.BankConnection.last_fetch_at, m.BankConnection.owner_id, standing=True),
            Trace(m.FinancialAccount.created_at, m.FinancialAccount.owner_id),
        ),
    ),
    Feature(
        "contracts",
        _day(12, 21),
        (
            Trace(
                m.Contract.updated_at,
                m.Contract.owner_id,
                or_(m.Contract.source == "user", m.Contract.status == "dismissed"),
            ),
        ),
    ),
    Feature(
        "projects",
        _day(12, 22),
        (
            Trace(
                m.Project.updated_at,
                m.Project.owner_id,
                or_(m.Project.source == "user", m.Project.status != "suggested"),
            ),
        ),
    ),
    Feature(
        "matters",
        _day(12, 25),
        (
            Trace(
                m.Matter.updated_at,
                m.Matter.owner_id,
                or_(m.Matter.state_source == "user", m.Matter.title_source == "user"),
            ),
            Trace(
                m.AttentionItem.answered_at,
                m.AttentionItem.answered_by,
                m.AttentionItem.kind == "matter",
            ),
        ),
    ),
    Feature("own_letters", _day(12, 25), (Trace(m.LetterDraft.updated_at, m.LetterDraft.owner_id),)),
    Feature(
        "tribes",
        _day(3),
        (
            Trace(m.TribeInvitation.created_at, m.TribeInvitation.invited_by),
            Trace(
                m.TribeInvitation.accepted_at,
                m.TribeInvitation.invited_by,
                m.TribeInvitation.revoked_at.is_(None),
                standing=True,
            ),
        ),
    ),
    Feature(
        "pdf_passwords",
        _day(12, 15),
        (
            Trace(m.PdfPassword.created_at, m.PdfPassword.owner_id),
            Trace(m.PdfPassword.last_used_at, m.PdfPassword.owner_id),
        ),
    ),
    Feature(
        "topic_folders",
        _day(12, 20),
        (
            Trace(
                m.UserProfile.updated_at, m.UserProfile.user_id, m.UserProfile.topic_folders.isnot(None), standing=True
            ),
            Trace(
                m.TribeSettings.updated_at,
                m.TribeSettings.updated_by,
                m.TribeSettings.topic_folders.isnot(None),
                standing=True,
            ),
        ),
    ),
    Feature(
        "context_profile",
        _day(12, 21),
        (Trace(m.UserContextProfile.updated_at, m.UserContextProfile.owner_id, standing=True),),
    ),
    Feature("corrections", _day(12, 21), (Trace(m.MetadataCorrection.created_at, m.MetadataCorrection.owner_id),)),
    Feature("branding", _day(12, 24), (Trace(m.Branding.updated_at, m.Branding.updated_by, standing=True),)),
    Feature(
        "login_linking", _day(12, 24), (Trace(m.LoginIdentity.created_at, m.LoginIdentity.owner_id, standing=True),)
    ),
    Feature(
        "assistants",
        _day(12, 22),
        (Trace(m.McpOAuthGrant.last_used_at, m.McpOAuthGrant.owner_id),),
        switch="mcp_remote_enabled",
    ),
    Feature(
        "api_tokens",
        _day(3),
        (
            Trace(
                m.ApiToken.last_used_at,
                m.ApiToken.owner_id,
                # The phone app and scan apps have their own lines.
                and_(
                    m.ApiToken.name.notlike("Mobile App%"),
                    or_(m.ApiToken.scopes.is_(None), m.ApiToken.scopes != f'["{SCAN}"]'),
                ),
            ),
        ),
    ),
    Feature(
        "scan_apps",
        _day(12, 24),
        (Trace(m.ApiToken.last_used_at, m.ApiToken.owner_id, m.ApiToken.scopes == f'["{SCAN}"]'),),
        switch="scan_app_intake_enabled",
    ),
    Feature("mail_address", _day(12, 24), (Trace(m.InboundMail.received_at, m.InboundMail.owner_id),)),
    Feature(
        "sftp",
        _day(12, 21),
        (Trace(m.SftpCredential.last_login_at, m.SftpCredential.owner_id),),
        switch="sftp_intake_enabled",
    ),
    Feature("paperless_import", _day(12, 21), (Trace(m.PaperlessImportJob.created_at, m.PaperlessImportJob.owner_id),)),
    Feature("archive_sort", _day(12, 21), (Trace(m.ArchiveSortRun.created_at, m.ArchiveSortRun.owner_id),)),
    Feature(
        "webhook_destination",
        _day(12, 24),
        (
            Trace(
                m.OutgoingWebhookCall.created_at,
                m.OutgoingWebhookCall.owner_id,
                m.OutgoingWebhookCall.is_test.is_(False),
            ),
        ),
    ),
    Feature("letter_look", _day(12, 29), (Trace(m.LetterLook.updated_at, m.LetterLook.owner_id),)),
    Feature("letter_font", _day(12, 29), (Trace(m.LetterFont.created_at, m.LetterFont.owner_id),)),
    Feature("letter_sender", _day(12, 29), (Trace(m.LetterSender.updated_at, m.LetterSender.owner_id),)),
    Feature("letter_text", _day(12, 29), (Trace(m.LetterText.created_at, m.LetterText.owner_id),)),
    Feature("letter_signature", _day(12, 29), (Trace(m.LetterSignature.updated_at, m.LetterSignature.owner_id),)),
    Feature("letters", _day(12, 24), (Trace(m.SentLetter.confirmed_at, m.SentLetter.owner_id),)),
    Feature(
        "notification_channels",
        _day(3, 9),
        (
            Trace(
                m.UserNotificationTarget.updated_at,
                m.UserNotificationTarget.owner_id,
                m.UserNotificationTarget.is_active.is_(True),
                standing=True,
            ),
        ),
        switch="feature_notification_channels",
    ),
    # Counted, because they leave no row.
    Feature("search", _day(3), switch="enable_search", keep=True),
    Feature("ask_archive", _day(12, 24), switch="feature_document_chat"),
    Feature("similar", _day(3), switch="vector_index_enabled"),
    Feature("duplicates", _day(3)),
    Feature("translate", _day(3)),
    Feature("calendar_feed", _day(12, 19), switch="feature_tax_and_deadlines"),
    Feature("graphql", _day(3), switch="feature_graphql"),
    # Off on a new installation.
    Feature(
        "comments",
        _day(3, 21),
        (
            Trace(m.DocumentComment.created_at, m.DocumentComment.user_id),
            Trace(m.DocumentAnnotation.created_at, m.DocumentAnnotation.user_id),
        ),
        switch="feature_comments_annotations",
    ),
    Feature(
        "sharing",
        _day(3, 8),
        (
            Trace(m.FileShare.created_at, m.FileShare.owner_id, standing=True),
            Trace(m.SharedLink.created_at, m.SharedLink.owner_id),
            Trace(m.StorageLink.created_at, m.StorageLink.owner_id),
        ),
        switch="feature_sharing",
    ),
    Feature(
        "document_mail",
        _day(12, 29),
        (Trace(m.SentMail.created_at, m.SentMail.owner_id),),
        switch="feature_document_mail",
    ),
    Feature(
        "saved_searches",
        _day(3),
        (Trace(m.SavedSearch.updated_at, m.SavedSearch.user_id, standing=True),),
        switch="feature_saved_searches",
    ),
    Feature(
        "user_pipelines",
        _day(3, 9),
        (Trace(m.Pipeline.updated_at, m.Pipeline.owner_id, m.Pipeline.owner_id.isnot(None), standing=True),),
        switch="feature_user_pipelines",
    ),
    Feature(
        "event_webhooks",
        _day(3),
        (Trace(m.WebhookConfig.updated_at, None, m.WebhookConfig.is_active.is_(True), standing=True),),
        switch="webhook_enabled",
    ),
    Feature(
        "automation_hooks",
        _day(3, 9),
        (
            Trace(
                m.AutomationHook.updated_at,
                m.AutomationHook.owner_id,
                m.AutomationHook.is_active.is_(True),
                standing=True,
            ),
        ),
        switch="automation_hooks_enabled",
    ),
    Feature(
        "referrals",
        _day(12, 24),
        (Trace(m.Referral.created_at, m.Referral.owner_id),),
        switch="referral_program_enabled",
    ),
    # Not needing these is the normal case, or others depend on them.
    Feature(
        "emergency_folder",
        _day(12, 24),
        (Trace(m.EmergencyContact.created_at, m.EmergencyContact.owner_id, standing=True),),
        switch="feature_emergency_folder",
        keep=True,
    ),
    Feature(
        "privacy_rules",
        _day(12),
        (
            Trace(
                m.PrivacyRuleModel.updated_at,
                m.PrivacyRuleModel.owner_id,
                m.PrivacyRuleModel.enabled.is_(True),
                standing=True,
            ),
        ),
        keep=True,
    ),
    Feature(
        "sign_in_protection",
        _day(12, 24),
        (
            Trace(m.LocalUserPasskey.created_at, m.LocalUserPasskey.local_user_id, standing=True),
            Trace(m.LocalUserPasskey.last_used_at, m.LocalUserPasskey.local_user_id),
            Trace(m.LocalUserTotp.confirmed_at, m.LocalUserTotp.local_user_id, standing=True),
        ),
        keep=True,
    ),
    Feature(
        "qr_login",
        _day(3, 16),
        (Trace(m.QRLoginChallenge.claimed_at, m.QRLoginChallenge.user_id),),
        switch="qr_login_enabled",
        keep=True,
    ),
)

COUNTED = frozenset(feature.key for feature in FEATURES if not feature.traces)


# ---------------------------------------------------------------------------
# Counting
# ---------------------------------------------------------------------------


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _start_counting(db: Session) -> None:
    """Note once on which day this installation began to count, so that nothing is called unused too early."""
    _insert(db, {"feature": COUNTING, "month": "start", "uses": 0, "last_used_on": _today()}, on_conflict=None)


def _insert(db: Session, values: dict[str, Any], on_conflict: dict[str, Any] | None) -> None:
    insert: Any = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
    statement = insert(m.FeatureUsage).values(**values)
    key = ["feature", "month"]
    if on_conflict is None:
        db.execute(statement.on_conflict_do_nothing(index_elements=key))
    else:
        db.execute(statement.on_conflict_do_update(index_elements=key, set_=on_conflict))


def counted(db: Session, name: str) -> int:
    """Return how often *name* was counted this month."""
    row = db.query(m.FeatureUsage.uses).filter_by(feature=name, month=f"{_today():%Y-%m}").scalar()
    return int(row or 0)


def count_up(db: Session, name: str) -> None:
    """Add one to the counter *name* of this month. The caller commits."""
    today = _today()
    _insert(
        db,
        {"feature": name, "month": f"{today:%Y-%m}", "uses": 1, "last_used_on": today},
        on_conflict={"uses": m.FeatureUsage.uses + 1, "last_used_on": today},
    )


def record_use(feature: str) -> None:
    """Count one use of *feature* in this month. Never raises, so counting cannot stop what it counts."""
    from app.database import SessionLocal

    if feature not in COUNTED:
        logger.warning("Feature %r has no counter", feature)
        return
    try:
        with SessionLocal() as db:
            _start_counting(db)
            count_up(db, feature)
            db.commit()
    except Exception as exc:  # noqa: BLE001 - counting must never stop the work it counts
        logger.warning("Could not count the use of %s: %s", feature, type(exc).__name__)


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def _as_date(value: Any) -> dt.date | None:
    return value.date() if isinstance(value, dt.datetime) else value


def _traced(db: Session, feature: Feature) -> tuple[dt.date | None, int | None, bool]:
    """Return the last day of use, the number of accounts and whether something set up is still at work."""
    last: dt.date | None = None
    accounts: set[str] = set()
    known = standing = False
    for trace in feature.traces:
        owner = trace.owner if trace.owner is not None else null()
        query = db.query(owner, func.max(trace.when)).filter(trace.when.isnot(None))
        if trace.where is not None:
            query = query.filter(trace.where)
        if trace.owner is not None:
            known = True
            query = query.group_by(trace.owner)
        for name, when in query:
            day = _as_date(when)
            if day is not None:
                last = max(last or day, day)
                standing = standing or trace.standing
                if name is not None:
                    accounts.add(str(name))
    return last, len(accounts) if known else None, standing


def _status(
    feature: Feature, last: dt.date | None, standing: bool, offered_since: dt.date | None, today: dt.date
) -> str:
    if feature.switch is not None and not getattr(settings, feature.switch):
        return "off"
    if standing or (last is not None and today - last <= UNUSED_AFTER):
        return "used"
    if feature.keep:
        return "keep"
    if offered_since is None or today - offered_since < UNUSED_AFTER:
        return "early"
    return "candidate"


def feature_overview(db: Session) -> list[dict[str, Any]]:
    """Return every feature with its last use, number of accounts and assessment, candidates first.

    The numbers cover the whole installation, so only the operator may see them. They hold no name of an account.
    ``accounts`` is ``None`` for features that are only counted in total.
    """
    cached = cache_get(_CACHE_KEY)
    if cached is not None:
        rows = [{**row, "last_used": row["last_used"] and dt.date.fromisoformat(row["last_used"])} for row in cached]
    else:
        counters = {
            str(key): _as_date(day)
            for key, day in db.query(m.FeatureUsage.feature, func.max(m.FeatureUsage.last_used_on)).group_by(
                m.FeatureUsage.feature
            )
        }
        if COUNTING not in counters:
            _start_counting(db)
            db.commit()
        started = _as_date(
            db.query(func.min(m.FileRecord.created_at)).execution_options(**{m.INCLUDE_TRASHED: True}).scalar()
        )
        rows = []
        for feature in FEATURES:
            last, accounts, standing = (
                _traced(db, feature) if feature.traces else (counters.get(feature.key), None, False)
            )
            # Offered here since the feature exists, but not before this installation (and its counter) did.
            begins = [feature.since, started, *([] if feature.traces else [counters.get(COUNTING)])]
            known = [day for day in begins if day is not None]
            offered_since = max(known) if len(known) == len(begins) else None
            rows.append(
                {
                    "key": feature.key,
                    "last_used": last,
                    "accounts": accounts,
                    "status": _status(feature, last, standing, offered_since, _today()),
                }
            )
        cache_set(
            _CACHE_KEY,
            [{**row, "last_used": row["last_used"] and row["last_used"].isoformat()} for row in rows],
            ttl=_CACHE_SECONDS,
        )
    rows.sort(key=lambda row: (_ORDER.index(row["status"]), -(row["last_used"] or dt.date.min).toordinal(), row["key"]))
    return rows
