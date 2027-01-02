# app/models.py

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy import event as _sa_event
from sqlalchemy import (
    false as sa_false,
)
from sqlalchemy import (
    true as sa_true,
)
from sqlalchemy.orm import ORMExecuteState as _ORMExecuteState
from sqlalchemy.orm import Session as _SaSession
from sqlalchemy.orm import validates as _validates
from sqlalchemy.orm import with_loader_criteria as _with_loader_criteria

from app.database import Base
from app.utils.tribe_colors import DEFAULT_COLOR, pick_color

# Foreign key constants
_FILES_ID_FK = "files.id"
_PIPELINES_ID_FK = "pipelines.id"
_ROUTING_RULES_TABLE = "pipeline_routing_rules"

DEFAULT_TENANT_ID = "default"
QUARANTINE_TRIBE_ID = "default-quarantine"


class Tenant(Base):
    """Hard security boundary for independent DocuElevate customers."""

    __tablename__ = "tenants"

    id = Column(String(64), primary_key=True)
    name = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class CredentialCheckState(Base):
    """Shared, transactional state for scheduled credential checks."""

    __tablename__ = "credential_check_states"

    id = Column(Integer, primary_key=True)
    service_name = Column(String(120), nullable=False, unique=True, index=True)
    failure_count = Column(Integer, nullable=False, default=0, server_default="0")
    recovered = Column(Boolean, nullable=False, default=False, server_default="0")
    last_notified_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class Tribe(Base):
    """Collaboration boundary inside exactly one tenant."""

    __tablename__ = "tribes"

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_tribes_tenant_name"),)


class TribeMembership(Base):
    """User membership and delegated role within a Tribe."""

    __tablename__ = "tribe_memberships"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    role = Column(String(32), nullable=False, default="member", server_default="member")
    # Compartment colour of this person in this Tribe, a key of TRIBE_COLORS. Set before the first flush.
    color = Column(String(16), nullable=False, server_default=DEFAULT_COLOR)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("tribe_id", "user_id", name="uq_tribe_memberships_tribe_user"),)


@_sa_event.listens_for(_SaSession, "before_flush")
def _assign_tribe_colors(session: _SaSession, _flush_context: object, _instances: object) -> None:
    """Give new Tribe members a colour nobody in their Tribe has yet."""
    new = [row for row in session.new if isinstance(row, TribeMembership) and not row.color]
    if not new:
        return
    used: dict[str, list[str]] = {}
    with session.no_autoflush:
        for row in new:
            tribe_id = str(row.tribe_id)
            if tribe_id not in used:
                stored = session.query(TribeMembership.color).filter(TribeMembership.tribe_id == tribe_id)
                used[tribe_id] = [color for (color,) in stored]
            row.color = pick_color(used[tribe_id])
            used[tribe_id].append(row.color)


