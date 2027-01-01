"""
Aggregated view routers for the application.
"""

from fastapi import APIRouter

from app.views.account import router as account_router  # Account area entry and moved pages
from app.views.account_logins import router as account_logins_router  # Connected sign-ins
from app.views.admin import router as admin_router
from app.views.admin_tribes import router as admin_tribes_router
from app.views.admin_users import router as admin_users_router
from app.views.answer_link import router as answer_link_router
from app.views.api_tokens import router as api_tokens_router
from app.views.app_login import router as app_login_router  # App sign-in with a mailed code (#1595)
from app.views.ask_archive import router as ask_archive_router
from app.views.assignment_rules import router as assignment_rules_router
from app.views.attention import router as attention_router
from app.views.audit_logs import router as audit_logs_router
from app.views.backup import router as backup_router
from app.views.box import router as box_router  # Box sign-in
from app.views.branding import router as branding_router
from app.views.calendar_feed import router as calendar_feed_router  # Calendar subscription (#1526)
from app.views.context_profile import router as context_profile_router  # Context profile (#1579)
from app.views.db_wizard import router as db_wizard_router
from app.views.demo import router as demo_router  # Public demo (#1534)
from app.views.devices import router as devices_router  # Mobile devices dashboard
from app.views.dropbox import router as dropbox_router
from app.views.emergency_folder import public_router as emergency_access_router  # Trusted people (#1543)
from app.views.emergency_folder import router as emergency_folder_router
from app.views.filemanager import router as filemanager_router
from app.views.financial_accounts import router as financial_accounts_router  # Accounts list (#1629)

# Import all the view routers
from app.views.general import router as general_router
from app.views.google_drive import router as google_drive_router
from app.views.guided_setup import router as guided_setup_router  # Guided setup (#1607)
from app.views.guides import router as guides_router  # Contract terms, first tax return (#2147)
from app.views.help import router as help_router  # Built-in help / How-To docs
from app.views.imap_accounts import router as imap_accounts_router
from app.views.integrations import router as integrations_router  # Unified integrations dashboard
from app.views.invite import router as invite_router  # Tribe invitation page (#1594)
from app.views.letters import router as letters_router  # Printed letters
from app.views.license_routes import router as license_router  # Add the license router
from app.views.living import router as living_router  # New price, utility statement, receipts, papers (#2147)
from app.views.login_steps import router as login_steps_router  # Second step and passkey sign-in (#1710)
from app.views.matters import router as matters_router  # Matters (#1937)
from app.views.mcp_connect import router as mcp_connect_router  # Assistants over MCP (#1560)
from app.views.merge_review import router as merge_review_router  # Merge proposals of single-page scans
from app.views.missing_documents import router as missing_documents_router  # What did not arrive (#1948)
from app.views.next_components import router as next_components_router  # Parts of the new interface (#1750)
from app.views.notifications import router as notifications_router
from app.views.onboarding import router as onboarding_router
from app.views.onedrive import router as onedrive_router
from app.views.paperless_import import router as paperless_import_router
from app.views.pipelines import router as pipelines_router  # Processing pipelines
from app.views.plans import router as plans_router  # Admin Plan Designer
from app.views.privacy_rules import router as privacy_rules_router
from app.views.profile import router as profile_router  # User self-service profile
from app.views.projects import router as projects_router  # Projects (#1564)
from app.views.qr_login import router as qr_login_router  # QR code mobile login
from app.views.queue import router as queue_router
from app.views.referrals import router as referrals_router  # Recommend DocuElevate
from app.views.reply_drafts import router as reply_drafts_router  # Own letters (#1943)
from app.views.scanner_setup import router as scanner_setup_router  # Scanner setup guide
from app.views.scheduled_jobs import router as scheduled_jobs_router  # Scheduled batch jobs
from app.views.search import router as search_router
from app.views.send_documents import router as send_documents_router  # Mail and links of a document
from app.views.settings import router as settings_router
from app.views.setup_hub import router as setup_hub_router  # Setup hub for every user
from app.views.share import router as share_router
from app.views.shared_links import router as shared_links_router
from app.views.split_review import router as split_review_router  # Split proposals of stack scans
from app.views.status import router as status_router
from app.views.subscriptions import router as subscriptions_router  # Pricing + subscription pages
from app.views.system_reset import router as system_reset_router  # System reset / factory reset
from app.views.tax_folder import router as tax_folder_router  # Tax folder (#1530)
from app.views.topic_folders import router as topic_folders_router  # Own topic folders (#1609)
from app.views.trash import router as trash_router
from app.views.tribe_manage import router as tribe_manage_router
from app.views.tribes import router as tribes_router
from app.views.upcoming import router as upcoming_router  # What is coming up (#1524)
from app.views.webhooks import router as webhooks_router
from app.views.wizard import router as wizard_router

