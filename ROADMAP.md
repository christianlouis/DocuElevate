# DocuElevate Roadmap

**Last Updated:** 2026-12-19
**Version:** 3.2

## Vision

DocuElevate aims to be the premier open-source intelligent document processing platform, providing seamless integration with cloud storage providers, advanced AI-powered metadata extraction, and enterprise-grade security and scalability.

## How to Read This Roadmap

DocuElevate ships frequently (automated semantic versioning), so this roadmap is organized around **milestone outcomes** and **themes**, not exact build numbers.

- **P0** = required for the milestone to feel “done”
- **P1** = strongly desired; may slip if needed
- **P2** = nice-to-have / opportunistic

For the detailed milestone breakdown and target dates, see [MILESTONES.md](MILESTONES.md).

## Current Focus and Delivery Order

Last brought in line with GitHub on 2026-12-19 (evening). DocuElevate has one job: take in
scans and mail, run OCR and AI metadata extraction, and deliver the result to
the configured destinations. To the outside it is **Familienpost**: your mail,
read, split and filed, where your files already are. Everything stays open
source (Apache-2.0); the hosted offer sells operation, not locked features.

Work follows the GitHub milestones below. `[x]` is done and merged, `[ ]` is
open. Merged does not mean rolled out: production needs a separate approval.

