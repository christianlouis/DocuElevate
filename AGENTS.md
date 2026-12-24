# AGENTS.md — DocuElevate

Shared instructions for every coding agent: Claude Code, GitHub Copilot, Jules, Codex and others.
Keep this file short and accurate. Put tool-specific notes in `CLAUDE.md` or `.github/copilot-instructions.md`, and put long explanations in `docs/`.

## What this is

DocuElevate takes in documents (web upload, API, IMAP, watch folders, bulk upload, browser extension, mobile app). It runs OCR and AI metadata extraction and delivers the results to storage providers. It supports multiple users, organized into tenants and Tribes.

- **Backend:** FastAPI (`app/main.py`), SQLAlchemy and Alembic, Celery with Redis (several queues), Strawberry GraphQL (`/graphql`), an MCP server (`app/mcp_server.py`), and a Click CLI (`docuelevate`, defined in `app/cli.py`)
- **AI and OCR:** LiteLLM provider abstraction (`app/utils/ai_provider.py`), Azure Document Intelligence, Tesseract, Gotenberg for conversion
- **Search:** Meilisearch for text search, Qdrant for vectors
- **Auth:** local users (bcrypt), OAuth/OIDC (Authentik and similar), social logins, API tokens (`de_…` Bearer), QR login for mobile
- **Frontend:** Jinja2 templates in `frontend/templates`, Tailwind, vanilla JS in `frontend/static/js`
- **Other clients:** `mobile/` (React Native), `browser-extension/`
- **Runtime:** Docker image `python:3.13.18-slim`. CI tests on 3.11, so write code that runs on both.

## Layout

| Path | What lives there |
|---|---|
| `app/api/` | REST routers, one per feature, mounted under `/api` by `app/api/__init__.py` |
| `app/views/` | HTML routes that render Jinja2 templates. Admin pages extend `admin/_layout.html` and are listed once in `app/views/admin_nav.py`. Personal settings pages (`/account/...`) extend `account/_layout.html` and are listed once in `app/views/account_nav.py`; both sidebars come from `components/sidebar_nav.html`. The main menu, the account menu and the setup hub (`/setup/overview`) are listed once in `app/views/main_nav.py` |
| `app/tasks/` | Celery tasks. Queue routing is in `app/celery_app.py` |
| `app/services/`, `app/utils/` | Shared logic. Settings live in `utils/settings_service.py` |
| `app/middleware/` | CSRF, security headers, audit log, request size, account lifecycle |
| `app/auth.py` | Login flows, `get_current_user`, `require_login` |
| `app/utils/user_scope.py` | Owner and tenant scoping (`apply_owner_filter`, `get_current_owner_id`) |
| `app/config.py` | Pydantic Settings. Every new setting also needs metadata in `settings_service.py` |
| `app/models.py` | All ORM models (one file) |
| `migrations/` | Alembic migrations. The chain is checked by `scripts/check_alembic_migrations.py` |
| `tests/` | Pytest suite (more than 300 files) |
| `docs/` | User and operator docs (MkDocs) |

## Commands

```bash
pip install -r requirements-dev.txt          # dev + prod dependencies
uvicorn app.main:app --reload --port 8000    # API and UI (API docs at /admin/api-docs)
celery -A app.celery_worker worker -Q document_processor,default,celery --loglevel=info
alembic upgrade head                         # apply migrations
alembic revision --autogenerate -m "..."     # new migration (review the generated file)

ruff format app/ tests/ && ruff check app/ tests/ --fix   # lint and format (CI runs both)
mypy app/                                    # type check (CI)
pip-audit -r requirements.txt                # dependency CVEs (CI)
djlint frontend/templates/ --lint            # template and accessibility lint (CI)

pytest tests/test_<area>.py -q --no-cov      # targeted tests: use these while iterating
./run_fast_tests.sh                          # quick suite in parallel
pytest -m "not e2e"                          # what CI runs (slow)
```

Run the tests for the area you changed, plus `ruff` and `mypy`. Run the full suite only before you open a PR, or when your change touches shared code (`auth.py`, `user_scope.py`, `config.py`, `models.py`, or middleware).

## Rules that matter most