# Create a main router that includes all the view routers
router = APIRouter()
router.include_router(wizard_router)  # Wizard first (for /setup)
router.include_router(split_review_router)  # /files/splits, before any /files/{file_id} route
router.include_router(merge_review_router)  # /files/merges, before any /files/{file_id} route
router.include_router(db_wizard_router)  # Database wizard
router.include_router(admin_router)  # Admin area landing page
router.include_router(admin_users_router)  # Admin user management
router.include_router(admin_tribes_router)  # Admin shared Tribes
router.include_router(branding_router)  # Own look of the instance and of Tribes (#1442)
router.include_router(tribe_manage_router)  # Management page for Tribe admins
router.include_router(matters_router)  # /matters and /matters/<id> (#1937)
router.include_router(mcp_connect_router)  # /oauth/consent and /account/assistants (#1560)
router.include_router(api_tokens_router)  # API token management
router.include_router(shared_links_router)  # Shared links management
router.include_router(share_router)  # Public share landing pages (no auth)
router.include_router(backup_router)  # Backup dashboard
router.include_router(general_router)
router.include_router(attention_router)
router.include_router(answer_link_router)  # Answer one question from a link, without sign-in (#1586)
router.include_router(status_router)
router.include_router(onedrive_router)
router.include_router(box_router)
router.include_router(dropbox_router)
router.include_router(google_drive_router)
router.include_router(license_router)  # Include the license router
router.include_router(settings_router)
router.include_router(filemanager_router)
router.include_router(search_router)
router.include_router(ask_archive_router)
router.include_router(queue_router)
router.include_router(subscriptions_router)  # Pricing + subscription pages
router.include_router(plans_router)  # Admin Plan Designer
router.include_router(onboarding_router)  # User onboarding wizard
router.include_router(pipelines_router)  # Processing pipelines
router.include_router(profile_router)  # User self-service profile settings
router.include_router(privacy_rules_router)  # Owner-controlled document privacy rules
router.include_router(tribes_router)  # Tenant-safe family/team spaces
router.include_router(qr_login_router)  # QR code mobile login page
router.include_router(imap_accounts_router)  # Per-user IMAP ingestion accounts
router.include_router(app_login_router)  # App sign-in with a mailed code (#1595)
router.include_router(invite_router)  # Tribe invitation page (#1594)
router.include_router(trash_router)  # Trash for deleted documents (#1706)
router.include_router(paperless_import_router)  # Paperless-ngx archive import (#1708)
router.include_router(integrations_router)  # Unified integrations dashboard
router.include_router(notifications_router)  # User notification dashboard
router.include_router(scheduled_jobs_router)  # Admin scheduled batch jobs
router.include_router(audit_logs_router)  # Comprehensive audit log viewer
router.include_router(webhooks_router)  # Outbound webhook management dashboard
router.include_router(scanner_setup_router)  # Scanner setup guide (/setup/scanner)
router.include_router(calendar_feed_router)  # /calendar/<token>.ics and /account/calendar
router.include_router(emergency_folder_router)  # /account/emergency-folder (#1543)
router.include_router(emergency_access_router)  # /emergency/<token>
router.include_router(topic_folders_router)  # /account/topic-folders (#1609)
router.include_router(assignment_rules_router)  # /account/rules
router.include_router(context_profile_router)  # /account/context (#1579)
router.include_router(projects_router)  # /projects (#1564)
router.include_router(financial_accounts_router)  # /account/financial-accounts (#1629)
router.include_router(referrals_router)  # /account/recommend and /r/<code>
router.include_router(reply_drafts_router)  # /reply-drafts and /files/<id>/reply
router.include_router(send_documents_router)  # /files/<id>/send
router.include_router(letters_router)  # /account/letters and /files/<id>/letter
router.include_router(demo_router)  # /demo (404 unless DEMO_MODE)
router.include_router(guides_router)  # /contracts/new, /tax/first; before /tax/{year}
router.include_router(living_router)
router.include_router(tax_folder_router)  # /tax and /tax-export/<token>
router.include_router(missing_documents_router)  # What is missing (/missing)
router.include_router(upcoming_router)  # What is coming up (/upcoming)
router.include_router(guided_setup_router)  # Guided setup (/setup/guided)
router.include_router(setup_hub_router)  # Setup hub (/setup/overview)
router.include_router(help_router)  # Built-in help / How-To docs
router.include_router(login_steps_router)  # Second step and passkey sign-in (#1710)
router.include_router(devices_router)  # Mobile devices dashboard
router.include_router(account_logins_router)  # /account/logins
router.include_router(account_router)  # Account area entry and redirects from former addresses
router.include_router(next_components_router)  # Overview of the new interface's components
router.include_router(system_reset_router)  # System reset / factory reset
