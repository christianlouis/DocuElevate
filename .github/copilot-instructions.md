# Copilot instructions for DocuElevate

The shared, maintained agent guide is **[AGENTS.md](../AGENTS.md)**. Read it first. It covers the stack, layout, commands, security rules and commit conventions. This file only adds notes specific to Copilot.

Path-specific rules live in `.github/instructions/`:
- `python-backend.instructions.md` → `app/**/*.py`
- `testing.instructions.md` → `tests/**/*.py`
- `frontend.instructions.md` → `frontend/**/*`
- `documentation.instructions.md` → `docs/**/*.md`

## Copilot coding agent workflow
1. Read the issue and AGENTS.md, then search for existing patterns before you write code.
2. Make the smallest correct change, with tests.
3. Run the quality gate before you push:
   ```bash
   ./scripts/run-ruff-and-fix.sh   # ruff format + check --fix (see AGENT_RUN_RUFF.md)
   mypy app/
   pytest tests/<files you touched> -q --no-cov
   ```
   CI runs the full suite, so you do not need to run it locally unless you changed shared code (see AGENTS.md).
4. Use a Conventional Commit title on the PR, and update `docs/` when behaviour changes.

## Copilot code review: always flag
- Authorization decisions that read `request.session["user"]` directly instead of `get_current_user()`.
- Queries on `FileRecord` that do not use `apply_owner_filter()` or `has_file_role()`.
- New uses of `get_current_user_id()` for storing or comparing ownership (use `get_current_owner_id()`).
- Outbound connections to user-supplied hosts without `is_private_ip` checks, both when saved and when used.
- `innerHTML` with unescaped `${…}`.
- Public endpoints or webhooks that accept requests when their verifying secret is missing.
- Model changes without a new Alembic migration, and new settings without `settings_service.py` metadata.
