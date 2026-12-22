-- Schema of a lite database created by the first release with the one-container image (#1584),
-- which init_db() stamps with revision 102_demo_accounts. Used by tests/test_sqlite_migrations.py.
CREATE TABLE tenants (
	id VARCHAR(64) NOT NULL,
	name VARCHAR(255) NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE credential_check_states (
	id INTEGER NOT NULL,
	service_name VARCHAR(120) NOT NULL,
	failure_count INTEGER DEFAULT '0' NOT NULL,
	recovered BOOLEAN DEFAULT '0' NOT NULL,
	last_notified_at DATETIME,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE documents (
	id INTEGER NOT NULL,
	filename VARCHAR,
	sender VARCHAR,
	recipient VARCHAR,
	tags VARCHAR,
	summary VARCHAR,
	PRIMARY KEY (id)
);
CREATE TABLE pdf_password_preferences (
	owner_id VARCHAR NOT NULL,
	auto_save BOOLEAN DEFAULT '0' NOT NULL,
	PRIMARY KEY (owner_id)
);
CREATE TABLE pdf_passwords (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
	owner_id VARCHAR NOT NULL,
	label VARCHAR(120) NOT NULL,
	password_encrypted TEXT NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	last_used_at DATETIME,
	use_count INTEGER DEFAULT '0' NOT NULL,
	CONSTRAINT uq_pdf_passwords_owner_label UNIQUE (owner_id, label)
);
CREATE TABLE document_intakes (
	id INTEGER NOT NULL,
	principal_id VARCHAR NOT NULL,
	idempotency_key VARCHAR(255) NOT NULL,
	source VARCHAR(100) NOT NULL,
	original_filename VARCHAR NOT NULL,
	metadata_json TEXT,
	local_path VARCHAR,
	task_id VARCHAR,
	state VARCHAR(20) DEFAULT 'pending' NOT NULL,
	error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_document_intake_principal_key UNIQUE (principal_id, idempotency_key)
);
CREATE TABLE imap_message_ledger (
	id INTEGER NOT NULL,
	owner_key VARCHAR(255) NOT NULL,
	mailbox_key VARCHAR(255) NOT NULL,
	uidvalidity VARCHAR(255) NOT NULL,
	uid BIGINT NOT NULL,
	message_id VARCHAR(998),
	state VARCHAR(32) DEFAULT 'pending' NOT NULL,
	attempts INTEGER DEFAULT '0' NOT NULL,
	last_error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	lane VARCHAR(16) DEFAULT 'backlog' NOT NULL,
	account_ref VARCHAR(255),
	discovery_state VARCHAR(24) DEFAULT 'discovered' NOT NULL,
	is_candidate BOOLEAN DEFAULT '0' NOT NULL,
	download_attempts INTEGER DEFAULT '0' NOT NULL,
	download_lease_token VARCHAR(64),
	download_lease_expires_at DATETIME,
	download_task_id VARCHAR(255),
	download_started_at DATETIME,
	downloaded_at DATETIME,
	next_download_at DATETIME,
	scanned_at DATETIME,
	metadata_json TEXT,
	PRIMARY KEY (id),
	CONSTRAINT uq_imap_ledger_owner_mailbox_uid UNIQUE (owner_key, mailbox_key, uidvalidity, uid)
);
CREATE TABLE imap_pipeline_cursors (
	id INTEGER NOT NULL,
	owner_key VARCHAR(255) NOT NULL,
	mailbox_key VARCHAR(255) NOT NULL,
	uidvalidity VARCHAR(255) NOT NULL,
	lane VARCHAR(16) NOT NULL,
	last_uid BIGINT DEFAULT '0' NOT NULL,
	highwater_uid BIGINT,
	initialized BOOLEAN DEFAULT '0' NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_imap_pipeline_cursor_identity UNIQUE (owner_key, mailbox_key, uidvalidity, lane)
);
CREATE TABLE imap_scan_cursors (
	mailbox_key VARCHAR(64) NOT NULL,
	uidvalidity VARCHAR(255) NOT NULL,
	last_uid BIGINT DEFAULT '0' NOT NULL,
	PRIMARY KEY (mailbox_key, uidvalidity)
);
CREATE TABLE upload_batches (
	id VARCHAR(36) NOT NULL,
	principal_id VARCHAR NOT NULL,
	owner_id VARCHAR,
	client_batch_id VARCHAR(255) NOT NULL,
	total_files INTEGER DEFAULT '0' NOT NULL,
	total_bytes BIGINT DEFAULT '0' NOT NULL,
	state VARCHAR(20) DEFAULT 'open' NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_upload_batch_principal_client UNIQUE (principal_id, client_batch_id)
);
CREATE TABLE upload_capacity (
	id INTEGER NOT NULL,
	reserved_files INTEGER DEFAULT '0' NOT NULL,
	reserved_bytes BIGINT DEFAULT '0' NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE corpus_llm_daily_usage (
	usage_date DATE NOT NULL,
	reserved_tokens BIGINT DEFAULT '0' NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (usage_date)
);
CREATE TABLE bulk_operations (
	id VARCHAR(36) NOT NULL,
	owner_id VARCHAR,
	action VARCHAR(50) NOT NULL,
	state VARCHAR(20) NOT NULL,
	total_items INTEGER NOT NULL,
	completed_items INTEGER NOT NULL,
	failed_items INTEGER NOT NULL,
	task_ids TEXT,
	result TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE knowledge_research_jobs (
	id VARCHAR(36) NOT NULL,
	owner_id VARCHAR NOT NULL,
	cache_key VARCHAR(64) NOT NULL,
	question TEXT NOT NULL,
	history_json TEXT DEFAULT '[]' NOT NULL,
	accessible_file_ids_json TEXT NOT NULL,
	state VARCHAR(20) DEFAULT 'queued' NOT NULL,
	total_documents INTEGER DEFAULT '0' NOT NULL,
	processed_documents INTEGER DEFAULT '0' NOT NULL,
	cancel_requested BOOLEAN DEFAULT '0' NOT NULL,
	result_json TEXT,
	error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE application_settings (
	id INTEGER NOT NULL,
	"key" VARCHAR NOT NULL,
	value VARCHAR,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE settings_audit_log (
	id INTEGER NOT NULL,
	"key" VARCHAR NOT NULL,
	old_value VARCHAR,
	new_value VARCHAR,
	changed_by VARCHAR NOT NULL,
	changed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	action VARCHAR NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE audit_logs (
	id INTEGER NOT NULL,
	timestamp DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	user VARCHAR NOT NULL,
	action VARCHAR NOT NULL,
	resource_type VARCHAR,
	resource_id VARCHAR,
	ip_address VARCHAR,
	details TEXT,
	severity VARCHAR(16) DEFAULT 'info' NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE saved_searches (
	id INTEGER NOT NULL,
	user_id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	filters TEXT NOT NULL,
	pinned BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT unique_user_search_name UNIQUE (user_id, name)
);
CREATE TABLE webhook_configs (
	id INTEGER NOT NULL,
	url VARCHAR NOT NULL,
	secret VARCHAR,
	events TEXT NOT NULL,
	is_active BOOLEAN NOT NULL,
	description VARCHAR,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE webhook_delivery_attempts (
	id INTEGER NOT NULL,
	webhook_config_id INTEGER,
	task_id VARCHAR,
	url VARCHAR NOT NULL,
	event VARCHAR,
	payload TEXT NOT NULL,
	status VARCHAR(30) NOT NULL,
	attempt_number INTEGER NOT NULL,
	response_status INTEGER,
	error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	delivered_at DATETIME,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE tax_exports (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	tax_year INTEGER NOT NULL,
	person_owner_id VARCHAR,
	include_unchecked BOOLEAN DEFAULT 0 NOT NULL,
	status VARCHAR(10) NOT NULL,
	file_path VARCHAR,
	item_count INTEGER,
	share_token_hash VARCHAR(64),
	share_expires_at DATETIME,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	expires_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE calendar_feed_tokens (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	token_hash VARCHAR(64) NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE demo_accounts (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	client_hash VARCHAR(64),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	expires_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE automation_hooks (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	target_url VARCHAR NOT NULL,
	secret VARCHAR,
	events TEXT NOT NULL,
	is_active BOOLEAN NOT NULL,
	hook_type VARCHAR(50) NOT NULL,
	description VARCHAR,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE local_users (
	id INTEGER NOT NULL,
	email VARCHAR(255) NOT NULL,
	username VARCHAR(64) NOT NULL,
	display_name VARCHAR(255),
	hashed_password VARCHAR(255) NOT NULL,
	is_active BOOLEAN DEFAULT '0' NOT NULL,
	is_admin BOOLEAN DEFAULT '0' NOT NULL,
	email_verification_token VARCHAR(128),
	email_verification_sent_at DATETIME,
	terms_accepted_version VARCHAR(64),
	terms_accepted_at DATETIME,
	privacy_accepted_version VARCHAR(64),
	privacy_accepted_at DATETIME,
	password_reset_token VARCHAR(128),
	password_reset_sent_at DATETIME,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE user_profiles (
	id INTEGER NOT NULL,
	user_id VARCHAR NOT NULL,
	display_name VARCHAR,
	daily_upload_limit INTEGER,
	notes TEXT,
	is_blocked BOOLEAN NOT NULL,
	subscription_tier VARCHAR(50),
	subscription_billing_cycle VARCHAR(10) DEFAULT 'monthly' NOT NULL,
	subscription_period_start DATETIME,
	allow_overage BOOLEAN DEFAULT '0' NOT NULL,
	subscription_change_pending_tier VARCHAR(50),
	subscription_change_pending_date DATETIME,
	is_complimentary BOOLEAN DEFAULT '0' NOT NULL,
	onboarding_completed BOOLEAN DEFAULT '0' NOT NULL,
	onboarding_completed_at DATETIME,
	onboarding_current_step INTEGER DEFAULT '1' NOT NULL,
	onboarding_journey_state TEXT,
	contact_email VARCHAR(255),
	preferred_destination VARCHAR(50),
	stripe_customer_id VARCHAR(64),
	terms_accepted_version VARCHAR(64),
	terms_accepted_at DATETIME,
	privacy_accepted_version VARCHAR(64),
	privacy_accepted_at DATETIME,
	preferred_language VARCHAR(10),
	default_document_language VARCHAR(10),
	ai_processing_enabled BOOLEAN,
	ai_byok_provider VARCHAR(20),
	ai_byok_model VARCHAR(100),
	ai_byok_api_key TEXT,
	ocr_byok_provider VARCHAR(20),
	ocr_byok_config TEXT,
	preferred_theme VARCHAR(10),
	preferred_design VARCHAR(20),
	avatar_data TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE account_deletion_tombstones (
	id INTEGER NOT NULL,
	owner_id VARCHAR(255) NOT NULL,
	status VARCHAR(20) DEFAULT 'deleting' NOT NULL,
	requested_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	completed_at DATETIME,
	error TEXT,
	cleanup_manifest TEXT,
	external_references TEXT,
	PRIMARY KEY (id)
);
CREATE TABLE provider_grants (
	id INTEGER NOT NULL,
	owner_id VARCHAR(255) NOT NULL,
	provider VARCHAR(40) NOT NULL,
	encrypted_token TEXT NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_provider_grant_owner_provider UNIQUE (owner_id, provider)
);
CREATE TABLE subscription_plans (
	id INTEGER NOT NULL,
	plan_id VARCHAR(50) NOT NULL,
	name VARCHAR(100) NOT NULL,
	tagline VARCHAR(255),
	price_monthly FLOAT NOT NULL,
	price_yearly FLOAT NOT NULL,
	currency VARCHAR(3) DEFAULT 'EUR' NOT NULL,
	max_seats INTEGER DEFAULT '1' NOT NULL,
	trial_days INTEGER NOT NULL,
	lifetime_file_limit INTEGER NOT NULL,
	daily_upload_limit INTEGER NOT NULL,
	monthly_upload_limit INTEGER NOT NULL,
	max_storage_destinations INTEGER NOT NULL,
	max_ocr_pages_monthly INTEGER NOT NULL,
	max_file_size_mb INTEGER NOT NULL,
	max_mailboxes INTEGER NOT NULL,
	overage_percent INTEGER NOT NULL,
	allow_overage_billing BOOLEAN NOT NULL,
	overage_price_per_doc FLOAT,
	overage_price_per_ocr_page FLOAT,
	is_active BOOLEAN NOT NULL,
	is_highlighted BOOLEAN NOT NULL,
	badge_text VARCHAR(50),
	cta_text VARCHAR(100) NOT NULL,
	sort_order INTEGER NOT NULL,
	features TEXT,
	api_access BOOLEAN NOT NULL,
	stripe_price_id_monthly VARCHAR(128),
	stripe_price_id_yearly VARCHAR(128),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE pipelines (
	id INTEGER NOT NULL,
	owner_id VARCHAR,
	name VARCHAR(255) NOT NULL,
	description TEXT,
	is_default BOOLEAN NOT NULL,
	is_active BOOLEAN NOT NULL,
	lifecycle_state VARCHAR(20) DEFAULT 'draft' NOT NULL,
	published_version INTEGER,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_pipelines_owner_name UNIQUE (owner_id, name)
);
CREATE TABLE imap_ingestion_profiles (
	id INTEGER NOT NULL,
	name VARCHAR(255) NOT NULL,
	description TEXT,
	owner_id VARCHAR,
	allowed_categories TEXT NOT NULL,
	is_builtin BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE backup_records (
	id INTEGER NOT NULL,
	filename VARCHAR(255) NOT NULL,
	local_path VARCHAR(1024),
	backup_type VARCHAR(20) NOT NULL,
	size_bytes INTEGER NOT NULL,
	checksum VARCHAR(64),
	status VARCHAR(20) NOT NULL,
	error_detail TEXT,
	verification_at DATETIME,
	verification_status VARCHAR(20),
	verification_detail TEXT,
	remote_destination VARCHAR(50),
	remote_path VARCHAR(1024),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	UNIQUE (filename)
);
CREATE TABLE user_integrations (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	direction VARCHAR(20) NOT NULL,
	integration_type VARCHAR(50) NOT NULL,
	name VARCHAR(255) NOT NULL,
	config TEXT,
	credentials TEXT,
	is_active BOOLEAN NOT NULL,
	last_used_at DATETIME,
	last_error TEXT,
	paused_at DATETIME,
	paused_reason VARCHAR(20),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE api_tokens (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	name VARCHAR(255) NOT NULL,
	token_hash VARCHAR(64) NOT NULL,
	token_prefix VARCHAR(16) NOT NULL,
	last_used_at DATETIME,
	last_used_ip VARCHAR(45),
	is_active BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	revoked_at DATETIME,
	expires_at DATETIME,
	PRIMARY KEY (id)
);
CREATE TABLE user_notification_targets (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	channel_type VARCHAR(20) NOT NULL,
	name VARCHAR(255) NOT NULL,
	config TEXT,
	is_active BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE user_notification_preferences (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	event_type VARCHAR(50) NOT NULL,
	channel_type VARCHAR(20) NOT NULL,
	target_id INTEGER,
	is_enabled BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	UNIQUE (owner_id, event_type, channel_type, target_id)
);
CREATE TABLE in_app_notifications (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	event_type VARCHAR(50) NOT NULL,
	title VARCHAR(255) NOT NULL,
	message TEXT,
	is_read BOOLEAN NOT NULL,
	file_id INTEGER,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE scheduled_jobs (
	id INTEGER NOT NULL,
	name VARCHAR(100) NOT NULL,
	display_name VARCHAR(255) NOT NULL,
	description TEXT,
	task_name VARCHAR(255) NOT NULL,
	enabled BOOLEAN NOT NULL,
	schedule_type VARCHAR(20) NOT NULL,
	cron_minute VARCHAR(50) NOT NULL,
	cron_hour VARCHAR(50) NOT NULL,
	cron_day_of_week VARCHAR(50) NOT NULL,
	cron_day_of_month VARCHAR(50) NOT NULL,
	cron_month_of_year VARCHAR(50) NOT NULL,
	interval_seconds INTEGER,
	last_run_at DATETIME,
	last_run_status VARCHAR(20),
	last_run_detail TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE classification_rules (
	id INTEGER NOT NULL,
	owner_id VARCHAR,
	name VARCHAR(255) NOT NULL,
	category VARCHAR(100) NOT NULL,
	rule_type VARCHAR(50) NOT NULL,
	pattern VARCHAR(1000) NOT NULL,
	priority INTEGER NOT NULL,
	case_sensitive BOOLEAN NOT NULL,
	enabled BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_classification_rules_owner_name UNIQUE (owner_id, name)
);
CREATE TABLE privacy_rules (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	name VARCHAR(255) NOT NULL,
	description TEXT,
	rule_type VARCHAR(50) NOT NULL,
	pattern VARCHAR(1000) NOT NULL,
	priority INTEGER NOT NULL,
	case_sensitive BOOLEAN NOT NULL,
	enabled BOOLEAN NOT NULL,
	policy_version INTEGER NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_privacy_rules_owner_name UNIQUE (owner_id, name)
);
CREATE TABLE mobile_devices (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	device_name VARCHAR(255),
	platform VARCHAR(20) NOT NULL,
	push_token VARCHAR(512) NOT NULL,
	is_active BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	last_seen_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_mobile_device_owner_token UNIQUE (owner_id, push_token)
);
CREATE TABLE user_sessions (
	id INTEGER NOT NULL,
	session_token VARCHAR(128) NOT NULL,
	user_id VARCHAR NOT NULL,
	ip_address VARCHAR(45),
	user_agent VARCHAR(512),
	device_info VARCHAR(255),
	is_revoked BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	last_active_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	expires_at DATETIME NOT NULL,
	revoked_at DATETIME,
	PRIMARY KEY (id)
);
CREATE TABLE qr_login_challenges (
	id INTEGER NOT NULL,
	challenge_token VARCHAR(128) NOT NULL,
	user_id VARCHAR NOT NULL,
	is_claimed BOOLEAN NOT NULL,
	is_cancelled BOOLEAN NOT NULL,
	created_by_ip VARCHAR(45),
	claimed_by_ip VARCHAR(45),
	device_name VARCHAR(255),
	issued_token_id INTEGER,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	expires_at DATETIME NOT NULL,
	claimed_at DATETIME,
	PRIMARY KEY (id)
);
CREATE TABLE compliance_templates (
	id INTEGER NOT NULL,
	name VARCHAR(50) NOT NULL,
	display_name VARCHAR(100) NOT NULL,
	description TEXT,
	settings_json TEXT NOT NULL,
	enabled BOOLEAN NOT NULL,
	status VARCHAR(20) NOT NULL,
	applied_at DATETIME,
	applied_by VARCHAR(255),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id)
);
CREATE TABLE tribes (
	id VARCHAR(64) NOT NULL,
	tenant_id VARCHAR(64) NOT NULL,
	name VARCHAR(255) NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_tribes_tenant_name UNIQUE (tenant_id, name),
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE
);
CREATE TABLE dropbox_import_jobs (
	id VARCHAR(36) NOT NULL,
	integration_id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	root_path VARCHAR NOT NULL,
	cursor TEXT,
	page_entry_keys TEXT DEFAULT '[]' NOT NULL,
	is_backfill BOOLEAN DEFAULT 1 NOT NULL,
	state VARCHAR(20) DEFAULT 'queued' NOT NULL,
	discovered INTEGER DEFAULT '0' NOT NULL,
	downloaded INTEGER DEFAULT '0' NOT NULL,
	skipped INTEGER DEFAULT '0' NOT NULL,
	queued INTEGER DEFAULT '0' NOT NULL,
	failed INTEGER DEFAULT '0' NOT NULL,
	error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(integration_id) REFERENCES user_integrations (id)
);
CREATE TABLE dropbox_import_objects (
	id INTEGER NOT NULL,
	integration_id INTEGER NOT NULL,
	dropbox_file_id VARCHAR NOT NULL,
	revision VARCHAR NOT NULL,
	remote_path TEXT NOT NULL,
	intake_id INTEGER,
	task_id VARCHAR,
	state VARCHAR(20) DEFAULT 'queued' NOT NULL,
	imported_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_dropbox_import_integration_file UNIQUE (integration_id, dropbox_file_id),
	FOREIGN KEY(integration_id) REFERENCES user_integrations (id),
	FOREIGN KEY(intake_id) REFERENCES document_intakes (id)
);
CREATE TABLE pipeline_steps (
	id INTEGER NOT NULL,
	pipeline_id INTEGER NOT NULL,
	position INTEGER NOT NULL,
	step_type VARCHAR(100) NOT NULL,
	label VARCHAR(255),
	config TEXT,
	enabled BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(pipeline_id) REFERENCES pipelines (id)
);
CREATE TABLE pipeline_versions (
	id INTEGER NOT NULL,
	pipeline_id INTEGER NOT NULL,
	version INTEGER NOT NULL,
	snapshot TEXT NOT NULL,
	published_by VARCHAR,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_pipeline_versions_number UNIQUE (pipeline_id, version),
	FOREIGN KEY(pipeline_id) REFERENCES pipelines (id)
);
CREATE TABLE user_imap_accounts (
	id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	name VARCHAR(255) NOT NULL,
	host VARCHAR(255) NOT NULL,
	port INTEGER NOT NULL,
	username VARCHAR(255) NOT NULL,
	password VARCHAR(1024) NOT NULL,
	use_ssl BOOLEAN NOT NULL,
	delete_after_process BOOLEAN NOT NULL,
	profile_id INTEGER,
	is_active BOOLEAN NOT NULL,
	last_checked_at DATETIME,
	last_error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(profile_id) REFERENCES imap_ingestion_profiles (id)
);
CREATE TABLE pipeline_routing_rules (
	id INTEGER NOT NULL,
	owner_id VARCHAR,
	name VARCHAR(255) NOT NULL,
	position INTEGER NOT NULL,
	field VARCHAR(255) NOT NULL,
	operator VARCHAR(50) NOT NULL,
	value VARCHAR(1024) NOT NULL,
	target_pipeline_id INTEGER NOT NULL,
	is_active BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(target_pipeline_id) REFERENCES pipelines (id)
);
CREATE TABLE tribe_memberships (
	id INTEGER NOT NULL,
	tenant_id VARCHAR(64) NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	user_id VARCHAR NOT NULL,
	role VARCHAR(32) DEFAULT 'member' NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_tribe_memberships_tribe_user UNIQUE (tribe_id, user_id),
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE,
	FOREIGN KEY(tribe_id) REFERENCES tribes (id) ON DELETE CASCADE
);
CREATE TABLE tribe_invitations (
	id INTEGER NOT NULL,
	tenant_id VARCHAR(64) NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	invitee_id VARCHAR NOT NULL,
	role VARCHAR(32) DEFAULT 'member' NOT NULL,
	token_hash VARCHAR(64) NOT NULL,
	invited_by VARCHAR NOT NULL,
	accepted_by VARCHAR,
	expires_at DATETIME NOT NULL,
	accepted_at DATETIME,
	revoked_at DATETIME,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE CASCADE,
	FOREIGN KEY(tribe_id) REFERENCES tribes (id) ON DELETE CASCADE
);
CREATE TABLE tribe_settings (
	tribe_id VARCHAR(64) NOT NULL,
	ai_default_enabled BOOLEAN,
	tribe_source_ai_policy VARCHAR(20) DEFAULT 'default_on' NOT NULL,
	ai_key_provider VARCHAR(20),
	ai_key_model VARCHAR(200),
	ai_key_encrypted TEXT,
	ai_key_set_by VARCHAR,
	updated_by VARCHAR,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (tribe_id),
	FOREIGN KEY(tribe_id) REFERENCES tribes (id) ON DELETE CASCADE
);
CREATE TABLE files (
	id INTEGER NOT NULL,
	owner_id VARCHAR,
	source_integration_id INTEGER,
	ai_source_locked BOOLEAN DEFAULT 0 NOT NULL,
	tenant_id VARCHAR(64) DEFAULT 'default' NOT NULL,
	tribe_id VARCHAR(64) DEFAULT 'default-quarantine' NOT NULL,
	filehash VARCHAR NOT NULL,
	original_filename VARCHAR,
	local_filename VARCHAR NOT NULL,
	original_file_path VARCHAR,
	processed_file_path VARCHAR,
	file_size INTEGER NOT NULL,
	mime_type VARCHAR,
	is_duplicate BOOLEAN NOT NULL,
	legal_hold BOOLEAN NOT NULL,
	is_private BOOLEAN DEFAULT '0' NOT NULL,
	privacy_manual_override BOOLEAN,
	duplicate_of_id INTEGER,
	split_parent_id INTEGER,
	tribe_intake BOOLEAN DEFAULT 0 NOT NULL,
	assignment_pending BOOLEAN DEFAULT 0 NOT NULL,
	ocr_text TEXT,
	ocr_quality_score INTEGER,
	ai_metadata TEXT,
	ai_quality_level VARCHAR(30),
	document_title VARCHAR,
	original_pdfa_path VARCHAR,
	processed_pdfa_path VARCHAR,
	embedding TEXT,
	pipeline_id INTEGER,
	pipeline_assignment_source VARCHAR(50),
	pipeline_routing_rule_id INTEGER,
	pipeline_assignment_reason TEXT,
	workflow_plan TEXT,
	workflow_plan_version INTEGER DEFAULT '1' NOT NULL,
	detected_language VARCHAR(10),
	default_language_text TEXT,
	default_language_code VARCHAR(10),
	translation_checkpoint TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(source_integration_id) REFERENCES user_integrations (id) ON DELETE SET NULL,
	FOREIGN KEY(tenant_id) REFERENCES tenants (id),
	FOREIGN KEY(tribe_id) REFERENCES tribes (id),
	FOREIGN KEY(duplicate_of_id) REFERENCES files (id),
	FOREIGN KEY(pipeline_id) REFERENCES pipelines (id),
	FOREIGN KEY(pipeline_routing_rule_id) REFERENCES pipeline_routing_rules (id)
);
CREATE TABLE separator_sheets (
	id VARCHAR(32) NOT NULL,
	tenant_id VARCHAR(64) NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	recipient_id VARCHAR NOT NULL,
	audience VARCHAR(16) DEFAULT 'person' NOT NULL,
	recipient_ids TEXT,
	created_by VARCHAR NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	first_used_file_id INTEGER,
	first_used_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(tribe_id) REFERENCES tribes (id) ON DELETE CASCADE
);
CREATE TABLE recipient_profiles (
	id INTEGER NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	kind VARCHAR(16) DEFAULT 'person' NOT NULL,
	user_id VARCHAR,
	label VARCHAR(255) NOT NULL,
	names TEXT,
	aliases TEXT,
	emails TEXT,
	identifiers TEXT,
	addresses TEXT,
	member_ids TEXT,
	updated_by VARCHAR,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(tribe_id) REFERENCES tribes (id) ON DELETE CASCADE
);
CREATE TABLE learned_identifiers (
	id INTEGER NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	user_id VARCHAR NOT NULL,
	kind VARCHAR(16) NOT NULL,
	digest VARCHAR(64) NOT NULL,
	hint VARCHAR(16) NOT NULL,
	source_file_id INTEGER,
	hits INTEGER DEFAULT '1' NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	last_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_learned_identifiers_tribe_kind_digest_user UNIQUE (tribe_id, kind, digest, user_id),
	FOREIGN KEY(tribe_id) REFERENCES tribes (id) ON DELETE CASCADE
);
CREATE TABLE file_destination_links (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	destination VARCHAR(100) NOT NULL,
	url TEXT NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_file_destination_link UNIQUE (file_id, destination),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE document_split_proposals (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	status VARCHAR(20) NOT NULL,
	page_count INTEGER,
	part_count INTEGER,
	confidence FLOAT,
	detector_version INTEGER NOT NULL,
	parts TEXT,
	detail TEXT,
	review VARCHAR(20),
	reviewed_by VARCHAR(255),
	reviewed_at DATETIME,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE document_recipients (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	user_id VARCHAR NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	reason VARCHAR(32) NOT NULL,
	sheet_id VARCHAR(32),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_document_recipients_file_user UNIQUE (file_id, user_id),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE recipient_classifications (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	tribe_id VARCHAR(64) NOT NULL,
	run_by VARCHAR NOT NULL,
	decision VARCHAR(16) NOT NULL,
	category VARCHAR(16) NOT NULL,
	confidence FLOAT NOT NULL,
	recipients TEXT,
	evidence TEXT,
	classifier_version INTEGER NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_recipient_classifications_file_tribe UNIQUE (file_id, tribe_id),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE destination_delivery_parts (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	integration_id INTEGER NOT NULL,
	content_hash VARCHAR(64) NOT NULL,
	policy_hash VARCHAR(64) NOT NULL,
	part_number INTEGER NOT NULL,
	part_count INTEGER NOT NULL,
	filename VARCHAR(255) NOT NULL,
	size_bytes INTEGER NOT NULL,
	status VARCHAR(16) DEFAULT 'pending' NOT NULL,
	error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_destination_delivery_part UNIQUE (file_id, integration_id, content_hash, policy_hash, part_number),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE,
	FOREIGN KEY(integration_id) REFERENCES user_integrations (id) ON DELETE CASCADE
);
CREATE TABLE upload_items (
	id INTEGER NOT NULL,
	batch_id VARCHAR(36) NOT NULL,
	client_id VARCHAR(255) NOT NULL,
	principal_id VARCHAR NOT NULL,
	file_id INTEGER,
	sha256 VARCHAR(64) NOT NULL,
	filename VARCHAR(255) NOT NULL,
	mime_type VARCHAR(255),
	size BIGINT NOT NULL,
	state VARCHAR(20) DEFAULT 'pending' NOT NULL,
	capacity_released BOOLEAN DEFAULT '0' NOT NULL,
	error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_upload_item_batch_client UNIQUE (batch_id, client_id),
	FOREIGN KEY(batch_id) REFERENCES upload_batches (id) ON DELETE CASCADE,
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE SET NULL
);
CREATE TABLE file_processing_steps (
	delivery_override VARCHAR(16),
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	step_name VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	started_at DATETIME,
	completed_at DATETIME,
	error_message TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT unique_file_step UNIQUE (file_id, step_name),
	FOREIGN KEY(file_id) REFERENCES files (id)
);
CREATE TABLE processing_logs (
	id INTEGER NOT NULL,
	file_id INTEGER,
	task_id VARCHAR,
	step_name VARCHAR,
	status VARCHAR,
	message VARCHAR,
	detail TEXT,
	timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id)
);
CREATE TABLE document_review_items (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	status VARCHAR(30) NOT NULL,
	reason VARCHAR NOT NULL,
	confidence_score INTEGER,
	created_by VARCHAR,
	resolved_by VARCHAR,
	resolution_note TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	resolved_at DATETIME,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id)
);
CREATE TABLE document_facts (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	owner_id VARCHAR,
	kind VARCHAR(24) NOT NULL,
	due_date DATE,
	amount_cents INTEGER,
	currency VARCHAR(3),
	payee VARCHAR(200),
	iban TEXT,
	payment_reference VARCHAR(200),
	label VARCHAR(200) NOT NULL,
	evidence VARCHAR(300),
	confidence INTEGER,
	status VARCHAR(12) NOT NULL,
	source VARCHAR(4) NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	resolved_at DATETIME,
	reminded_7d DATETIME,
	reminded_1d DATETIME,
	reminded_due DATETIME,
	reminded_overdue DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE tax_items (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	owner_id VARCHAR,
	tax_year INTEGER NOT NULL,
	person_owner_id VARCHAR,
	category VARCHAR(32) NOT NULL,
	amount_cents INTEGER,
	note VARCHAR(300),
	confidence INTEGER,
	source VARCHAR(4) NOT NULL,
	status VARCHAR(12) NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE
);
CREATE TABLE shared_links (
	id INTEGER NOT NULL,
	token VARCHAR(64) NOT NULL,
	file_id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	label VARCHAR(255),
	expires_at DATETIME,
	max_views INTEGER,
	view_count INTEGER NOT NULL,
	password_hash VARCHAR(128),
	is_active BOOLEAN NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	revoked_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id)
);
CREATE TABLE privacy_decision_audits (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	rule_id INTEGER,
	source VARCHAR(20) NOT NULL,
	is_private BOOLEAN NOT NULL,
	policy_version INTEGER,
	evidence TEXT,
	confidence INTEGER,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id) ON DELETE CASCADE,
	FOREIGN KEY(rule_id) REFERENCES privacy_rules (id) ON DELETE SET NULL
);
CREATE TABLE document_comments (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	user_id VARCHAR NOT NULL,
	parent_id INTEGER,
	body TEXT NOT NULL,
	mentions TEXT,
	is_resolved BOOLEAN DEFAULT '0' NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id),
	FOREIGN KEY(parent_id) REFERENCES document_comments (id)
);
CREATE TABLE document_annotations (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	user_id VARCHAR NOT NULL,
	page INTEGER NOT NULL,
	x FLOAT NOT NULL,
	y FLOAT NOT NULL,
	width FLOAT NOT NULL,
	height FLOAT NOT NULL,
	content TEXT NOT NULL,
	annotation_type VARCHAR(50) DEFAULT 'note' NOT NULL,
	color VARCHAR(20),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	FOREIGN KEY(file_id) REFERENCES files (id)
);
CREATE TABLE file_shares (
	id INTEGER NOT NULL,
	file_id INTEGER NOT NULL,
	owner_id VARCHAR NOT NULL,
	shared_with_user_id VARCHAR NOT NULL,
	role VARCHAR(20) NOT NULL,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	CONSTRAINT uq_file_share_file_user UNIQUE (file_id, shared_with_user_id),
	FOREIGN KEY(file_id) REFERENCES files (id)
);
CREATE TABLE upload_outbox (
	id INTEGER NOT NULL,
	item_id INTEGER NOT NULL,
	attempts INTEGER DEFAULT '0' NOT NULL,
	dispatched_at DATETIME,
	claim_token VARCHAR(36),
	claim_expires_at DATETIME,
	pipeline_started_at DATETIME,
	last_error TEXT,
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
	PRIMARY KEY (id),
	UNIQUE (item_id),
	FOREIGN KEY(item_id) REFERENCES upload_items (id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX ix_credential_check_states_service_name ON credential_check_states (service_name);
CREATE INDEX ix_documents_id ON documents (id);
CREATE UNIQUE INDEX ix_documents_filename ON documents (filename);
CREATE INDEX ix_pdf_passwords_owner_id ON pdf_passwords (owner_id);
CREATE INDEX ix_document_intakes_task_id ON document_intakes (task_id);
CREATE INDEX ix_document_intakes_principal_id ON document_intakes (principal_id);
CREATE INDEX ix_document_intakes_id ON document_intakes (id);
CREATE INDEX ix_document_intakes_state ON document_intakes (state);
CREATE INDEX ix_document_intakes_source ON document_intakes (source);
CREATE INDEX ix_imap_message_ledger_state ON imap_message_ledger (state);
CREATE INDEX ix_imap_message_ledger_download_task_id ON imap_message_ledger (download_task_id);
CREATE INDEX ix_imap_ledger_lease_expiry ON imap_message_ledger (download_lease_expires_at);
CREATE INDEX ix_imap_message_ledger_account_ref ON imap_message_ledger (account_ref);
CREATE INDEX ix_imap_ledger_outbox_claim ON imap_message_ledger (account_ref, lane, discovery_state, next_download_at, id);
CREATE INDEX ix_imap_message_ledger_scanned_at ON imap_message_ledger (scanned_at);
CREATE INDEX ix_imap_message_ledger_download_lease_token ON imap_message_ledger (download_lease_token);
CREATE INDEX ix_imap_ledger_downloaded_at ON imap_message_ledger (downloaded_at);
CREATE INDEX ix_imap_ledger_state ON imap_message_ledger (owner_key, mailbox_key, state);
CREATE INDEX ix_imap_message_ledger_lane ON imap_message_ledger (lane);
CREATE INDEX ix_imap_message_ledger_id ON imap_message_ledger (id);
CREATE INDEX ix_imap_message_ledger_next_download_at ON imap_message_ledger (next_download_at);
CREATE INDEX ix_imap_message_ledger_is_candidate ON imap_message_ledger (is_candidate);
CREATE INDEX ix_imap_pipeline_cursor_lane ON imap_pipeline_cursors (mailbox_key, lane);
CREATE INDEX ix_upload_batches_owner_id ON upload_batches (owner_id);
CREATE INDEX ix_upload_batches_state ON upload_batches (state);
CREATE INDEX ix_upload_batches_principal_id ON upload_batches (principal_id);
CREATE INDEX ix_bulk_operations_owner_id ON bulk_operations (owner_id);
CREATE INDEX ix_bulk_operations_created_at ON bulk_operations (created_at);
CREATE INDEX ix_bulk_operations_action ON bulk_operations (action);
CREATE INDEX ix_bulk_operations_state ON bulk_operations (state);
CREATE INDEX ix_knowledge_research_jobs_created_at ON knowledge_research_jobs (created_at);
CREATE INDEX ix_knowledge_research_jobs_state ON knowledge_research_jobs (state);
CREATE UNIQUE INDEX uq_knowledge_research_active_owner_cache ON knowledge_research_jobs (owner_id, cache_key) WHERE state IN ('queued', 'running');
CREATE INDEX ix_knowledge_research_jobs_owner_id ON knowledge_research_jobs (owner_id);
CREATE INDEX ix_knowledge_research_jobs_cache_key ON knowledge_research_jobs (cache_key);
CREATE UNIQUE INDEX ix_application_settings_key ON application_settings ("key");
CREATE INDEX ix_application_settings_id ON application_settings (id);
CREATE INDEX ix_settings_audit_log_key ON settings_audit_log ("key");
CREATE INDEX ix_settings_audit_log_id ON settings_audit_log (id);
CREATE INDEX ix_settings_audit_log_changed_at ON settings_audit_log (changed_at);
CREATE INDEX ix_audit_logs_id ON audit_logs (id);
CREATE INDEX ix_audit_logs_resource_type ON audit_logs (resource_type);
CREATE INDEX ix_audit_logs_user ON audit_logs (user);
CREATE INDEX ix_audit_logs_action ON audit_logs (action);
CREATE INDEX ix_audit_logs_timestamp ON audit_logs (timestamp);
CREATE INDEX ix_saved_searches_id ON saved_searches (id);
CREATE INDEX ix_saved_searches_user_id ON saved_searches (user_id);
CREATE INDEX ix_webhook_configs_id ON webhook_configs (id);
CREATE INDEX ix_webhook_delivery_attempts_id ON webhook_delivery_attempts (id);
CREATE INDEX ix_webhook_delivery_attempts_status ON webhook_delivery_attempts (status);
CREATE INDEX ix_webhook_delivery_attempts_task_id ON webhook_delivery_attempts (task_id);
CREATE INDEX ix_webhook_delivery_attempts_event ON webhook_delivery_attempts (event);
CREATE INDEX ix_webhook_delivery_attempts_webhook_config_id ON webhook_delivery_attempts (webhook_config_id);
CREATE INDEX ix_tax_exports_id ON tax_exports (id);
CREATE UNIQUE INDEX ix_tax_exports_share_token_hash ON tax_exports (share_token_hash);
CREATE INDEX ix_tax_exports_owner_id ON tax_exports (owner_id);
CREATE UNIQUE INDEX ix_calendar_feed_tokens_token_hash ON calendar_feed_tokens (token_hash);
CREATE UNIQUE INDEX ix_calendar_feed_tokens_owner_id ON calendar_feed_tokens (owner_id);
CREATE INDEX ix_calendar_feed_tokens_id ON calendar_feed_tokens (id);
CREATE INDEX ix_demo_accounts_id ON demo_accounts (id);
CREATE INDEX ix_demo_accounts_expires_at ON demo_accounts (expires_at);
CREATE INDEX ix_demo_accounts_client_hash ON demo_accounts (client_hash);
CREATE UNIQUE INDEX ix_demo_accounts_owner_id ON demo_accounts (owner_id);
CREATE INDEX ix_automation_hooks_owner_id ON automation_hooks (owner_id);
CREATE INDEX ix_automation_hooks_id ON automation_hooks (id);
CREATE INDEX ix_local_users_id ON local_users (id);
CREATE UNIQUE INDEX ix_local_users_username ON local_users (username);
CREATE UNIQUE INDEX ix_local_users_email ON local_users (email);
CREATE UNIQUE INDEX ix_user_profiles_user_id ON user_profiles (user_id);
CREATE INDEX ix_user_profiles_id ON user_profiles (id);
CREATE UNIQUE INDEX ix_account_deletion_tombstones_owner_id ON account_deletion_tombstones (owner_id);
CREATE INDEX ix_account_deletion_tombstones_status ON account_deletion_tombstones (status);
CREATE INDEX ix_account_deletion_tombstones_id ON account_deletion_tombstones (id);
CREATE INDEX ix_provider_grants_owner_id ON provider_grants (owner_id);
CREATE UNIQUE INDEX ix_subscription_plans_plan_id ON subscription_plans (plan_id);
CREATE INDEX ix_subscription_plans_id ON subscription_plans (id);
CREATE INDEX ix_pipelines_owner_id ON pipelines (owner_id);
CREATE INDEX ix_pipelines_id ON pipelines (id);
CREATE INDEX ix_imap_ingestion_profiles_id ON imap_ingestion_profiles (id);
CREATE INDEX ix_imap_ingestion_profiles_owner_id ON imap_ingestion_profiles (owner_id);
CREATE INDEX ix_backup_records_backup_type ON backup_records (backup_type);
CREATE INDEX ix_backup_records_created_at ON backup_records (created_at);
CREATE INDEX ix_backup_records_id ON backup_records (id);
CREATE INDEX ix_user_integrations_integration_type ON user_integrations (integration_type);
CREATE INDEX ix_user_integrations_owner_id ON user_integrations (owner_id);
CREATE INDEX ix_user_integrations_direction ON user_integrations (direction);
CREATE INDEX ix_user_integrations_id ON user_integrations (id);
CREATE UNIQUE INDEX ix_api_tokens_token_hash ON api_tokens (token_hash);
CREATE INDEX ix_api_tokens_id ON api_tokens (id);
CREATE INDEX ix_api_tokens_owner_id ON api_tokens (owner_id);
CREATE INDEX ix_user_notification_targets_owner_id ON user_notification_targets (owner_id);
CREATE INDEX ix_user_notification_targets_id ON user_notification_targets (id);
CREATE INDEX ix_user_notification_preferences_owner_id ON user_notification_preferences (owner_id);
CREATE INDEX ix_user_notification_preferences_id ON user_notification_preferences (id);
CREATE INDEX ix_in_app_notifications_is_read ON in_app_notifications (is_read);
CREATE INDEX ix_in_app_notifications_created_at ON in_app_notifications (created_at);
CREATE INDEX ix_in_app_notifications_owner_id ON in_app_notifications (owner_id);
CREATE INDEX ix_in_app_notifications_id ON in_app_notifications (id);
CREATE INDEX ix_scheduled_jobs_id ON scheduled_jobs (id);
CREATE UNIQUE INDEX ix_scheduled_jobs_name ON scheduled_jobs (name);
CREATE INDEX ix_classification_rules_category ON classification_rules (category);
CREATE INDEX ix_classification_rules_id ON classification_rules (id);
CREATE INDEX ix_classification_rules_owner_id ON classification_rules (owner_id);
CREATE INDEX ix_privacy_rules_id ON privacy_rules (id);
CREATE INDEX ix_privacy_rules_owner_id ON privacy_rules (owner_id);
CREATE INDEX ix_mobile_devices_id ON mobile_devices (id);
CREATE INDEX ix_mobile_devices_owner_id ON mobile_devices (owner_id);
CREATE INDEX ix_user_sessions_id ON user_sessions (id);
CREATE INDEX ix_user_sessions_user_id ON user_sessions (user_id);
CREATE UNIQUE INDEX ix_user_sessions_session_token ON user_sessions (session_token);
CREATE INDEX ix_qr_login_challenges_id ON qr_login_challenges (id);
CREATE UNIQUE INDEX ix_qr_login_challenges_challenge_token ON qr_login_challenges (challenge_token);
CREATE INDEX ix_qr_login_challenges_user_id ON qr_login_challenges (user_id);
CREATE INDEX ix_compliance_templates_id ON compliance_templates (id);
CREATE UNIQUE INDEX ix_compliance_templates_name ON compliance_templates (name);
CREATE INDEX ix_tribes_tenant_id ON tribes (tenant_id);
CREATE INDEX ix_dropbox_import_jobs_owner_id ON dropbox_import_jobs (owner_id);
CREATE INDEX ix_dropbox_import_jobs_state ON dropbox_import_jobs (state);
CREATE INDEX ix_dropbox_import_jobs_integration_id ON dropbox_import_jobs (integration_id);
CREATE INDEX ix_dropbox_import_objects_integration_id ON dropbox_import_objects (integration_id);
CREATE INDEX ix_pipeline_steps_id ON pipeline_steps (id);
CREATE INDEX ix_pipeline_steps_pipeline_id ON pipeline_steps (pipeline_id);
CREATE INDEX ix_pipeline_versions_id ON pipeline_versions (id);
CREATE INDEX ix_pipeline_versions_pipeline_id ON pipeline_versions (pipeline_id);
CREATE INDEX ix_user_imap_accounts_owner_id ON user_imap_accounts (owner_id);
CREATE INDEX ix_user_imap_accounts_id ON user_imap_accounts (id);
CREATE INDEX ix_pipeline_routing_rules_id ON pipeline_routing_rules (id);
CREATE INDEX ix_pipeline_routing_rules_target_pipeline_id ON pipeline_routing_rules (target_pipeline_id);
CREATE INDEX ix_pipeline_routing_rules_owner_id ON pipeline_routing_rules (owner_id);
CREATE INDEX ix_tribe_memberships_id ON tribe_memberships (id);
CREATE INDEX ix_tribe_memberships_tenant_id ON tribe_memberships (tenant_id);
CREATE INDEX ix_tribe_memberships_user_id ON tribe_memberships (user_id);
CREATE INDEX ix_tribe_memberships_tribe_id ON tribe_memberships (tribe_id);
CREATE INDEX ix_tribe_invitations_invited_by ON tribe_invitations (invited_by);
CREATE INDEX ix_tribe_invitations_invitee_id ON tribe_invitations (invitee_id);
CREATE INDEX ix_tribe_invitations_tenant_id ON tribe_invitations (tenant_id);
CREATE INDEX ix_tribe_invitations_expires_at ON tribe_invitations (expires_at);
CREATE INDEX ix_tribe_invitations_accepted_by ON tribe_invitations (accepted_by);
CREATE UNIQUE INDEX ix_tribe_invitations_token_hash ON tribe_invitations (token_hash);
CREATE INDEX ix_tribe_invitations_tribe_id ON tribe_invitations (tribe_id);
CREATE INDEX ix_tribe_invitations_id ON tribe_invitations (id);
CREATE INDEX ix_files_split_parent_id ON files (split_parent_id);
CREATE INDEX ix_files_mime_type ON files (mime_type);
CREATE INDEX ix_files_is_private ON files (is_private);
CREATE INDEX ix_files_created_at ON files (created_at);
CREATE INDEX ix_files_id ON files (id);
CREATE INDEX ix_files_pipeline_assignment_source ON files (pipeline_assignment_source);
CREATE INDEX ix_files_pipeline_id ON files (pipeline_id);
CREATE INDEX ix_files_filehash ON files (filehash);
CREATE INDEX ix_files_legal_hold ON files (legal_hold);
CREATE INDEX ix_files_tribe_id ON files (tribe_id);
CREATE INDEX ix_files_owner_id ON files (owner_id);
CREATE INDEX ix_files_tenant_id ON files (tenant_id);
CREATE INDEX ix_files_is_duplicate ON files (is_duplicate);
CREATE INDEX ix_files_assignment_pending ON files (assignment_pending);
CREATE INDEX ix_files_source_integration_id ON files (source_integration_id);
CREATE INDEX ix_files_pipeline_routing_rule_id ON files (pipeline_routing_rule_id);
CREATE INDEX ix_separator_sheets_tribe_id ON separator_sheets (tribe_id);
CREATE INDEX ix_separator_sheets_created_by ON separator_sheets (created_by);
CREATE INDEX ix_separator_sheets_tenant_id ON separator_sheets (tenant_id);
CREATE INDEX ix_separator_sheets_recipient_id ON separator_sheets (recipient_id);
CREATE INDEX ix_recipient_profiles_id ON recipient_profiles (id);
CREATE INDEX ix_recipient_profiles_tribe_id ON recipient_profiles (tribe_id);
CREATE INDEX ix_recipient_profiles_user_id ON recipient_profiles (user_id);
CREATE INDEX ix_learned_identifiers_user_id ON learned_identifiers (user_id);
CREATE INDEX ix_learned_identifiers_id ON learned_identifiers (id);
CREATE INDEX ix_learned_identifiers_digest ON learned_identifiers (digest);
CREATE INDEX ix_learned_identifiers_tribe_id ON learned_identifiers (tribe_id);
CREATE INDEX ix_file_destination_links_file_id ON file_destination_links (file_id);
CREATE INDEX ix_file_destination_links_id ON file_destination_links (id);
CREATE INDEX ix_document_split_proposals_status ON document_split_proposals (status);
CREATE UNIQUE INDEX ix_document_split_proposals_file_id ON document_split_proposals (file_id);
CREATE INDEX ix_document_split_proposals_review ON document_split_proposals (review);
CREATE INDEX ix_document_split_proposals_id ON document_split_proposals (id);
CREATE INDEX ix_document_recipients_user_id ON document_recipients (user_id);
CREATE INDEX ix_document_recipients_id ON document_recipients (id);
CREATE INDEX ix_document_recipients_file_id ON document_recipients (file_id);
CREATE INDEX ix_recipient_classifications_decision ON recipient_classifications (decision);
CREATE INDEX ix_recipient_classifications_id ON recipient_classifications (id);
CREATE INDEX ix_recipient_classifications_tribe_id ON recipient_classifications (tribe_id);
CREATE INDEX ix_recipient_classifications_file_id ON recipient_classifications (file_id);
CREATE INDEX ix_destination_delivery_parts_integration_id ON destination_delivery_parts (integration_id);
CREATE INDEX ix_destination_delivery_parts_id ON destination_delivery_parts (id);
CREATE INDEX ix_destination_delivery_parts_status ON destination_delivery_parts (status);
CREATE INDEX ix_destination_delivery_parts_file_id ON destination_delivery_parts (file_id);
CREATE INDEX ix_upload_items_state ON upload_items (state);
CREATE INDEX ix_upload_items_batch_id ON upload_items (batch_id);
CREATE INDEX ix_upload_items_sha256 ON upload_items (sha256);
CREATE INDEX ix_upload_items_file_id ON upload_items (file_id);
CREATE INDEX ix_upload_items_capacity_released ON upload_items (capacity_released);
CREATE INDEX ix_upload_items_principal_id ON upload_items (principal_id);
CREATE INDEX ix_file_processing_steps_file_id ON file_processing_steps (file_id);
CREATE INDEX ix_file_processing_steps_step_name ON file_processing_steps (step_name);
CREATE INDEX ix_file_processing_steps_id ON file_processing_steps (id);
CREATE INDEX ix_file_processing_steps_status ON file_processing_steps (status);
CREATE INDEX ix_processing_logs_timestamp ON processing_logs (timestamp);
CREATE INDEX ix_processing_logs_id ON processing_logs (id);
CREATE INDEX ix_processing_logs_task_id ON processing_logs (task_id);
CREATE INDEX ix_processing_logs_file_id ON processing_logs (file_id);
CREATE INDEX ix_document_review_items_file_id ON document_review_items (file_id);
CREATE INDEX ix_document_review_items_status ON document_review_items (status);
CREATE INDEX ix_document_review_items_created_by ON document_review_items (created_by);
CREATE INDEX ix_document_review_items_id ON document_review_items (id);
CREATE INDEX ix_document_facts_due_date ON document_facts (due_date);
CREATE INDEX ix_document_facts_id ON document_facts (id);
CREATE INDEX ix_document_facts_owner_id ON document_facts (owner_id);
CREATE INDEX ix_document_facts_file_id ON document_facts (file_id);
CREATE INDEX ix_document_facts_status ON document_facts (status);
CREATE INDEX ix_tax_items_tax_year ON tax_items (tax_year);
CREATE INDEX ix_tax_items_id ON tax_items (id);
CREATE INDEX ix_tax_items_status ON tax_items (status);
CREATE INDEX ix_tax_items_owner_id ON tax_items (owner_id);
CREATE INDEX ix_tax_items_person_owner_id ON tax_items (person_owner_id);
CREATE INDEX ix_tax_items_file_id ON tax_items (file_id);
CREATE INDEX ix_shared_links_owner_id ON shared_links (owner_id);
CREATE UNIQUE INDEX ix_shared_links_token ON shared_links (token);
CREATE INDEX ix_shared_links_file_id ON shared_links (file_id);
CREATE INDEX ix_shared_links_id ON shared_links (id);
CREATE INDEX ix_privacy_decision_audits_id ON privacy_decision_audits (id);
CREATE INDEX ix_privacy_decision_audits_rule_id ON privacy_decision_audits (rule_id);
CREATE INDEX ix_privacy_decision_audits_owner_id ON privacy_decision_audits (owner_id);
CREATE INDEX ix_privacy_decision_audits_file_id ON privacy_decision_audits (file_id);
CREATE INDEX ix_document_comments_id ON document_comments (id);
CREATE INDEX ix_document_comments_user_id ON document_comments (user_id);
CREATE INDEX ix_document_comments_file_id ON document_comments (file_id);
CREATE INDEX ix_document_comments_parent_id ON document_comments (parent_id);
CREATE INDEX ix_document_annotations_user_id ON document_annotations (user_id);
CREATE INDEX ix_document_annotations_id ON document_annotations (id);
CREATE INDEX ix_document_annotations_file_id ON document_annotations (file_id);
CREATE INDEX ix_file_shares_owner_id ON file_shares (owner_id);
CREATE INDEX ix_file_shares_id ON file_shares (id);
CREATE INDEX ix_file_shares_shared_with_user_id ON file_shares (shared_with_user_id);
CREATE INDEX ix_file_shares_file_id ON file_shares (file_id);
CREATE INDEX ix_upload_outbox_claim_token ON upload_outbox (claim_token);
CREATE INDEX ix_upload_outbox_claim_expires_at ON upload_outbox (claim_expires_at);
