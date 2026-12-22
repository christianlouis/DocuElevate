"""Give creation times back their database default where a moved database lost it (#1747).

Rows that already lack a time keep it empty: the real time is unknown and must not be invented.
"""

import sqlalchemy as sa
from alembic import op

revision = "141_restore_time_defaults"
down_revision = "140_ai_training_allowed"
branch_labels = None
depends_on = None

# Frozen copy of every column that models.py declares with server_default=func.now().
TIME_COLUMNS: dict[str, tuple[str, ...]] = {
    "account_deletion_tombstones": ("requested_at",),
    "api_tokens": ("created_at",),
    "application_settings": ("created_at", "updated_at"),
    "archive_sort_runs": ("created_at", "updated_at"),
    "attention_items": ("created_at", "updated_at"),
    "audit_logs": ("timestamp",),
    "automation_hooks": ("created_at", "updated_at"),
    "backup_records": ("created_at",),
    "bank_connections": ("created_at", "updated_at"),
    "bank_lines": ("created_at",),
    "binder_exports": ("created_at",),
    "bulk_operations": ("created_at", "updated_at"),
    "calendar_feed_tokens": ("created_at",),
    "carveout_deliveries": ("created_at",),
    "classification_rules": ("created_at", "updated_at"),
    "compliance_templates": ("created_at", "updated_at"),
    "contract_documents": ("created_at",),
    "contract_prices": ("created_at",),
    "contracts": ("created_at", "updated_at"),
    "corpus_llm_daily_usage": ("updated_at",),
    "credential_check_states": ("updated_at",),
    "demo_accounts": ("created_at",),
    "destination_delivery_parts": ("created_at", "updated_at"),
    "document_annotations": ("created_at", "updated_at"),
    "document_comments": ("created_at", "updated_at"),
    "document_facts": ("created_at", "updated_at"),
    "document_intakes": ("created_at", "updated_at"),
    "document_merge_proposals": ("created_at",),
    "document_recipients": ("created_at",),
    "document_review_items": ("created_at", "updated_at"),
    "document_split_proposals": ("updated_at",),
    "dropbox_import_jobs": ("created_at", "updated_at"),
    "dropbox_import_objects": ("imported_at",),
    "fact_backfill_jobs": ("created_at", "updated_at"),
    "file_destination_links": ("updated_at",),
    "file_processing_steps": ("created_at", "updated_at"),
    "file_shares": ("created_at", "updated_at"),
    "files": ("created_at",),
    "financial_account_documents": ("created_at",),
    "financial_accounts": ("created_at", "updated_at"),
    "imap_ingestion_profiles": ("created_at", "updated_at"),
    "imap_message_ledger": ("created_at", "updated_at"),
    "imap_pipeline_cursors": ("updated_at",),
    "in_app_notifications": ("created_at",),
    "knowledge_research_jobs": ("created_at", "updated_at"),
    "learned_identifiers": ("created_at", "last_seen_at"),
    "local_users": ("created_at", "updated_at"),
    "mcp_oauth_clients": ("created_at",),
    "metadata_corrections": ("created_at",),
    "mobile_devices": ("created_at",),
    "paperless_import_jobs": ("created_at", "updated_at"),
    "paperless_import_objects": ("imported_at",),
    "pdf_passwords": ("created_at",),
    "pipeline_routing_rules": ("created_at", "updated_at"),
    "pipeline_steps": ("created_at", "updated_at"),
    "pipeline_versions": ("created_at",),
    "pipelines": ("created_at", "updated_at"),
    "privacy_decision_audits": ("created_at",),
    "privacy_rules": ("created_at", "updated_at"),
    "processing_logs": ("timestamp",),
    "property_year_settings": ("updated_at",),
    "qr_login_challenges": ("created_at",),
    "receipt_months": ("updated_at",),
    "receipt_reminders": ("updated_at",),
    "recipient_classifications": ("updated_at",),
    "recipient_profiles": ("updated_at",),
    "saved_searches": ("created_at", "updated_at"),
    "scheduled_jobs": ("created_at", "updated_at"),
    "separator_sheets": ("created_at",),
    "settings_audit_log": ("changed_at",),
    "sftp_credentials": ("created_at", "updated_at"),
    "shared_links": ("created_at",),
    "subscription_plans": ("created_at", "updated_at"),
    "tax_exports": ("created_at",),
    "tax_items": ("created_at", "updated_at"),
    "tenants": ("created_at",),
    "tribe_invitations": ("created_at",),
    "tribe_memberships": ("created_at",),
    "tribe_settings": ("updated_at",),
    "tribes": ("created_at",),
    "upload_batches": ("created_at", "updated_at"),
    "upload_capacity": ("updated_at",),
    "upload_items": ("created_at", "updated_at"),
    "upload_outbox": ("created_at",),
    "user_context_profiles": ("created_at", "updated_at"),
    "user_imap_accounts": ("created_at", "updated_at"),
    "user_integrations": ("created_at", "updated_at"),
    "user_notification_preferences": ("created_at", "updated_at"),
    "user_notification_targets": ("created_at", "updated_at"),
    "user_profiles": ("created_at", "updated_at"),
    "user_sessions": ("created_at", "last_active_at"),
    "webhook_configs": ("created_at", "updated_at"),
    "webhook_delivery_attempts": ("created_at", "updated_at"),
}
TEXT_DEFAULTS = {("audit_logs", "severity"): "info", ("tribe_memberships", "color"): "peach"}


def _restore_defaults(inspector: sa.Inspector, tables: set[str]) -> None:
    wanted: dict[str, dict[str, sa.TextClause | str]] = {
        table: {column: sa.text("CURRENT_TIMESTAMP") for column in columns} for table, columns in TIME_COLUMNS.items()
    }
    for (table, column), value in TEXT_DEFAULTS.items():
        wanted.setdefault(table, {})[column] = value

    for table, defaults in wanted.items():
        if table not in tables:
            continue
        missing = [c for c in inspector.get_columns(table) if c["name"] in defaults and c["default"] is None]
        if not missing:
            continue
        # Batch mode rebuilds the table on SQLite and is a plain ALTER TABLE elsewhere.
        with op.batch_alter_table(table) as batch_op:
            for column in missing:
                batch_op.alter_column(
                    column["name"],
                    server_default=defaults[column["name"]],
                    existing_type=column["type"],
                    existing_nullable=column["nullable"],
                )


def upgrade() -> None:
    """Set missing defaults and create settings_audit_log, which no earlier migration creates."""
    bind = op.get_bind()
    postgresql = bind.dialect.name == "postgresql"
    if postgresql:
        # Fail and retry instead of queueing every reader behind a long-running transaction.
        op.execute("SET LOCAL lock_timeout = '10s'")

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    _restore_defaults(inspector, tables)

    if "settings_audit_log" not in tables:
        op.create_table(
            "settings_audit_log",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("old_value", sa.String(), nullable=True),
            sa.Column("new_value", sa.String(), nullable=True),
            sa.Column("changed_by", sa.String(), nullable=False),
            sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("action", sa.String(), nullable=False),
        )
        for column in ("id", "key", "changed_at"):
            op.create_index(f"ix_settings_audit_log_{column}", "settings_audit_log", [column])

    if postgresql:
        op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    """Keep the defaults and the table: earlier versions of the models expect both."""