class TribeDeparture(Base):
    """Somebody was removed from a Tribe, and these documents of theirs went along (#2113).

    ``file_ids`` is a JSON list. It is kept so that the move can be taken back (``docuelevate tribe-departures``).
    ``tribe_id`` is no foreign key: the entry stays when the Tribe is deleted.
    """

    __tablename__ = "tribe_departures"

    id = Column(Integer, primary_key=True, index=True)
    tribe_id = Column(String(64), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    role = Column(String(32), nullable=False)
    removed_by = Column(String, nullable=True)
    file_ids = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    undone_at = Column(DateTime(timezone=True), nullable=True)


class TribeInvitation(Base):
    """Auditable, revocable invitation into exactly one Tribe."""

    __tablename__ = "tribe_invitations"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False, index=True)
    invitee_id = Column(String, nullable=False, index=True)
    role = Column(String(32), nullable=False, default="member", server_default="member")
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    invited_by = Column(String, nullable=False, index=True)
    accepted_by = Column(String, nullable=True, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class AppWelcome(Base):
    """How far an invited member without a login has come on the way into the app (#1595)."""

    __tablename__ = "app_welcomes"

    id = Column(Integer, primary_key=True)
    invitation_id = Column(Integer, ForeignKey("tribe_invitations.id", ondelete="CASCADE"), nullable=False, unique=True)
    link_hash = Column(String(64), nullable=False, unique=True)
    locale = Column(String(10), nullable=False)
    clicked_at = Column(DateTime(timezone=True), nullable=True)
    code_hash = Column(String(64), nullable=True, unique=True)
    code_expires_at = Column(DateTime(timezone=True), nullable=True)
    code_sent_at = Column(DateTime(timezone=True), nullable=True)
    reminded_at = Column(DateTime(timezone=True), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TribeSettings(Base):
    """AI settings a Tribe admin sets for the whole Tribe (#1431).

    ``ai_default_enabled`` is the default for members without their own choice
    (NULL = instance default ``AI_PROCESSING_DEFAULT_ENABLED``). AI is opt-out, so
    the instance default is on. ``tribe_source_ai_policy`` decides AI for files
    from the Tribe's shared sources whose recipients are not certain: ``default_on``
    (AI unless a person it may be for objected) or ``all_consent`` (no AI until the
    recipients are known). Known recipients decide themselves: all must allow it.

    ``ai_key_*`` holds an AI key for the whole Tribe (#1431, step 3). Members
    without their own key use it instead of the instance key. ``ai_key_provider``
    is ``openai`` or ``anthropic`` (set by a Tribe admin, model from the offered
    list) or ``instance`` (set by an instance admin: the instance's own AI
    endpoint with a separate key and optional model, e.g. a LiteLLM key that
    routes to a different provider account). The key is stored encrypted.
    """

    __tablename__ = "tribe_settings"

    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), primary_key=True)
    ai_default_enabled = Column(Boolean, nullable=True)
    tribe_source_ai_policy = Column(String(20), nullable=False, default="default_on", server_default="default_on")
    ai_key_provider = Column(String(20), nullable=True)
    ai_key_model = Column(String(200), nullable=True)
    ai_key_encrypted = Column(Text, nullable=True)
    # Default topic folders for members without their own list (#1609): JSON list of names.
    topic_folders = Column(Text, nullable=True)
    # Default filing structure for members without their own choice (#1617): simple / recommended, NULL = simple.
    filing_structure = Column(String(20), nullable=True)
    # On: a letter addressed only to other members is also filed in its owner's own storage.
    file_owner_copies = Column(Boolean, nullable=False, default=True, server_default=sa_true())
    ai_key_set_by = Column(String, nullable=True)
    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Branding(Base):
    """The own look of the instance or of one Tribe (#1442). NULL means "as the instance", or the built-in look.

    ``scope`` is ``instance`` or the id of the Tribe. The two ``tribes_*`` switches only count in the row of the
    instance: whether Tribes may have a look of their own, and whether people who are not signed in may see it
    (own sign-in address, invitations, shared links).
    """

    __tablename__ = "branding"

    scope = Column(String(64), primary_key=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=True, unique=True)
    product_name = Column(String(40), nullable=True)
    accent = Column(String(7), nullable=True)
    neutral = Column(String(7), nullable=True)
    font = Column(String(30), nullable=True)
    corners = Column(String(10), nullable=True)
    footer_text = Column(String(200), nullable=True)
    support_url = Column(String(500), nullable=True)
    login_slug = Column(String(40), nullable=True, unique=True)
    logo_id = Column(String(32), nullable=True)
    logo_dark_id = Column(String(32), nullable=True)
    icon_id = Column(String(32), nullable=True)
    font_id = Column(String(32), nullable=True)
    tribes_allowed = Column(Boolean, nullable=False, default=True, server_default=sa_true())
    tribes_public = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BrandingFile(Base):
    """An uploaded logo, icon or font (#1442). Served to everyone who knows its random id, so never anything private."""

    __tablename__ = "branding_files"

    id = Column(String(32), primary_key=True)
    scope = Column(String(64), ForeignKey("branding.scope", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(10), nullable=False)
    content_type = Column(String(50), nullable=False)
    data = Column(LargeBinary, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TribeSubscription(Base):
    """The package of one Tribe (#1503). A Tribe without a row has none, and its members keep their own plan.

    ``status`` is ``trial``, ``active`` or ``ended``. A Tribe the operator marks as ``free_of_charge`` is never
    billed and never ends.
    """

    __tablename__ = "tribe_subscriptions"

    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), primary_key=True)
    plan_id = Column(String(50), nullable=False)
    status = Column(String(20), nullable=False)
    billing_cycle = Column(String(10), nullable=False, default="monthly", server_default="monthly")
    period_start = Column(DateTime(timezone=True), nullable=True)
    trial_ends_at = Column(DateTime(timezone=True), nullable=True)
    free_of_charge = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    stripe_customer_id = Column(String(64), nullable=True, index=True)
    stripe_subscription_id = Column(String(64), nullable=True, index=True)
    # Billing contact: the Tribe admin who started the package. Emptied when that account is deleted.
    contact_id = Column(String, nullable=True)
    # Set when the admins were told that the Tribe is above its fair-use number; emptied when it is below again.
    fair_use_noticed_at = Column(DateTime(timezone=True), nullable=True)
    # Since when the Tribe can only read (#1504), and the last reminder that went out (see app/utils/tribe_trial.py).
    ended_at = Column(DateTime(timezone=True), nullable=True)
    reminder_stage = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReferralCode(Base):
    """The code in the link with which a person recommends DocuElevate (``/r/<code>``)."""

    __tablename__ = "referral_codes"

    owner_id = Column(String, primary_key=True)
    code = Column(String(16), nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Referral(Base):
    """An account that came through the link of ``owner_id``, see app/services/referrals.py."""

    __tablename__ = "referrals"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    # The new account. Emptied when it is deleted.
    referred_id = Column(String, nullable=True, unique=True)
    # joined, paid, rewarded or void
    state = Column(String(10), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    # When the waiting time was over and the new customer still paid.
    checked_at = Column(DateTime(timezone=True), nullable=True)
    rewarded_at = Column(DateTime(timezone=True), nullable=True)


class TribeUsageDaily(Base):
    """What a Tribe used on one day, one row per kind of service (#1506). Numbers only, see app/utils/tribe_usage.py.

    ``service`` is ``documents``, ``ai:<model>`` or ``ocr:<provider>``. ``owner_id`` is only filled for work that
    belongs to no Tribe. ``tribe_id`` is no foreign key: what a deleted Tribe has cost stays in the sums.
    """

    __tablename__ = "tribe_usage_daily"
    __table_args__ = (
        UniqueConstraint("day", "tribe_id", "owner_id", "service", "own_key", name="uq_tribe_usage_daily_row"),
        Index("ix_tribe_usage_daily_tribe_day", "tribe_id", "day"),
    )

    id = Column(Integer, primary_key=True)
    day = Column(Date, nullable=False)
    tribe_id = Column(String(64), nullable=False, default="", server_default="")
    owner_id = Column(String(255), nullable=False, default="", server_default="")
    service = Column(String(160), nullable=False)
    # Paid by an account's or a Tribe's own provider account, so it costs the operator nothing.
    own_key = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    documents = Column(Integer, nullable=False, default=0, server_default="0")
    pages = Column(Integer, nullable=False, default=0, server_default="0")
    calls = Column(Integer, nullable=False, default=0, server_default="0")
    input_tokens = Column(BigInteger, nullable=False, default=0, server_default="0")
    output_tokens = Column(BigInteger, nullable=False, default=0, server_default="0")
    cost_cents = Column(Float, nullable=False, default=0.0, server_default="0")
    # Calls whose cost is not known, because the price table or the provider's answer has a gap.
    unpriced = Column(Integer, nullable=False, default=0, server_default="0")


class FeatureUsage(Base):
    """How often a feature that leaves no other trace was used, one row per feature and month (#1933).

    Numbers only: no account, no search text, no document. See app/utils/feature_usage.py.
    """

    __tablename__ = "feature_usage"

    feature = Column(String(40), primary_key=True)
    month = Column(String(7), primary_key=True)  # YYYY-MM
    uses = Column(Integer, nullable=False, default=0, server_default="0")
    last_used_on = Column(Date, nullable=False)


class DocumentMetadata(Base):
    __tablename__ = "documents"

    id = Column(Integer, primary_key=True, index=True)
    filename = Column(String, unique=True, index=True)
    sender = Column(String)
    recipient = Column(String)
    tags = Column(String)
    summary = Column(String)


class PdfPasswordPreference(Base):
    """No row means the account has not opted into saving successful manual inputs."""

    __tablename__ = "pdf_password_preferences"

    owner_id = Column(String, primary_key=True)
    auto_save = Column(Boolean, nullable=False, default=False, server_default="0")


class PdfPassword(Base):
    """Encrypted, account-scoped password for protected incoming documents."""

    __tablename__ = "pdf_passwords"
    # Stale IDs from an open unlock form must never select a replacement password.
    __table_args__ = (
        UniqueConstraint("owner_id", "label", name="uq_pdf_passwords_owner_label"),
        {"sqlite_autoincrement": True},
    )

    id = Column(Integer, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    label = Column(String(120), nullable=False)
    password_encrypted = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    use_count = Column(Integer, nullable=False, default=0, server_default="0")


class FileRecord(Base):
    __tablename__ = "files"

    id = Column(Integer, primary_key=True, index=True)

    # Owner identifier for multi-user mode.
    # Stores the user's unique identifier (e.g. email or OAuth sub claim).
    # NULL means the file belongs to the shared/global space (single-user mode).
    owner_id = Column(String, nullable=True, index=True)

    # Trusted source integration provenance.  This is populated only by the
    # ingestion tasks (never from a delivery request), so destination
    # size-policy overrides can safely target selected source integrations.
    source_integration_id = Column(
        Integer,
        ForeignKey("user_integrations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Set when the source that kept this file away from AI is deleted: deleting the
    # source nulls ``source_integration_id`` (SET NULL), so its AI block must be
    # kept on the file itself. A locked file never goes to AI or cloud OCR.
    ai_source_locked = Column(Boolean, nullable=False, default=False, server_default=sa_false())

    # Every document is bound to one Tribe inside one tenant before it can be
    # exposed.  Server defaults keep direct/offline record creation safe by
    # placing it in the non-member quarantine; normal ingestion assigns the
    # owner's personal/shared Tribe explicitly.
    tenant_id = Column(
        String(64),
        ForeignKey("tenants.id"),
        nullable=False,
        default=DEFAULT_TENANT_ID,
        server_default=DEFAULT_TENANT_ID,
        index=True,
    )
    tribe_id = Column(
        String(64),
        ForeignKey("tribes.id"),
        nullable=False,
        default=QUARANTINE_TRIBE_ID,
        server_default=QUARANTINE_TRIBE_ID,
        index=True,
    )

    # The Tribe whose package this document counts against (#1503). It says nothing about who may see the
    # document. NULL = counted for the owner, as before packages per Tribe.
    billing_tribe_id = Column(String(64), nullable=True, index=True)
    # The Tribe the owner uploaded this document to. It moves there after the privacy checks (#1844); until then it
    # stays in the owner's personal space. NULL = nothing to move.
    filing_tribe_id = Column(String(64), nullable=True)
    # Set when the document was counted in tribe_usage_daily (#1506), so reprocessing never counts it again.
    usage_booked_at = Column(DateTime(timezone=True), nullable=True)

    # Hash of the file content (e.g. SHA-256)
    # Note: duplicates are allowed so filehash is not unique
    filehash = Column(String, index=True, nullable=False)

    # The name of the file as it was originally uploaded (if known)
    original_filename = Column(String)

    # The name/path we store on disk (e.g. /workdir/tmp/<uuid>.pdf)
    local_filename = Column(String, nullable=False)

    # Immutable original copy path (e.g. /workdir/original/<uuid>.pdf)
    # This is the first copy made when the file is ingested
    original_file_path = Column(String)
    # The photo, Office file or mail text as it was sent, when the original is the PDF made from it
    # (app.utils.sent_files). NULL = the original is what was sent, or the document is older than this column.
    sent_file_path = Column(String, nullable=True)

    # Processed copy path (e.g. /workdir/processed/2024-01-01_Invoice.pdf)
    # This is the final file with embedded metadata before upload
    processed_file_path = Column(String)

    # Size of the file in bytes
    file_size = Column(Integer, nullable=False)

    # MIME type or extension (optional)
    mime_type = Column(String, index=True)

    # Deduplication tracking: True if this file is a duplicate of another file
    # When a duplicate is detected, this file record is created but marked as duplicate
    is_duplicate = Column(Boolean, default=False, nullable=False, index=True)

    # Legal hold prevents destructive deletion while records are under review or retention.
    legal_hold = Column(Boolean, default=False, nullable=False, index=True)

    # Owner-controlled privacy boundary.  False means the document may be
    # visible to other authorised members of its tenant/tribe; True means
    # only the document owner (or an explicit public share link) may read it.
    is_private = Column(Boolean, default=False, server_default="0", nullable=False, index=True)

    # Explicit owner choice.  NULL keeps the file under automatic privacy
    # rules; True/False pins the corresponding private flag until the owner
    # returns the file to automatic handling.
    privacy_manual_override = Column(Boolean, nullable=True)

    # Protection level (#1577): A, B, C, D1, D2 or E; NULL = not classified yet (agents treat it like D2).
    # The source is "derived" (rules), "ai_raised" or "manual"; a manual level is never changed automatically.
    protection_level = Column(String(2), nullable=True, index=True)
    protection_level_source = Column(String(20), nullable=True)

    # If this is a duplicate, record the ID of the original file for reference
    duplicate_of_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=True)

    # Set on a document that was cut out of a stack scan: the id of that scan (#1355)
    split_parent_id = Column(Integer, nullable=True, index=True)

    # Tribe sources without a fixed user: ``tribe_intake`` marks a document that came
    # in through the shared intake of its Tribe; ``assignment_pending`` keeps it in the
    # Tribe inbox until a separator sheet or a Tribe admin names the people it is for.
    tribe_intake = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    assignment_pending = Column(Boolean, nullable=False, default=False, server_default=sa_false(), index=True)
    # Whether the text names the people a document of the shared intake is for: "clear" or "unclear",
    # NULL = not checked yet. The people are in ``intake_people``; they decide about AI (#1431).
    intake_people_state = Column(String(16), nullable=True)

    # Full OCR/extracted text for full-text search and RAG
    ocr_text = Column(Text, nullable=True)

    # AI-assessed quality score for the OCR/extracted text (0–100; NULL = not yet assessed)
    ocr_quality_score = Column(Integer, nullable=True)

    # AI-extracted metadata stored as JSON string (filename, tags, title, sender, etc.)
    ai_metadata = Column(Text, nullable=True)
    ai_quality_level = Column(String(30), nullable=True)

    # Human-readable document title from AI metadata
    document_title = Column(String, nullable=True)

    # PDF/A archival variant paths (generated when ENABLE_PDFA_CONVERSION is True)
    original_pdfa_path = Column(String, nullable=True)  # PDF/A copy of the original ingested file
    processed_pdfa_path = Column(String, nullable=True)  # PDF/A copy of the processed file
    scan_archive_path = Column(String, nullable=True)  # Validated PDF/A-2u scan, never sent to destinations

    # How the pages must stand, relative to the original: a JSON list of clockwise angles, or an object when a person
    # did more than turning them (app.utils.page_turns).
    # NULL = nobody turned a page, the automatic orientation decides.
    page_turns = Column(Text, nullable=True)
    # Who chose this; the version made from them names this person.
    page_turns_by = Column(String(255), nullable=True)

    # Lines a person corrected in the recognized text: JSON (app.utils.text_corrections). NULL = none.
    text_corrections = Column(Text, nullable=True)
    text_corrections_by = Column(String(255), nullable=True)

    # Level of the weakest electronic signature and what is known about each (app.services.document_signatures).
    # NULL = not signed, or not looked at yet.
    signature_level = Column(String(20), nullable=True, index=True)
    signature_report = Column(Text, nullable=True)

    # Pre-computed text embedding vector stored as JSON array of floats
    embedding = Column(Text, nullable=True)
    # Provider and model that made ``embedding`` ("api:<model>" or "local:<model>@<rev>");
    # NULL for vectors written before this was recorded (API vectors).
    embedding_model = Column(String(160), nullable=True, index=True)

    # Processing pipeline assigned to this file (NULL = use system default)
    pipeline_id = Column(Integer, ForeignKey(_PIPELINES_ID_FK), nullable=True, index=True)

    # Why the current processing profile was selected.
    pipeline_assignment_source = Column(String(50), nullable=True, index=True)
    pipeline_routing_rule_id = Column(Integer, ForeignKey(f"{_ROUTING_RULES_TABLE}.id"), nullable=True, index=True)
    pipeline_assignment_reason = Column(Text, nullable=True)

    # Immutable snapshot of the ordered, enabled processing-profile steps that
    # applied when processing started.  Status and retry behavior use this
    # snapshot rather than a pipeline that may later be edited.
    workflow_plan = Column(Text, nullable=True)
    workflow_plan_version = Column(Integer, nullable=False, default=1, server_default="1")

    # Detected document language (ISO 639-1 code, e.g. "de", "en", "fr")
    # Extracted from AI metadata during processing; cached here for fast access.
    detected_language = Column(String(10), nullable=True)

    # Default-language translation of the extracted text.
    # Stored when the detected language differs from the user's/system default
    # document language.  Only the original text and this translation are persisted;
    # other languages are translated on the fly via the AI provider.
    default_language_text = Column(Text, nullable=True)

    # ISO 639-1 code of the default-language translation stored above (e.g. "en").
    default_language_code = Column(String(10), nullable=True)

    # Durable, private checkpoint for long default-language translations.  The
    # JSON value contains only chunk metadata and completed translated chunks;
    # default_language_text remains NULL until every chunk has succeeded.
    translation_checkpoint = Column(Text, nullable=True)

    # Page numbering check (#1399): "complete", "incomplete" or "unknown" (no numbering found);
    # NULL until checked. The detail holds the JSON verdict from app.utils.page_completeness.
    page_completeness = Column(String(20), nullable=True, index=True)
    page_completeness_detail = Column(Text, nullable=True)

    # A complete rescan that replaces this incomplete file (#1399). A superseded file
    # stays stored but leaves the documents list, search and delivery until restored.
    superseded_by_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    superseded_at = Column(DateTime(timezone=True), nullable=True)

    # Trash (#1706): a deleted file keeps its row until TRASH_RETENTION_DAYS have passed.  Every ORM SELECT leaves
    # trashed rows out (app.utils.trash); only the trash page, restore and the purge job ask for them explicitly.
    deleted_at = Column(DateTime(timezone=True), nullable=True, index=True)
    deleted_by = Column(String, nullable=True)
    # A deleted stack whose received file stays as proof for the letters made from it (#2083, app.utils.kept_originals).
    # ``deleted_at`` stays set as well, so it is hidden everywhere.
    kept_as_proof_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # Set when an old record was relinked to its stored original (#1780). The document reached its destinations
    # long ago, so processing it again adds text and metadata but sends nothing out.
    delivery_suppressed = Column(Boolean, nullable=False, default=False, server_default=sa_false())

    # When the facts backfill (#1528) last looked for dates in this older document; NULL = never.
    facts_checked_at = Column(DateTime(timezone=True), nullable=True)

    # Timestamp when we inserted this record
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class FileDestinationLink(Base):
    """Where a delivered document can be opened at a storage destination.

    One row per file and destination key (the ``upload_to_<key>`` suffix, e.g.
    ``user_integration_4``).  Only ``http``/``https`` URLs are stored.  The
    link is shown to the document's owner so they can open the stored copy.
    """

    __tablename__ = "file_destination_links"
    __table_args__ = (UniqueConstraint("file_id", "destination", name="uq_file_destination_link"),)

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    destination = Column(String(100), nullable=False)
    url = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class DocumentSplitProposal(Base):
    """A proposed split of a multi-letter scan into separate documents (#1355).

    One row per file, written by the split dry run. ``parts`` holds the JSON
    proposal from :mod:`app.utils.document_boundaries` (page ranges, reasons,
    confidence). Writing a proposal never changes the file itself.
    ``status`` is one of ``single``, ``proposed``, ``needs_review``,
    ``skipped`` or ``error``. ``review`` is a person's verdict on the
    proposal from the admin page (``correct``, ``wrong``, ``later``) or ``None``.
    """

    __tablename__ = "document_split_proposals"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, unique=True, index=True)
    status = Column(String(20), nullable=False, index=True)
    page_count = Column(Integer, nullable=True)
    part_count = Column(Integer, nullable=True)
    confidence = Column(Float, nullable=True)
    detector_version = Column(Integer, nullable=False)
    parts = Column(Text, nullable=True)
    detail = Column(Text, nullable=True)
    review = Column(String(20), nullable=True, index=True)
    reviewed_by = Column(String(255), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    #: The person wants the whole scan as a document of its own next to the letters made from it.
    keep_whole = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class DocumentMergeProposal(Base):
    """A proposal to merge single-page files that are pages of one document (#1394).

    ``file_ids`` is the JSON list of the source files in page order; ``merge_key`` is the same ids sorted and
    joined, so one set of files is proposed once. ``status`` is ``proposed``, ``applying``, ``applied`` or
    ``rejected``. Applying writes one new file (``merged_file_id``); the source files stay as they are.
    """

    __tablename__ = "document_merge_proposals"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=True, index=True)
    first_file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    merge_key = Column(String(500), nullable=False, unique=True)
    file_ids = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="proposed", server_default="proposed", index=True)
    confidence = Column(Float, nullable=True)
    reasons = Column(Text, nullable=True)
    merger_version = Column(Integer, nullable=False)
    merged_file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True)
    merged_path = Column(Text, nullable=True)
    merged_filehash = Column(String(64), nullable=True, index=True)
    # Checksum and pages of every source file at the moment of merging, as JSON (app.utils.document_versions).
    merged_sources = Column(Text, nullable=True)
    resolved_by = Column(String(255), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SeparatorSheet(Base):
    """A printed separator sheet that names a recipient (#1487).

    The QR code on the sheet holds only ``id``; this row maps it to the person
    the documents behind the sheet are for. Sheets without a recipient are not
    stored. ``first_used_file_id`` records the first scan the sheet was found in.
    """

    __tablename__ = "separator_sheets"

    id = Column(String(32), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False, index=True)
    recipient_id = Column(String, nullable=False, index=True)
    # "person": the people in ``recipient_ids`` (JSON list, first = owner of Tribe intake);
    # "tribe": everyone who is a member of the Tribe when the sheet is used.
    audience = Column(String(16), nullable=False, default="person", server_default="person")
    recipient_ids = Column(Text, nullable=True)
    created_by = Column(String, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    first_used_file_id = Column(Integer, nullable=True)
    first_used_at = Column(DateTime(timezone=True), nullable=True)


class DocumentRecipient(Base):
    """A person a document is for, besides its owner (#1487, #1144).

    Recording a recipient never changes the document's owner, Tribe or shares;
    it only adds the recipient's own destinations to the delivery.
    """

    __tablename__ = "document_recipients"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    tribe_id = Column(String(64), nullable=False)
    reason = Column(String(32), nullable=False)
    sheet_id = Column(String(32), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("file_id", "user_id", name="uq_document_recipients_file_user"),)


class IntakePerson(Base):
    """A Tribe member a waiting document of the shared intake is, or may be, for (#1431).

    Recognised without AI from the locally read text. It only decides whether the document may go to AI
    (``FileRecord.intake_people_state`` says whether the people are certain). It never routes, shares or
    delivers anything; that is what ``DocumentRecipient`` is for.
    """

    __tablename__ = "intake_people"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("file_id", "user_id", name="uq_intake_people_file_user"),)


class RecipientProfile(Base):
    """Identity signals of a person or a household in a Tribe (#1143).

    ``kind`` is ``person`` (``user_id`` set) or ``household`` (``member_ids``
    lists the users a label such as "Familie Krakau" stands for). The list
    fields are JSON arrays of strings: ``names`` and ``aliases`` (as written on
    letters), ``emails``, ``identifiers`` (customer, contract, insurance numbers)
    and ``addresses`` (street lines). Maintained by Tribe admins.
    """

    __tablename__ = "recipient_profiles"

    id = Column(Integer, primary_key=True, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(16), nullable=False, default="person", server_default="person")
    user_id = Column(String, nullable=True, index=True)
    label = Column(String(255), nullable=False)
    names = Column(Text, nullable=True)
    aliases = Column(Text, nullable=True)
    emails = Column(Text, nullable=True)
    identifiers = Column(Text, nullable=True)
    addresses = Column(Text, nullable=True)
    member_ids = Column(Text, nullable=True)
    updated_by = Column(String, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LearnedIdentifier(Base):
    """A customer, contract or insurance number or IBAN learned for one Tribe member.

    Learned when a document of the Tribe's shared intake goes to exactly one
    person. Only a keyed hash (``digest``) and the last characters (``hint``)
    are stored, never the number itself. A digest learned for more than one
    member is ambiguous and routes nothing.
    """

    __tablename__ = "learned_identifiers"

    id = Column(Integer, primary_key=True, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    kind = Column(String(16), nullable=False)
    digest = Column(String(64), nullable=False, index=True)
    hint = Column(String(16), nullable=False)
    source_file_id = Column(Integer, nullable=True)
    hits = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("tribe_id", "kind", "digest", "user_id", name="uq_learned_identifiers_tribe_kind_digest_user"),
    )


class TribeRoutingChange(Base):
    """History of what decides who gets a Tribe's shared post (#1146). Rows are only added.

    ``action`` is one of :mod:`app.utils.tribe_history`. ``before`` and ``after`` are JSON; ``undoes`` names the
    change that this one took back. ``user_id`` is the person it is about, so that deleting their account
    removes the entry; ``actor_id`` is empty when DocuElevate decided on its own.
    """

    __tablename__ = "tribe_routing_changes"

    id = Column(Integer, primary_key=True, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False, index=True)
    action = Column(String(32), nullable=False)
    target_id = Column(String(64), nullable=True)
    user_id = Column(String, nullable=True, index=True)
    actor_id = Column(String, nullable=True, index=True)
    before = Column(Text, nullable=True)
    after = Column(Text, nullable=True)
    undoes = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    # A change can be taken back once, also when two people press the button at the same time.
    __table_args__ = (UniqueConstraint("undoes", name="uq_tribe_routing_changes_undoes"),)


class RecipientClassification(Base):
    """Dry-run result of the recipient check for one document (#1143, #1145).

    ``decision`` is ``auto`` (one person), ``shared`` (several), ``review`` or
    ``unmatched``. ``recipients`` and ``evidence`` are JSON. Writing a result
    never changes the document, its owner, shares or destinations.
    """

    __tablename__ = "recipient_classifications"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    tribe_id = Column(String(64), nullable=False, index=True)
    run_by = Column(String, nullable=False)
    decision = Column(String(16), nullable=False, index=True)
    category = Column(String(16), nullable=False)
    confidence = Column(Float, nullable=False)
    recipients = Column(Text, nullable=True)
    evidence = Column(Text, nullable=True)
    classifier_version = Column(Integer, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    # The Tribe admin's own decision (#1145): JSON list of user ids, ``[]`` for "not for anyone
    # else", NULL while undecided. A new dry run never touches these columns.
    confirmed_recipients = Column(Text, nullable=True)
    confirmed_by = Column(String, nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("file_id", "tribe_id", name="uq_recipient_classifications_file_tribe"),)


class CarveoutDelivery(Base):
    """One copy of a carve-out document for one person and one of their destinations (#1145).

    The unique key makes "Deliver copies" idempotent: a second run finds the row
    and queues nothing. Whether the copy arrived is read from the file's
    ``upload_to_user_integration_<destination_id>`` processing step. ``status``
    is ``queued``, ``queue_failed`` or ``withdrawn``. Withdrawing never deletes
    the copy in the person's storage.
    """

    __tablename__ = "carveout_deliveries"

    id = Column(Integer, primary_key=True, index=True)
    tribe_id = Column(String(64), nullable=False, index=True)
    run_by = Column(String, nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    destination_id = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False, default="queued", server_default="queued")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    withdrawn_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("file_id", "user_id", "destination_id", name="uq_carveout_deliveries_file_user_dest"),
    )


class DestinationDeliveryPart(Base):
    """Idempotent ledger for size-policy delivery parts."""

    __tablename__ = "destination_delivery_parts"
    __table_args__ = (
        UniqueConstraint(
            "file_id",
            "integration_id",
            "content_hash",
            "policy_hash",
            "part_number",
            name="uq_destination_delivery_part",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False, index=True)
    content_hash = Column(String(64), nullable=False)
    policy_hash = Column(String(64), nullable=False)
    part_number = Column(Integer, nullable=False)
    part_count = Column(Integer, nullable=False)
    filename = Column(String(255), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False, default="pending", server_default="pending", index=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class DocumentIntake(Base):
    """Durable idempotency and task ledger for machine document intake."""

    __tablename__ = "document_intakes"
    __table_args__ = (UniqueConstraint("principal_id", "idempotency_key", name="uq_document_intake_principal_key"),)

    id = Column(Integer, primary_key=True, index=True)
    principal_id = Column(String, nullable=False, index=True)
    idempotency_key = Column(String(255), nullable=False)
    source = Column(String(100), nullable=False, index=True)
    original_filename = Column(String, nullable=False)
    metadata_json = Column(Text, nullable=True)
    local_path = Column(String, nullable=True)
    task_id = Column(String, nullable=True, index=True)
    state = Column(String(20), nullable=False, default="pending", server_default="pending", index=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ImapMessageLedger(Base):
    """Durable, mailbox/owner-scoped state for resumable IMAP ingestion."""

    __tablename__ = "imap_message_ledger"
    __table_args__ = (
        UniqueConstraint(
            "owner_key",
            "mailbox_key",
            "uidvalidity",
            "uid",
            name="uq_imap_ledger_owner_mailbox_uid",
        ),
        Index("ix_imap_ledger_state", "owner_key", "mailbox_key", "state"),
        Index("ix_imap_ledger_outbox_claim", "account_ref", "lane", "discovery_state", "next_download_at", "id"),
        Index("ix_imap_ledger_lease_expiry", "download_lease_expires_at"),
        Index("ix_imap_ledger_downloaded_at", "downloaded_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_key = Column(String(255), nullable=False)
    mailbox_key = Column(String(255), nullable=False)
    uidvalidity = Column(String(255), nullable=False)
    uid = Column(BigInteger, nullable=False)
    message_id = Column(String(998), nullable=True)
    state = Column(String(32), nullable=False, default="pending", server_default="pending", index=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    # Additive fields used by the lane-separated metadata/download pipeline.
    lane = Column(String(16), nullable=False, default="backlog", server_default="backlog", index=True)
    account_ref = Column(String(255), nullable=True, index=True)
    discovery_state = Column(String(24), nullable=False, default="discovered", server_default="discovered")
    is_candidate = Column(Boolean, nullable=False, default=False, server_default="0", index=True)
    download_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    download_lease_token = Column(String(64), nullable=True, index=True)
    download_lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    download_task_id = Column(String(255), nullable=True, index=True)
    download_started_at = Column(DateTime(timezone=True), nullable=True)
    downloaded_at = Column(DateTime(timezone=True), nullable=True)
    next_download_at = Column(DateTime(timezone=True), nullable=True, index=True)
    scanned_at = Column(DateTime(timezone=True), nullable=True, index=True)
    metadata_json = Column(Text, nullable=True)


class ImapPipelineCursor(Base):
    """Independent durable cursor/high-water mark for one IMAP pipeline lane."""

    __tablename__ = "imap_pipeline_cursors"
    __table_args__ = (
        UniqueConstraint(
            "owner_key",
            "mailbox_key",
            "uidvalidity",
            "lane",
            name="uq_imap_pipeline_cursor_identity",
        ),
        Index("ix_imap_pipeline_cursor_lane", "mailbox_key", "lane"),
    )

    id = Column(Integer, primary_key=True)
    owner_key = Column(String(255), nullable=False)
    mailbox_key = Column(String(255), nullable=False)
    uidvalidity = Column(String(255), nullable=False)
    lane = Column(String(16), nullable=False)
    last_uid = Column(BigInteger, nullable=False, default=0, server_default="0")
    highwater_uid = Column(BigInteger, nullable=True)
    initialized = Column(Boolean, nullable=False, default=False, server_default="0")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ImapScanCursor(Base):
    """Last attempted UID, used to rotate fairly across a selected mailbox."""

    __tablename__ = "imap_scan_cursors"
    mailbox_key = Column(String(64), primary_key=True)
    uidvalidity = Column(String(255), primary_key=True)
    last_uid = Column(BigInteger, nullable=False, default=0, server_default="0")


class UploadBatch(Base):
    """Durable client upload batch; keeps large uploads resumable across reloads."""

    __tablename__ = "upload_batches"
    __table_args__ = (UniqueConstraint("principal_id", "client_batch_id", name="uq_upload_batch_principal_client"),)

    id = Column(String(36), primary_key=True)
    principal_id = Column(String, nullable=False, index=True)
    owner_id = Column(String, nullable=True, index=True)
    client_batch_id = Column(String(255), nullable=False)
    total_files = Column(Integer, nullable=False, default=0, server_default="0")
    total_bytes = Column(BigInteger, nullable=False, default=0, server_default="0")
    state = Column(String(20), nullable=False, default="open", server_default="open", index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class UploadItem(Base):
    """One idempotent file in an upload batch."""

    __tablename__ = "upload_items"
    __table_args__ = (UniqueConstraint("batch_id", "client_id", name="uq_upload_item_batch_client"),)

    id = Column(Integer, primary_key=True)
    batch_id = Column(String(36), ForeignKey("upload_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    client_id = Column(String(255), nullable=False)
    principal_id = Column(String, nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    sha256 = Column(String(64), nullable=False, index=True)
    filename = Column(String(255), nullable=False)
    mime_type = Column(String(255), nullable=True)
    size = Column(BigInteger, nullable=False)
    state = Column(String(20), nullable=False, default="pending", server_default="pending", index=True)
    # Capacity is released exactly once, independently of the visible result
    # state (failed documents must remain visibly failed).
    capacity_released = Column(Boolean, nullable=False, default=False, server_default="0", index=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class UploadOutbox(Base):
    """Transactional handoff from durable acceptance to Celery."""

    __tablename__ = "upload_outbox"
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey("upload_items.id", ondelete="CASCADE"), nullable=False, unique=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    dispatched_at = Column(DateTime(timezone=True), nullable=True)
    # A lease makes draining safe when more than one API/beat worker is alive.
    # It is deliberately separate from dispatched_at: a crashed publisher can
    # be retried after its lease expires.
    claim_token = Column(String(36), nullable=True, index=True)
    claim_expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    pipeline_started_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class UploadCapacity(Base):
    """Singleton, transactional global backlog reservation ledger.

    This is intentionally a database row rather than process memory so all
    API pods make the same admission decision.  It limits work accepted for
    background processing; filesystem free-space is checked separately just
    before the durable rename is acknowledged.
    """

    __tablename__ = "upload_capacity"
    id = Column(Integer, primary_key=True, default=1)
    reserved_files = Column(Integer, nullable=False, default=0, server_default="0")
    reserved_bytes = Column(BigInteger, nullable=False, default=0, server_default="0")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class DropboxImportJob(Base):
    """Progress ledger for a resumable recursive Dropbox corpus import."""

    __tablename__ = "dropbox_import_jobs"

    id = Column(String(36), primary_key=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id"), nullable=False, index=True)
    owner_id = Column(String, nullable=False, index=True)
    root_path = Column(String, nullable=False)
    cursor = Column(Text, nullable=True)
    page_entry_keys = Column(Text, nullable=False, default="[]", server_default="[]")
    is_backfill = Column(Boolean, nullable=False, default=True, server_default=true())
    state = Column(String(20), nullable=False, default="queued", server_default="queued", index=True)
    discovered = Column(Integer, nullable=False, default=0, server_default="0")
    downloaded = Column(Integer, nullable=False, default=0, server_default="0")
    skipped = Column(Integer, nullable=False, default=0, server_default="0")
    queued = Column(Integer, nullable=False, default=0, server_default="0")
    failed = Column(Integer, nullable=False, default=0, server_default="0")
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class DropboxImportObject(Base):
    """Last imported Dropbox revision for cross-run deduplication."""

    __tablename__ = "dropbox_import_objects"
    __table_args__ = (UniqueConstraint("integration_id", "dropbox_file_id", name="uq_dropbox_import_integration_file"),)

    id = Column(Integer, primary_key=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id"), nullable=False, index=True)
    dropbox_file_id = Column(String, nullable=False)
    revision = Column(String, nullable=False)
    remote_path = Column(Text, nullable=False)
    intake_id = Column(Integer, ForeignKey("document_intakes.id"), nullable=True)
    task_id = Column(String, nullable=True)
    state = Column(String(20), nullable=False, default="queued", server_default="queued")
    imported_at = Column(DateTime(timezone=True), server_default=func.now())


class PaperlessImportJob(Base):
    """Progress ledger for a resumable import of a Paperless-ngx archive (#1708)."""

    __tablename__ = "paperless_import_jobs"

    id = Column(String(36), primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False, index=True)
    # keep = take over Paperless text and metadata, no AI; pipeline = run the normal processing
    mode = Column(String(20), nullable=False, default="keep", server_default="keep")
    dry_run = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    state = Column(String(20), nullable=False, default="queued", server_default="queued", index=True)
    next_page = Column(Integer, nullable=False, default=1, server_default="1")
    total = Column(Integer, nullable=True)
    imported = Column(Integer, nullable=False, default=0, server_default="0")
    skipped = Column(Integer, nullable=False, default=0, server_default="0")
    failed = Column(Integer, nullable=False, default=0, server_default="0")
    sample = Column(Text, nullable=True)  # JSON list of the first documents (dry run)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PaperlessImportObject(Base):
    """A Paperless document already imported for an owner, so a rerun skips it."""

    __tablename__ = "paperless_import_objects"
    __table_args__ = (UniqueConstraint("owner_id", "paperless_host", "paperless_id", name="uq_paperless_import_doc"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    paperless_host = Column(String(255), nullable=False)
    paperless_id = Column(Integer, nullable=False)
    checksum = Column(String(64), nullable=True, index=True)
    file_id = Column(Integer, ForeignKey("files.id", ondelete="SET NULL"), nullable=True)
    imported_at = Column(DateTime(timezone=True), server_default=func.now())


class MetadataCorrection(Base):
    """A user's correction of an AI metadata field: counted (#1932), and an example for later documents (#1709)."""

    __tablename__ = "metadata_corrections"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    file_id = Column(Integer, ForeignKey("files.id", ondelete="SET NULL"), nullable=True, index=True)
    field = Column(String(40), nullable=False)
    ai_value = Column(Text, nullable=True)
    user_value = Column(Text, nullable=True)
    # Sender as the AI named it (shown in the prompt) and its normalised form for matching.
    correspondent = Column(String(300), nullable=True)
    correspondent_key = Column(String(300), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class CorpusLlmDailyUsage(Base):
    """Durable conservative LLM reservations for corpus imports by UTC day."""

    __tablename__ = "corpus_llm_daily_usage"

    usage_date = Column(Date, primary_key=True)
    reserved_tokens = Column(BigInteger, nullable=False, default=0, server_default="0")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FileProcessingStep(Base):
    """
    Tracks the current status of each processing step for a file.
    This provides a definitive, queryable state for each step without scanning logs.
    """

    __tablename__ = "file_processing_steps"

    delivery_override = Column(String(16), nullable=True)

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=False, index=True)
    step_name = Column(String, nullable=False, index=True)  # e.g., "hash_file", "upload_to_dropbox"
    status = Column(String, nullable=False, index=True)  # "pending", "in_progress", "success", "failure", "skipped"
    started_at = Column(DateTime(timezone=True), nullable=True)  # When step started
    completed_at = Column(DateTime(timezone=True), nullable=True)  # When step finished (success/failure)
    error_message = Column(Text, nullable=True)  # Error message if status is "failure"
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("file_id", "step_name", name="unique_file_step"),)


class BulkOperation(Base):
    """Recoverable status for a bulk action initiated from search results."""

    __tablename__ = "bulk_operations"

    id = Column(String(36), primary_key=True)
    owner_id = Column(String, nullable=True, index=True)
    action = Column(String(50), nullable=False, index=True)
    state = Column(String(20), nullable=False, default="queued", index=True)
    total_items = Column(Integer, nullable=False, default=0)
    completed_items = Column(Integer, nullable=False, default=0)
    failed_items = Column(Integer, nullable=False, default=0)
    task_ids = Column(Text, nullable=True)
    result = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class KnowledgeResearchJob(Base):
    """Durable owner-scoped state for exhaustive document analytics."""

    __tablename__ = "knowledge_research_jobs"
    __table_args__ = (
        Index(
            "uq_knowledge_research_active_owner_cache",
            "owner_id",
            "cache_key",
            unique=True,
            sqlite_where=text("state IN ('queued', 'running')"),
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
    )

    id = Column(String(36), primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    cache_key = Column(String(64), nullable=False, index=True)
    question = Column(Text, nullable=False)
    history_json = Column(Text, nullable=False, default="[]", server_default="[]")
    accessible_file_ids_json = Column(Text, nullable=False)
    state = Column(String(20), nullable=False, default="queued", server_default="queued", index=True)
    total_documents = Column(Integer, nullable=False, default=0, server_default="0")
    processed_documents = Column(Integer, nullable=False, default=0, server_default="0")
    cancel_requested = Column(Boolean, nullable=False, default=False, server_default="0")
    result_json = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ProcessingLog(Base):
    __tablename__ = "processing_logs"
    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=True, index=True)  # Optional file association
    task_id = Column(String, index=True)  # Celery task ID
    step_name = Column(String)  # e.g., "OCR", "convert_to_pdf", "upload_s3"
    status = Column(String)  # "pending", "in_progress", "success", "failure"
    message = Column(String, nullable=True)  # Error text or success note
    detail = Column(Text, nullable=True)  # Verbose worker log output for diagnostics
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class ApplicationSettings(Base):
    """Store application settings in database with precedence over environment variables"""

    __tablename__ = "application_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String, unique=True, index=True, nullable=False)  # Setting key (e.g., 'database_url')
    value = Column(String, nullable=True)  # Setting value (stored as string, converted as needed)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SettingsAuditLog(Base):
    """Audit log for all configuration changes made via the settings UI."""

    __tablename__ = "settings_audit_log"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String, nullable=False, index=True)  # Setting key that was changed
    old_value = Column(String, nullable=True)  # Previous value (None if first-time set)
    new_value = Column(String, nullable=True)  # New value (None if deleted)
    changed_by = Column(String, nullable=False)  # Username of the admin who made the change
    changed_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    action = Column(String, nullable=False)  # "update" or "delete"


class AuditLog(Base):
    """Comprehensive audit log for compliance tracking.

    Records all significant actions: login/logout, document CRUD, settings
    changes, and administrative operations.  Rows are append-only; the API
    and service layer never update or delete entries.
    """

    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    user = Column(String, nullable=False, index=True)  # Username or "anonymous" / "system"
    action = Column(String, nullable=False, index=True)  # e.g. "login", "document.create", "settings.update"
    resource_type = Column(String, nullable=True, index=True)  # e.g. "document", "user", "settings"
    resource_id = Column(String, nullable=True)  # ID of the affected resource
    ip_address = Column(String, nullable=True)  # Client IP address
    details = Column(Text, nullable=True)  # JSON-encoded extra context
    severity = Column(String(16), nullable=False, server_default="info")  # info / warning / error / critical


class SavedSearch(Base):
    """User-defined saved search filters for quick access to frequently used filter combinations."""

    __tablename__ = "saved_searches"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String, nullable=False, index=True)  # Username or user identifier from session
    name = Column(String, nullable=False)  # Human-readable name for the saved search
    filters = Column(Text, nullable=False)  # JSON-encoded filter parameters
    pinned = Column(Boolean, nullable=False, default=False)  # Whether the search is pinned ahead of the rest
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("user_id", "name", name="unique_user_search_name"),)


class WebhookConfig(Base):
    """Webhook configuration for notifying external systems of document events."""

    __tablename__ = "webhook_configs"

    id = Column(Integer, primary_key=True, index=True)
    url = Column(String, nullable=False)  # Target URL for webhook delivery
    secret = Column(String, nullable=True)  # Shared secret for HMAC-SHA256 signature
    events = Column(Text, nullable=False)  # JSON list of subscribed events
    is_active = Column(Boolean, default=True, nullable=False)  # Whether the webhook is active
    description = Column(String, nullable=True)  # Optional human-readable description
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class WebhookDeliveryAttempt(Base):
    """Persisted outbound webhook delivery attempt for audit and replay."""

    __tablename__ = "webhook_delivery_attempts"

    id = Column(Integer, primary_key=True, index=True)
    webhook_config_id = Column(Integer, nullable=True, index=True)
    task_id = Column(String, nullable=True, index=True)
    url = Column(String, nullable=False)
    event = Column(String, nullable=True, index=True)
    payload = Column(Text, nullable=False)
    status = Column(String(30), nullable=False, default="pending", index=True)
    attempt_number = Column(Integer, nullable=False, default=1)
    response_status = Column(Integer, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class OutgoingWebhookCall(Base):
    """One call of a webhook destination (#1558), without its payload: that would be a second copy of the document.

    ``owner_id`` is the owner of the destination; account deletion removes rows by this column.
    """

    __tablename__ = "outgoing_webhook_calls"

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False, index=True)
    owner_id = Column(String, nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=True, index=True)
    delivery_id = Column(String(36), nullable=False)
    event = Column(String(40), nullable=False)
    status = Column(String(12), nullable=False)  # "delivered", "failed" (will be repeated) or "given_up"
    attempt = Column(Integer, nullable=False, default=1, server_default="1")
    response_status = Column(Integer, nullable=True)
    error = Column(String(300), nullable=True)
    duration_ms = Column(Integer, nullable=True)
    is_test = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class DocumentReviewItem(Base):
    """Document queued for human review."""

    __tablename__ = "document_review_items"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=False, index=True)
    status = Column(String(30), nullable=False, default="pending", index=True)
    reason = Column(String, nullable=False)
    confidence_score = Column(Integer, nullable=True)
    created_by = Column(String, nullable=True, index=True)
    resolved_by = Column(String, nullable=True)
    resolution_note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AttentionItem(Base):
    """One question that needs a person, with 2–4 fixed answers (#1585).

    Every "Needs you" source (review, split check, person assignment, failed delivery, due date, agent
    question) writes one open item per ``kind`` + ``file_id`` + ``owner_id``, so any channel (web, app,
    mail link, chat, MCP) answers it through :func:`app.utils.attention_items.answer_question` with the
    same permission check. ``question`` never holds document text beyond the title. ``options`` is a JSON
    list of ``{key, label}``; ``answerable_by`` is ``"owner"``, ``"tribe_admin"`` or a JSON list of owner
    ids; ``context`` holds what the action needs (review item id, fact id, failed steps, candidates).
    ``state`` is ``open``, ``answered``, ``expired``, ``obsolete`` or ``dismissed``.  Questions of assistants
    (#1563) also carry who asked (``agent_name``), the asker's key and the user's own words (``answer_text``).
    """

    __tablename__ = "attention_items"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(20), nullable=False, index=True)
    owner_id = Column(String(255), nullable=True)
    tribe_id = Column(String(64), nullable=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=True, index=True)
    question = Column(String(300), nullable=False)
    options = Column(Text, nullable=False)
    answerable_by = Column(Text, nullable=False, default='"owner"', server_default='"owner"')
    agent_may_answer = Column(Boolean, nullable=False, default=True, server_default=true())
    context = Column(Text, nullable=True)
    due_at = Column(DateTime(timezone=True), nullable=True)
    snooze_until = Column(DateTime(timezone=True), nullable=True)
    # When an unanswered question comes back (#1635); NULL = three days after it was asked.
    resurface_at = Column(DateTime(timezone=True), nullable=True)
    resurface_count = Column(Integer, nullable=False, default=0, server_default="0")
    state = Column(String(12), nullable=False, default="open", server_default="open")
    answer_key = Column(String(100), nullable=True)
    answered_by = Column(String(255), nullable=True)
    answered_via = Column(String(10), nullable=True)
    answered_at = Column(DateTime(timezone=True), nullable=True)
    agent_name = Column(String(100), nullable=True)
    agent_key = Column(String(200), nullable=True)
    answer_text = Column(String(1000), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_attention_items_owner_state", "owner_id", "state"),
        Index("uq_attention_items_owner_agent_key", "owner_id", "agent_key", unique=True),
    )


class NotificationPlan(Base):
    """When and how one person hears about open questions (#1587); no row means the defaults.

    Hours are local hours of the instance time zone. ``quiet_from`` = ``quiet_to`` or NULL means no quiet hours.
    ``last_round_at`` is the last daily round: it keeps mail and push to one a day and tells which questions are new.
    ``seen_language`` is the language of the person's last visit, for people who never chose one.
    """

    __tablename__ = "notification_plans"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, unique=True, index=True)
    digest_enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    digest_hour = Column(Integer, nullable=False, default=7, server_default="7")
    quiet_from = Column(Integer, nullable=True)
    quiet_to = Column(Integer, nullable=True)
    push_enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    seen_language = Column(String(10), nullable=True)
    last_round_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class AttentionAnswerLink(Base):
    """A link with which one person answers one question without signing in (#1586).

    Only the SHA-256 hash of the secret is stored. ``owner_id`` is the person who answers with it, not necessarily the
    owner of the document (a Tribe admin assigns intake documents); account deletion removes rows by this column.
    """

    __tablename__ = "attention_answer_links"

    id = Column(Integer, primary_key=True, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    item_id = Column(Integer, ForeignKey("attention_items.id", ondelete="CASCADE"), nullable=False, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DocumentFact(Base):
    """Something the reader must do or know by a date, taken from a document (#1523).

    ``source`` is ``ai`` for facts the extraction found and ``user`` for facts a person created or edited.
    Only open ``ai`` facts are replaced when extraction runs again.
    """

    __tablename__ = "document_facts"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    owner_id = Column(String, nullable=True, index=True)
    kind = Column(String(24), nullable=False)
    due_date = Column(Date, nullable=True, index=True)
    amount_cents = Column(Integer, nullable=True)
    currency = Column(String(3), nullable=True)
    payee = Column(String(200), nullable=True)
    iban = Column(Text, nullable=True)  # stored encrypted (app.utils.encryption)
    payment_reference = Column(String(200), nullable=True)
    label = Column(String(200), nullable=False)
    evidence = Column(String(300), nullable=True)
    #: How a deadline that starts with the delivery was counted, as JSON (app.utils.deadline_rules).
    basis = Column(Text, nullable=True)
    confidence = Column(Integer, nullable=True)
    status = Column(String(12), nullable=False, default="open", index=True)
    source = Column(String(4), nullable=False, default="ai")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    # Which reminders went out (#1525); a restart or a second run on the same day sends nothing twice.
    reminded_7d = Column(DateTime(timezone=True), nullable=True)
    reminded_1d = Column(DateTime(timezone=True), nullable=True)
    reminded_due = Column(DateTime(timezone=True), nullable=True)
    reminded_overdue = Column(DateTime(timezone=True), nullable=True)
    #: When the owner was told to change a standing order or transfer because of this fact.
    reminded_change = Column(DateTime(timezone=True), nullable=True)
    # Set while a payment in the bank statement closed this fact (#1939): its booking date, and its ``bank_lines.id``
    # so that undoing the link opens only what this payment closed. No foreign key: the date outlives the line.
    paid_on = Column(Date, nullable=True)
    paid_line_id = Column(Integer, nullable=True)
    #: When it was opened again after it was closed (#1970); the run over earlier payments leaves such a fact alone.
    reopened_at = Column(DateTime(timezone=True), nullable=True)

    @_validates("status")
    def _status_changed(self, _key: str, value: str) -> str:
        """Whoever changes the status takes over from the payment that closed the fact."""
        self.paid_on = self.paid_line_id = None
        if value == "open" and self.status not in (None, "open"):
            self.reopened_at = datetime.now(timezone.utc)
        return value


class FactBackfillJob(Base):
    """A user's run that looks for dates in their older documents (#1528).

    Only documents up to ``max_file_id`` that were created on or after ``since`` take part, so the estimate
    shown before the start is the number of documents the run handles. ``status`` is ``running``, ``stopped``
    or ``done``; a stopped run continues after ``last_file_id``.
    """

    __tablename__ = "fact_backfill_jobs"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=True, index=True)
    since = Column(Date, nullable=False)
    max_file_id = Column(Integer, nullable=False)
    last_file_id = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(12), nullable=False, default="running", server_default="running", index=True)
    total = Column(Integer, nullable=False, default=0, server_default="0")
    processed = Column(Integer, nullable=False, default=0, server_default="0")
    facts_found = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class Contract(Base):
    """A running contract of one provider and one contract or customer number (#1531).

    Suggested when a contract, policy or price notice arrives; ``status`` is ``suggested``, ``active``,
    ``ended``, ``dismissed`` (a person said it is no contract) or ``replaced`` (an earlier suggestion that the
    look at all letters of the sender did not confirm) or ``merged`` (it went into ``merged_into_id``). ``provider_key`` and ``reference_key`` are the normalised match keys: documents only join a
    contract with the same provider and the same reference, never across providers. ``period`` is ``month``,
    ``quarter``, ``half_year`` or ``year``.
    """

    __tablename__ = "contracts"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=True, index=True)
    provider = Column(String(200), nullable=False)
    provider_key = Column(String(200), nullable=False, index=True)
    kind = Column(String(40), nullable=True)
    reference = Column(String(200), nullable=True)
    reference_key = Column(String(200), nullable=True, index=True)
    price_cents = Column(Integer, nullable=True)
    currency = Column(String(3), nullable=True)
    period = Column(String(12), nullable=True)
    #: How the person pays it, in their own words: standing_order, transfer or direct_debit.
    payment_kind = Column(String(16), nullable=True)
    start_date = Column(Date, nullable=True)
    renews_on = Column(Date, nullable=True)
    cancel_by = Column(Date, nullable=True)
    status = Column(String(12), nullable=False, default="suggested", server_default="suggested", index=True)
    source = Column(String(4), nullable=False, default="ai", server_default="ai")
    #: What it is in a few words, and one of the categories of :mod:`app.utils.contract_review`.
    name = Column(String(120), nullable=True)
    category = Column(String(12), nullable=True)
    #: Who has the contract, as the letters write it.
    holder = Column(String(200), nullable=True)
    #: JSON list of further numbers of the same contract.
    numbers = Column(Text, nullable=True)
    #: The property it is for.
    project_id = Column(
        Integer, ForeignKey("projects.id", name="fk_contracts_project", ondelete="SET NULL"), nullable=True, index=True
    )
    ended_on = Column(Date, nullable=True)
    #: The day it was cancelled, by a letter or in the person's own words; it runs on until ``ended_on``.
    cancelled_on = Column(Date, nullable=True)
    #: One sentence of the AI: why it runs or ended.
    reason = Column(String(300), nullable=True)
    #: When the AI last looked at all letters of this sender, and when the person last set the status.
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    #: The contract a person merged this one into, and as JSON what to take back when they undo it.
    merged_into_id = Column(
        Integer,
        ForeignKey("contracts.id", name="fk_contracts_merged_into", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    merge_undo = Column(Text, nullable=True)
    #: Whose contract it is when the person chose that themselves, see :mod:`app.services.contract_people`.
    person_key = Column(String(255), nullable=True)
    #: The terms a person entered, see :mod:`app.utils.contract_terms`. Without ``renewal_months`` the contract runs on
    #: without a limit after the first term.
    term_months = Column(Integer, nullable=True)
    notice_count = Column(Integer, nullable=True)
    notice_unit = Column(String(8), nullable=True)
    renewal_months = Column(Integer, nullable=True)
    #: Until when it can be withdrawn from, when it was made online, by phone or at the door.
    withdraw_until = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class OwnDate(Base):
    """A date without a letter: entered by the person, or computed from a contract or a tax year (#2139).

    ``kind`` is ``own``, ``contract``, ``withdraw`` or ``tax``. ``ref`` names what a computed date belongs to,
    such as ``contract:12``, and is there only once per person. ``title`` is the person's text, or the name that the
    text of the kind needs. ``status`` is ``open``, ``done`` or ``dismissed``. ``reminded_for`` is the due date that a
    reminder went out for.
    """

    __tablename__ = "own_dates"
    __table_args__ = (UniqueConstraint("owner_id", "ref", name="uq_own_dates_owner_ref"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    kind = Column(String(12), nullable=False)
    ref = Column(String(60), nullable=True)
    title = Column(String(200), nullable=False, default="", server_default="")
    due_date = Column(Date, nullable=False)
    status = Column(String(10), nullable=False, default="open", server_default="open")
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    reminded_for = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class PaperOriginal(Base):
    """The paper of a document that a person keeps: the number written on it, and where it lies (#1949).

    ``series`` is the Tribe or person whose folders count together, see :mod:`app.services.paper_originals`. A number
    is there only once per series. ``paperless_state`` says what Paperless-ngx did with it: ``sent``, ``taken`` (it has
    another number there, or another document has this one) or ``failed``; ``None`` when nothing was sent.
    """

    __tablename__ = "paper_originals"
    __table_args__ = (UniqueConstraint("series", "number", name="uq_paper_originals_series_number"),)

    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), primary_key=True, autoincrement=False)
    series = Column(String(64), nullable=False)
    number = Column(Integer, nullable=False, index=True)
    place = Column(String(200), nullable=False, default="", server_default="")
    paperless_state = Column(String(8), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class PaperSeries(Base):
    """The highest paper number a Tribe or person ever used. It never goes down: the number may still be on a paper."""

    __tablename__ = "paper_series"

    series = Column(String(64), primary_key=True)
    last_number = Column(Integer, nullable=False, default=0, server_default="0")


class GuideState(Base):
    """What a person answered on the guided pages: so far which tips they saw (#2142).

    ``content`` is a JSON object with one entry per page. It is private and never leaves the account.
    """

    __tablename__ = "guide_states"

    owner_id = Column(String(255), primary_key=True)
    content = Column(Text, nullable=False, default="{}", server_default="{}")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ContractReview(Base):
    """One look of the AI at the letters of a person to find their contracts.

    ``todo`` is a JSON list of the calls still to do: for each the ids of one letter per group of senders.
    ``max_file_id`` is the newest letter that was included; the nightly look starts after it.
    """

    __tablename__ = "contract_reviews"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=True, index=True)
    state = Column(String(8), nullable=False)  # running, done, failed
    todo = Column(Text, nullable=True)
    calls = Column(Integer, nullable=False, default=0, server_default="0")
    calls_done = Column(Integer, nullable=False, default=0, server_default="0")
    calls_failed = Column(Integer, nullable=False, default=0, server_default="0")
    found = Column(Integer, nullable=False, default=0, server_default="0")
    max_file_id = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ContractDocument(Base):
    """A document that belongs to a contract (#1531)."""

    __tablename__ = "contract_documents"
    __table_args__ = (UniqueConstraint("contract_id", "file_id", name="uq_contract_documents_contract_file"),)

    id = Column(Integer, primary_key=True, index=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ContractPrice(Base):
    """An earlier price of a contract, valid until ``valid_until`` (#1531)."""

    __tablename__ = "contract_prices"

    id = Column(Integer, primary_key=True, index=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False, index=True)
    price_cents = Column(Integer, nullable=False)
    currency = Column(String(3), nullable=True)
    period = Column(String(12), nullable=True)
    valid_until = Column(Date, nullable=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Matter(Base):
    """Letters about one thing that ends, such as an invoice and its reminder, or a claim (#1934, #1936).

    ``state`` is ``open``, ``waiting`` (for a reply, until ``waiting_until``) or ``done``; ``done_reason`` is ``paid``,
    ``quiet`` or ``user``. ``state_source`` and ``title_source`` say whether a rule or the person set the value last.
    An open matter with ``waiting_until`` waited for a reply that did not arrive by that day (#1938).
    Only the owner changes a matter; others see it when they may see every letter in it.
    """

    __tablename__ = "matters"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=True, index=True)
    title = Column(String(300), nullable=False)
    title_source = Column(String(4), nullable=False, default="rule", server_default="rule")
    counterparty = Column(String(200), nullable=True)
    counterparty_key = Column(String(200), nullable=True, index=True)
    state = Column(String(8), nullable=False, default="open", server_default="open", index=True)
    state_source = Column(String(4), nullable=False, default="rule", server_default="rule")
    #: When the state last changed. A matter that a person opened again stays open for 90 days from here.
    state_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    waiting_until = Column(Date, nullable=True)
    done_reason = Column(String(8), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class DuplicateCheck(Base):
    """What was found when a new document was compared with the archive, and what its owner decided.

    While ``state`` is ``held`` the document is neither filed nor delivered, and ``payload`` keeps what the next step
    needs. ``details`` is JSON with the compared facts and how good both versions are. The states are in
    ``app.services.duplicate_check``.
    """

    __tablename__ = "duplicate_checks"
    __table_args__ = (UniqueConstraint("file_id", name="uq_duplicate_checks_file_id"),)

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False)
    other_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    state = Column(String(16), nullable=False, index=True)
    percent = Column(Integer, nullable=False, default=0, server_default="0")
    details = Column(Text, nullable=True)
    payload = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by = Column(String, nullable=True)


class DuplicateKey(Base):
    """One of the keys under which a document is found when a new one has the same content.

    The keys are checksums of words and numbers (``app.utils.duplicate_rules``). Key 0 only says that the document was
    read and has nothing to be found by.
    """

    __tablename__ = "duplicate_keys"
    __table_args__ = (Index("ix_duplicate_keys_key_file", "key", "file_id"),)

    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), primary_key=True)
    key = Column(BigInteger, primary_key=True, autoincrement=False)


class DuplicateLook(Base):
    """How the first page of a document without text looks, so that a second picture of the same thing is found.

    ``small`` is the page drawn very small and ``coarse`` smaller still, for a quick first choice. Both are empty for a
    page that says too little, such as an icon or an empty sheet (``app.utils.duplicate_look``).
    """

    __tablename__ = "duplicate_looks"

    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), primary_key=True, autoincrement=False)
    coarse = Column(LargeBinary, nullable=True)
    small = Column(LargeBinary, nullable=True)


class MatterDocument(Base):
    """A letter in a matter (#1936). A letter is ``linked`` to one matter at most.

    ``rejected`` keeps in mind that a person took the letter out. Rows with ``source`` = ``user`` are never changed by
    a rule. ``reason`` is JSON with the rule and the shared numbers; ``direction`` is ``in`` or ``out``.
    """

    __tablename__ = "matter_documents"
    __table_args__ = (
        UniqueConstraint("matter_id", "file_id", name="uq_matter_documents_matter_file"),
        Index(
            "uq_matter_documents_linked_file",
            "file_id",
            unique=True,
            postgresql_where=text("status = 'linked'"),
            sqlite_where=text("status = 'linked'"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    matter_id = Column(Integer, ForeignKey("matters.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(8), nullable=False, default="linked", server_default="linked")
    source = Column(String(4), nullable=False, default="rule", server_default="rule")
    reason = Column(Text, nullable=True)
    direction = Column(String(3), nullable=False, default="in", server_default="in")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    decided_at = Column(DateTime(timezone=True), nullable=True)


class RegularMailHint(Base):
    """A regular letter that did not arrive as usual, and what its owner said about it (#1947). One row per series.

    ``state`` is ``open`` (shown), ``later`` (the letter is still coming, ask again on ``ask_again_on``), ``skipped``
    (not this time), ``ended`` (no hint for this series any more) or ``arrived``. The series are worked out anew from
    the documents every day; only hints are stored.
    """

    __tablename__ = "regular_mail_hints"
    __table_args__ = (UniqueConstraint("owner_id", "sender_key", "kind_key", name="uq_regular_mail_hints_series"),)

    id = Column(Integer, primary_key=True, index=True)
    #: Empty only on an instance without sign-in.
    owner_id = Column(String(255), nullable=True, index=True)
    sender_key = Column(String(200), nullable=False)
    kind_key = Column(String(40), nullable=False)
    #: The last letter of the series, and its sender and title for the hint.
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    sender = Column(String(200), nullable=False)
    title = Column(String(300), nullable=False)
    rhythm = Column(String(10), nullable=False)
    last_day = Column(Date, nullable=False)
    expected_on = Column(Date, nullable=False)
    state = Column(String(8), nullable=False, default="open", server_default="open", index=True)
    ask_again_on = Column(Date, nullable=True)
    #: How often this gap was asked about: twice at most.
    asked = Column(Integer, nullable=False, default=1, server_default="1")
    #: The day of the daily mail that named the hint; empty while no mail did.
    mailed_on = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class MissingDocumentNote(Base):
    """What a person said about a document that is missing (#1948), where its source has no place for that itself.

    ``state`` is ``not_needed``, ``there`` or ``uploaded``: a file with ``upload_hash`` was fetched for the entry and is
    still being processed (#1951).
    """

    __tablename__ = "missing_document_notes"
    __table_args__ = (UniqueConstraint("owner_id", "entry", name="uq_missing_document_notes_entry"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False)
    #: The key of the entry, see :mod:`app.services.missing_documents`.
    entry = Column(String(200), nullable=False)
    state = Column(String(12), nullable=False)
    upload_hash = Column(String(64), nullable=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class SenderPortal(Base):
    """The page where a person downloads the letters of one sender (#1951): only the address, never a password."""

    __tablename__ = "sender_portals"
    __table_args__ = (UniqueConstraint("owner_id", "sender_key", name="uq_sender_portals_sender"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False)
    sender_key = Column(String(200), nullable=False)
    sender = Column(String(200), nullable=False)
    url = Column(String(500), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class DocumentReference(Base):
    """An invoice, claim, case or order number on a letter (#1936), as printed and normalised for comparison.

    ``counterparty`` and ``letter_date`` are kept here because letters of one stack are processed side by side, before
    their details are stored with the document. ``state`` is ``refused`` once a person said that this number does not
    connect the letter, and ``waiting`` while its question has to wait because five others are open.
    """

    __tablename__ = "document_references"
    __table_args__ = (
        UniqueConstraint("file_id", "value_key", name="uq_document_references_file_value"),
        Index("ix_document_references_owner_value", "owner_id", "value_key"),
    )

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    owner_id = Column(String(255), nullable=True)
    kind = Column(String(8), nullable=False)
    value = Column(String(200), nullable=False)
    value_key = Column(String(40), nullable=False)
    counterparty = Column(String(200), nullable=True)
    letter_date = Column(Date, nullable=True)
    state = Column(String(8), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TaxItem(Base):
    """A document that belongs in the income tax return of a year (#1529).

    ``status``: ``suggested`` (the model found it), ``confirmed`` or ``rejected``.  ``source`` is ``ai``, ``user`` or
    ``agent`` (written with an API token; always ``suggested`` until the user confirms);
    items a person touched are never replaced by a later extraction.  ``person_owner_id`` is whose return it is:
    an account, ``taxperson:<id>`` (:class:`TaxPerson`) or ``property:<id>`` for the papers of an owners'
    association, which are nobody's return; ``None`` means the household.  A tax item never changes who may see the document.
    """

    __tablename__ = "tax_items"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    owner_id = Column(String, nullable=True, index=True)
    tax_year = Column(Integer, nullable=False, index=True)
    person_owner_id = Column(String, nullable=True, index=True)
    category = Column(String(32), nullable=False)
    amount_cents = Column(Integer, nullable=True)
    note = Column(String(300), nullable=True)
    confidence = Column(Integer, nullable=True)
    source = Column(String(8), nullable=False, default="ai")  # ai, user, agent (an API token, #1581)
    status = Column(String(12), nullable=False, default="suggested", index=True)
    # What the expense is for (#1581): private, employee, business, rental; the object or project by name until
    # projects (#1564) exist; the share that counts (mixed trips) and why.
    purpose = Column(String(12), nullable=True)
    project_label = Column(String(120), nullable=True)
    share_percent = Column(Integer, nullable=False, default=100, server_default="100")
    reason = Column(String(300), nullable=True)
    travel_kind = Column(String(20), nullable=True)  # lodging, transport, meals_allowance (category travel)
    # What the person's other answers say about it: the model's first category once another one took its place, who
    # changed the suggestion (``answers`` = a rule, ``ai`` = a later look), whether it hardly belongs in the return.
    first_category = Column(String(32), nullable=True)
    advice = Column(String(8), nullable=True)
    advice_out = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    advice_reason = Column(String(300), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TaxPerson(Base):
    """Somebody whose tax return the owner also does and who has no account, e.g. a parent.

    ``names`` is a JSON list of the ways letters write the name.  Tax items name the person as
    ``taxperson:<id>`` in ``person_owner_id``; nobody gets access to a document by that.
    """

    __tablename__ = "tax_people"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    names = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TaxReview(Base):
    """One look of the AI at the open tax suggestions of a person and year, after every ten answers.

    ``answers`` is how many answers there were at that time; the next look starts ten answers later.
    """

    __tablename__ = "tax_reviews"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=True, index=True)
    person_owner_id = Column(String(255), nullable=True)
    tax_year = Column(Integer, nullable=False)
    answers = Column(Integer, nullable=False)
    state = Column(String(8), nullable=False)  # pending, done, failed
    looked_at = Column(Integer, nullable=False, default=0, server_default="0")
    changed = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=True)


class TaxExport(Base):
    """A ZIP of a tax folder for one year and person, kept for 24 hours (#1530).

    ``share_token_hash`` is set when the owner hands the ZIP to a tax adviser; the download link needs no account
    and dies with the file.  The ZIP and the row are removed by the cleanup task after ``expires_at``.
    """

    __tablename__ = "tax_exports"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    tax_year = Column(Integer, nullable=False)
    person_owner_id = Column(String, nullable=True)
    include_unchecked = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    # "folder" = folders by category with overview (#1530); "datev" = DATEV XML interface online (#1622);
    # "package" = business payments with their receipts (#1618).
    export_format = Column(String(12), nullable=False, default="folder", server_default="folder")
    month = Column(Integer, nullable=True)  # only for "datev": one month instead of the year
    status = Column(String(10), nullable=False, default="pending")  # pending, ready, failed
    file_path = Column(String, nullable=True)
    item_count = Column(Integer, nullable=True)
    share_token_hash = Column(String(64), nullable=True, unique=True, index=True)
    share_expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)


class BinderExport(Base):
    """A print-ready year binder PDF (#1619): cover, index, tab sheets and stamped documents.

    ``plan`` holds the sections and file ids chosen when the user asked for it (JSON), so the worker renders
    exactly what the preview showed.  The PDF and the row are removed by the cleanup task after ``expires_at``.
    """

    __tablename__ = "binder_exports"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    year = Column(Integer, nullable=False)
    scope = Column(String(300), nullable=False, default="all")
    sort_order = Column(String(10), nullable=False, default="oldest")
    locale = Column(String(10), nullable=True)
    plan = Column(Text, nullable=False)
    status = Column(String(10), nullable=False, default="pending")  # pending, ready, failed
    file_path = Column(String, nullable=True)
    page_count = Column(Integer, nullable=True)
    document_count = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)


class PropertyYearSetting(Base):
    """What a person expects in the year file of one property (#1621).

    A row with ``year`` NULL holds the person's own list of expected documents for the property (``expected``,
    JSON); without it the default list applies.  A row with a year holds the expected documents marked "not
    applicable" that year (``not_applicable``, JSON list of keys).  ``property_code`` is the short hash of the
    property name, so the name is not repeated here.
    """

    __tablename__ = "property_year_settings"
    __table_args__ = (UniqueConstraint("owner_id", "property_code", "year", name="uq_property_year_setting"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    property_code = Column(String(12), nullable=False)
    year = Column(Integer, nullable=True)
    expected = Column(Text, nullable=True)
    not_applicable = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CalendarFeedToken(Base):
    """Secret behind a user's calendar subscription URL (#1526).

    Only the SHA-256 hash of the token is stored; the URL is shown once when it is created.
    One row per owner, so a new link replaces the old one.
    """

    __tablename__ = "calendar_feed_tokens"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class DemoAccount(Base):
    """A throwaway visitor account of a public demo instance (#1534).

    The row says when the account expires; the cleanup task deletes the account and all its data after that.
    ``client_hash`` is a SHA-256 of the visitor address, used only to limit how many demos one address can start.
    """

    __tablename__ = "demo_accounts"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    client_hash = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)


class AutomationHook(Base):
    """Zapier / Make.com compatible webhook subscription for automation triggers.

    External automation platforms subscribe to DocuElevate events via the REST
    hooks protocol.  When an event fires, DocuElevate POSTs a Zapier-compatible
    flat JSON payload to ``target_url``.  The ``hook_type`` field records which
    platform created the subscription (informational only).
    """

    __tablename__ = "automation_hooks"

    id = Column(Integer, primary_key=True, index=True)
    # Hooks are tenant/user scoped; a subscription must never receive events
    # belonging to another authenticated principal.
    owner_id = Column(String, nullable=False, index=True, default="")
    target_url = Column(String, nullable=False)  # URL to POST events to
    secret = Column(String, nullable=True)  # Optional HMAC-SHA256 signing secret
    events = Column(Text, nullable=False)  # JSON list of subscribed event names
    is_active = Column(Boolean, default=True, nullable=False)
    hook_type = Column(String(50), nullable=False, default="generic")  # zapier | make | generic
    description = Column(String, nullable=True)  # Optional human-readable label
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LocalUser(Base):
    """A locally-registered user authenticated by email and bcrypt password.

    Created during the self-registration flow when ``allow_local_signup`` is
    enabled.  The account is inactive (``is_active=False``) until the user
    clicks the verification link sent to their email address.
    """

    __tablename__ = "local_users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    display_name = Column(String(255), nullable=True)
    hashed_password = Column(String(255), nullable=False)
    is_active = Column(Boolean, nullable=False, default=False, server_default="0")
    is_admin = Column(Boolean, nullable=False, default=False, server_default="0")
    email_verification_token = Column(String(128), nullable=True)
    email_verification_sent_at = Column(DateTime(timezone=True), nullable=True)
    # Immutable-at-signup evidence for the legal documents the user accepted.
    # Nullable keeps existing local accounts compatible with the migration.
    terms_accepted_version = Column(String(64), nullable=True)
    terms_accepted_at = Column(DateTime(timezone=True), nullable=True)
    privacy_accepted_version = Column(String(64), nullable=True)
    privacy_accepted_at = Column(DateTime(timezone=True), nullable=True)
    password_reset_token = Column(String(128), nullable=True)
    password_reset_sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LocalUserTotp(Base):
    """The authenticator app of a local account (#1710).

    ``confirmed_at`` stays empty until the person entered a first code; only then the sign-in asks for one.
    Rows of the four tables below belong to a ``LocalUser``. Whoever deletes accounts calls
    ``app.services.second_factor.remove_all`` first: SQLite does not follow the foreign keys and may give the id away
    again.
    """

    __tablename__ = "local_user_totp"

    id = Column(Integer, primary_key=True)
    local_user_id = Column(Integer, ForeignKey("local_users.id", ondelete="CASCADE"), nullable=False, unique=True)
    secret_encrypted = Column(Text, nullable=False)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    #: Time step of the last accepted code, so that no code works twice.
    last_used_step = Column(Integer, nullable=True)
    failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    locked_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class LocalUserRecoveryCode(Base):
    """A one-time code for a sign-in without the authenticator app. Only its hash is stored."""

    __tablename__ = "local_user_recovery_codes"

    id = Column(Integer, primary_key=True)
    local_user_id = Column(Integer, ForeignKey("local_users.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash = Column(String(64), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)


class LocalUserPasskey(Base):
    """A WebAuthn passkey of a local account: only the public half, the private one never leaves the device."""

    __tablename__ = "local_user_passkeys"

    id = Column(Integer, primary_key=True)
    local_user_id = Column(Integer, ForeignKey("local_users.id", ondelete="CASCADE"), nullable=False, index=True)
    #: SHA-256 of the credential id: the id itself may be longer than an index allows.
    credential_hash = Column(String(64), nullable=False, unique=True)
    credential_id = Column(Text, nullable=False)
    public_key = Column(Text, nullable=False)
    #: Random id of the account for the authenticator, the same for all its passkeys. Says nothing about the person.
    user_handle = Column(String(128), nullable=False)
    sign_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    name = Column(String(80), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_used_at = Column(DateTime(timezone=True), nullable=True)


class LoginTicket(Base):
    """A started sign-in step that works once: a passkey challenge, or a password that waits for the second factor.

    The browser holds the token in its signed cookie. The server side makes sure that an old cookie cannot be used
    again.
    """

    __tablename__ = "login_tickets"

    id = Column(Integer, primary_key=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    purpose = Column(String(24), nullable=False)
    local_user_id = Column(Integer, ForeignKey("local_users.id", ondelete="CASCADE"), nullable=True, index=True)
    #: WebAuthn challenge and user handle as JSON.
    payload = Column(Text, nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)


class UserProfile(Base):
    """Per-user profile for admin-managed settings in multi-user mode.

    Each row corresponds to one authenticated user (identified by their
    ``user_id``, which matches ``FileRecord.owner_id``).  The admin can
    create or update profiles to override global defaults such as the
    daily upload limit and to attach notes or block a user.
    """

    __tablename__ = "user_profiles"

    id = Column(Integer, primary_key=True, index=True)

    # Stable user identifier — matches FileRecord.owner_id (OAuth sub / email / username)
    user_id = Column(String, unique=True, nullable=False, index=True)

    # Optional human-readable display name set by the admin
    display_name = Column(String, nullable=True)

    # Per-user daily upload limit; NULL means "use global default"
    daily_upload_limit = Column(Integer, nullable=True)

    # Admin-only free-text notes about this user
    notes = Column(Text, nullable=True)

    # When True the user is prevented from uploading new documents
    is_blocked = Column(Boolean, default=False, nullable=False)

    # Subscription tier: "free" | "starter" | "professional" | "business"
    # NULL is treated as "free" by the subscription utility.
    subscription_tier = Column(String(50), nullable=True, default="free")

    # Billing cycle and overage settings (added in migration 016)
    subscription_billing_cycle = Column(String(10), nullable=False, default="monthly", server_default="monthly")
    subscription_period_start = Column(DateTime(timezone=True), nullable=True)
    allow_overage = Column(Boolean, nullable=False, default=False, server_default="0")
    # When True, this one account may add any number of storage destinations,
    # whatever its plan says (migration 125). Set by the operator only.
    unlimited_destinations = Column(Boolean, nullable=False, default=False, server_default="0")

    # Pending subscription change (added in migration 020_add_subscription_change_pending)
    # When a user requests a downgrade, the new tier is stored here and the
    # change is applied on `subscription_change_pending_date`.  Upgrades are
    # applied immediately and these fields are left NULL.
    subscription_change_pending_tier = Column(String(50), nullable=True)
    subscription_change_pending_date = Column(DateTime(timezone=True), nullable=True)

    # When True, the user is on a complimentary (uncharged) plan — they keep all tier
    # quota benefits but are never billed via Stripe.  Automatically set for admin users.
    is_complimentary = Column(Boolean, nullable=False, default=False, server_default="0")

    # The Tribe this person is working in: their own uploads go there and count against its package, lists and search
    # show only its documents (#1503, #1844). NULL = all Tribes.
    active_tribe_id = Column(String(64), nullable=True)

    # Onboarding tracking (added in migration 017)
    onboarding_completed = Column(Boolean, nullable=False, default=False, server_default="0")
    onboarding_completed_at = Column(DateTime(timezone=True), nullable=True)
    # Resumable per-user product journey.  The JSON payload contains only
    # progress metadata (completed/skipped topics), never credentials.
    onboarding_current_step = Column(Integer, nullable=False, default=1, server_default="1")
    onboarding_journey_state = Column(Text, nullable=True)
    contact_email = Column(String(255), nullable=True)
    preferred_destination = Column(String(50), nullable=True)
    # Google may check the address of a letter (#2071), once the operator has entered a key
    address_check_enabled = Column(Boolean, nullable=False, default=True, server_default=sa_true())
    stripe_customer_id = Column(String(64), nullable=True)
    # Own topic folders (#1609): JSON list of up to 30 names the AI chooses from; NULL = none.
    topic_folders = Column(Text, nullable=True)
    # Filing structure (#1617): "simple" or "recommended"; NULL = the Tribe default, else simple.
    filing_structure = Column(String(20), nullable=True)
    # Legal acknowledgements for OAuth/social accounts, which do not pass
    # through LocalUser signup.
    terms_accepted_version = Column(String(64), nullable=True)
    terms_accepted_at = Column(DateTime(timezone=True), nullable=True)
    privacy_accepted_version = Column(String(64), nullable=True)
    privacy_accepted_at = Column(DateTime(timezone=True), nullable=True)

    # UI language preference for i18n (ISO 639-1 code, e.g. "en", "de", "fr")
    # NULL means "auto-detect from browser Accept-Language header"
    preferred_language = Column(String(10), nullable=True)

    # Default document language for translated versions (ISO 639-1 code).
    # When a document's detected language differs from this value, the system
    # automatically generates and stores a translation into this language.
    # NULL means "use the global DEFAULT_DOCUMENT_LANGUAGE setting".
    default_document_language = Column(String(10), nullable=True)

    # Per-account AI switch (migration 079). NULL = instance default (AI_PROCESSING_DEFAULT_ENABLED).
    # False = no document text or page image of this account goes to an AI or cloud OCR provider.
    ai_processing_enabled = Column(Boolean, nullable=True)
    # The account allows the instance key whose provider account shares data for training (#1555), for
    # documents that are only its own. NULL/False = the key without training (OPENAI_NO_TRAINING_API_KEY).
    ai_training_allowed = Column(Boolean, nullable=True)
    # Bring your own AI key (migration 080): provider ("openai" | "anthropic"), chosen model and the
    # API key encrypted with app.utils.encryption. All three set = the account's AI calls use them.
    ai_byok_provider = Column(String(20), nullable=True)
    ai_byok_model = Column(String(100), nullable=True)
    ai_byok_api_key = Column(Text, nullable=True)
    # Own cloud OCR credentials (migration 081): provider name and its settings as encrypted JSON.
    ocr_byok_provider = Column(String(20), nullable=True)
    ocr_byok_config = Column(Text, nullable=True)

    # UI colour scheme preference: "light" | "dark" | "system" (NULL = instance default UI_DEFAULT_COLOR_SCHEME)
    preferred_theme = Column(String(10), nullable=True)
    # UI design (migration 085): "docuelevate" | "calm" | "paper" | "precision" | "classic" (NULL = instance default UI_THEME)
    preferred_design = Column(String(20), nullable=True)
    # Web interface (migration 156): "classic" | "next" (NULL = follow the instance setting UI_INTERFACE_MODE)
    preferred_interface = Column(String(10), nullable=True)
    # Show the "upload diagnostics" button on every page (migration 132). Off unless the user turns it on.
    show_upload_diagnostics = Column(Boolean, nullable=False, default=False, server_default="0")

    # Custom profile avatar stored as a base64 data-URL (e.g. "data:image/png;base64,...")
    # NULL means use the Gravatar fallback derived from the user's e-mail address.
    avatar_data = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AccountDeletionTombstone(Base):
    """Durable account deletion state used to fence stale jobs and sessions.

    The owner identifier is a SHA-256 hash, retained as a pseudonymous fence;
    it is not anonymous and may be guessable. Workers must respect the fence.
    """

    __tablename__ = "account_deletion_tombstones"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, unique=True, index=True)
    status = Column(String(20), nullable=False, default="deleting", server_default="deleting", index=True)
    requested_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    error = Column(Text, nullable=True)
    cleanup_manifest = Column(Text, nullable=True)
    external_references = Column(Text, nullable=True)


class ProviderGrant(Base):
    """Encrypted OAuth grant retained only for provider revocation."""

    __tablename__ = "provider_grants"
    __table_args__ = (UniqueConstraint("owner_id", "provider", name="uq_provider_grant_owner_provider"),)
    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    provider = Column(String(40), nullable=False)
    encrypted_token = Column(Text, nullable=False)


class LoginIdentity(Base):
    """A provider sign-in that opens an existing profile (#1593).

    Normally the provider's ``sub`` is the owner ID. A member who first existed only as a profile keeps the profile's
    ID, with its documents and destinations, and this row maps the sign-in to it. People can also connect further
    sign-ins to their account themselves (``/account/logins``).
    """

    __tablename__ = "login_identities"
    __table_args__ = (UniqueConstraint("provider", "subject", name="uq_login_identity_provider_subject"),)

    id = Column(Integer, primary_key=True)
    provider = Column(String(40), nullable=False)
    subject = Column(String(255), nullable=False)
    owner_id = Column(String, nullable=False, index=True)
    # ``preferred_username`` of the account: saved searches, comments and pipelines are stored under it.
    username = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SubscriptionPlan(Base):
    """Dynamically configurable subscription plan stored in the database.

    Plans are shown on the public /pricing page and assigned to users via
    UserProfile.subscription_tier (which stores plan_id).  On first start the
    default plans are seeded from TIER_DEFAULTS in app/utils/subscription.py.
    """

    __tablename__ = "subscription_plans"

    id = Column(Integer, primary_key=True, index=True)
    plan_id = Column(String(50), unique=True, nullable=False, index=True)
    name = Column(String(100), nullable=False)
    tagline = Column(String(255), nullable=True)

    # Pricing
    price_monthly = Column(Float, nullable=False, default=0.0)
    price_yearly = Column(Float, nullable=False, default=0.0)
    currency = Column(String(3), nullable=False, default="EUR", server_default="EUR")
    max_seats = Column(Integer, nullable=False, default=1, server_default="1")
    trial_days = Column(Integer, nullable=False, default=0)

    # Volume limits (0 = unlimited)
    lifetime_file_limit = Column(Integer, nullable=False, default=0)
    daily_upload_limit = Column(Integer, nullable=False, default=0)
    monthly_upload_limit = Column(Integer, nullable=False, default=0)
    max_storage_destinations = Column(Integer, nullable=False, default=0)
    max_ocr_pages_monthly = Column(Integer, nullable=False, default=0)
    max_file_size_mb = Column(Integer, nullable=False, default=0)
    max_mailboxes = Column(Integer, nullable=False, default=0)

    # Overage configuration
    overage_percent = Column(Integer, nullable=False, default=20)
    allow_overage_billing = Column(Boolean, nullable=False, default=False)
    overage_price_per_doc = Column(Float, nullable=True)
    overage_price_per_ocr_page = Column(Float, nullable=True)

    # Display / marketing
    is_active = Column(Boolean, nullable=False, default=True)
    is_highlighted = Column(Boolean, nullable=False, default=False)
    badge_text = Column(String(50), nullable=True)
    cta_text = Column(String(100), nullable=False, default="Get started")
    sort_order = Column(Integer, nullable=False, default=0)
    features = Column(Text, nullable=True)  # JSON-encoded list[str]
    api_access = Column(Boolean, nullable=False, default=False)
    stripe_price_id_monthly = Column(String(128), nullable=True)
    stripe_price_id_yearly = Column(String(128), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Pipeline(Base):
    """User-defined processing profile for document handling.

    Pipelines are user-specific.  A pipeline with ``owner_id = NULL`` is a
    *system default* pipeline that only admins may create.  Regular users
    create pipelines under their own ``owner_id``.  When a file has no
    explicit pipeline assigned, the active system default is used.

    The current runtime uses these records as processing profiles, not as an
    executable workflow engine.  OCR step config is applied at runtime; step
    order and non-OCR steps are stored for planning and UI context.
    """

    __tablename__ = "pipelines"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_pipelines_owner_name"),)

    id = Column(Integer, primary_key=True, index=True)

    # Owner of this pipeline.  NULL = system/admin pipeline visible to everyone.
    owner_id = Column(String, nullable=True, index=True)

    # Human-readable name (unique per owner)
    name = Column(String(255), nullable=False)

    # Optional description
    description = Column(Text, nullable=True)

    # When True this pipeline is the default for new files belonging to the owner
    # (or the global default when owner_id is NULL).  Only one pipeline per
    # owner may be active default at a time — enforced at the application level.
    is_default = Column(Boolean, nullable=False, default=False)

    # Soft-disable without deleting
    is_active = Column(Boolean, nullable=False, default=True)
    lifecycle_state = Column(String(20), nullable=False, default="draft", server_default="draft")
    published_version = Column(Integer, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PipelineStep(Base):
    """A processing profile step entry.

    Step order, labels, and enabled state are retained as profile metadata.
    The current runtime applies OCR step config but does not execute this
    table as an ordered workflow plan.
    """

    __tablename__ = "pipeline_steps"

    id = Column(Integer, primary_key=True, index=True)
    pipeline_id = Column(Integer, ForeignKey(_PIPELINES_ID_FK), nullable=False, index=True)

    # Display/planning order within the profile (lower = earlier)
    position = Column(Integer, nullable=False, default=0)

    # One of the recognised step types (see PIPELINE_STEP_TYPES in pipelines.py)
    step_type = Column(String(100), nullable=False)

    # Optional human-readable label override (defaults to step_type label)
    label = Column(String(255), nullable=True)

    # JSON-encoded step-specific configuration dict
    config = Column(Text, nullable=True)

    # Profile metadata only for most step types; OCR config is runtime-applied.
    enabled = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PipelineVersion(Base):
    """Immutable published snapshot of a processing profile."""

    __tablename__ = "pipeline_versions"
    __table_args__ = (UniqueConstraint("pipeline_id", "version", name="uq_pipeline_versions_number"),)

    id = Column(Integer, primary_key=True, index=True)
    pipeline_id = Column(Integer, ForeignKey(_PIPELINES_ID_FK), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    snapshot = Column(Text, nullable=False)
    published_by = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ImapIngestionProfile(Base):
    """Named ingestion profile controlling which attachment types are accepted from IMAP emails.

    Profiles group file-type categories (e.g. "pdf", "office", "images") so users
    can precisely control what gets ingested from each mailbox.

    System-provided built-in profiles (``is_builtin=True``) are seeded by the
    migration and cannot be deleted or renamed.  Users may create their own profiles
    (``owner_id`` set to their identifier) or rely on the global system profiles
    (``owner_id=None``).

    ``allowed_categories`` stores a JSON list of category strings, e.g.::

        '["pdf", "office", "opendocument", "text", "web"]'

    Valid category names are defined in ``app.utils.allowed_types.FILE_TYPE_CATEGORIES``.
    """

    __tablename__ = "imap_ingestion_profiles"

    id = Column(Integer, primary_key=True, index=True)

    # Human-readable profile name (e.g. "Documents Only", "Documents + Images")
    name = Column(String(255), nullable=False)

    # Optional description shown in the UI
    description = Column(Text, nullable=True)

    # Owner of this profile. NULL = global/system profile available to all users.
    owner_id = Column(String, nullable=True, index=True)

    # JSON-encoded list of enabled category keys.  Example: '["pdf","office","text"]'
    # See FILE_TYPE_CATEGORIES in app/utils/allowed_types.py for valid values.
    allowed_categories = Column(Text, nullable=False, default='["pdf","office","opendocument","text","web"]')

    # Built-in system profiles that cannot be deleted or modified via the API.
    is_builtin = Column(Boolean, nullable=False, default=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SftpCredential(Base):
    """A user's login for the built-in SFTP intake service (#1707).

    One row per account. The password is stored as a bcrypt hash and shown to the user only once; a public key may
    be added instead of (or in addition to) the password. Revoking deletes the row.
    """

    __tablename__ = "sftp_credentials"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, unique=True, index=True)
    username = Column(String(64), nullable=False, unique=True, index=True)
    password_hash = Column(String(255), nullable=True)
    public_key = Column(Text, nullable=True)
    public_key_fingerprint = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    last_login_at = Column(DateTime(timezone=True), nullable=True)


class InboundAddress(Base):
    """A mail address whose post becomes documents of one person or one Tribe (#1557).

    ``local_part`` is what replaces ``{name}`` in ``INBOUND_MAIL_ADDRESS_PATTERN``: the chosen ``name``, optionally
    followed by a dot and a random part. ``integration_id`` points at the source the documents carry, so the AI
    switch per source and the Tribe inbox work as for every other source. ``allowed_senders`` is a JSON list of
    addresses and ``@domain`` entries.
    """

    __tablename__ = "inbound_addresses"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    tribe_id = Column(String(64), ForeignKey("tribes.id", ondelete="CASCADE"), nullable=True, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id", ondelete="SET NULL"), nullable=True)
    name = Column(String(40), nullable=False)
    secret_part = Column(String(16), nullable=True)
    local_part = Column(String(64), nullable=False, unique=True, index=True)
    allowed_senders = Column(Text, nullable=False, default="[]", server_default="[]")
    hold_unknown = Column(Boolean, nullable=False, default=True, server_default=true())
    #: ``scanner`` (only allowed senders) or ``shops`` (every confirmed sender, with a copy to ``copy_to``, #1634).
    kind = Column(String(10), nullable=False, default="scanner", server_default="scanner")
    copy_to = Column(String(320), nullable=True, index=True)
    #: ``pending`` until the owner of ``copy_to`` confirmed it, then ``verified``; ``paused`` after failed copies.
    copy_state = Column(String(10), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class InboundCopyTarget(Base):
    """A destination address DocuElevate created at Cloudflare for mail copies (#1634).

    The row stays until the address is removed there, also after its account is gone. It therefore names no owner:
    a target that no :class:`InboundAddress` uses is on its way out.
    """

    __tablename__ = "inbound_copy_targets"

    id = Column(Integer, primary_key=True)
    email = Column(String(320), nullable=False, unique=True, index=True)
    external_id = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class RetiredInboundName(Base):
    """A mail address that was given up (#1557). Nobody else can take it and receive the former owner's post.

    Only hashes are kept, so the row may outlive the account.
    """

    __tablename__ = "retired_inbound_names"

    id = Column(Integer, primary_key=True)
    local_part_hash = Column(String(64), nullable=False, unique=True, index=True)
    holder_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class InboundMail(Base):
    """One mail that arrived at an :class:`InboundAddress` (#1557); the original is the file at ``raw_path``.

    A mail that DocuElevate collected from a mailbox and kept (#2118) has the provider ``mailbox`` and no address.

    ``state``: ``held`` (waits for a decision about the sender), ``queued``, ``processing``, ``done``,
    ``no_documents``, ``failed``, ``rejected`` or ``expired``. ``message_key`` is a hash of the Message-ID, so a
    provider that delivers twice creates one mail.
    """

    __tablename__ = "inbound_mails"
    __table_args__ = (UniqueConstraint("address_id", "message_key", name="uq_inbound_mail_message"),)

    id = Column(Integer, primary_key=True)
    #: Empty once the address was given up; mails that became documents stay.
    address_id = Column(Integer, ForeignKey("inbound_addresses.id", ondelete="SET NULL"), nullable=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    provider = Column(String(20), nullable=False)
    message_key = Column(String(64), nullable=False)
    sender = Column(String(320), nullable=False, default="", server_default="")
    subject = Column(String(255), nullable=False, default="", server_default="")
    raw_path = Column(Text, nullable=True)
    size = Column(Integer, nullable=False, default=0, server_default="0")
    state = Column(String(16), nullable=False, default="queued", server_default="queued", index=True)
    #: Why the mail waits: ``unknown_sender`` or ``suspicious``.
    hold_reason = Column(String(20), nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    error = Column(String(255), nullable=True)
    attention_item_id = Column(Integer, nullable=True)
    #: A document of this mail was deleted for good, and the mail stays for the others (#2083). It still holds the
    #: deleted one, so only the person who received the mail may open it.
    document_deleted = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    #: What became of the copy (#1634): ``copied``, or why there is none: ``auth``, ``cap``, ``failed``.
    copy_result = Column(String(10), nullable=True)
    received_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class InboundMailFile(Base):
    """Which documents came out of which mail (#1557)."""

    __tablename__ = "inbound_mail_files"
    __table_args__ = (UniqueConstraint("mail_id", "file_id", name="uq_inbound_mail_file"),)

    id = Column(Integer, primary_key=True)
    mail_id = Column(Integer, ForeignKey("inbound_mails.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)


class UserImapAccount(Base):
    """Per-user IMAP ingestion account.

    Each row represents one IMAP mailbox that a user wants DocuElevate to
    poll for document attachments.  The periodic ``pull_all_inboxes`` Celery
    task iterates over all active accounts and processes any new emails.

    Quota enforcement: the user's subscription plan's ``max_mailboxes`` field
    controls how many accounts a user may configure (0 = unlimited for paid
    plans; free tier is not permitted any accounts).
    """

    __tablename__ = "user_imap_accounts"

    id = Column(Integer, primary_key=True, index=True)

    # Stable owner identifier — matches FileRecord.owner_id
    owner_id = Column(String, nullable=False, index=True)

    # Human-readable label chosen by the user (e.g. "Work Gmail", "Scanner mailbox")
    name = Column(String(255), nullable=False)

    # IMAP connection settings
    host = Column(String(255), nullable=False)
    port = Column(Integer, nullable=False, default=993)
    username = Column(String(255), nullable=False)
    # Password stored encrypted using Fernet symmetric encryption via
    # app.utils.encryption.encrypt_value / decrypt_value (keyed from SESSION_SECRET).
    # New records are always encrypted; legacy plaintext records are transparently
    # handled by decrypt_value which returns the value unchanged when no "enc:" prefix
    # is present.
    # NULL for accounts that sign in with OAuth (``auth_type != "password"``).
    password = Column(String(1024), nullable=True)
    use_ssl = Column(Boolean, nullable=False, default=True)

    # How DocuElevate signs in: "password" (IMAP LOGIN) or "oauth_microsoft" (XOAUTH2, #1704).
    auth_type = Column(String(32), nullable=False, default="password", server_default="password")
    # OAuth tokens, encrypted with app.utils.encryption.  Never returned by the API and never logged.
    oauth_refresh_token = Column(Text, nullable=True)
    oauth_access_token = Column(Text, nullable=True)
    oauth_token_expires_at = Column(DateTime(timezone=True), nullable=True)

    # Processing options
    # When True, emails are deleted from the mailbox after their attachments are processed
    delete_after_process = Column(Boolean, nullable=False, default=False)

    # Optional reference to an ImapIngestionProfile.
    # NULL means "use the global imap_attachment_filter setting" (system default).
    profile_id = Column(Integer, ForeignKey("imap_ingestion_profiles.id"), nullable=True)

    # When False the account is not polled by the periodic task (but not deleted)
    is_active = Column(Boolean, nullable=False, default=True)

    # Set when somebody switches on a mailbox they connected by signing in (#1536): only mails from this moment on
    # are read, attachments are chosen carefully and nothing in the mailbox is changed. NULL: read in full, as before.
    collect_since = Column(DateTime(timezone=True), nullable=True)
    # False keeps the documents of this mailbox away from AI. Only used together with ``collect_since``.
    ai_processing = Column(Boolean, nullable=False, default=True, server_default=sa_true())
    # True also keeps the whole mail a document came with, as proof of its origin (#2118).
    keep_mails = Column(Boolean, nullable=False, default=False, server_default=sa_false())

    # Last time this mailbox was successfully polled
    last_checked_at = Column(DateTime(timezone=True), nullable=True)

    # Last error message if the most recent poll failed (NULL = last poll succeeded)
    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BackupRecord(Base):
    """Tracks database backup files and their retention metadata.

    Each row represents one backup archive (a gzipped SQLite dump).
    ``backup_type`` classifies the backup for retention purposes:
    - ``hourly``  – kept for up to 4 days (96 snapshots)
    - ``daily``   – kept for up to 3 weeks (21 snapshots)
    - ``weekly``  – kept for up to 13 weeks (≈ 90 days)
    ``local_path`` is the full filesystem path of the local copy (``None``
    once pruned).  ``remote_destination`` and ``remote_path`` describe the
    remote copy when one has been uploaded to a storage provider or e-mailed.
    """

    __tablename__ = "backup_records"

    id = Column(Integer, primary_key=True, index=True)

    # Human-readable archive filename (e.g. backup_hourly_2026-03-07T12-00-00-123456.db.gz)
    filename = Column(String(255), nullable=False, unique=True)

    # Full path on the local filesystem (may be NULL for remote-only backups)
    local_path = Column(String(1024), nullable=True)

    # Classification used by the retention policy
    backup_type = Column(String(20), nullable=False, index=True)  # hourly | daily | weekly

    # Archive size in bytes (0 if unknown)
    size_bytes = Column(Integer, nullable=False, default=0)

    # Checksum of the archive for integrity verification (SHA-256 hex)
    checksum = Column(String(64), nullable=True)

    # Whether the backup was successfully created
    status = Column(String(20), nullable=False, default="ok")  # ok | failed

    # User-safe diagnostic for the most recent failed attempt
    error_detail = Column(Text, nullable=True)

    # Optional isolated restore verification result for this archive
    verification_at = Column(DateTime(timezone=True), nullable=True)
    verification_status = Column(String(20), nullable=True)  # passed | failed | error | skipped | unsupported
    verification_detail = Column(Text, nullable=True)

    # Storage destination where a remote copy was uploaded (e.g. "s3", "dropbox", "email")
    remote_destination = Column(String(50), nullable=True)

    # Path / key of the remote copy (bucket key, folder path, etc.)
    remote_path = Column(String(1024), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    @classmethod
    def newest_first(cls) -> tuple[Any, ...]:
        """Order for every query that decides which backup is the newest or may go.

        Old rows can lack ``created_at`` (#1747). PostgreSQL sorts those before all others when descending, so they
        passed for the newest backups, and the clean-up deleted each fresh dump instead of the oldest one.
        """
        return cls.created_at.is_(None), cls.created_at.desc(), cls.id.desc()


# ---------------------------------------------------------------------------
# Integration direction / type constants
# ---------------------------------------------------------------------------


class IntegrationDirection:
    """Direction of data flow for a UserIntegration."""

    SOURCE = "SOURCE"
    DESTINATION = "DESTINATION"

    ALL = {SOURCE, DESTINATION}


class IntegrationType:
    """Supported integration types for UserIntegration."""

    # Source integrations (ingestion)
    IMAP = "IMAP"
    WATCH_FOLDER = "WATCH_FOLDER"
    WEBHOOK = "WEBHOOK"
    #: Own mail address (#1557). Not in ``ALL``: only ``app.services.inbound_addresses`` creates and removes it.
    MAIL_ADDRESS = "MAIL_ADDRESS"

    # Destination integrations (storage / output)
    S3 = "S3"
    DROPBOX = "DROPBOX"
    GOOGLE_DRIVE = "GOOGLE_DRIVE"
    ONEDRIVE = "ONEDRIVE"
    WEBDAV = "WEBDAV"
    NEXTCLOUD = "NEXTCLOUD"
    FTP = "FTP"
    SFTP = "SFTP"
    EMAIL = "EMAIL"
    PAPERLESS = "PAPERLESS"
    RCLONE = "RCLONE"
    SHAREPOINT = "SHAREPOINT"
    ICLOUD = "ICLOUD"
    VECTOR_DATABASE = "VECTOR_DATABASE"
    NOTION = "NOTION"
    BOX = "BOX"
    AZURE_STORAGE = "AZURE_STORAGE"
    #: Calls a web address with a payload of the person's own design (#1558). ``WEBHOOK`` above is a source.
    OUTGOING_WEBHOOK = "OUTGOING_WEBHOOK"

    ALL = {
        IMAP,
        WATCH_FOLDER,
        WEBHOOK,
        S3,
        DROPBOX,
        GOOGLE_DRIVE,
        ONEDRIVE,
        WEBDAV,
        NEXTCLOUD,
        FTP,
        SFTP,
        EMAIL,
        PAPERLESS,
        RCLONE,
        SHAREPOINT,
        ICLOUD,
        VECTOR_DATABASE,
        NOTION,
        BOX,
        AZURE_STORAGE,
        OUTGOING_WEBHOOK,
    }


class UserIntegration(Base):
    """Generic per-user integration record (source or destination).

    Replaces ad-hoc per-integration-type tables with a single, extensible
    model that supports any combination of ingestion sources and storage
    destinations without schema changes when new integrations are added.

    ``config`` holds non-sensitive connection settings as a JSON string
    (e.g. host, port, bucket name, folder path).

    ``credentials`` holds sensitive secrets (passwords, tokens, API keys)
    as a Fernet-encrypted JSON string.  Always use
    ``app.utils.encryption.encrypt_value`` / ``decrypt_value`` when
    writing / reading this field.

    Example config + credentials shapes by integration type:

    IMAP:
      config      = {"host": "imap.example.com", "port": 993,
                     "username": "user@example.com", "use_ssl": true,
                     "delete_after_process": false,
                     "gmail_apply_labels": true}
      credentials = {"password": "secret"}

    WATCH_FOLDER (local):
      config      = {"source_type": "local",
                     "folder_path": "/data/inbox",
                     "delete_after_process": false}

    WATCH_FOLDER (s3):
      config      = {"source_type": "s3", "bucket": "my-bucket",
                     "region": "us-east-1", "prefix": "inbox/",
                     "endpoint_url": null, "delete_after_process": false}
      credentials = {"access_key_id": "AKI…", "secret_access_key": "…"}

    WATCH_FOLDER (dropbox):
      config      = {"source_type": "dropbox",
                     "folder_path": "/Inbox/Scanner",
                     "delete_after_process": false}
      credentials = {"refresh_token": "…", "app_key": "…",
                     "app_secret": "…"}

    WATCH_FOLDER (google_drive):
      config      = {"source_type": "google_drive",
                     "folder_id": "1abc…",
                     "delete_after_process": false}
      credentials = {"credentials_json": "{…service-account…}"}

    WATCH_FOLDER (onedrive):
      config      = {"source_type": "onedrive",
                     "folder_path": "/Documents/Inbox",
                     "delete_after_process": false}
      credentials = {"refresh_token": "…", "client_id": "…",
                     "client_secret": "…"}

    WATCH_FOLDER (nextcloud):
      config      = {"source_type": "nextcloud",
                     "url": "https://cloud.example.com",
                     "folder_path": "/Documents/Inbox",
                     "delete_after_process": false}
      credentials = {"username": "user", "password": "secret"}

    WATCH_FOLDER (webdav):
      config      = {"source_type": "webdav",
                     "url": "https://webdav.example.com/dav/",
                     "folder_path": "/remote.php/webdav/Inbox",
                     "delete_after_process": false}
      credentials = {"username": "user", "password": "secret"}

    S3:
      config      = {"bucket": "my-bucket", "region": "us-east-1",
                     "endpoint_url": null, "folder_prefix": ""}
      credentials = {"access_key_id": "AKI…", "secret_access_key": "…"}

    DROPBOX:
      config      = {"folder": "/DocuElevate"}
      credentials = {"refresh_token": "…", "app_key": "…",
                     "app_secret": "…"}

    GOOGLE_DRIVE:
      config      = {"folder_id": "1abc…"}
      credentials = {"credentials_json": "{…service-account or OAuth…}"}

    VECTOR_DATABASE:
      config      = {"provider": "qdrant"}
      credentials = null  # operator-managed Qdrant connection

    WEBDAV / NEXTCLOUD:
      config      = {"url": "https://cloud.example.com/dav/",
                     "folder": "/Documents"}
      credentials = {"username": "user", "password": "secret"}
    """

    __tablename__ = "user_integrations"

    id = Column(Integer, primary_key=True, index=True)

    # Stable owner identifier — matches FileRecord.owner_id / UserImapAccount.owner_id
    owner_id = Column(String, nullable=False, index=True)

    # "SOURCE" or "DESTINATION"  (see IntegrationDirection)
    direction = Column(String(20), nullable=False, index=True)

    # One of the IntegrationType constants (e.g. "IMAP", "S3", "DROPBOX")
    integration_type = Column(String(50), nullable=False, index=True)

    # Human-readable label chosen by the user (e.g. "Work Gmail", "S3 Archive")
    name = Column(String(255), nullable=False)

    # Non-sensitive connection configuration (JSON string)
    config = Column(Text, nullable=True)

    # Sensitive credentials — always stored encrypted via encrypt_value()
    credentials = Column(Text, nullable=True)

    # When False the integration is not polled / used by background tasks
    is_active = Column(Boolean, nullable=False, default=True)

    # Timestamp of the last successful use of this integration
    last_used_at = Column(DateTime(timezone=True), nullable=True)

    # Last error message if the most recent operation failed (NULL = last op succeeded)
    last_error = Column(Text, nullable=True)

    # Destination health (#1346): set while a destination is full, unauthorized or
    # unreachable. Deliveries wait instead of failing until a probe succeeds.
    paused_at = Column(DateTime(timezone=True), nullable=True)
    paused_reason = Column(String(20), nullable=True)

    # Set when the credentials belong to someone else (#1596), e.g. a Tribe admin's Dropbox used for a member's
    # folder. NULL means the owner's own credentials. Only that person or a shared Tribe admin may redirect it.
    credentials_owner_id = Column(String, nullable=True, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class StorageCopy(Base):
    """The question whether existing documents also go to a storage destination, and the run that copies them.

    Which documents still have to go is never stored: that follows from ``FileProcessingStep``. ``max_file_id`` is the
    newest document of the run. Later ones arrive through the normal filing.
    """

    __tablename__ = "storage_copies"
    __table_args__ = (UniqueConstraint("integration_id", name="uq_storage_copies_integration"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False)
    #: offered, running, paused (by the person), stopped (too many failures), done, closed (said no, or read the result)
    state = Column(String(8), nullable=False)
    max_file_id = Column(Integer, nullable=False, default=0, server_default="0")
    total = Column(Integer, nullable=False, default=0, server_default="0")
    started_at = Column(DateTime(timezone=True), nullable=True)
    #: Failures are counted from here, so that a person can go on after a stop.
    resumed_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ApiToken(Base):
    """Personal API token for programmatic access.

    Users can create multiple tokens, each with a human-readable name.
    Only the SHA-256 hash of the token is stored; the plaintext is shown
    exactly once at creation time.  A short prefix (first 8 chars) is
    persisted for easy identification in the UI.

    Usage tracking records the timestamp and IP address of the most
    recent request that used the token.
    """

    __tablename__ = "api_tokens"

    id = Column(Integer, primary_key=True, index=True)

    # Stable owner identifier — matches FileRecord.owner_id / UserIntegration.owner_id
    owner_id = Column(String, nullable=False, index=True)

    # Human-readable label chosen by the user (e.g. "CI Pipeline", "Webhook Upload")
    name = Column(String(255), nullable=False)

    # SHA-256 hex digest of the full token value
    token_hash = Column(String(64), nullable=False, unique=True, index=True)

    # First 12 characters of the token for display (e.g. "de_Ab3xY7kL…")
    token_prefix = Column(String(16), nullable=False)

    # Usage tracking
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    last_used_ip = Column(String(45), nullable=True)  # IPv6 max length

    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    # Optional expiry: if set, the token is rejected after this timestamp.
    expires_at = Column(DateTime(timezone=True), nullable=True)

    # JSON list of scopes (#1580, app/utils/token_scopes.py). ["*"] = everything the owner may do (old tokens).
    scopes = Column(Text, nullable=False, default='["*"]', server_default='["*"]')


class McpOAuthClient(Base):
    """An assistant app that registered itself to connect over MCP (#1560, RFC 7591).

    Anyone may register; a client can do nothing until a signed-in user allows it on the consent page.
    ``metadata_json`` holds the registration without the secret, which is stored encrypted.
    """

    __tablename__ = "mcp_oauth_clients"

    client_id = Column(String(64), primary_key=True)
    client_name = Column(String(100), nullable=True)
    metadata_json = Column(Text, nullable=False)
    client_secret = Column(Text, nullable=True)  # encrypted (app.utils.encryption)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class McpOAuthGrant(Base):
    """One user's permission for one assistant to read documents over MCP (#1560).

    The row is created on the consent page together with a one-time code and later holds the hashes of the
    current access and refresh token.  Setting ``revoked_at`` ends the connection at once.
    """

    __tablename__ = "mcp_oauth_grants"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    client_id = Column(String(64), nullable=False, index=True)
    client_name = Column(String(100), nullable=True)
    redirect_host = Column(String(255), nullable=False)
    scopes = Column(Text, nullable=False)  # JSON list, app/services/mcp_oauth.py
    # Allowed with contents before protection levels existed (#1577): still reads documents without a level.
    reads_unclassified = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    resource = Column(String(500), nullable=False)

    code_hash = Column(String(64), nullable=True, unique=True, index=True)
    code_params = Column(Text, nullable=True)  # JSON: redirect_uri, explicit flag, PKCE challenge
    code_expires_at = Column(DateTime(timezone=True), nullable=True)
    code_used_at = Column(DateTime(timezone=True), nullable=True)

    access_hash = Column(String(64), nullable=True, unique=True, index=True)
    access_expires_at = Column(DateTime(timezone=True), nullable=True)
    refresh_hash = Column(String(64), nullable=True, unique=True, index=True)
    refresh_expires_at = Column(DateTime(timezone=True), nullable=True)
    previous_refresh_hash = Column(String(64), nullable=True, index=True)
    rotated_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)


class SharedLink(Base):
    """Shareable, time-limited or view-limited document link.

    A ``SharedLink`` grants unauthenticated access to one ``FileRecord``
    via a cryptographically random URL token.  The link may optionally
    expire after a given datetime, be limited to a fixed number of views,
    and require a password.  Only a PBKDF2-HMAC-SHA256 hash of the
    password is stored.

    Owners can view and revoke their active links from the management UI.
    """

    __tablename__ = "shared_links"

    id = Column(Integer, primary_key=True, index=True)

    # Unique URL-safe token — forms the public /share/<token> URL.
    token = Column(String(64), nullable=False, unique=True, index=True)

    # File this link grants access to.
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=False, index=True)

    # Owner who created the link (matches FileRecord.owner_id).
    owner_id = Column(String, nullable=False, index=True)

    # Optional human-readable description chosen by the creator.
    label = Column(String(255), nullable=True)

    # Time-based expiration (NULL = never expires).
    expires_at = Column(DateTime(timezone=True), nullable=True)

    # View-count limit (NULL = unlimited).
    max_views = Column(Integer, nullable=True)

    # Cumulative view count (incremented on every successful access).
    view_count = Column(Integer, nullable=False, default=0)

    # Optional password protection — stores PBKDF2-HMAC-SHA256 hex digest.
    password_hash = Column(String(128), nullable=True)

    # Whether the link is still valid (set to False to revoke immediately).
    is_active = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    revoked_at = Column(DateTime(timezone=True), nullable=True)


class UserNotificationTarget(Base):
    """Per-user notification target (email or webhook channel)."""

    __tablename__ = "user_notification_targets"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    channel_type = Column(String(20), nullable=False)  # "email" or "webhook"
    name = Column(String(255), nullable=False)  # Human-readable label
    config = Column(Text, nullable=True)  # JSON: smtp config or webhook url
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class UserNotificationPreference(Base):
    """Mapping: which user events trigger which notification channel."""

    __tablename__ = "user_notification_preferences"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    event_type = Column(String(50), nullable=False)  # "document.processed", "document.failed"
    channel_type = Column(String(20), nullable=False)  # "in_app", "email", "webhook"
    target_id = Column(Integer, nullable=True)  # NULL = in_app, else UserNotificationTarget.id
    is_enabled = Column(Boolean, nullable=False, default=True)

    __table_args__ = (UniqueConstraint("owner_id", "event_type", "channel_type", "target_id"),)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class InAppNotification(Base):
    """In-app notification record for the bell icon / inbox."""

    __tablename__ = "in_app_notifications"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    event_type = Column(String(50), nullable=False)  # "document.processed", "document.failed"
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=True)
    is_read = Column(Boolean, nullable=False, default=False, index=True)
    file_id = Column(Integer, nullable=True)  # Optional link to FileRecord
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class ScheduledJob(Base):
    """
    Configuration record for an admin-managed scheduled batch processing job.

    Each row represents one recurring job entry.  The Celery Beat schedule is
    built from these rows at worker startup; changes take effect after the
    worker process is restarted.

    Schedule types
    --------------
    - ``"cron"``     – standard cron expression fields (minute/hour/…)
    - ``"interval"`` – fixed interval in seconds (e.g. 3600 for hourly)
    """

    __tablename__ = "scheduled_jobs"

    id = Column(Integer, primary_key=True, index=True)

    # Unique machine-readable key used as the Celery Beat schedule entry name.
    name = Column(String(100), unique=True, nullable=False, index=True)

    # Human-readable display name shown in the admin UI.
    display_name = Column(String(255), nullable=False)

    # Short description of what the job does.
    description = Column(Text, nullable=True)

    # Fully-qualified Celery task name, e.g. "app.tasks.batch_tasks.process_new_documents".
    task_name = Column(String(255), nullable=False)

    # Whether the job is active.  Inactive jobs are excluded from the beat schedule.
    enabled = Column(Boolean, nullable=False, default=True)

    # Schedule type: "cron" or "interval".
    schedule_type = Column(String(20), nullable=False, default="cron")

    # --- Cron fields (used when schedule_type == "cron") ---
    cron_minute = Column(String(50), nullable=False, default="0")
    cron_hour = Column(String(50), nullable=False, default="*")
    cron_day_of_week = Column(String(50), nullable=False, default="*")
    cron_day_of_month = Column(String(50), nullable=False, default="*")
    cron_month_of_year = Column(String(50), nullable=False, default="*")

    # --- Interval field (used when schedule_type == "interval") ---
    # Interval in seconds; e.g. 3600 = hourly, 86400 = daily.
    interval_seconds = Column(Integer, nullable=True)

    # Timestamps populated by the worker after each execution.
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    last_run_status = Column(String(20), nullable=True)  # "success", "failed", "running"
    last_run_detail = Column(Text, nullable=True)  # Brief result summary or error

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ClassificationRuleModel(Base):
    """Custom document classification rule.

    Rules are evaluated during the ``classify`` pipeline step to assign a
    category to a document.  System-wide rules have ``owner_id IS NULL``;
    user-specific rules belong to a single owner.
    """

    __tablename__ = "classification_rules"

    id = Column(Integer, primary_key=True, index=True)

    # NULL = system-wide rule visible to all users.
    owner_id = Column(String, nullable=True, index=True)

    # Human-readable rule name (unique per owner).
    name = Column(String(255), nullable=False)

    # Target category (e.g. "invoice", "contract", "receipt").
    category = Column(String(100), nullable=False, index=True)

    # Rule type: "filename_pattern", "content_keyword", or "metadata_match".
    rule_type = Column(String(50), nullable=False)

    # The matching pattern:
    #   - filename_pattern: a regex
    #   - content_keyword: pipe-separated keywords
    #   - metadata_match: "field=value"
    pattern = Column(String(1000), nullable=False)

    # Higher priority rules are evaluated first (default 0).
    priority = Column(Integer, nullable=False, default=0)

    # Whether pattern matching is case-sensitive.
    case_sensitive = Column(Boolean, nullable=False, default=False)

    # Disabled rules are skipped during classification.
    enabled = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_classification_rules_owner_name"),)


class PrivacyRuleModel(Base):
    """Owner-scoped rule that may only set a file's ``is_private`` flag."""

    __tablename__ = "privacy_rules"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    rule_type = Column(String(50), nullable=False)
    pattern = Column(String(1000), nullable=False)
    priority = Column(Integer, nullable=False, default=0)
    case_sensitive = Column(Boolean, nullable=False, default=False)
    enabled = Column(Boolean, nullable=False, default=True)
    policy_version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_privacy_rules_owner_name"),)


class PrivacyDecisionAudit(Base):
    """Immutable reason record for an owner or rule privacy decision."""

    __tablename__ = "privacy_decision_audits"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    owner_id = Column(String, nullable=False, index=True)
    rule_id = Column(Integer, ForeignKey("privacy_rules.id", ondelete="SET NULL"), nullable=True, index=True)
    source = Column(String(20), nullable=False)
    is_private = Column(Boolean, nullable=False)
    policy_version = Column(Integer, nullable=True)
    evidence = Column(Text, nullable=True)
    confidence = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class MobileDevice(Base):
    """Registered mobile device for push notifications.

    Stores the push token (Expo push token, FCM token, or APNs token) for a
    specific user device so that document-processing events can be forwarded
    as push notifications to the native mobile app.
    """

    __tablename__ = "mobile_devices"

    id = Column(Integer, primary_key=True, index=True)

    # User that owns this device registration.
    owner_id = Column(String, nullable=False, index=True)

    # Human-readable name the user gave this device (e.g. "John's iPhone").
    device_name = Column(String(255), nullable=True)

    # Platform: "ios", "android", or "web".
    platform = Column(String(20), nullable=False, default="ios")

    # Expo push token (ExponentPushToken[…]) or raw FCM/APNs token.
    push_token = Column(String(512), nullable=False)

    # Whether push notifications are enabled for this device.
    is_active = Column(Boolean, nullable=False, default=True)

    # Timestamps.
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("owner_id", "push_token", name="uq_mobile_device_owner_token"),)


class UserSession(Base):
    """Server-side session tracking for invalidation and device management.

    Each row represents an active browser or app session.  The ``session_token``
    is stored in the user's cookie and validated on every authenticated request.
    Revoking a row (``is_revoked=True``) immediately terminates that session
    on the next request.
    """

    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True, index=True)

    # Cryptographically random token stored in the session cookie.
    session_token = Column(String(128), unique=True, nullable=False, index=True)

    # Stable owner identifier — matches FileRecord.owner_id.
    user_id = Column(String, nullable=False, index=True)

    # Client metadata for display in the session management UI.
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(512), nullable=True)
    device_info = Column(String(255), nullable=True)

    is_revoked = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_active_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)


class LoginDevice(Base):
    """A browser that has signed in to an account before, known by a random cookie. Only its hash is stored."""

    __tablename__ = "login_devices"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    device_hash = Column(String(64), nullable=False)
    device_info = Column(String(255), nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, index=True)

    __table_args__ = (UniqueConstraint("owner_id", "device_hash", name="uq_login_device_owner_hash"),)


class SecurityEvent(Base):
    """A sign-in or a change that matters for security, and whether somebody was warned about it.

    Written by app/services/security_events.py, judged and reported by app/services/security_alerts.py.
    """

    __tablename__ = "security_events"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, index=True)
    kind = Column(String(40), nullable=False, index=True)
    # The account that signed in or that made the change; None for a request without sign-in.
    owner_id = Column(String, nullable=True, index=True)
    actor = Column(String(255), nullable=True)
    is_admin = Column(Boolean, nullable=False, default=False)
    method = Column(String(64), nullable=True)
    ip_address = Column(String(64), nullable=True)
    device_info = Column(String(255), nullable=True)
    known_device = Column(Boolean, nullable=False, default=False)
    # Who runs the network of the address, and the country that company is registered in.
    network = Column(String(255), nullable=True)
    country = Column(String(2), nullable=True)
    details = Column(Text, nullable=True)  # JSON: what changed; never a secret
    reasons = Column(Text, nullable=True)  # JSON list: why somebody was warned
    handled_at = Column(DateTime(timezone=True), nullable=True, index=True)
    alerted_at = Column(DateTime(timezone=True), nullable=True, index=True)


class QRLoginChallenge(Base):
    """Time-limited QR code login challenge for mobile app authentication.

    A logged-in web user generates a challenge that produces a QR code.  The
    mobile app scans the QR code and calls the claim endpoint with the
    ``challenge_token``.  The server verifies the challenge is still valid,
    unclaimed, and unexpired, then issues an API token for the mobile app.

    Security properties:
    * Time-bound (default 2 minutes).
    * Single-use (``is_claimed`` prevents replay).
    * Cryptographically random 64-byte token.
    * Bound to the creating user — only that user's mobile device receives a
      token.
    """

    __tablename__ = "qr_login_challenges"

    id = Column(Integer, primary_key=True, index=True)

    # Cryptographically random token encoded in the QR code.
    challenge_token = Column(String(128), unique=True, nullable=False, index=True)

    # The user who created this challenge (from the web session).
    user_id = Column(String, nullable=False, index=True)

    # Set when a Tribe admin created the challenge for a member without a login (#1626):
    # the admin and the Tribe. The app is then signed in as ``user_id`` with limited rights.
    created_by = Column(String, nullable=True)
    tribe_id = Column(String(64), nullable=True)

    # Whether the challenge has been successfully claimed by a mobile app.
    is_claimed = Column(Boolean, nullable=False, default=False)

    # Whether the challenge has been explicitly cancelled or expired.
    is_cancelled = Column(Boolean, nullable=False, default=False)

    # IP address of the web client that created the challenge.
    created_by_ip = Column(String(45), nullable=True)

    # IP address of the mobile client that claimed the challenge.
    claimed_by_ip = Column(String(45), nullable=True)

    # Device name provided by the mobile app when claiming.
    device_name = Column(String(255), nullable=True)

    # The API token ID that was issued to the mobile app (for audit trail).
    issued_token_id = Column(Integer, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)


class ComplianceTemplate(Base):
    """Pre-built compliance configuration templates (GDPR, HIPAA, SOC2).

    Each row represents an applied compliance template.  The ``settings_json``
    column stores the concrete setting key/value pairs that were written when
    the template was applied.  ``status`` tracks the current compliance posture.

    Unused since the compliance page was removed (#1567).  The table stays so no migration is needed.
    """

    __tablename__ = "compliance_templates"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(50), unique=True, nullable=False, index=True)  # GDPR, HIPAA, SOC2
    display_name = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    settings_json = Column(Text, nullable=False, default="{}")  # JSON of applied settings
    enabled = Column(Boolean, nullable=False, default=False)
    status = Column(String(20), nullable=False, default="not_applied")  # not_applied, compliant, partial, non_compliant
    applied_at = Column(DateTime(timezone=True), nullable=True)
    applied_by = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PipelineRoutingRule(Base):
    """Conditional routing rule that assigns documents to pipelines.

    Rules are evaluated in ascending ``position`` order for a given owner.
    The first rule whose condition matches the document properties wins and
    the document is routed to ``target_pipeline_id``.  If no rule matches,
    the caller falls back to the owner's (or system) default pipeline.

    Supported fields:
        file_type, document_type, category, filename, size, and any key
        inside the AI-extracted metadata JSON (prefixed ``metadata.``).

    Supported operators:
        equals, not_equals, contains, not_contains, regex, gt, lt, gte, lte.
    """

    __tablename__ = _ROUTING_RULES_TABLE

    id = Column(Integer, primary_key=True, index=True)

    # Owner of this rule.  NULL = system-wide rule (admin only).
    owner_id = Column(String, nullable=True, index=True)

    # Human-readable label for the rule.
    name = Column(String(255), nullable=False)

    # Evaluation order (lower = earlier).  First matching rule wins.
    position = Column(Integer, nullable=False, default=0)

    # The document property to evaluate.
    # Built-in: file_type, document_type, category, filename, size.
    # For AI metadata fields, use the "metadata.<key>" prefix.
    field = Column(String(255), nullable=False)

    # Comparison operator.
    operator = Column(String(50), nullable=False)

    # Value to compare against (always stored as text; cast as needed).
    value = Column(String(1024), nullable=False)

    # Target pipeline when the condition matches.
    target_pipeline_id = Column(Integer, ForeignKey(_PIPELINES_ID_FK), nullable=False, index=True)

    # Soft-disable without deleting.
    is_active = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class DocumentComment(Base):
    """Threaded comment on a document.

    Supports threaded replies via ``parent_id`` and @mentions via the
    ``mentions`` column (comma-separated user identifiers).
    """

    __tablename__ = "document_comments"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    parent_id = Column(Integer, ForeignKey("document_comments.id"), nullable=True, index=True)
    body = Column(Text, nullable=False)
    mentions = Column(Text, nullable=True)
    is_resolved = Column(Boolean, nullable=False, default=False, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class DocumentAnnotation(Base):
    """Text annotation on a specific page and position of a PDF document.

    Stores the bounding-box coordinates (``x``, ``y``, ``width``,
    ``height``) relative to the page dimensions so that the annotation
    can be rendered on top of the PDF viewer.
    """

    __tablename__ = "document_annotations"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    page = Column(Integer, nullable=False)
    x = Column(Float, nullable=False)
    y = Column(Float, nullable=False)
    width = Column(Float, nullable=False, default=0)
    height = Column(Float, nullable=False, default=0)
    content = Column(Text, nullable=False)
    annotation_type = Column(String(50), nullable=False, default="note", server_default="note")
    color = Column(String(20), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ---------------------------------------------------------------------------
# File sharing
# ---------------------------------------------------------------------------

# Valid roles for FileShare.role
FILE_SHARE_ROLE_VIEWER = "viewer"
FILE_SHARE_ROLE_EDITOR = "editor"
FILE_SHARE_ROLES = (FILE_SHARE_ROLE_VIEWER, FILE_SHARE_ROLE_EDITOR)


class FileShare(Base):
    """Grants a named user access to a ``FileRecord`` owned by someone else.

    The ``owner_id`` column records who created the share (must be the file
    owner).  ``shared_with_user_id`` is the recipient's stable user
    identifier (the same kind of string used in ``FileRecord.owner_id``).

    Roles
    -----
    ``viewer``  — can read the file, comments, and annotations; may add
                  comments/annotations; cannot delete or share.
    ``editor``  — all viewer rights plus the ability to edit document
                  metadata; cannot delete or re-share.

    Only the file owner may create, update, or revoke shares.
    """

    __tablename__ = "file_shares"

    id = Column(Integer, primary_key=True, index=True)

    # The document being shared.
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK), nullable=False, index=True)

    # The user who granted the share (must match FileRecord.owner_id).
    owner_id = Column(String, nullable=False, index=True)

    # The user receiving the share.
    shared_with_user_id = Column(String, nullable=False, index=True)

    # "viewer" or "editor"
    role = Column(String(20), nullable=False, default=FILE_SHARE_ROLE_VIEWER)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("file_id", "shared_with_user_id", name="uq_file_share_file_user"),)


class ReadingGrant(Base):
    """One member of a Tribe lets another one read all their letters, until they take it back.

    A row alone opens nothing: ``app.utils.user_scope.granted_file_ids`` decides on every access which letters it
    covers, and only while both people share a Tribe.
    """

    __tablename__ = "reading_grants"

    id = Column(Integer, primary_key=True, index=True)
    giver_id = Column(String, nullable=False, index=True)
    reader_id = Column(String, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("giver_id", "reader_id", name="uq_reading_grants_giver_reader"),)


class Project(Base):
    """Something documents belong to besides person and folder, e.g. a house or a renovation (#1564).

    A project belongs to one person and has no login. ``status`` is ``suggested`` (found in the documents, waits
    for a yes), ``active``, ``archived`` or ``dismissed`` (a no; the same suggestion does not come back). The
    properties of the context profile (#1579) are the projects of the kinds ``rental``, ``own_use`` and
    ``association`` (a whole building that belongs to several owners). ``tax_person_id`` is whose tax return a
    property belongs to; ``None`` means the owner's own.
    ``suggestion_key`` is the normalised address a suggestion came from.
    """

    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("owner_id", "suggestion_key", name="uq_projects_owner_suggestion"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    kind = Column(String(12), nullable=False, default="other", server_default="other")
    address = Column(String(300), nullable=True)
    description = Column(Text, nullable=True)
    status = Column(String(12), nullable=False, default="active", server_default="active", index=True)
    source = Column(String(12), nullable=False, default="user", server_default="user")
    suggestion_key = Column(String(200), nullable=True)
    tax_person_id = Column(
        Integer, ForeignKey("tax_people.id", name="fk_projects_tax_person", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ProjectIdentifier(Base):
    """A mark by which documents of a project are recognised (#1564).

    ``kind`` is ``address``, ``name``, ``person``, ``sender`` or ``number``. ``confirmed`` and ``rejected`` count
    the person's own decisions on documents this mark led to; they decide whether it may assign by itself.
    """

    __tablename__ = "project_identifiers"
    __table_args__ = (UniqueConstraint("project_id", "kind", "value_key", name="uq_project_identifiers_value"),)

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(10), nullable=False)
    value = Column(String(200), nullable=False)
    value_key = Column(String(200), nullable=False, index=True)
    source = Column(String(12), nullable=False, default="user", server_default="user")
    confirmed = Column(Integer, nullable=False, default=0, server_default="0")
    rejected = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ProjectDocument(Base):
    """A document of a project (#1564): ``suggested``, ``confirmed`` or ``rejected``.

    ``source`` is ``user`` when the person decided and ``rule`` when a mark led here. ``reason`` is a JSON list
    of the marks (kind and value) that matched.
    """

    __tablename__ = "project_documents"
    __table_args__ = (UniqueConstraint("project_id", "file_id", name="uq_project_documents_project_file"),)

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(12), nullable=False, default="suggested", server_default="suggested", index=True)
    source = Column(String(12), nullable=False, default="rule", server_default="rule")
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    decided_at = Column(DateTime(timezone=True), nullable=True)


class AssignmentRule(Base):
    """What a person said in their own words about whom letters concern, and how DocuElevate understood it.

    ``conditions`` is JSON, see :mod:`app.utils.assignment_rules`. ``action`` is ``about`` (the letter concerns
    the target; nobody gets access) or ``address`` (the letter lies with a member of the Tribe). ``target`` is
    ``me``, ``taxperson:<id>``, ``property:<project id>`` or ``member:<user id>``.
    """

    __tablename__ = "assignment_rules"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    sentence = Column(Text, nullable=False)
    conditions = Column(Text, nullable=False)
    action = Column(String(8), nullable=False)
    target = Column(String(300), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default=sa_true())
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class AssignmentHit(Base):
    """A letter a rule caught (``applied``), one it caught wrongly (``wrong``), or a person's own answer (``manual``).

    A manual row has no rule; its target may be empty, which means that the letter is about nobody in particular.
    Neither kind of answer is ever replaced by a rule.
    """

    __tablename__ = "assignment_hits"
    __table_args__ = (UniqueConstraint("rule_id", "file_id", name="uq_assignment_hits_rule_file"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    rule_id = Column(Integer, ForeignKey("assignment_rules.id", ondelete="CASCADE"), nullable=True, index=True)
    action = Column(String(8), nullable=False)
    target = Column(String(300), nullable=False)
    status = Column(String(8), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class AgentNote(Base):
    """A Markdown note DocuElevate keeps up to date in one destination (#1775).

    ``note_key`` is ``action:<file id>``, ``contract:<id>`` or ``project:<id>:<year>``. ``file_name`` never changes
    once written, so the note is updated in place. ``content_hash`` is the hash of the text last delivered.
    ``ai_text`` is the summary of the AI; ``ai_hash`` stands for the facts it was made from and ``ai_sources`` is a
    JSON list of the documents it used, so the text is dropped when one of them may no longer be shown.
    """

    __tablename__ = "agent_notes"
    __table_args__ = (UniqueConstraint("integration_id", "note_key", name="uq_agent_notes_integration_key"),)

    id = Column(Integer, primary_key=True, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False, index=True)
    note_key = Column(String(80), nullable=False)
    file_name = Column(String(255), nullable=False)
    content_hash = Column(String(64), nullable=True)
    ai_text = Column(Text, nullable=True)
    ai_hash = Column(String(64), nullable=True)
    ai_model = Column(String(120), nullable=True)
    ai_sources = Column(Text, nullable=True)
    ai_created_at = Column(DateTime(timezone=True), nullable=True)
    written_at = Column(DateTime(timezone=True), nullable=True)


class UserContextProfile(Base):
    """What an agent needs to sort a person's documents (#1579): calendar, employer, business, objects.

    ``calendar_ics_url`` is encrypted with ``app.utils.encryption`` and never returned by the API; DocuElevate
    stores only the address, no appointments. ``employer_reimburses`` is a JSON list. ``objects`` is no longer
    used: properties are projects now (#1564); the old values stay as a way back.
    """

    __tablename__ = "user_context_profiles"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    calendar_ics_url = Column(Text, nullable=True)
    employer = Column(String(200), nullable=True)
    employer_reimburses = Column(Text, nullable=True)
    has_business = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    business_profit_method = Column(String(10), nullable=True)
    objects = Column(Text, nullable=True)
    notes_for_agents = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FinancialAccount(Base):
    """A bank account, card or payment service of a person (#1629), proposed from filed statements or added by hand.

    ``number_encrypted`` holds the IBAN or card number encrypted with ``app.utils.encryption``; ``number_hash`` is a
    keyed hash for matching and ``number_last4`` the only part ever shown. ``status`` is ``suggested``,
    ``confirmed`` or ``ignored``.
    """

    __tablename__ = "financial_accounts"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    institution = Column(String(200), nullable=True)
    kind = Column(String(20), nullable=False, default="current")
    label = Column(String(200), nullable=True)
    number_encrypted = Column(Text, nullable=True)
    number_hash = Column(String(64), nullable=True, index=True)
    number_last4 = Column(String(8), nullable=True)
    rhythm = Column(String(10), nullable=False, default="monthly")
    purpose = Column(String(10), nullable=False, default="private")
    property_name = Column(String(120), nullable=True)
    status = Column(String(10), nullable=False, default="suggested", index=True)
    #: Bank sign-in that fetches the lines of this account (#1633), and the last day already fetched.
    bank_connection_id = Column(
        Integer,
        ForeignKey("bank_connections.id", name="fk_financial_accounts_bank_connection", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    lines_fetched_until = Column(Date, nullable=True)
    #: Also take in the bank's PDF statements (#1781). Off until the person switches it on.
    fetch_statements = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    #: Where the person downloads the statement and what to click there (#1630); empty = the built-in default.
    statement_url = Column(String(500), nullable=True)
    statement_hint = Column(String(500), nullable=True)
    #: JSON: which column of this account's CSV export means what, set once by the person (#1632).
    csv_mapping = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BankConnection(Base):
    """One access to a bank (#1633): a FinTS sign-in, or a consent given through Enable Banking (``provider``).

    ``login_encrypted`` holds the sign-in name or the consent's session, ``state_encrypted`` what the other side
    expects to see again (system id, TAN method, an open approval).  ``pin_encrypted`` is empty unless the person
    asked to keep the PIN and the operator allows it.  ``busy_until`` keeps two requests out of the same dialog.
    """

    __tablename__ = "bank_connections"
    __table_args__ = (UniqueConstraint("owner_id", "bank_code", "login_hash", name="uq_bank_connection_login"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    #: fints or enable_banking
    provider = Column(String(16), nullable=False, default="fints", server_default="fints")
    #: Bank code (FinTS) or the country of the bank (Enable Banking).
    bank_code = Column(String(8), nullable=False)
    bank_name = Column(String(200), nullable=True)
    server_url = Column(String(300), nullable=False)
    login_hash = Column(String(64), nullable=False)
    login_encrypted = Column(Text, nullable=False)
    state_encrypted = Column(Text, nullable=True)
    pin_encrypted = Column(Text, nullable=True)
    #: Whether the bank offers PDF statements over FinTS; empty until the first sign-in.
    offers_statements = Column(Boolean, nullable=True)
    #: Until when a consent given through Enable Banking is valid.
    consent_until = Column(DateTime(timezone=True), nullable=True)
    #: new, active, waiting_bank (the bank does not know the product registration yet)
    status = Column(String(16), nullable=False, default="new", server_default="new")
    last_error = Column(String(40), nullable=True)
    last_fetch_at = Column(DateTime(timezone=True), nullable=True)
    busy_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class BankLine(Base):
    """One booked line of a financial account.  ``line_hash`` makes every import idempotent.

    Visible to the account's owner only; never sent to a destination and never part of a companion file.
    """

    __tablename__ = "bank_lines"
    __table_args__ = (
        UniqueConstraint("account_id", "line_hash", name="uq_bank_line_hash"),
        Index("ix_bank_lines_account_date", "account_id", "booking_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("financial_accounts.id", ondelete="CASCADE"), nullable=False)
    owner_id = Column(String, nullable=False, index=True)
    booking_date = Column(Date, nullable=False)
    value_date = Column(Date, nullable=True)
    amount_cents = Column(BigInteger, nullable=False)
    currency = Column(String(3), nullable=False, default="EUR", server_default="EUR")
    counterparty = Column(String(300), nullable=True)
    reference = Column(Text, nullable=True)
    #: Keyed hash of the other side's IBAN, to find the document that names the same IBAN. Never shown.
    counterparty_key = Column(String(64), nullable=True)
    #: How money went out: standing_order, transfer or direct_debit; empty when the bank does not say.
    payment_kind = Column(String(16), nullable=True)
    #: fints, eb (Enable Banking), csv, camt, mt940 or pdf (#1632); ``file_id`` is the statement document the line was read from.
    source = Column(String(10), nullable=False, default="fints", server_default="fints")
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    line_hash = Column(String(64), nullable=False)
    #: The person said that this payment needs no receipt (#1606).
    no_receipt_needed = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class FetchedStatement(Base):
    """A PDF statement the bank delivered over FinTS (#1781), so that it is taken in only once.

    ``sha256`` finds the document again when it is processed: it is linked to this account and month then.
    """

    __tablename__ = "fetched_statements"
    __table_args__ = (UniqueConstraint("account_id", "sha256", name="uq_fetched_statement"),)

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("financial_accounts.id", ondelete="CASCADE"), nullable=False)
    owner_id = Column(String, nullable=False, index=True)
    #: Year and number at the bank (``2026-03``), if it numbers its statements.
    number = Column(String(12), nullable=True)
    month = Column(String(7), nullable=True)
    sha256 = Column(String(64), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class BankServiceKey(Base):
    """A person's own access to Enable Banking (#1633): application id and private key, both encrypted."""

    __tablename__ = "bank_service_keys"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    application_encrypted = Column(Text, nullable=False)
    private_key_encrypted = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PaymentLink(Base):
    """A booked line and the receipt that belongs to it (#1606).

    ``status`` is ``linked``, ``suggested`` or ``rejected`` (undone or refused by the person, never proposed again).
    ``rule`` says why: ``reference``, ``iban``, ``similar``, ``sum`` or ``user``.  Several receipts can share a line.
    """

    __tablename__ = "payment_links"
    __table_args__ = (UniqueConstraint("line_id", "file_id", name="uq_payment_link"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    line_id = Column(Integer, ForeignKey("bank_lines.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(10), nullable=False)
    rule = Column(String(10), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FinancialAccountDocument(Base):
    """A filed statement of a financial account (#1629); a document belongs to at most one account."""

    __tablename__ = "financial_account_documents"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("financial_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, unique=True)
    owner_id = Column(String, nullable=False, index=True)
    statement_month = Column(String(7), nullable=True)
    #: The person chose the month themselves (#1630); a later detection keeps it.
    month_by_user = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    #: Reading with AI, only after a click (#1804): ``queued``, ``reading``, or why it gave nothing (``unproven``,
    #: ``no_lines``, ``too_long``, ``off``, ``failed``). NULL: never asked for, or the lines are there.
    ai_state = Column(String(12), nullable=True)
    ai_asked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class FinancialAccountMonth(Base):
    """What a person said about one month of an account (#1630): no statement needed, or a file they just uploaded.

    ``upload_hash`` is the SHA-256 of the file chosen in the checklist; the document with this hash is linked to the
    account and month as soon as it is processed, also when its account number cannot be read.
    """

    __tablename__ = "financial_account_months"
    __table_args__ = (UniqueConstraint("account_id", "month", name="uq_financial_account_month"),)

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("financial_accounts.id", ondelete="CASCADE"), nullable=False)
    owner_id = Column(String, nullable=False, index=True)
    month = Column(String(7), nullable=False)
    not_needed = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    upload_hash = Column(String(64), nullable=True, index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReceiptMonth(Base):
    """State of one person's monthly receipts session (#1620): open, closed, or closed with gaps.

    The month is the intake month (``YYYY-MM``).  Closing can be undone; then the row goes back to ``open``.
    """

    __tablename__ = "receipt_months"
    __table_args__ = (UniqueConstraint("owner_id", "month", name="uq_receipt_month"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    month = Column(String(7), nullable=False)
    state = Column(String(12), nullable=False, default="open")  # open, closed, closed_gaps
    closed_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReceiptReminder(Base):
    """The monthly receipts reminder of one person (#1620).  Off until the person switches it on.

    ``week`` is the week of the month (1 to 4, or 5 for the last); ``weekday`` is 0 = Monday to 6 = Sunday.
    ``last_sent_month`` is the session month the last reminder was about, so a day is never reminded twice.
    """

    __tablename__ = "receipt_reminders"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    enabled = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    weekday = Column(Integer, nullable=False, default=5, server_default="5")
    week = Column(Integer, nullable=False, default=1, server_default="1")
    last_sent_month = Column(String(7), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class EmergencyFolder(Base):
    """What a person set for their emergency folder (#1543): the waiting period and a note for the trusted people.

    No row means the defaults. ``note`` is encrypted with ``app.utils.encryption``.
    """

    __tablename__ = "emergency_folders"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    wait_days = Column(Integer, nullable=False, default=7, server_default="7")
    note = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class EmergencyDocument(Base):
    """A document its owner put into the emergency folder by hand (#1543)."""

    __tablename__ = "emergency_documents"
    __table_args__ = (UniqueConstraint("owner_id", "file_id", name="uq_emergency_documents_owner_file"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EmergencyContact(Base):
    """A trusted person and the state of their access (#1543); rules in ``app.services.emergency_folder``.

    ``status`` is ``idle``, ``requested`` (the owner was not told yet), ``waiting``, ``open`` or ``refused``. Only
    hashes of the two secrets are stored: ``token_hash`` belongs to the lasting link that can only ask,
    ``access_hash`` to the link that shows the documents while the folder is open.
    """

    __tablename__ = "emergency_contacts"
    __table_args__ = (UniqueConstraint("owner_id", "email", name="uq_emergency_contacts_owner_email"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    email = Column(String(320), nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    access_hash = Column(String(64), nullable=True, unique=True, index=True)
    status = Column(String(12), nullable=False, default="idle", server_default="idle", index=True)
    requested_at = Column(DateTime(timezone=True), nullable=True)
    opens_at = Column(DateTime(timezone=True), nullable=True)
    reminded_at = Column(DateTime(timezone=True), nullable=True)
    opened_at = Column(DateTime(timezone=True), nullable=True)
    closes_at = Column(DateTime(timezone=True), nullable=True)
    access_sent_at = Column(DateTime(timezone=True), nullable=True)
    viewed_at = Column(DateTime(timezone=True), nullable=True)
    refused_at = Column(DateTime(timezone=True), nullable=True)
    attention_item_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ArchiveSortRun(Base):
    """One run of "sort the archive as copies" (#1610): the stored dry-run plan of an imported Dropbox archive."""

    __tablename__ = "archive_sort_runs"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String, nullable=False, index=True)
    integration_id = Column(Integer, ForeignKey("user_integrations.id"), nullable=False, index=True)
    #: Slice in days (newest documents), None = the whole archive.
    days = Column(Integer, nullable=True)
    #: queued, running, done, failed
    state = Column(String(12), nullable=False, default="queued", server_default="queued")
    total = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class OriginalCopy(Base):
    """The external copy of a document's original (#1829).

    The row outlives the document: it is what tells the sweep to remove the external object as well. That is why there
    is no foreign key, and why the column is not called ``file_id``: deleting an account empties every table that has a
    ``file_id``, and the object would stay in the external storage with nobody knowing about it.
    """

    __tablename__ = "original_copies"

    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, nullable=False, unique=True, index=True)
    #: The local file the copy was made from; differs from the document's path after its original was replaced.
    source_path = Column(String(1024), nullable=False)
    destination = Column(String(20), nullable=False)  # s3 | s3_secondary
    bucket = Column(String(255), nullable=False)
    object_key = Column(String(1024), nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    sha256 = Column(String(64), nullable=False)
    copied_at = Column(DateTime(timezone=True), nullable=False)


class StampRenewal(Base):
    """One new time stamp that keeps many older ones valid (#2108), see ``app.utils.stamp_renewal``.

    ``sha256`` is the root of a hash tree over the older stamps, and ``token`` the time stamp on it. ``lists`` holds the
    revocation lists of the certificates behind the older stamps. A renewal is itself renewed like any other stamp.
    """

    __tablename__ = "stamp_renewals"

    id = Column(Integer, primary_key=True)
    sha256 = Column(String(64), nullable=False)
    token = Column(LargeBinary, nullable=False)
    stamped_at = Column(DateTime(timezone=True), nullable=False)
    authority = Column(String(255), nullable=False)
    issuer_state = Column(String(12), nullable=False, index=True)
    #: How many stamps the tree was built over.
    covered = Column(Integer, nullable=False)
    lists = Column(LargeBinary, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    renewal_id = Column(Integer, ForeignKey("stamp_renewals.id"), nullable=True)
    renewal_way = Column(LargeBinary, nullable=True)


class ArrivalStamp(Base):
    """A time stamp on the original of a document: proof that this file existed then and was not changed since.

    ``token`` is the signed answer of the time stamping service (RFC 3161). ``issuer_state`` says what the trusted lists
    of the European Union know about the service: ``pending`` (not looked up yet), ``qualified`` or ``other``.
    """

    __tablename__ = "arrival_stamps"
    __table_args__ = (UniqueConstraint("file_id", "source_path", name="uq_arrival_stamps_file_source"),)

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False)
    #: The original that was stamped; an original that was replaced later gets a stamp of its own.
    source_path = Column(String(1024), nullable=False)
    sha256 = Column(String(64), nullable=False)
    token = Column(LargeBinary, nullable=False)
    stamped_at = Column(DateTime(timezone=True), nullable=False)
    authority = Column(String(255), nullable=False)
    issuer_state = Column(String(12), nullable=False, index=True)
    #: When the first certificate behind the stamp runs out. NULL until it was read from the stamp.
    expires_at = Column(DateTime(timezone=True), nullable=True)
    #: The newer time stamp that covers this one, and the way to its checksum: 32 bytes for each step.
    renewal_id = Column(Integer, ForeignKey("stamp_renewals.id", name="fk_arrival_stamps_renewal_id"), nullable=True)
    renewal_way = Column(LargeBinary, nullable=True)


class MailStamp(Base):
    """A time stamp on a received mail that brought documents (#2086). Goes when the mail itself is deleted."""

    __tablename__ = "mail_stamps"

    id = Column(Integer, primary_key=True)
    mail_id = Column(Integer, ForeignKey("inbound_mails.id", ondelete="CASCADE"), nullable=False, unique=True)
    sha256 = Column(String(64), nullable=False)
    token = Column(LargeBinary, nullable=False)
    stamped_at = Column(DateTime(timezone=True), nullable=False)
    authority = Column(String(255), nullable=False)
    issuer_state = Column(String(12), nullable=False, index=True)
    #: When the first certificate behind the stamp runs out. NULL until it was read from the stamp.
    expires_at = Column(DateTime(timezone=True), nullable=True)
    #: The newer time stamp that covers this one, and the way to its checksum: 32 bytes for each step.
    renewal_id = Column(Integer, ForeignKey("stamp_renewals.id", name="fk_mail_stamps_renewal_id"), nullable=True)
    renewal_way = Column(LargeBinary, nullable=True)


class DocumentVersion(Base):
    """One state of a document's file (#2082). Rows are only ever added, see ``app.utils.document_versions``.

    Number 0 is the received file, byte for byte. ``kind`` is ``received``, ``processed`` (made by the machine) or
    ``edited`` (a person asked for the change). ``steps`` is a JSON list of what was done, relative to ``made_from``.
    """

    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("file_id", "number", name="uq_document_versions_file_number"),
        Index("ix_document_versions_kind_created_at", "kind", "created_at"),
    )

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False)
    number = Column(Integer, nullable=False)
    kind = Column(String(10), nullable=False)
    #: NULL when the file was already gone when the row was written (a protected PDF that was unlocked before).
    path = Column(String(1024), nullable=True, index=True)
    sha256 = Column(String(64), nullable=False)
    size_bytes = Column(BigInteger, nullable=True)
    media_type = Column(String(255), nullable=False)
    #: Number of the version it was made from.
    made_from = Column(Integer, nullable=True)
    steps = Column(Text, nullable=False)
    #: The version of DocuElevate that wrote the row.
    program = Column(String(40), nullable=False)
    #: NULL for the machine, and when it is not known who it was.
    made_by = Column(String(255), nullable=True, index=True)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)


class VersionStamp(Base):
    """The time stamp of a version (#2084), see ``app.utils.version_stamp``.

    ``record`` is the exact text that was stamped: the checksums of the version, of the one it was made from and of the
    received file, and the steps. ``token`` and ``issuer_state`` are the same as in ``ArrivalStamp``.
    """

    __tablename__ = "version_stamps"
    __table_args__ = (UniqueConstraint("file_id", "number", name="uq_version_stamps_file_number"),)

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False)
    number = Column(Integer, nullable=False)
    record = Column(Text, nullable=False)
    token = Column(LargeBinary, nullable=False)
    stamped_at = Column(DateTime(timezone=True), nullable=False)
    authority = Column(String(255), nullable=False)
    issuer_state = Column(String(12), nullable=False, index=True)
    #: When the first certificate behind the stamp runs out. NULL until it was read from the stamp.
    expires_at = Column(DateTime(timezone=True), nullable=True)
    #: The newer time stamp that covers this one, and the way to its checksum: 32 bytes for each step.
    renewal_id = Column(Integer, ForeignKey("stamp_renewals.id", name="fk_version_stamps_renewal_id"), nullable=True)
    renewal_way = Column(LargeBinary, nullable=True)


class DocumentSource(Base):
    """Where the pages of a document came from that was cut from a stack or merged from other documents (#2082).

    ``sha256`` and ``pages`` stay when the source is deleted; only ``source_file_id`` becomes NULL then.
    """

    __tablename__ = "document_sources"
    __table_args__ = (UniqueConstraint("file_id", "position", name="uq_document_sources_file_position"),)

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False)
    #: Order of the sources in the document, from 0.
    position = Column(Integer, nullable=False)
    source_file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    #: Number of the version that was cut; NULL when the file cut was a working copy that no version names.
    source_version = Column(Integer, nullable=True)
    sha256 = Column(String(64), nullable=False)
    #: JSON list of page numbers in the source, starting at 1.
    pages = Column(Text, nullable=False)
    #: JSON list with the clockwise angle each of these pages was turned by first; NULL when none was (#2086).
    turns = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)


@_sa_event.listens_for(DocumentVersion, "before_update")
@_sa_event.listens_for(DocumentVersion, "before_delete")
@_sa_event.listens_for(DocumentSource, "before_update")
@_sa_event.listens_for(DocumentSource, "before_delete")
def _keep_history_as_written(_mapper: object, _connection: object, target: object) -> None:
    """The history of a document is only added to. Deleting the document for good works on the tables."""
    raise RuntimeError(f"{type(target).__name__} rows are never changed")


class TrashedCopy(Base):
    """What happens to the copy of a deleted document at one storage destination.

    A row exists once a person deleted the document "everywhere". ``wanted`` is ``gone`` while the document is in the
    trash and ``back`` after it was restored. ``state`` is ``open`` until the worker takes it (``working``), then
    ``removed``, ``missing`` (there was no copy), ``kept`` (left alone, see ``reason``), ``returned`` or ``failed``.
    ``undo`` holds the JSON the destination needs to bring the copy back.
    """

    __tablename__ = "trashed_copies"
    __table_args__ = (UniqueConstraint("file_id", "integration_id", name="uq_trashed_copies_file_integration"),)

    id = Column(Integer, primary_key=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    integration_id = Column(Integer, nullable=False)
    #: Name of the destination at that time, so the trash can still name it when it is gone.
    label = Column(String(255), nullable=False)
    wanted = Column(String(8), nullable=False)
    state = Column(String(10), nullable=False, index=True)
    reason = Column(String(16), nullable=True)
    undo = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class LetterAccount(Base):
    """A person's access to a letter service that prints and posts letters. One per person.

    ``credentials_encrypted`` holds a JSON object. ``live`` is off until the person switches it on: before that the
    service only checks what it gets and prints nothing.
    """

    __tablename__ = "letter_accounts"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, unique=True, index=True)
    provider = Column(String(20), nullable=False)
    credentials_encrypted = Column(Text, nullable=False)
    sender_name = Column(String(80), nullable=False)
    sender_street = Column(String(80), nullable=False)
    sender_zip = Column(String(20), nullable=False)
    sender_city = Column(String(80), nullable=False)
    live = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SentLetter(Base):
    """One letter: shown with its price first (``prepared``), and handed to the service only after a confirmation.

    ``reference`` goes along to the service. It finds the letter again when the answer to the upload got lost.
    """

    __tablename__ = "sent_letters"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String, nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    title = Column(String(300), nullable=False)
    provider = Column(String(20), nullable=False)
    provider_id = Column(String(40), nullable=True)
    reference = Column(String(40), nullable=False, unique=True)
    #: print, or by e-mail: maildirect (only), mailsecure (printed if it cannot be delivered), mailplus (both)
    delivery = Column(String(12), nullable=False, default="print", server_default="print")
    #: prepared, sending, unclear, accepted, held, sent, cancelled, failed or checked (a test, nothing was printed)
    status = Column(String(12), nullable=False, default="prepared", server_default="prepared", index=True)
    is_test = Column(Boolean, nullable=False)
    #: JSON: recipient and print options as confirmed by the person.
    options = Column(Text, nullable=False)
    pages = Column(Integer, nullable=False)
    sha256 = Column(String(64), nullable=False)
    #: What the service quoted before sending, and what it charged including VAT.
    quoted_cents = Column(Integer, nullable=True)
    charged_cents = Column(Integer, nullable=True)
    error = Column(String(40), nullable=True)
    tracking_code = Column(String(40), nullable=True)
    tracking_status = Column(String(300), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    checked_at = Column(DateTime(timezone=True), nullable=True)


class LetterProof(Base):
    """A letter that a person posted without DocuElevate, as they noted it (#1945).

    ``proof_file_id`` is the scanned receipt, a document of its own. Nobody checks these details, so they never say
    that the letter arrived.
    """

    __tablename__ = "letter_proofs"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="CASCADE"), nullable=False, index=True)
    proof_file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    #: letter, drop or hand (registered), fax, or person (handed in)
    way = Column(String(8), nullable=False)
    sent_on = Column(Date, nullable=False)
    tracking_code = Column(String(40), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SentMail(Base):
    """One e-mail with a document that a person sent out of DocuElevate, as attachment or as a link."""

    __tablename__ = "sent_mails"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    #: Made by the page for each mail, so that a repeated request never sends it twice.
    request_id = Column(String(64), nullable=False)
    #: JSON list of addresses.
    recipients = Column(Text, nullable=False)
    subject = Column(String(300), nullable=False)
    sender = Column(String(255), nullable=False)
    #: Went through the mail server of the operator; only these count towards the daily limit.
    via_server = Column(Boolean, nullable=False)
    shared_link_id = Column(Integer, nullable=True)
    #: sending, sent, unclear (the server did not confirm it) or failed
    status = Column(String(12), nullable=False)
    error = Column(String(40), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, index=True)

    __table_args__ = (UniqueConstraint("owner_id", "request_id", name="uq_sent_mails_owner_request"),)


class StorageLink(Base):
    """A public link that DocuElevate made at a storage service, for the copy of a document there.

    ``remote`` is the JSON the service needs to end the link. Not every service ends a link by itself, so a worker
    ends it once ``expires_at`` has passed.
    """

    __tablename__ = "storage_links"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    integration_id = Column(Integer, nullable=False)
    #: Name of the destination at that time.
    label = Column(String(255), nullable=False)
    title = Column(String(300), nullable=False)
    url = Column(Text, nullable=False)
    remote = Column(Text, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    ended_at = Column(DateTime(timezone=True), nullable=True, index=True)


class LetterDraft(Base):
    """A letter that a person writes: a cancellation, an objection or a free reply (#1943). Only its author sees it.

    ``content`` is a JSON object with addresses, details, text and where each value comes from. ``file_id`` is the
    letter it answers. Filing makes a document of its own out of it (``filed_file_id``); nothing is ever sent from here.
    """

    __tablename__ = "letter_drafts"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    kind = Column(String(12), nullable=False)
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    contract_id = Column(Integer, ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True, index=True)
    content = Column(Text, nullable=False)
    filed_file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    filed_at = Column(DateTime(timezone=True), nullable=True)
    #: Cancellations (#2067): the day by which a confirmation should be there, and the day the reminder was sent for.
    confirm_by = Column(Date, nullable=True)
    confirm_reminded = Column(Date, nullable=True)
    #: When the person said that it is confirmed, and by which letter.
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    confirmed_file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    #: The version that was signed electronically elsewhere (#2068): its hash and who signed it, as JSON.
    signed_report = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LetterSignature(Base):
    """The picture of a person's signature for own letters (#2061), as an encrypted PNG on a clear background."""

    __tablename__ = "letter_signatures"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, unique=True, index=True)
    picture_encrypted = Column(Text, nullable=False)
    width_mm = Column(Integer, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LetterLook(Base):
    """A look for own letters that a person saved under an own name (#2072): template, layout, colour, font."""

    __tablename__ = "letter_looks"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_letter_looks_owner_name"),)

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    name = Column(String(40), nullable=False)
    choices = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LetterFont(Base):
    """A font a person may use in own letters (#2060). Private: no route hands the files out."""

    __tablename__ = "letter_fonts"
    #: An id is never used twice, because looks name a font by its id.
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    name = Column(String(40), nullable=False)
    family = Column(String(255), nullable=False)
    bold_family = Column(String(255), nullable=False)
    regular = Column(LargeBinary, nullable=False)
    bold = Column(LargeBinary, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class LetterText(Base):
    """A letter a person keeps to write it again (#2064), usually with gaps like ``[Datum fehlt]``. Private."""

    __tablename__ = "letter_texts"

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    name = Column(String(80), nullable=False)
    subject = Column(String(300), nullable=False, default="", server_default="")
    body = Column(Text, nullable=False)
    closing = Column(String(80), nullable=False, default="", server_default="")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class LetterSender(Base):
    """Somebody a person writes letters as (#2058): the person, an office of theirs, or a relative. Private."""

    __tablename__ = "letter_senders"
    #: An id is never used twice, because open drafts name their sender by it.
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    owner_id = Column(String(255), nullable=False, index=True)
    #: How the person calls it. It never appears in a letter.
    label = Column(String(40), nullable=False, default="", server_default="")
    name = Column(String(80), nullable=False, default="", server_default="")
    extra = Column(String(80), nullable=False, default="", server_default="")
    street = Column(String(80), nullable=False, default="", server_default="")
    zip = Column(String(12), nullable=False, default="", server_default="")
    city = Column(String(80), nullable=False, default="", server_default="")
    phone = Column(String(40), nullable=False, default="", server_default="")
    email = Column(String(80), nullable=False, default="", server_default="")
    closing = Column(String(80), nullable=False, default="", server_default="")
    #: A line below the typed name, for example the office.
    under_name = Column(String(80), nullable=False, default="", server_default="")
    #: What a letter of this sender starts with: ``none``, ``picture`` or ``space``.
    signature = Column(String(10), nullable=False, default="none", server_default="none")
    look = Column(Text, nullable=True)
    is_default = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    #: Whom this sender writes for (#2059), and how the letter puts it: ``representation`` or ``order``.
    on_behalf_of = Column(String(80), nullable=False, default="", server_default="")
    manner = Column(String(20), nullable=False, default="representation", server_default="representation")
    #: The power of attorney, one of the person's own documents, with its last day.
    proof_file_id = Column(Integer, ForeignKey("files.id", ondelete="SET NULL"), nullable=True, index=True)
    proof_until = Column(Date, nullable=True)
    #: The last day that the reminder was sent for.
    proof_reminded = Column(Date, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LetterAddress(Base):
    """An entry of a person's address book: written down for own letters (#1943) or read from a letter (#2063).

    ``party_key`` is the normalised name of the other side. Empty is the own address from before
    :class:`LetterSender`, which nothing reads any more.
    """

    __tablename__ = "letter_addresses"
    __table_args__ = (UniqueConstraint("owner_id", "party_key", name="uq_letter_addresses_owner_party"),)

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(String(255), nullable=False, index=True)
    party_key = Column(String(200), nullable=False, default="", server_default="")
    name = Column(String(80), nullable=False, default="", server_default="")
    extra = Column(String(80), nullable=False, default="", server_default="")
    street = Column(String(80), nullable=False, default="", server_default="")
    zip = Column(String(12), nullable=False, default="", server_default="")
    city = Column(String(80), nullable=False, default="", server_default="")
    country = Column(String(80), nullable=False, default="", server_default="")
    #: ``person``: written or used by the person, never overwritten. ``letter``: read from *file_id*.
    source = Column(String(10), nullable=False, default="person", server_default="person")
    #: Removed by the person. Only the name stays, so that the next letter does not bring the address back.
    hidden = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    file_id = Column(Integer, ForeignKey(_FILES_ID_FK, ondelete="SET NULL"), nullable=True, index=True)
    letter_day = Column(Date, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ArchiveSortItem(Base):
    """One file of an archive sort run: copy *source_path* to *target_path*; the original is never touched."""

    __tablename__ = "archive_sort_items"
    __table_args__ = (UniqueConstraint("run_id", "source_path", name="uq_archive_sort_item_source"),)

    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("archive_sort_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    file_id = Column(Integer, nullable=True)
    source_path = Column(Text, nullable=False)
    target_path = Column(Text, nullable=False)
    #: pending, copied, exists (target was already there, left alone), failed
    state = Column(String(12), nullable=False, default="pending", server_default="pending", index=True)
    error = Column(String(255), nullable=True)


# ---------------------------------------------------------------------------
# Trash (#1706): hide trashed documents from every ORM query
# ---------------------------------------------------------------------------

#: Execution option that lets a query see trashed documents (trash page, restore, purge).
INCLUDE_TRASHED = "include_trashed"


@_sa_event.listens_for(_SaSession, "do_orm_execute")
def _hide_trashed_files(orm_execute_state: _ORMExecuteState) -> None:
    """Add ``files.deleted_at IS NULL`` to every ORM SELECT that touches ``FileRecord``.

    About 400 places query documents; filtering once here keeps a trashed document out of lists, search, counts,
    deliveries and workers without changing each of them.  Refreshing an object that is already loaded is left alone,
    so code that just trashed a record can still read it.
    """
    if (
        orm_execute_state.is_select
        and not orm_execute_state.is_column_load
        and not orm_execute_state.is_relationship_load
        and not orm_execute_state.execution_options.get(INCLUDE_TRASHED, False)
    ):
        orm_execute_state.statement = orm_execute_state.statement.options(
            _with_loader_criteria(FileRecord, lambda cls: cls.deleted_at.is_(None), include_aliases=True)
        )
