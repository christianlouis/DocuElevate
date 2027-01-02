"""
API Router module that combines all API endpoints
"""

import logging

from fastapi import APIRouter, Depends

from app.api.account import router as account_router
from app.api.account_context import router as account_context_router  # Context profile for agents (#1579)
from app.api.account_security import router as account_security_router  # Second factor, passkeys (#1710)
from app.api.addresses import router as addresses_router  # Address book for letters (#2063)
from app.api.admin_overview import router as admin_overview_router
from app.api.admin_tribes import router as admin_tribes_router
from app.api.admin_users import router as admin_users_router
from app.api.agent_questions import router as agent_questions_router
from app.api.api_tokens import router as api_tokens_router
from app.api.archive_sort import router as archive_sort_router  # Sort an archive as copies (#1610)
from app.api.assignment_rules import letter_router as letter_assignment_router
from app.api.assignment_rules import router as assignment_rules_router
from app.api.attention import router as attention_router
from app.api.audit_logs import router as audit_logs_router
from app.api.automation import router as automation_router
from app.api.azure import router as azure_router
from app.api.backup import router as backup_router
from app.api.bank_connections import router as bank_connections_router  # Bank accounts over FinTS (#1633)
from app.api.bank_consents import router as bank_consents_router  # Bank accounts over Enable Banking (#1633)
from app.api.bank_lines import router as bank_lines_router  # Lines of an account (#1632)
from app.api.billing import router as billing_router
from app.api.binders import router as binders_router  # Year binder to print (#1619)
from app.api.branding import router as branding_router
from app.api.bulk_upload import router as bulk_upload_router
from app.api.calendar_feed import router as calendar_feed_router  # Calendar subscription (#1526)
from app.api.cancellations import router as cancellations_router  # Cancellations until confirmed (#2067)
from app.api.carveout import router as carveout_router
from app.api.classification_rules import router as classification_rules_router
from app.api.comments import router as comments_router
from app.api.contracts import router as contracts_router
from app.api.data_processors import router as data_processors_router
from app.api.database import router as database_router
from app.api.diagnostic import router as diagnostic_router
from app.api.document_merges import router as document_merges_router
from app.api.document_signatures import router as document_signatures_router
from app.api.document_splits import router as document_splits_router
from app.api.document_text import router as document_text_router
from app.api.document_transfer import router as document_transfer_router
from app.api.document_versions import router as document_versions_router
from app.api.dropbox import router as dropbox_router
from app.api.dropbox_imports import router as dropbox_imports_router
from app.api.duplicates import router as duplicates_router
from app.api.emergency_folder import router as emergency_folder_router  # Emergency folder (#1543)
from app.api.facts import router as facts_router
from app.api.files import router as files_router
from app.api.financial_accounts import router as financial_accounts_router  # Accounts list (#1629)
from app.api.google_drive import router as google_drive_router
from app.api.guides import router as guides_router
from app.api.i18n import router as i18n_router
from app.api.imap_accounts import router as imap_accounts_router
from app.api.imap_profiles import router as imap_profiles_router
from app.api.inbound_mail import router as inbound_mail_router
from app.api.intake import router as intake_router
from app.api.integration_folders import router as integration_folders_router
from app.api.integrations import router as integrations_router
from app.api.knowledge import router as knowledge_router
from app.api.letter_fonts import router as letter_fonts_router  # Own fonts for letters (#2060)
from app.api.letter_looks import router as letter_looks_router  # Looks of own letters (#2072)
from app.api.letter_proofs import router as letter_proofs_router  # Letters posted by hand (#1945)
from app.api.letter_senders import router as letter_senders_router  # Senders of own letters (#2058)
from app.api.letter_texts import router as letter_texts_router  # Own texts for letters (#2064)
from app.api.letters import router as letters_router  # Printed letters
from app.api.living import router as living_router
from app.api.logs import router as logs_router
from app.api.matters import router as matters_router
from app.api.missing_documents import router as missing_documents_router  # What did not arrive (#1948)
from app.api.mobile import router as mobile_router
from app.api.mobile_next import router as mobile_next_router
from app.api.notifications import router as notifications_router
from app.api.onboarding import router as onboarding_router
from app.api.onboarding_home import router as onboarding_home_router
from app.api.onedrive import router as onedrive_router
from app.api.openai import router as openai_router
from app.api.outgoing_webhooks import router as outgoing_webhooks_router
from app.api.page_turns import router as page_turns_router
from app.api.paper_originals import router as paper_originals_router
from app.api.paperless_imports import router as paperless_imports_router
from app.api.pass_on import letter_router
from app.api.pass_on import router as pass_on_router
from app.api.payments import router as payments_router  # Payments and their receipts (#1606)
from app.api.pdf_passwords import router as pdf_passwords_router
from app.api.pipelines import router as pipelines_router
from app.api.plans import router as plans_router
from app.api.privacy_rules import router as privacy_rules_router
from app.api.process import router as process_router
from app.api.profile import router as profile_router
from app.api.projects import router as projects_router
from app.api.properties import router as properties_router  # Property year file (#1621)
from app.api.protection_backfill import router as protection_backfill_router
from app.api.qr_auth import router as qr_auth_router
from app.api.queue import router as queue_router
from app.api.reading_grants import router as reading_grants_router
from app.api.receipt_session import router as receipt_session_router  # Monthly receipts session (#1620)
from app.api.regular_mail import router as regular_mail_router
from app.api.reply_drafts import router as reply_drafts_router  # Own letters (#1943)
from app.api.review_queue import router as review_queue_router
from app.api.routing_rules import router as routing_rules_router
from app.api.saved_searches import router as saved_searches_router
from app.api.scan_apps import router as scan_apps_router
from app.api.scanner_guide import router as scanner_guide_router
from app.api.scheduled_jobs import router as scheduled_jobs_router
from app.api.search import router as search_router
from app.api.send_documents import router as send_documents_router  # Mail and links of a document
from app.api.separator_sheets import router as separator_sheets_router
from app.api.sessions import router as sessions_router
from app.api.settings import router as settings_router
from app.api.setup_interview import router as setup_interview_router  # Guided setup (#1607)
from app.api.sftp_intake import router as sftp_intake_router
from app.api.shared_links import public_router as shared_links_public_router
from app.api.shared_links import router as shared_links_router
from app.api.sharing import router as sharing_router
from app.api.signatures import router as signatures_router  # Picture of the own signature (#2061)
from app.api.signed_letters import router as signed_letters_router  # Letters signed elsewhere (#2068)
from app.api.similarity import router as similarity_router
from app.api.storage_copies import router as storage_copies_router
from app.api.subscriptions import router as subscriptions_router
from app.api.summary_backfill import router as summary_backfill_router
from app.api.system_reset import router as system_reset_router
from app.api.tax_folder import router as tax_folder_router  # Tax folder (#1530)
from app.api.tax_items import router as tax_items_router  # Tax relevance (#1529)
from app.api.topic_folders import router as topic_folders_router  # Own topic folders (#1609)
from app.api.translation import router as translation_router
from app.api.tribe_inbox import router as tribe_inbox_router
from app.api.tribe_plan import router as tribe_plan_router
from app.api.tribes import router as tribes_router
from app.api.url_upload import router as url_upload_router

