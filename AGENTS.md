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
./run_fast_tests.sh                          # quick suite in parallel (needs: pip install pytest-xdist)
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
- Every new user-visible string goes in `frontend/translations/en.json` only (`_("section.key")` in templates, `translate()` in Python). Do not edit the other locale files, because a sync job generates them.
- Every new setting needs a `config.py` field, metadata in `settings_service.py` (a test enforces this), and an entry in `docs/ConfigurationGuide.md`.
- Mock external services (AI providers, storage APIs, SMTP, IMAP) in tests. New code needs tests.
- Browser extension: when you change `browser-extension/manifest.json` (permissions, version), update `browser-extension/CHROMEWEBSTORE.md` (one justification per permission). Run `node --test browser-extension/tests/pdf-core.test.js`.

### Do not edit by hand
`VERSION`, `CHANGELOG.md`, `BUILD_DATE`, `GIT_SHA`, `RUNTIME_INFO` (all written by the release workflow), existing files in `migrations/versions/`, the `[tool.semantic_release]` section of `pyproject.toml`, and the docker-compose service names (`api`, `worker`, `beat`, `redis`, `gotenberg`, …).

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
- Cut it after the last PR is merged and the release run for that merge has finished:
  `gh api -X POST repos/christianlouis/DocuElevate/actions/workflows/release.yml/dispatches -f ref=main -f 'inputs[bump]=minor'` (or `major`).
- Then rewrite the GitHub Release notes for minor and major releases: what is in it and what changes for users, not only the commit list.
- Production rollouts do not depend on version numbers: Argo CD deploys the `main-<sha>` image tag. See `docs/ReleaseNaming.md`.
