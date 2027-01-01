"""Transactional, retryable self-service account deletion.

The service deliberately performs a preflight before changing the database:
legal holds, unsafe paths, and shared file references fail closed.  A durable
tombstone fences queued work and stale credentials throughout the lifecycle.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import AccountDeletionTombstone, DocumentIntake, FileRecord, FileShare, LocalUser, ProviderGrant
from app.utils import document_versions

CONFIRMATION = "DELETE MY ACCOUNT"


class AccountDeletionError(RuntimeError):
    status_code = 503


class DeletionBlocked(AccountDeletionError):
    status_code = 409


class UnsafeDeletion(AccountDeletionError):
    status_code = 409


class SubscriptionStillRunning(AccountDeletionError):
    """Stripe did not confirm the end of a subscription (#1845)."""


def tombstone_key(owner_id: str) -> str:
    """Return a stable pseudonymous deletion fence for a canonical owner."""
    # This is an identity lookup key, never a password verifier or a secret.
    # Mark its non-authentication purpose explicitly for security analyzers.
    return hashlib.sha256(owner_id.encode("utf-8"), usedforsecurity=False).hexdigest()


def deletion_blocked(db: Session, owner_id: str) -> bool:
    row = (
        db.query(AccountDeletionTombstone).filter(AccountDeletionTombstone.owner_id == tombstone_key(owner_id)).first()
    )
    return row is not None and row.status in {"deleting", "deleted", "failed"}


def assert_account_active(db: Session, owner_id: str) -> None:
    """Raise when an ingestion/worker must not create new owner data."""
    row = (
        db.query(AccountDeletionTombstone).filter(AccountDeletionTombstone.owner_id == tombstone_key(owner_id)).first()
    )
    if row is not None and row.status in {"deleting", "deleted", "failed"}:
        raise DeletionBlocked("account deletion is in progress or complete")


def _safe_paths(files: list[FileRecord], workdir: str | Path) -> list[Path]:
    root = Path(workdir).expanduser().resolve()
    paths: list[Path] = []
    seen: set[Path] = set()
    for file in files:
        if file.legal_hold:
            raise DeletionBlocked(f"document {file.id} is under legal hold")
        for raw in (
            file.local_filename,
            file.original_file_path,
            getattr(file, "sent_file_path", None),
            file.processed_file_path,
            getattr(file, "original_pdfa_path", None),
            getattr(file, "processed_pdfa_path", None),
            getattr(file, "scan_archive_path", None),
        ):
            if not raw:
                continue
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            # Resolve the parent even when the file has already disappeared.
            resolved = candidate.resolve(strict=False)
            if resolved == root or root not in resolved.parents:
                raise UnsafeDeletion(f"managed file path escapes workdir: {raw}")
            if candidate.is_symlink():
                raise UnsafeDeletion(f"refusing symlink deletion: {raw}")
            if resolved not in seen:
                seen.add(resolved)
                paths.append(candidate)
    return paths


def _delete_mapped_owner_rows(db: Session, owner_id: str) -> int:
    """Delete all explicitly owner/user/principal scoped records.

    Mapping inspection keeps this list in sync with newly introduced scoped
    records while excluding global tables and the lifecycle tombstone.
    """
    deleted = 0
    excluded = {FileRecord, AccountDeletionTombstone, LocalUser}
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in {c.__table__.name for c in excluded}:
            continue
        predicates = [
            table.c[name] == owner_id
            for name in ("owner_id", "user_id", "principal_id", "invitee_id", "invited_by", "accepted_by")
            if name in table.c
        ]
        if predicates:
            deleted += db.execute(delete(table).where(or_(*predicates))).rowcount or 0
    return deleted


def _safe_paths_for_sharing(file: FileRecord, workdir: str | Path) -> list[Path]:
    root = Path(workdir).expanduser().resolve()
    paths = []
    for raw in (
        file.local_filename,
        file.original_file_path,
        getattr(file, "sent_file_path", None),
        file.processed_file_path,
        getattr(file, "original_pdfa_path", None),
        getattr(file, "processed_pdfa_path", None),
        getattr(file, "scan_archive_path", None),
    ):
        if raw:
            path = Path(raw).expanduser()
            paths.append((path if path.is_absolute() else root / path).resolve(strict=False))
    return paths


def _delete_external_indexes(owner_id: str, file_ids: list[int]) -> None:
    if not file_ids:
        return
    meili_mode = getattr(settings, "meilisearch_deletion_mode", "managed")
    vector_mode = getattr(settings, "vector_index_deletion_mode", "managed")
    if meili_mode == "never_used" and settings.enable_search:
        raise RuntimeError("Meilisearch deletion mode never_used contradicts enabled search")
    if vector_mode == "never_used" and settings.vector_index_enabled:
        raise RuntimeError("Qdrant deletion mode never_used contradicts enabled vector indexing")

    if meili_mode == "managed":
        if not settings.meilisearch_url:
            raise RuntimeError("Managed Meilisearch cleanup requires an endpoint")
        import meilisearch

        client = meilisearch.Client(url=settings.meilisearch_url, api_key=settings.meilisearch_api_key or None)
        try:
            index = client.get_index(settings.meilisearch_index_name)
        except Exception as exc:
            from app.tasks.batch_tasks import _is_missing_search_index_error

            if not _is_missing_search_index_error(exc):
                raise
            index = None
        if index:
            for file_id in file_ids:
                task = index.delete_document(file_id)
                result = client.wait_for_task(task.task_uid)
                status = result.status if hasattr(result, "status") else result.get("status")
                if status != "succeeded":
                    raise RuntimeError("Meilisearch deletion was not confirmed")
    if vector_mode == "managed":
        if not settings.vector_index_url:
            raise RuntimeError("Managed Qdrant cleanup requires an endpoint")
        from app.utils.vector_index import QdrantVectorIndex

        QdrantVectorIndex().delete_documents(file_ids, owner_id=owner_id)


def _revoke_apple_grants(db: Session, owner_id: str) -> None:
    import requests

    from app.utils.apple_signin import apple_client_secret
    from app.utils.encryption import decrypt_value

    grants = db.query(ProviderGrant).filter_by(owner_id=owner_id, provider="apple").all()
    for grant in grants:
        secret = apple_client_secret()
        token = decrypt_value(grant.encrypted_token)
        if not token or token.startswith("enc:"):
            raise RuntimeError("Apple grant decryption unavailable")
        response = requests.post(
            "https://appleid.apple.com/auth/revoke",
            data={
                "client_id": settings.social_auth_apple_client_id,
                "client_secret": secret,
                "token": token,
                "token_type_hint": "refresh_token",
            },
            timeout=15,
        )
        response.raise_for_status()


def delete_account(
    db: Session, owner_id: str, *, confirmation: str, workdir: str | Path | None = None
) -> dict[str, Any]:
    if confirmation != CONFIRMATION:
        raise DeletionBlocked("irreversible confirmation is required")
    if not owner_id or owner_id == "anonymous":
        raise DeletionBlocked("an authenticated owner is required")
    from app.services.account_lifecycle_lock import account_lifecycle_lock

    with account_lifecycle_lock(db, owner_id, exclusive=True):
        return _delete_account_locked(db, owner_id, workdir=workdir)


def _delete_account_locked(db: Session, owner_id: str, *, workdir: str | Path | None) -> dict[str, Any]:
    from app.models import (
        DocumentComment,
        DropboxImportObject,
        ImapMessageLedger,
        ImapScanCursor,
        Pipeline,
        PipelineRoutingRule,
        PipelineStep,
        PipelineVersion,
        UserIntegration,
    )
    from app.services.subscription_end import SubscriptionNotEnded, end_payments, tell_new_contacts
    from app.utils.trash import with_trashed

    tombstone = db.query(AccountDeletionTombstone).filter_by(owner_id=tombstone_key(owner_id)).first()
    if tombstone is not None and tombstone.status == "deleted":
        return {"status": "deleted", "files_deleted": 0, "already_deleted": True}
    fenced = tombstone is not None
    try:
        # With the trash and the kept originals of deleted stacks: their files have to go as well.
        files = with_trashed(db.query(FileRecord)).filter(FileRecord.owner_id == owner_id).all()
        owned_pipeline_ids = db.query(Pipeline.id).filter(Pipeline.owner_id == owner_id)
        foreign_rule = (
            db.query(PipelineRoutingRule.id)
            .filter(
                PipelineRoutingRule.target_pipeline_id.in_(owned_pipeline_ids),
                or_(PipelineRoutingRule.owner_id != owner_id, PipelineRoutingRule.owner_id.is_(None)),
            )
            .first()
        )
        if foreign_rule is not None:
            raise DeletionBlocked(
                "Shared pipeline has routing rules owned by another account; remove or reassign them before deletion"
            )
        root = workdir or settings.workdir
        paths = _safe_paths(files, root)
        # Files that no column of the document names: accepted intakes, and the versions of each document (#2082).
        intake_paths = [
            i.local_path for i in db.query(DocumentIntake).filter_by(principal_id=owner_id).all() if i.local_path
        ]
        for names in document_versions.stored_paths(db, [f.id for f in files]).values():
            intake_paths.extend(names)
        paths.extend(
            _safe_paths(
                [
                    type(
                        "IntakeFile",
                        (),
                        {
                            "legal_hold": False,
                            "local_filename": p,
                            "original_file_path": None,
                            "processed_file_path": None,
                        },
                    )()
                    for p in intake_paths
                ],
                root,
            )
        )
        # SQL != does not include NULL; unowned documents also protect paths.
        others = (
            with_trashed(db.query(FileRecord))
            .filter(or_(FileRecord.owner_id != owner_id, FileRecord.owner_id.is_(None)))
            .all()
        )
        shared = {str(p) for f in others for p in _safe_paths_for_sharing(f, root)}
        for intake in (
            db.query(DocumentIntake)
            .filter(or_(DocumentIntake.principal_id != owner_id, DocumentIntake.principal_id.is_(None)))
            .all()
        ):
            if intake.local_path:
                candidate = Path(intake.local_path).expanduser()
                shared.add(
                    str(
                        (
                            candidate if candidate.is_absolute() else Path(root).expanduser().resolve() / candidate
                        ).resolve(strict=False)
                    )
                )
        for names in document_versions.stored_paths(db, [f.id for f in others]).values():
            shared.update(str(Path(name).resolve(strict=False)) for name in names)
        paths = [p for p in paths if str(p.resolve(strict=False)) not in shared]
        file_ids = [f.id for f in files]
        # Last step before the account is closed: when Stripe does not answer, nothing has changed yet (#1845).
        try:
            handed_over = end_payments(db, owner_id)
        except SubscriptionNotEnded as exc:
            raise SubscriptionStillRunning(str(exc)) from exc
        if tombstone is None:
            tombstone = AccountDeletionTombstone(owner_id=tombstone_key(owner_id), status="deleting")
            tombstone.cleanup_manifest = json.dumps({"file_ids": file_ids, "paths": [str(p) for p in paths]})
            db.add(tombstone)
        else:
            manifest = json.loads(tombstone.cleanup_manifest or "{}")
            file_ids = manifest.get("file_ids", file_ids)
            # Revalidate retained paths and sharing on every retry.
            raw_paths = manifest.get("paths", [str(p) for p in paths])
            paths = _safe_paths(
                [
                    type(
                        "SavedPath",
                        (),
                        {
                            "legal_hold": False,
                            "local_filename": p,
                            "original_file_path": None,
                            "processed_file_path": None,
                        },
                    )()
                    for p in raw_paths
                ],
                root,
            )
            paths = [p for p in paths if str(p.resolve(strict=False)) not in shared]
            tombstone.status = "deleting"
            tombstone.error = None
        db.commit()
        fenced = True
        tell_new_contacts(db, handed_over)
        _revoke_apple_grants(db, owner_id)
        _delete_external_indexes(owner_id, file_ids)
        for path in paths:
            if path.exists():
                path.unlink()
        for file_id in file_ids:
            shutil.rmtree(document_versions.folder_of(file_id), ignore_errors=True)
        # Incoming mails (#1557): a Tribe's address goes to another admin, the person's own originals go.
        from app.models import InboundMail, MailStamp
        from app.services.inbound_addresses import release_for_account_deletion
        from app.services.inbound_mail import originals_of_owner

        release_for_account_deletion(db, owner_id)
        for path in originals_of_owner(db, owner_id):
            path.unlink(missing_ok=True)
        # SQLite gives the ids of deleted mails out again, so their stamps are not left to the foreign key.
        db.query(MailStamp).filter(
            MailStamp.mail_id.in_(db.query(InboundMail.id).filter(InboundMail.owner_id == owner_id))
        ).delete(synchronize_session=False)

        # Delete indirect children before their owner-scoped parent rows.
        pipeline_ids = db.query(Pipeline.id).filter(Pipeline.owner_id == owner_id)
        routing_ids = db.query(PipelineRoutingRule.id).filter(PipelineRoutingRule.owner_id == owner_id)
        other_files = or_(FileRecord.owner_id != owner_id, FileRecord.owner_id.is_(None))
        for column, ids in (
            (FileRecord.duplicate_of_id, file_ids),
            (FileRecord.pipeline_id, pipeline_ids),
            (FileRecord.pipeline_routing_rule_id, routing_ids),
        ):
            db.query(FileRecord).filter(other_files, column.in_(ids)).update({column: None}, synchronize_session=False)
        deleted_comment_ids = [
            row[0]
            for row in db.query(DocumentComment.id)
            .filter(or_(DocumentComment.user_id == owner_id, DocumentComment.file_id.in_(file_ids)))
            .all()
        ]
        if deleted_comment_ids:
            db.query(DocumentComment).filter(
                DocumentComment.parent_id.in_(deleted_comment_ids), ~DocumentComment.id.in_(deleted_comment_ids)
            ).update({DocumentComment.parent_id: None}, synchronize_session=False)
        integration_ids = db.query(UserIntegration.id).filter(UserIntegration.owner_id == owner_id)
        intake_ids = db.query(DocumentIntake.id).filter(DocumentIntake.principal_id == owner_id)
        db.query(PipelineStep).filter(PipelineStep.pipeline_id.in_(pipeline_ids)).delete(synchronize_session=False)
        db.query(PipelineVersion).filter(PipelineVersion.pipeline_id.in_(pipeline_ids)).delete(
            synchronize_session=False
        )
        db.query(DropboxImportObject).filter(
            or_(DropboxImportObject.integration_id.in_(integration_ids), DropboxImportObject.intake_id.in_(intake_ids))
        ).delete(synchronize_session=False)
        document_versions.forget_sources(db, file_ids)
        document_versions.forget_person(db, owner_id)
        dependent_deleted = 0
        for table in reversed(Base.metadata.sorted_tables):
            if table.name in {FileRecord.__table__.name, AccountDeletionTombstone.__table__.name}:
                continue
            if "file_id" in table.c and file_ids:
                dependent_deleted += db.execute(delete(table).where(table.c.file_id.in_(file_ids))).rowcount or 0
        db.query(FileShare).filter(
            (FileShare.owner_id == owner_id) | (FileShare.shared_with_user_id == owner_id)
        ).delete(synchronize_session=False)
        db.query(FileRecord).filter(FileRecord.owner_id == owner_id).delete(synchronize_session=False)
        # Cursors are keyed by the hashed mailbox identity rather than owner.
        # Derive the owner's cursor keys from their ledger rows so another
        # owner's mailbox state is never removed by account deletion.
        owner_mailbox_keys = {
            row[0]
            for row in db.query(ImapMessageLedger.mailbox_key)
            .filter(ImapMessageLedger.owner_key == owner_id)
            .distinct()
            .all()
        }
        if owner_mailbox_keys:
            db.query(ImapScanCursor).filter(ImapScanCursor.mailbox_key.in_(owner_mailbox_keys)).delete(
                synchronize_session=False
            )
            db.query(ImapMessageLedger).filter(ImapMessageLedger.owner_key == owner_id).delete(
                synchronize_session=False
            )
        # Separator sheets printed by or for the account (#1487); the mapped sweep
        # only knows owner/user columns.
        from app.models import SeparatorSheet

        dependent_deleted += (
            db.query(SeparatorSheet)
            .filter((SeparatorSheet.recipient_id == owner_id) | (SeparatorSheet.created_by == owner_id))
            .delete(synchronize_session=False)
        )
        # The package belongs to the Tribe and stays; a contact nobody took over (no Stripe key) goes (#1503).
        from app.models import TribeSubscription

        db.query(TribeSubscription).filter(TribeSubscription.contact_id == owner_id).update(
            {TribeSubscription.contact_id: None}, synchronize_session=False
        )
        from app.services.referrals import forget_person

        forget_person(db, owner_id)
        # The mapped owner sweep includes PdfPassword in multi-user mode.
        # The single-account vault uses a fixed key even for a named login.
        if not settings.multi_user_enabled:
            from app.models import PdfPassword, PdfPasswordPreference
            from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER
            from app.utils.processing_logs import delete_password_logs

            dependent_deleted += (
                db.query(PdfPassword).filter_by(owner_id=SINGLE_USER_PRIVACY_OWNER).delete(synchronize_session=False)
            )
            dependent_deleted += (
                db.query(PdfPasswordPreference)
                .filter_by(owner_id=SINGLE_USER_PRIVACY_OWNER)
                .delete(synchronize_session=False)
            )
            # Single-user intake may have no named owner. Keep its documents
            # and normal history, but remove events tied to the deleted vault.
            unowned_files = select(FileRecord.id).where(FileRecord.owner_id.is_(None))
            dependent_deleted += delete_password_logs(db, unowned_files)
        from app.utils.reading_grants import forget_person as forget_grants
        from app.utils.tribe_history import forget_person

        dependent_deleted += forget_grants(db, owner_id)

        dependent_deleted += forget_person(db, owner_id)
        dependent_deleted += _delete_mapped_owner_rows(db, owner_id)
        from app.services.second_factor import remove_all

        for (local_user_id,) in db.query(LocalUser.id).filter(LocalUser.email == owner_id).all():
            remove_all(db, local_user_id)
        db.query(LocalUser).filter(LocalUser.email == owner_id).delete(synchronize_session=False)
        tombstone.status = "deleted"
        tombstone.error = None
        tombstone.cleanup_manifest = None
        tombstone.completed_at = datetime.now(timezone.utc)
        db.commit()
        # The route of the person's mail address and the mailbox for its copies also go at Cloudflare (#1634).
        from app.services.mail_copies import request_sync

        request_sync()
        return {
            "status": "deleted",
            "files_deleted": len(file_ids),
            "dependent_records_deleted": dependent_deleted,
            "external_copies_not_deleted": True,
        }
    except Exception as exc:
        db.rollback()
        if not fenced:
            raise
        row = db.query(AccountDeletionTombstone).filter_by(owner_id=tombstone_key(owner_id)).first()
        if row is not None:
            row.status = "failed"
            row.error = type(exc).__name__
            db.commit()
        if isinstance(exc, SubscriptionStillRunning):
            raise
        raise AccountDeletionError(
            "account cleanup could not be verified; check configured services and retry"
        ) from exc