# Import all the individual routers
from app.api.user import router as user_router
from app.api.user_ai import ocr_router as user_ocr_router
from app.api.user_ai import router as user_ai_router
from app.api.webhooks import router as webhooks_router
from app.utils.features import require_admin_unless_feature, require_feature

# Set up logging
logger = logging.getLogger(__name__)

# Create the main router that includes all the others
router = APIRouter()

# Include all the routers
router.include_router(admin_users_router)
router.include_router(admin_tribes_router)
router.include_router(branding_router)
router.include_router(account_router)
router.include_router(api_tokens_router)
router.include_router(user_router)
router.include_router(backup_router)
router.include_router(files_router)
router.include_router(process_router)
router.include_router(diagnostic_router)
router.include_router(onedrive_router)
router.include_router(dropbox_router)
router.include_router(dropbox_imports_router, dependencies=[Depends(require_admin_unless_feature("user_pipelines"))])
router.include_router(openai_router)
router.include_router(azure_router)
router.include_router(google_drive_router)
router.include_router(logs_router)
router.include_router(knowledge_router)
router.include_router(settings_router)
router.include_router(url_upload_router)
router.include_router(search_router)
router.include_router(queue_router)
router.include_router(admin_overview_router)
router.include_router(review_queue_router)
router.include_router(agent_questions_router)
router.include_router(attention_router)
router.include_router(saved_searches_router, dependencies=[Depends(require_feature("saved_searches"))])
router.include_router(similarity_router)
router.include_router(shared_links_router, dependencies=[Depends(require_feature("sharing"))])
router.include_router(shared_links_public_router, dependencies=[Depends(require_feature("sharing"))])
router.include_router(duplicates_router)
router.include_router(webhooks_router)
router.include_router(database_router)
router.include_router(subscriptions_router)
router.include_router(plans_router)
router.include_router(onboarding_router)
router.include_router(onboarding_home_router)
router.include_router(billing_router)
router.include_router(pipelines_router, dependencies=[Depends(require_admin_unless_feature("user_pipelines"))])
router.include_router(user_ai_router)
router.include_router(user_ocr_router)
router.include_router(profile_router)
router.include_router(data_processors_router)
router.include_router(account_security_router)
router.include_router(pdf_passwords_router)
router.include_router(scan_apps_router)
router.include_router(sftp_intake_router)
router.include_router(inbound_mail_router)
router.include_router(paperless_imports_router)
router.include_router(scanner_guide_router)
router.include_router(separator_sheets_router)
router.include_router(carveout_router)
router.include_router(tribe_inbox_router)
router.include_router(document_transfer_router)
router.include_router(privacy_rules_router)
router.include_router(routing_rules_router, dependencies=[Depends(require_admin_unless_feature("user_pipelines"))])
router.include_router(imap_accounts_router)
router.include_router(imap_profiles_router)
# First, because /integrations/{integration_id} would take its fixed paths.
router.include_router(outgoing_webhooks_router)
router.include_router(integrations_router)
router.include_router(integration_folders_router)
router.include_router(storage_copies_router)
router.include_router(intake_router)
router.include_router(bulk_upload_router)
router.include_router(notifications_router)
router.include_router(scheduled_jobs_router)
router.include_router(protection_backfill_router)
router.include_router(summary_backfill_router)
router.include_router(document_splits_router)
router.include_router(page_turns_router)
router.include_router(document_text_router)
router.include_router(paper_originals_router)
router.include_router(document_versions_router)
router.include_router(document_merges_router)
router.include_router(contracts_router)
router.include_router(matters_router)
router.include_router(missing_documents_router, dependencies=[Depends(require_feature("tax_and_deadlines"))])
router.include_router(regular_mail_router, dependencies=[Depends(require_feature("tax_and_deadlines"))])
router.include_router(projects_router)
router.include_router(audit_logs_router)
router.include_router(i18n_router)
router.include_router(mobile_router)
router.include_router(mobile_next_router)
router.include_router(sessions_router)
router.include_router(qr_auth_router)
router.include_router(system_reset_router)
router.include_router(translation_router)
router.include_router(tribe_plan_router)
router.include_router(tribes_router)
router.include_router(
    classification_rules_router, dependencies=[Depends(require_admin_unless_feature("user_pipelines"))]
)
router.include_router(automation_router)
router.include_router(comments_router, dependencies=[Depends(require_feature("comments_annotations"))])
router.include_router(facts_router)
router.include_router(tax_items_router)
router.include_router(tax_folder_router)
router.include_router(binders_router)
router.include_router(properties_router)
router.include_router(receipt_session_router)
router.include_router(archive_sort_router)
router.include_router(calendar_feed_router)
router.include_router(setup_interview_router)
router.include_router(topic_folders_router)
router.include_router(emergency_folder_router)
router.include_router(reading_grants_router)
router.include_router(account_context_router)
router.include_router(financial_accounts_router)
router.include_router(bank_connections_router)
router.include_router(bank_consents_router)
router.include_router(bank_lines_router)
router.include_router(payments_router)
router.include_router(letters_router)
router.include_router(letter_proofs_router)
router.include_router(send_documents_router)
router.include_router(addresses_router)
router.include_router(signatures_router)
router.include_router(letter_looks_router)
router.include_router(letter_fonts_router)
router.include_router(letter_senders_router)
router.include_router(cancellations_router)
router.include_router(signed_letters_router)
router.include_router(document_signatures_router)
router.include_router(letter_texts_router)
router.include_router(reply_drafts_router)
router.include_router(guides_router)
router.include_router(living_router)
router.include_router(sharing_router, dependencies=[Depends(require_feature("sharing"))])
router.include_router(letter_router)
router.include_router(assignment_rules_router)
router.include_router(letter_assignment_router)
router.include_router(pass_on_router, dependencies=[Depends(require_feature("sharing"))])
