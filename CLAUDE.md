# CLAUDE.md

@AGENTS.md

## Claude Code notes

- The test suite is large. While iterating, run only the files you touched, with `--no-cov` (coverage is on by default through `addopts`, and it slows runs down a lot): `pytest tests/test_api_files_comprehensive.py -q --no-cov -x`.
- `pytest-xdist` is in `requirements-dev.txt`. The whole suite runs in about 4 minutes with `pytest tests/ -m "not e2e" -n auto --no-cov`; a single file is faster without `-n`.
- Before you change auth, scoping or middleware, read `app/auth.py` (`get_current_user`, `require_login`) and `app/utils/user_scope.py`. Then search for existing tests: `rg -l "<function_name>" tests/`.
- `app/utils/settings_service.py` (4.5k lines) and `app/api/files.py` (2.4k lines) are large. Read the parts you need instead of the whole file.
- `SECURITY_AUDIT.md` and `.jules/sentinel.md` record past security decisions. Check them before you change a security control.
- Ask before running `alembic upgrade` against any database that is not a local or test database. Ask before changing anything under `helm/`, `examples/terraform/` or `.github/workflows/`.