Next, in this order (set on 2026-12-19): the small items #1553, #1566, #1567
and #1568; then the next module, one container (#1539) and local AI (#1541);
then e-invoices (#1559), the own mail address (#1557), the MCP server (#1560)
and the rest of tax during the year (#1563); projects, AI key per person and
protection levels (#1564, #1555, #1565) after Christian's review.

### 1. Kernjob — make the core job reliable (nearly done)

- [x] Processing status separate from delivery status (#1345)
- [x] Destination health: pause, notify once, redeliver (#1346, #1190)
- [x] Bulk redelivery without reprocessing (#1347)
- [x] Free-space guard for every intake path (#1348)
- [x] Unreadable PDFs: one repair attempt, clear end state (#1349)
- [x] Size-aware Paperless upload timeout (#1350)
- [x] Preprod credentials rotated (#1162), Stripe webhook fails closed (#1351),
      rate limiting and SSRF checks (#1352)
- [x] Backups verified by restoring them (#1191)
- [x] Retired `gpt-4o-mini` removed as code default (#1511)
- [x] Gateway fallbacks for the metadata and level aliases, before the
      `gpt-4o-mini` shutdown on 2027-01-14 (#1545)
- [ ] Finish the junk clean-up: delete quarantine and clean-up folders on
      Nextcloud, SFTP and S3 (#1553, approved)
- [ ] Remove Evernote as a destination (#1566)
- [ ] Count documents per year and the rest of the wrong October 2023 dates
      (#1568)
- [ ] Full restore drill with a runbook (#1513)
- [ ] Manual approval for production syncs (#1201)
- [ ] Extraction evaluation: harness is built, a golden set of real documents
      is missing (#880)
- [ ] Smaller items: watch-folder connection tests (#1045), fresh Docker
      install (#1134), Uptime Kuma acceptance (#1195), review follow-ups
      (#1050, #1063, #1072, #1091)

### 2. Trennung — scans first, then people

- [x] Split stack scans by content, on ingest and for the backlog (#1355,
      built; switched on step by step)
- [x] QR separator sheets (#1484), sheets per person and for the whole Tribe
      (#1487), Tribe inbox, routing learned from customer and contract numbers
- [x] Recipient profiles and carve-out dry run, first step (#1143, #1145)
- [ ] Acceptance test on the real scanner (#1510)
- [ ] Detect missing pages, sort out superseded rescans (#1399)
- [ ] Merge single-page scans of one document (#1394)
- [ ] Review queue and copy-only export per person (#1145), owner-controlled
      privacy in the Tribe (#1147), per-person routing of shared intake (#1144).
      Parent issue: #1142.
- [ ] Projects as a third axis next to person and domain, learned from
      identifiers, embeddings and examples; extra project destinations only as
      copies (#1564)
- [ ] AI key per person: only Christian's own documents use the key with
      training opt-in (#1555, waiting for review)
- [ ] Protection levels A–E and data classes (#1565, concept under review)

### 3. Mobile — the app shows what needs you

- [x] Work lists as JSON (#1493), "Needs you" tab (#1494)
- [x] Actions on failed and undelivered documents (#1495), review and metadata
      correction (#1496), push when a document needs the user (#1497), links
      to the web for setup and Tribe (#1499)
- [ ] Crash reporting (#1498), a phone folder as a source (#1520)
- [ ] Renew the iOS certificate before 2027-03-14 (#1512)
- Android: not for now (#1500). Setup, Tribe management and the admin area
  stay on the web. Epic: #1492.

### 4. Nach dem Ablegen — use after filing

The largest functional gap to archive apps: a filed letter is forgotten.

- [x] Document facts: due dates, deadlines, amounts, contract terms (#1523)
- [x] "Coming up" list (#1524), reminders (#1525), calendar feed (#1526)
- [x] Tax relevance (#1529) and the tax folder per year and person with export
      (#1530)
- [ ] E-invoices: read ZUGFeRD, Factur-X and XRechnung (also plain XML) before
      OCR and AI, so amounts and due dates are exact (#1559)
- [ ] MCP server for agents and second brains: extend the existing
      `app/mcp_server.py`, action notes and condensed notes (#1560, takes over
      #1082)
- [ ] Tax during the year: report missing receipts against bank transactions
      through MCP (#1563)
- [ ] Payment QR code (#1527), backfill for filed documents (#1528), contracts
      and fixed costs (#1531). Epic: #1522.

### 5. Einstieg — the first filed letter in ten minutes

- [x] Scanner setup guide with a test scan (#1533)
- [ ] Own mail address without a mail server: inbound webhooks from mail
      providers, allowed senders, unknown senders wait for review (#1557)
- [ ] Public demo with synthetic letters (#1534)
- [ ] One measured quality figure on an open test set (#1535)
- [ ] Mailbox receipts from Gmail and Outlook with one click (#1536)
- [ ] Front page and README in the Familienpost story (#1537). Epic: #1532.

### 6. Selbstbetrieb — the open version made easy

DocuElevate is the inbox in front of an archive such as Paperless-ngx, not a
rival archive.

- [ ] One-container image (#1539)
- [ ] Paperless-ngx companion: preset and guide (#1540)
- [ ] Local AI tested and documented (#1541)
- [ ] Self-hosting page (#1542). Epic: #1538.

### 7. Oberfläche — slim UI and admin area (mostly done)

- [x] Main navigation, account area, admin overview, start page, documents
      page, shared components, German copy, themes
- [ ] Remaining admin pages under `/admin` (#1406), account detail page
      (#1407), setup area (#1412), grouped settings (#1415), white-label
      branding (#1442). Epic: #1416.
- [ ] Menu item "Quellen und Ziele", duplicates per person, compliance page
      removed (#1567)

### 8. SaaS — start in the Tribe model

The Tribe is the tenant and the unit that pays: Solo, Familie, Family &
Friends, 30-day trial, no free plan, one instance.

- [x] Plan catalogue per Tribe in EUR (#1502)
- [x] Tribe isolation proven over every route (#1505)
- [x] Tribe AI settings and keys, Tribe management page (#1431, built)
- [ ] Subscription on the Tribe (#1503), trial (#1504), usage and cost per
      Tribe (#1506), self-serve start (#1507), Stripe go-live (#1508), legal
      pages (#1509), launch readiness (#1298). Tribe tenancy (#1146) and
      onboarding (#1151) belong here. Epic: #1501.
- The older enterprise issues (#866, #199, #200, #882–#884, #1297) stay
  parked. #894 went into #1558.

### Done: Arbeitslisten

Start page tiles lead to work lists where things can be done: failed, delivery
and review lists, metadata editing, PDF passwords, scan clean-up, AI quality
levels by click (epic #1453). Milestone closed on 2026-12-19.

### Später — parked

Search ranking and Chat with Library (#871, #478), knowledge and corpus
follow-ups, emergency folder (#1543), letter mail partner (#1544),
single-host-loss resilience (#902), a configurable outgoing webhook destination
(#1558). Local AI is covered by #1541 (#479 closed).

### Definition of done for the core job

1. Every document ends in exactly one of three states: delivered everywhere,
   waiting for destination X with a reason, or needing a person with a reason.
2. A backlog of 10,000 documents drains without manual intervention.
3. A 24-hour destination outage loses nothing and duplicates nothing.
4. Metadata quality is measured on the golden set and re-measured on every
   prompt or model change.
5. Restore from backup is tested (#1062, #1102, full drill #1513).

### Frozen areas

Comments and annotations, GraphQL, compliance templates and knowledge search
receive security fixes only. The mobile app and the browser extension are no
longer frozen: the app has its own milestone (Mobile), the extension is kept
store-ready. No new native destinations are added; there are enough. The exceptions decided
on 2026-12-19 are the inbound mail webhook (#1557), e-invoices (#1559) and one
generic outgoing webhook destination (#1558, parked). The DearConcierge
integration stays a later goal: the REST API with API tokens, webhooks and the
MCP server with its retrieval contract (#1560, takes over #1082) are the only
interface, with no DearConcierge-specific code paths.

GitHub issues and milestones are the source of truth for executable scope. This
document explains sequencing and product intent; it should not duplicate a sprint
backlog.

Production promotion is not implied by a merge or Preprod acceptance. The
production deployment needs a separate manual approval.

## User-specific sources, profiles, and destinations

This is the next document-integration acceptance track. It is deliberately about
document sources, owner profiles, classification, and sinks; SaaS packaging and
broader Tribe product work are separate planning tracks and are not acceptance
criteria here. The implementation evidence below is from the current integration
line ([PR #1294](https://github.com/christianlouis/DocuElevate/pull/1294)), not a claim that production has accepted the journey.

### Delivery order

1. **P0 — Prove the actual owner-to-sink journey and make it safe to roll back.**
   Run a disposable end-to-end test with generic PersonA, PersonB, and PersonC
   accounts. Each person must be able to configure a source/profile and at least
   one personal destination; a processed document must reach only the owner's
   configured active destinations. Missing or failed owner-destination lookup must
   fail closed (no global destination fallback), be observable, retryable where
   safe, and be reversible by disabling the integration or rolling back the
   release. The existing code already queries active owner-matched destinations
   and dispatches one task per integration (`app/tasks/send_to_all.py`), decrypts
   credentials at execution time (`app/tasks/upload_to_user_integration.py`), and
   has focused fallback tests (`tests/test_user_destination_routing.py`); these
   are foundations, not live E2E evidence.
2. **P1 — Classification to user pipeline and ownership.**
   Add explainable classification from source/document metadata to an owner,
   profile, and permitted pipeline. Record who owns the rule, who may change it,
   the proposed result, the final correction, and the destination decision. A
   correction must not broaden access or silently route to an operator/global
   sink.
3. **P2 — Shared intake rules with explicit scope.**
   Support rules by person, topic, and object (for example, a household or
   employer), with one document able to fan out to multiple explicitly authorized
   targets. Cover a joint document, an optional explicitly configured
   Tribe-owner copy, object-specific destinations (Example Street10/12), and a
   topic destination (tax-review folder). Shared copies require an explicit rule;
   they are never inferred from a global default.
4. **P3 — Click-login OAuth setup.**
   Simplify setup so a user can click a provider login without creating a separate
   provider app/key for every person, while keeping provider consent, state,
   redirect-URI, scope, revocation, and ownership boundaries explicit. This is
   future work; the current provider app requirements remain in the matrix below.

### Current configuration and OAuth boundary (implementation evidence)

| Provider/handler | Personal configuration today | Mandatory central dependency today | Acceptance status |
|---|---|---|---|
| Google Drive | Owner-scoped integration stores OAuth refresh credentials; the destination handler also accepts owner-scoped `credentials_json` for a service account. | The current personal OAuth start/callback uses operator `google_drive_client_id` and `google_drive_client_secret`; those central OAuth settings are not mandatory when the owner explicitly supplies service-account credentials. | Personal sink implemented; no-admin/app-key-free OAuth setup is **not** accepted. |
| OneDrive | Owner-scoped integration stores refresh token and can store client ID/secret and tenant/folder config. | A client ID/secret and tenant are still required; the flow may reuse operator settings or accept per-integration values. | Personal sink implemented; click-login simplification is future P3. |
| Dropbox | Owner-scoped integration stores refresh token/app key/app secret and folder; an explicitly enabled global app-key/secret may be reused for setup. | Provider app registration is still required (central reuse is optional/configured, not a global destination fallback). | Personal sink implemented; live provider E2E remains open. |
| Evernote | Owner-scoped integration uses only its encrypted auth token and notebook/configuration (`app/tasks/upload_to_evernote.py`). | No global destination credential is used by the personal helper. | Personal sink implemented; live account E2E remains open. |
| Notion | Owner-scoped token and page/database configuration are passed to the personal handler. | No provider OAuth app is required by the current token-based handler. | Personal sink implemented; live account E2E remains open. |
| Email and SFTP | Personal handler reads SMTP/SFTP connection fields and secrets from the owner integration. SFTP host-key trust can additionally use system host keys or operator `sftp_known_hosts_file` (`app/tasks/upload_to_user_integration.py`). | Email endpoint/credentials must be supplied per integration. SFTP still requires host-key trust (system/central known-hosts or an explicitly configured per-integration known-hosts file); this is not a destination fallback. | Personal handlers implemented; live delivery E2E remains open. |
| WebDAV/Nextcloud, S3, FTP, Paperless, rclone, SharePoint, iCloud, vector | Generic owner integration model/dispatcher has handlers and encrypted config shapes (`app/models.py`, `app/tasks/upload_to_user_integration.py`). | Provider endpoint and credentials remain configuration requirements; coverage is not equivalent to accepted live E2E. | Track individually in P0 E2E; do not infer completion from handler presence. |

Global/admin settings remain valid for legacy single-user or explicitly global
destinations. They are not an implicit fallback for an owned document once strict
owner routing is enabled. Personal source and sink credentials must remain scoped
to the owning integration, encrypted at rest, absent from task payloads/logs, and
revocable. This matrix intentionally names only repository paths and generic
fixtures; it contains no real people, addresses, or provider accounts.

### Operator runtime prerequisites versus personal settings

The following is the current deployment boundary, not a proposal to make every
setting user-editable. Values marked **required** are operator/runtime inputs for
the application to boot or process documents; **optional** means the related
feature stays disabled or uses its documented local default. None of these
operator values may become an implicit destination for an owner-scoped document.

| Area | Current operator/runtime setting | Current status and source |
|---|---|---|
| Database | `DATABASE_URL` / `database_url` | **Required** (`app/config.py:14`); persistence and owner routing depend on it. |
| Queue/cache | `REDIS_URL` / `redis_url` (Celery URLs may override it) | **Required** for the deployed worker/lock topology; defaults to the Compose Redis service (`app/config.py:15-33`). |
| Work files | `WORKDIR` / `workdir` | **Required runtime location**, with `/workdir` default (`app/config.py:116`); it is not a personal destination. |
| Encryption and auth | `SESSION_SECRET` / `session_secret`; `AUTH_ENABLED`, admin credentials as applicable | **Required** when authentication is enabled; the secret is also the current encryption-key basis and must be rotated using the documented previous-secret path (`app/config.py:322-334,1819-1822`). |
| Application URL | `PUBLIC_BASE_URL` / `public_base_url` (and `external_hostname`) | **Optional locally**, but required for reliable OAuth redirect URLs behind a proxy (`app/config.py:277-286`). |
| AI/processing | `AI_PROVIDER` plus the selected provider endpoint/key (for example `OPENAI_BASE_URL` + `OPENAI_API_KEY`, or Azure/Mistral/Gemini equivalents) | AI-backed extraction/merge is **required for those enabled processing paths**; local Tesseract OCR is the default, so a paid OCR key is not universally required (`app/config.py:52-60,230-245,267-276`). |
| Conversion | `GOTENBERG_URL` / `gotenberg_url` | **Optional by deployment/format**; the current default is the Compose service (`app/config.py:230-234`). A conversion-dependent acceptance case must provision it and record the result. |
| Search index | `MEILISEARCH_URL`, optional `MEILISEARCH_API_KEY`, `MEILISEARCH_INDEX_NAME`, `ENABLE_SEARCH` | **Optional feature** with local defaults; search/index availability is not a prerequisite for owner-to-sink delivery (`app/config.py:884-891`). |
| System notifications | Shared `EMAIL_*` SMTP settings and notification URLs | **Optional operator notification channel** for password/verification/system messages; it is separate from a user's document-delivery SMTP (`app/config.py:804-811,1125-1149`). |
| Personal EMAIL destination | Owner `UserIntegration` config/credentials: SMTP host/port/TLS, sender, recipient, username/password | **Per-user**, encrypted and owner-bound; it must not read the shared system SMTP values (`app/tasks/upload_to_user_integration.py:565-622`, `tests/test_upload_handlers.py`). |
| Personal IMAP source | Owner `UserImapAccount`/IMAP integration host, port, username, password, TLS/delete/profile settings | **Per-user**, encrypted and owner-bound. The current source handler is generic password-based IMAP plus optional legacy system slots; OAuth support is not claimed here (`app/tasks/imap_tasks.py:159-213`, `app/views/imap_accounts.py:46-105`). |

Provider OAuth has two distinct parts: a centrally registered application
(client ID/secret, redirect URI and scopes) and each person's consented token plus
target/folder. P3 can centralize the first part so a person need not register an
app/key, but it cannot remove the second part or ownership checks. Current GDrive
also supports the explicit owner-scoped service-account `credentials_json` path;
therefore “central OAuth app required” must not be generalized to every GDrive
configuration. Current SFTP host-key verification similarly may depend on central
known-hosts trust, even though endpoint credentials remain personal.

## Preprod Pilot: DearConcierge Knowledge Bridge

The first agent-facing document retrieval pilot is deliberately isolated in the
new DocuElevate preprod line. Production remains pinned to the Evergreen legacy
release. Delivery is split into independently reversible slices:

1. **P0 — Authenticated document intake**
   - Accept a multipart document plus source metadata through a dedicated intake endpoint.
   - Reuse DocuElevate API Bearer tokens and OAuth sessions; optionally accept a
     separately configured shared intake secret for machine-to-machine migration.
   - Write to the existing work directory and enqueue the normal processing pipeline.
   - Make an idempotency key mandatory for automated senders so retries cannot create duplicates.
2. **P0 — Legacy document bridge**
   - Add an optional outbound destination that sends the completed document bytes and
     provenance metadata to the preprod intake endpoint.
   - Keep the bridge disabled by default and isolated from processing success: delivery
     failures are retryable and observable but never invalidate the legacy document.
   - Retrofit only this bounded sender into Evergreen after it passes preprod contract tests.
3. **P0 — Dropbox collection import**
   - Import an existing Dropbox tree recursively without deleting source files.
   - Persist a cursor/checkpoint and Dropbox revision per source object so the import is
     resumable and re-runs only changed content.
   - Route every downloaded file through the same authenticated intake/processing contract.
4. **P0 — Chunk-level vector index**
   - Split complete OCR text into overlapping token-aware chunks and store source-backed
     payloads in a private Qdrant collection.
   - Keep the existing whole-document embedding for duplicate detection; vector export is
     optional and idempotent.
   - Provide explicit backfill and health/status operations for the existing corpus.
5. **P0 — Complete lexical corpus index**
   - Reconcile every processed, non-duplicate document into Meilisearch without a
     fixed corpus-size ceiling.
   - Use bounded, resumable bulk updates on a dedicated worker and expose the
     remaining gap so exhaustive answers cannot silently claim incomplete coverage.
6. **P0 — DearConcierge retrieval contract**
   - Expose authenticated semantic search and cited full-text retrieval with DocuElevate's
     existing owner/share checks applied to every result.
   - Support OAuth browser sessions and personal Bearer tokens first; add an MCP adapter as
     a thin client over the same API rather than duplicating authorization logic.
7. **P0 — Preprod acceptance and promotion gate**
   - Prove retry/idempotency, owner isolation, Dropbox resume, vector backfill, citation
     retrieval, and end-to-end DearConcierge queries in preprod.
   - Do not change the production image or enable the Evergreen sender without a separate,
     explicit production approval.

The detailed contract, security boundaries, rollout order, and acceptance evidence are
maintained in [docs/DearConciergeKnowledgeBridge.md](docs/DearConciergeKnowledgeBridge.md).

## Release Naming

Selected delivery tracks carry codenames to mark key project moments. A planning
track is not automatically a release codename: runtime names appear only when the
actual semantic version matches an entry in `release_names.json`. Clarity,
Conductor, and Signal are currently planning-track names because their former
`0.6.x`–`0.8.x` version numbers have already shipped. For details, see
[docs/ReleaseNaming.md](docs/ReleaseNaming.md).

| Delivery Track | Codename        | Theme |
|----------|------------------|-------|
| Planning | **Clarity**      | Search, discovery, and modern UX |
| Planning | **Conductor**    | Workflows, orchestration, and integrations |
| Planning | **Signal**       | AI quality, multilingual, and “Chat with Library” foundations |
| v1.0.0   | **Summit**       | Enterprise readiness (multi-tenancy, RBAC, scaling) |
| v2.0.0   | **Horizon**      | Platform expansion and ecosystem maturity |
| v2.1.0+  | **Sentinel**     | Governance, compliance, and policy-driven automation |
| v3.0.0   | **Constellation**| Integration hub, agents, and interoperability |

## Current Product Capabilities (Today)

### Core Features ✅
- Multi-channel ingestion (web upload, IMAP email, watched folders, mobile, CLI, API)
- Multi-engine OCR + AI extraction with configurable providers
- Customizable processing pipelines and routing rules
- Full-text search and document discovery
- Multi-destination distribution (cloud providers, DMS, protocols, email)
- Admin UI for configuration (database-backed settings, encryption, setup wizard)
- [x] Tenant/Tribe document boundary foundation with canonical per-file `is_private` enforcement
- [x] Per-user onboarding creates an isolated personal Tribe and can create an initial shared Family/Team Tribe
- [ ] Tribe membership, invitations, delegated routing administration, and explicit shared-intake UI (#1146)
- Production hardening building blocks (CI/CD, security docs, deployment guides)

### Hosted SaaS Product Track

DocuElevate can become a hosted Personal/Team service on top of the existing
processing pipeline and personal-integration model. The hosted offer is a
provider-operated service, not a rebranding of the self-hosted deployment.

- **Umbrella:** [#1297](https://github.com/christianlouis/DocuElevate/issues/1297) defines the hosted service contract, measurable entitlements, usage records, release channels, SLOs, support boundaries, and launch evidence.
- **Launch gate:** do not market hosted multi-customer isolation until [#199](https://github.com/christianlouis/DocuElevate/issues/199), [#1134](https://github.com/christianlouis/DocuElevate/issues/1134), [#1151](https://github.com/christianlouis/DocuElevate/issues/1151), and the tenant/Tribe privacy work ([#1142](https://github.com/christianlouis/DocuElevate/issues/1142), [#1146](https://github.com/christianlouis/DocuElevate/issues/1146), [#1147](https://github.com/christianlouis/DocuElevate/issues/1147)) are accepted with browser/API/worker evidence.
- **Connector gate:** [#1040](https://github.com/christianlouis/DocuElevate/issues/1040) provides the common OAuth folder-picker and reconnect contract; user grants remain encrypted and user/Tribe scoped.
- **Commercial gate:** [#884](https://github.com/christianlouis/DocuElevate/issues/884) provides tenant-scoped quotas and usage/billing hooks. Stripe UI alone is not the hosted entitlement contract.
- **Trust gate:** [#1560](https://github.com/christianlouis/DocuElevate/issues/1560) (retrieval contract, formerly #1082) and [#882](https://github.com/christianlouis/DocuElevate/issues/882) cover the retrieval and audit contracts required for a supportable service; [#883](https://github.com/christianlouis/DocuElevate/issues/883) remains the enterprise SSO path.
- **Product boundary:** hosted Personal/Team packaging is the first commercial slice. Enterprise SSO, durable eventing ([#1558](https://github.com/christianlouis/DocuElevate/issues/1558), formerly #894), SCIM, compliance evidence, and multi-region operations remain later gates and must not be implied by the first launch.
- **Release alignment:** the current `v0.191.x` line remains the incremental product release line. The hosted SaaS MVP is tracked under GitHub milestone `v1.0.0 - Enterprise Edition`; [#1298](https://github.com/christianlouis/DocuElevate/issues/1298) owns the release-readiness checklist. No SaaS launch release is cut until the umbrella acceptance criteria and launch gates have evidence. Once accepted, publish the hosted offer as a separately named GitHub release with its own notes and support boundary.

The detailed product boundary, package proposal, and acceptance criteria live in
[`docs/SaaSProductProposal.md`](docs/SaaSProductProposal.md). This track
organizes existing implementation issues; it does not duplicate their scope.

## Feature Landscape (Themes)

### 1) Search & Discovery
- **P0:** hybrid search (keyword + semantic), fast faceted filtering, saved searches
- **P1:** “explain results” (why a document matched), query suggestions, pinned results
- **P2:** entity search (people/companies/amounts/dates) and graph-style exploration

### 2) AI Quality & Trust
- **P0:** confidence scoring, human review/edit loop, extraction evaluation harness
- **P1:** per-document-type schemas/templates, active learning (feedback improves extraction)
- **P2:** multi-model routing (choose model by cost/latency/accuracy per step)

### 3) Workflow Automation & Orchestration
- **P0:** first-class workflow model (steps, state, retries), workflow-aware UI status
- **P1:** visual workflow builder, scheduling, webhooks, and event-driven triggers
- **P2:** agentic workflows (“autopilot” suggestions with approval gates)

### 4) Integrations & Ecosystem (Including MCP)
- **P0:** stable webhooks + outbound actions (Slack/Teams, email, DMS), bi-directional sync where supported
- **P1:** “Integration Hub” (Zapier/Make/n8n style), connector templates, secrets handling patterns
- **P2:** **MCP**: ship a DocuElevate MCP server (search, retrieve, summarize, route) + allow MCP tools as pipeline steps

### 5) Governance, Compliance, and Security
- **P0:** audit trails, tamper-evident logs, API key lifecycle/rotation, admin activity feed
- **P1:** retention policies, legal hold, PII detection + redaction, data residency controls
- **P2:** compliance packs (SOC2/GDPR/HIPAA), BYOK/KMS integration paths

### 6) Enterprise & Scale
- **P0:** multi-tenancy, RBAC, horizontal scaling reference architecture
- **P1:** SCIM provisioning, SAML/Okta/Azure AD hardening, quotas/billing at org level
- **P2:** multi-region deployment patterns and disaster recovery playbooks

## Release Plan

The former planning tracks Clarity, Conductor and Signal and the anchors
v1.0.0 Summit and v3.0.0 Constellation were retired as GitHub milestones on
2026-11-29. Their open issues moved to the milestones `Kernjob`, `Trennung`,
`SaaS` and `Später` described under "Current Focus and Delivery Order". The
theme sections above remain as a description of the product landscape, not as a
delivery commitment. The codenames in the table under "Release Naming" stay
reserved for the matching semantic versions.

## Research Bets (Optional / Experimental)

These are longer-horizon bets that should only be productized if they prove real user value.

- Knowledge graph over extracted entities (contracts ↔ vendors ↔ invoices)
- Auto-generated “case files” (collections) from intent (“tax 2025”, “project alpha”)
- Privacy-preserving learning (federated patterns) to improve extraction quality
- Document provenance (signing, attestations) and tamper detection

## Community & Ecosystem

### Developer Experience
- [ ] Plugin system for custom processors
- [ ] Marketplace for extensions
- [ ] SDK for multiple languages (Python, JavaScript, Go)
- [ ] Template library for common workflows
- [ ] Video tutorials and courses

### Documentation
- [x] User guide
- [x] API documentation
- [x] Deployment guide
- [ ] Architecture deep-dive
- [ ] Contributing guide enhancements
- [ ] Video walkthroughs
- [ ] Internationalization (i18n) of docs

### Community Building
- [ ] Regular community calls
- [ ] Bug bounty program
- [ ] Ambassador program
- [ ] Annual conference/meetup
- [ ] Certification program

## Technology Debt

### Refactoring Needed
- [x] Migrate from PyPDF2 to pypdf (modern fork) - ✅ Completed 2026-02-12
- [ ] Standardize error handling across modules
- [ ] Consolidate configuration management
- [ ] Optimize database queries
- [ ] Reduce code duplication in storage providers

### Performance Optimization
- [ ] Profile and optimize hot paths
- [ ] Implement lazy loading for UI
- [ ] Add CDN for static assets
- [ ] Optimize Docker image size
- [ ] Database indexing strategy

## Deprecation Notice

### Planned Deprecations
- None currently planned

### Migration Guides
- Will be provided for any breaking changes

## How to Contribute

See [CONTRIBUTING.md](CONTRIBUTING.md) for detailed guidelines. Roadmap items are open for discussion and contributions!

### Priority Labels
- 🔴 Critical - Security, data loss, or major bugs
- 🟠 High - Important features or significant improvements
- 🟡 Medium - Nice-to-have features or minor improvements
- 🟢 Low - Future considerations or research items

## Feedback & Requests

- **GitHub Issues:** Feature requests and bug reports
- **GitHub Discussions:** General questions and ideas
- **Email:** [Maintainer contact from repository]

---

*This roadmap is a living document and may change based on community feedback, technical constraints, and strategic priorities.*