### Security (multi-tenant SaaS, so treat every request as potentially hostile)
- **Auth dependencies:** use `get_current_user()` / `require_login` and the owner helpers in `user_scope.py`. Never read `request.session["user"]` to make an authorization decision, because that skips session revocation. For admin endpoints, use a dependency that goes through `get_current_user()`.
- **Data scoping:** every query on `FileRecord` must go through `apply_owner_filter()` or `has_file_role()`. Admin rights never override a user's `is_private` flag.
- **One user ID:** use `get_current_owner_id()` (`sub` → `preferred_username` → `email` → `id`) for anything you store or compare. Do not add new uses of `get_current_user_id()`.
- **Outbound requests to user-supplied hosts** (integrations, webhooks, URL upload, IMAP, watch folders) must be checked with `app.utils.network.is_private_ip` both when the setting is saved and when the worker connects.
- **Filenames and paths:** clean them with `app.utils.filename_utils.sanitize_filename`. `os.path.basename` alone is not enough.
- **Frontend:** never assign untrusted data to `innerHTML`. Use `textContent`, or `window.escapeHtml(...)` for every `${…}` inside an HTML string. Server error text (`data.detail`, `err.message`) counts as untrusted.
- **Secrets:** stored credentials are encrypted with `app.utils.encryption`. Never log tokens, passwords or document contents. Never commit real secrets, including in `.env.demo`.
- **Webhooks and other public endpoints:** fail closed when the verifying secret is not configured.
- Record each security fix in `.jules/sentinel.md` (date, vulnerability, learning, prevention).

### Code
- Use type hints throughout (`list[str]`, `str | None`). Write docstrings on public functions. Lines are at most 120 characters.
- Use `logger = logging.getLogger(__name__)`, and log with context but no sensitive data.
- Use `async def` for I/O-bound routes. Do not run CPU-heavy work (hashing, PDF parsing) on the event loop.
- Celery tasks must be idempotent and set a `soft_time_limit`/`time_limit` when they call external tools. Route a new task in `app/celery_app.py`.
- Every model change needs a new Alembic migration. Never edit existing migrations.
- Every new or changed user-visible string goes in `frontend/translations/en.json` and, in the same PR, in `frontend/translations/de.json` (`_("section.key")` in templates, `translate()` in Python). Write the German by hand and address the user with "du", never "Sie". `tests/test_i18n.py` fails when a German text is missing (Christian decided this on 2026-12-24). Do not edit the other locale files; `scripts/translate_texts.py` fills them before a release. The iPhone app has its own texts in `mobile/src/i18n/` (same rules; `--mobile`).
- **Naming:** the group of people who share documents is always called **Tribe** in everything users see (templates, translations, menus, page titles, mails, onboarding, docs, mobile app), in every language. Never call it Family, Team, Group, Household or (shared) space, and do not propose renaming it (Christian decided this). A concrete Tribe's own name, such as "Familie Krakau", is fine. `tests/test_tribe_wording.py` enforces this.
- Every new setting needs a `config.py` field, metadata in `settings_service.py` (a test enforces this), and an entry in `docs/ConfigurationGuide.md`.
- Mock external services (AI providers, storage APIs, SMTP, IMAP) in tests. New code needs tests.
- Browser extension: when you change `browser-extension/manifest.json` (permissions, version), update `browser-extension/CHROMEWEBSTORE.md` (one justification per permission). Run `node --test browser-extension/tests/*.test.js`.

### Do not edit by hand
`VERSION`, `CHANGELOG.md`, `BUILD_DATE`, `GIT_SHA`, `RUNTIME_INFO` (all written by the release workflow), existing files in `migrations/versions/`, the `[tool.semantic_release]` section of `pyproject.toml`, and the docker-compose service names (`api`, `worker`, `beat`, `redis`, `gotenberg`, …).

## Start work on an issue

1. Open [ROADMAP.md](ROADMAP.md), section "Work queue". Take the first issue labelled `agentic-ready`. Do not start issues labelled `in-progress`, `blocked`, `needs-design` or `needs-decision`, epics, or anything in the milestone `Später`, unless you were asked to.
2. Read the issue's **Agent brief** at the top: status, what it depends on, and "Start here" with the files to open first. If the code no longer matches the brief, trust the code and correct the brief.
3. Add the label `in-progress`, create a branch and open a draft PR early. Remove the label when the PR is merged or given up.
4. Stay inside the issue's scope. What you find on the way becomes a new issue (template: `.github/ISSUE_TEMPLATE/task.md`), not part of the PR.
5. A question only the maintainer can answer: write it into the issue under "Decision needed" with options and a recommendation, and set `needs-decision`. Do not guess on anything that touches data ownership, privacy, money or deletion.
6. A new issue needs a milestone, one type label, `area:` and `priority:` labels and exactly one status label (`agentic-ready`, `needs-design`, `needs-decision`, `blocked`).

## Definition of Done

A change is done when all of this holds. The issue's own acceptance list comes on top.

1. **Acceptance:** every item of the issue's acceptance list is ticked in the PR text with its evidence (test name, command output or screenshot). Items that are not met are listed as open.
2. **Tests:** new and changed behaviour has tests; external services are mocked. The tests for the area, `ruff format`, `ruff check` and `mypy app/` pass. The full suite ran if shared code changed (`auth.py`, `user_scope.py`, `config.py`, `models.py`, middleware).
3. **Security:** the rules above hold. New routes have an authorisation test with a second user and, where Tribes are involved, a second Tribe. A security fix is recorded in `.jules/sentinel.md`.
4. **Data:** a model change has a new Alembic migration that runs on PostgreSQL and on SQLite (the lite image uses SQLite). Nothing is deleted or overwritten without a way back.
5. **Safe by default:** a change that alters existing documents in bulk, sends something outside, or costs AI calls is behind a switch that is off, and has a dry run. Bulk AI runs start with a slice and a sample check. AI quality levels are never raised automatically.
6. **Text and settings:** user-visible strings are in `frontend/translations/en.json` and `de.json`. A new setting has its config field, its metadata and its line in `docs/ConfigurationGuide.md`.
7. **Docs:** the page in `docs/` that describes the feature is updated in the same PR. A new user-facing feature has at least a short how-to.
8. **PR:** Conventional Commit title, CI green. Write `Closes #n` only when every acceptance item is met; otherwise write `Refs #n` and leave a comment on the issue that says what is left.
9. **Afterwards:** the issue is closed or its brief is updated, follow-up issues exist, and `python scripts/roadmap_tables.py` was run if labels, milestones or issues changed.

Merged is not live. Real-world checks named in an issue (a scan on the real scanner, a look at production) are part of done and say who does them.

## Commits and PRs
- Use Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`). Semantic-release reads them to decide whether a merge makes a release.
- Never use `!` or `BREAKING CHANGE:` in a commit. Describe a breaking change in the PR description under a "Breaking" heading.
- Keep commits small and focused. Update the relevant docs in `docs/` in the same PR.
- The PR must pass CI: ruff, mypy, the Alembic chain check, djlint, pip-audit, and the tests.

## Versions and releases
- Every merge to `main` with `feat`, `fix` or `perf` makes a **patch** release (1.0.0 → 1.0.1). The release workflow stops if an automatic release would change the first two numbers.
- A **major** release (1.x → 2.0.0) marks a whole new aspect of the product: a large milestone or epic (for example "tax for the self-employed", or core job plus splitting for 1.0) is closed and every issue in it meets the Definition of Done. Never cut a major for anything less, and never for a set of unrelated small items. Add the major's codename to `release_names.json` (major prefix key, e.g. `"2"`) in a PR before you cut it.
- A **minor** release (1.0.x → 1.1.0) marks a finished smaller milestone or a finished part of an epic that users notice, with the Definition of Done met. The thread that closes the last issue cuts it.
- Claude threads decide minor or major themselves (Christian delegated this on 2026-12-20). When in doubt, cut a minor. Say in the thread which release you cut and why.
- Before a minor or major release, run `python scripts/translate_texts.py`. It shows how many texts the other languages lack and what filling them costs. Fill them with `--apply` in a PR (see `docs/InternationalizationGuide.md`).
- Cut it after the last PR is merged and the release run for that merge has finished:
  `gh api -X POST repos/christianlouis/DocuElevate/actions/workflows/release.yml/dispatches -f ref=main -f 'inputs[bump]=minor'` (or `major`).
- Then rewrite the GitHub Release notes for minor and major releases: what is in it and what changes for users, not only the commit list.
- Production rollouts do not depend on version numbers: Argo CD deploys the `main-<sha>` image tag. See `docs/ReleaseNaming.md`.
