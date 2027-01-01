"""DocuElevate command-line interface.

Provides a pipe-friendly CLI for scripting and automation against the
DocuElevate REST API.  Authentication is via personal API tokens (the
same tokens managed at ``/account/api-tokens`` in the web UI).

Usage::

    docuelevate --url http://my-instance --token de_xxx list
    DOCUELEVATE_URL=http://my-instance DOCUELEVATE_API_TOKEN=de_xxx docuelevate list

Commands
--------
upload      Upload one or more local files for processing.
download    Download a processed (or original) file by ID.
search      Full-text search across all documents.
list        List documents with optional filtering.
token       Sub-commands: create / list / revoke API tokens.
eval        Measure the quality of the AI models.
db          Copy a local lite database to the full setup.
"""

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import click
import requests

from app.utils.i18n import translate

# ---------------------------------------------------------------------------
# Environment-variable defaults
# ---------------------------------------------------------------------------

ENV_URL = "DOCUELEVATE_URL"
ENV_TOKEN = "DOCUELEVATE_API_TOKEN"

_DEFAULT_URL = "http://localhost:8000"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_headers(token: str) -> dict[str, str]:
    """Return Authorization headers for the given API token."""
    return {"Authorization": f"Bearer {token}"}


def _api(
    method: str,
    base_url: str,
    path: str,
    token: str,
    timeout: int = 60,
    **kwargs: Any,
) -> requests.Response:
    """Make an authenticated API request and return the response.

    Args:
        method: HTTP method (GET, POST, DELETE, …).
        base_url: The base URL of the DocuElevate instance.
        path: API path starting with ``/``.
        token: Plaintext API token.
        timeout: Request timeout in seconds (default: 60).
        **kwargs: Extra keyword arguments forwarded to :func:`requests.request`.

    Returns:
        The :class:`requests.Response` object.

    Raises:
        click.ClickException: On network errors.
    """
    url = base_url.rstrip("/") + path
    headers = _build_headers(token)
    try:
        resp = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
    except requests.ConnectionError as exc:
        raise click.ClickException(f"Could not connect to {base_url}: {exc}") from exc
    except requests.Timeout as exc:
        raise click.ClickException(f"Request timed out: {exc}") from exc
    return resp


def _require_ok(resp: requests.Response) -> dict[str, Any] | list[Any]:
    """Assert a successful HTTP response and return parsed JSON.

    Args:
        resp: The response to check.

    Returns:
        Parsed JSON payload.

    Raises:
        click.ClickException: If the response status indicates an error.
    """
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except Exception:
            detail = resp.text
        raise click.ClickException(f"API error {resp.status_code}: {detail}")
    try:
        return resp.json()
    except Exception:
        return {}


def _output(data: Any, fmt: str) -> None:
    """Write *data* to stdout in the requested format.

    Args:
        data: The value to serialise (dict, list, or primitive).
        fmt: Either ``"json"`` (machine-readable) or ``"table"`` (human-readable).
    """
    if fmt == "json":
        click.echo(json.dumps(data, indent=2, default=str))
    else:
        _print_table(data)


def _print_table(data: Any) -> None:
    """Pretty-print a list of dicts as a fixed-width table.

    Falls back to JSON if the data is not a homogeneous list of dicts.

    Args:
        data: Data to render.
    """
    if isinstance(data, dict):
        # Single-object output — print as key: value pairs
        for key, value in data.items():
            click.echo(f"  {key}: {value}")
        return

    if not isinstance(data, list) or not data:
        click.echo(json.dumps(data, indent=2, default=str))
        return

    if not isinstance(data[0], dict):
        for item in data:
            click.echo(str(item))
        return

    # Determine column widths
    keys = list(data[0].keys())
    widths: dict[str, int] = {k: len(k) for k in keys}
    for row in data:
        for k in keys:
            widths[k] = max(widths[k], len(str(row.get(k, ""))))

    header = "  ".join(k.upper().ljust(widths[k]) for k in keys)
    separator = "  ".join("-" * widths[k] for k in keys)
    click.echo(header)
    click.echo(separator)
    for row in data:
        click.echo("  ".join(str(row.get(k, "")).ljust(widths[k]) for k in keys))


# ---------------------------------------------------------------------------
# Root command group
# ---------------------------------------------------------------------------


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--url",
    envvar=ENV_URL,
    default=_DEFAULT_URL,
    show_default=True,
    show_envvar=True,
    help="Base URL of the DocuElevate instance.",
    metavar="URL",
)
@click.option(
    "--token",
    envvar=ENV_TOKEN,
    default=None,
    show_envvar=True,
    help=translate("cli.token_help"),
    metavar="TOKEN",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["table", "json"], case_sensitive=False),
    default="table",
    show_default=True,
    help="Output format.  Use 'json' for machine-readable / pipe-friendly output.",
)
@click.option(
    "--timeout",
    default=60,
    show_default=True,
    envvar="DOCUELEVATE_TIMEOUT",
    show_envvar=True,
    type=int,
    help="HTTP request timeout in seconds.",
)
@click.version_option(package_name="docuelevate", prog_name="docuelevate")
@click.pass_context
def cli(ctx: click.Context, url: str, token: str | None, fmt: str, timeout: int) -> None:
    """DocuElevate CLI — interact with DocuElevate from the command line.

    Configure the target instance and credentials via options or environment
    variables:

    \b
      DOCUELEVATE_URL            Base URL of the instance (default: http://localhost:8000)
      DOCUELEVATE_API_TOKEN      Personal API token (de_…)
      DOCUELEVATE_TIMEOUT        HTTP request timeout in seconds (default: 60)

    Examples:

    \b
      # Upload a file
      docuelevate --token de_xxx upload report.pdf

    \b
      # List files as JSON for further processing
      docuelevate --token de_xxx --format json list | jq '.[].original_filename'

    \b
      # Search for invoices
      docuelevate --token de_xxx search "invoice amazon"
    """
    ctx.ensure_object(dict)
    ctx.obj["url"] = url
    ctx.obj["token"] = token
    ctx.obj["fmt"] = fmt
    ctx.obj["timeout"] = timeout


def _get_token(ctx: click.Context) -> str:
    """Return the token from context, raising ClickException if absent.

    Args:
        ctx: The current Click context.

    Returns:
        The API token string.

    Raises:
        click.ClickException: If no token has been provided.
    """
    token = ctx.obj.get("token")
    if not token:
        raise click.ClickException(f"No API token provided.  Use --token or set the {ENV_TOKEN} environment variable.")
    return token


def _owner_scope_request(token: str) -> Any:
    """Build a minimal but complete request that carries a Bearer API token.

    A bare ASGI scope (no ``method``/``path``) makes the token-scope check in
    ``get_current_owner_id`` raise, so Bearer-based owner resolution would fail
    in multi-user mode.  Supplying both lets the scope check run normally.
    """
    from fastapi import Request

    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "scheme": "https",
            "server": ("localhost", 443),
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "session": {},
        }
    )


# ---------------------------------------------------------------------------
# list command
# ---------------------------------------------------------------------------


@cli.command("list")
@click.option("--page", default=1, show_default=True, help="Page number.")
@click.option("--per-page", default=25, show_default=True, help="Items per page (max 200).")
@click.option("--search", default=None, help="Filter by filename substring.")
@click.option("--mime-type", default=None, help="Filter by MIME type (e.g. application/pdf).")
@click.option("--status", "file_status", default=None, help="Filter by status: pending, processing, completed, failed.")
@click.option("--sort-by", default="created_at", show_default=True, help="Sort field.")
@click.option("--sort-order", type=click.Choice(["asc", "desc"]), default="desc", show_default=True)
@click.pass_context
def list_files(
    ctx: click.Context,
    page: int,
    per_page: int,
    search: str | None,
    mime_type: str | None,
    file_status: str | None,
    sort_by: str,
    sort_order: str,
) -> None:
    """List documents stored in DocuElevate.

    Examples:

    \b
      docuelevate list
      docuelevate list --status completed --per-page 10
      docuelevate --format json list | jq '.[].original_filename'
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    fmt: str = ctx.obj["fmt"]
    timeout: int = ctx.obj["timeout"]

    params: dict[str, Any] = {
        "page": page,
        "per_page": per_page,
        "sort_by": sort_by,
        "sort_order": sort_order,
    }
    if search:
        params["search"] = search
    if mime_type:
        params["mime_type"] = mime_type
    if file_status:
        params["status"] = file_status

    resp = _api("GET", url, "/api/files", token, timeout=timeout, params=params)
    payload = _require_ok(resp)

    # Extract the list from the paginated response
    files: list[dict[str, Any]] = payload.get("files", payload) if isinstance(payload, dict) else payload  # type: ignore[assignment]
    pagination: dict[str, Any] = payload.get("pagination", {}) if isinstance(payload, dict) else {}

    if fmt == "json":
        _output(files, fmt)
    else:
        # Trim fields for readable table
        rows = [
            {
                "id": f.get("id"),
                "filename": f.get("original_filename"),
                "size": f.get("file_size"),
                "status": f.get("status"),
                "created_at": str(f.get("created_at", ""))[:19],
            }
            for f in files
        ]
        _output(rows, fmt)
        if pagination:
            click.echo(f"\nPage {pagination.get('page')}/{pagination.get('pages')}  ({pagination.get('total')} total)")


# ---------------------------------------------------------------------------
# upload command
# ---------------------------------------------------------------------------


@cli.command("upload")
@click.argument("files", nargs=-1, required=True, type=click.Path(exists=True, readable=True))
@click.option(
    "--batch-size",
    default=5,
    show_default=True,
    help="Maximum number of concurrent uploads (sequential when 1).",
)
@click.pass_context
def upload_files(ctx: click.Context, files: tuple[str, ...], batch_size: int) -> None:
    """Upload one or more local files for processing.

    Supports glob patterns and multiple arguments for batch uploads.

    Examples:

    \b
      docuelevate upload report.pdf
      docuelevate upload *.pdf invoice_*.png
      docuelevate upload --batch-size 3 /scans/*.pdf
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    fmt: str = ctx.obj["fmt"]
    timeout: int = ctx.obj["timeout"]

    results: list[dict[str, Any]] = []
    failed = 0

    for i, file_path in enumerate(files, 1):
        path = Path(file_path)
        click.echo(f"[{i}/{len(files)}] Uploading {path.name}…", err=True)
        try:
            with path.open("rb") as fh:
                resp = _api(
                    "POST",
                    url,
                    "/api/ui-upload",
                    token,
                    timeout=timeout,
                    files={"file": (path.name, fh)},
                )
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except Exception:
                    detail = resp.text
                click.echo(f"  ERROR {resp.status_code}: {detail}", err=True)
                results.append({"file": path.name, "status": "error", "detail": detail})
                failed += 1
            else:
                data = resp.json()
                results.append({"file": path.name, "status": "queued", **data})
                click.echo(f"  OK  task_id={data.get('task_id', '?')}", err=True)
        except click.ClickException:
            raise
        except Exception as exc:
            click.echo(f"  ERROR: {exc}", err=True)
            results.append({"file": path.name, "status": "error", "detail": str(exc)})
            failed += 1

    _output(results, fmt)

    if failed:
        click.echo(f"\n{failed}/{len(files)} upload(s) failed.", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# download command
# ---------------------------------------------------------------------------


@cli.command("download")
@click.argument("file_id", type=int)
@click.option(
    "--output",
    "-o",
    default=None,
    help="Destination file path.  Defaults to the server-provided filename in the current directory.",
    type=click.Path(),
)
@click.option(
    "--version",
    type=click.Choice(["processed", "original"]),
    default="processed",
    show_default=True,
    help="Which version to download.",
)
@click.pass_context
def download_file(ctx: click.Context, file_id: int, output: str | None, version: str) -> None:
    """Download a file by its numeric ID.

    Examples:

    \b
      docuelevate download 42
      docuelevate download 42 --version original -o /tmp/orig.pdf
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    timeout: int = ctx.obj["timeout"]

    resp = _api(
        "GET",
        url,
        f"/api/files/{file_id}/download",
        token,
        timeout=timeout,
        params={"version": version},
        stream=True,
    )
    _require_ok(resp)

    # Determine output filename
    if output:
        dest = Path(output)
    else:
        content_disp = resp.headers.get("content-disposition", "")
        filename = f"file_{file_id}"
        for raw_part in content_disp.split(";"):
            clean = raw_part.strip()
            if clean.startswith("filename="):
                filename = clean[len("filename=") :].strip('"').strip("'")
                break
            if clean.startswith("filename*="):
                raw = clean[len("filename*=") :]
                if raw.upper().startswith("UTF-8''"):
                    filename = unquote(raw[7:])
                    break
        dest = Path(filename)

    with dest.open("wb") as fh:
        for chunk in resp.iter_content(chunk_size=65536):
            fh.write(chunk)

    click.echo(f"Downloaded {dest} ({dest.stat().st_size} bytes)")


# ---------------------------------------------------------------------------
# search command
# ---------------------------------------------------------------------------


@cli.command("search")
@click.argument("query")
@click.option("--mime-type", default=None, help="Filter by MIME type.")
@click.option("--document-type", default=None, help="Filter by document type (e.g. Invoice).")
@click.option("--tags", default=None, help="Filter by tag.")
@click.option("--language", default=None, help="Filter by language code (e.g. en, de).")
@click.option("--page", default=1, show_default=True)
@click.option("--per-page", default=20, show_default=True, help="Results per page (max 100).")
@click.pass_context
def search(
    ctx: click.Context,
    query: str,
    mime_type: str | None,
    document_type: str | None,
    tags: str | None,
    language: str | None,
    page: int,
    per_page: int,
) -> None:
    """Full-text search across all documents.

    Examples:

    \b
      docuelevate search "invoice amazon"
      docuelevate search "contract" --document-type Contract --language en
      docuelevate --format json search "receipt" | jq '.[].file_id'
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    fmt: str = ctx.obj["fmt"]
    timeout: int = ctx.obj["timeout"]

    params: dict[str, Any] = {"q": query, "page": page, "per_page": per_page}
    if mime_type:
        params["mime_type"] = mime_type
    if document_type:
        params["document_type"] = document_type
    if tags:
        params["tags"] = tags
    if language:
        params["language"] = language

    resp = _api("GET", url, "/api/search", token, timeout=timeout, params=params)
    payload = _require_ok(resp)

    results: list[dict[str, Any]] = (
        payload.get("results", payload) if isinstance(payload, dict) else payload  # type: ignore[assignment]
    )
    total: int = payload.get("total", len(results)) if isinstance(payload, dict) else len(results)
    pages: int = payload.get("pages", 1) if isinstance(payload, dict) else 1

    if fmt == "json":
        _output(results, fmt)
    else:
        rows = [
            {
                "file_id": r.get("file_id"),
                "filename": r.get("original_filename"),
                "type": r.get("document_type"),
                "tags": ",".join(r.get("tags") or []),
            }
            for r in results
        ]
        _output(rows, fmt)
        click.echo(f"\nPage {page}/{pages}  ({total} total results)")


# ---------------------------------------------------------------------------
# token sub-group
# ---------------------------------------------------------------------------


@cli.group("token")
@click.pass_context
def token_group(ctx: click.Context) -> None:
    """Manage personal API tokens.

    Tokens can be created, listed, and revoked.  Token rotation is achieved
    by creating a new token before revoking the old one.

    Examples:

    \b
      docuelevate token create "CI Pipeline"
      docuelevate token list
      docuelevate token revoke 3
    """


@token_group.command("create")
@click.argument("name")
@click.pass_context
def token_create(ctx: click.Context, name: str) -> None:
    """Create a new personal API token.

    The full token value is printed exactly once.  Store it securely.

    Examples:

    \b
      docuelevate token create "My script"
      docuelevate --format json token create "CI" | jq -r '.token'
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    fmt: str = ctx.obj["fmt"]
    timeout: int = ctx.obj["timeout"]

    resp = _api("POST", url, "/api/api-tokens/", token, timeout=timeout, json={"name": name})
    payload = _require_ok(resp)

    if fmt == "json":
        _output(payload, fmt)
    else:
        if not isinstance(payload, dict):
            raise click.ClickException("Unexpected API response format.")
        click.echo("Token created successfully:")
        click.echo(f"  ID:     {payload.get('id')}")
        click.echo(f"  Name:   {payload.get('name')}")
        click.echo(f"  Prefix: {payload.get('token_prefix')}")
        click.echo(f"  Token:  {payload.get('token')}")
        click.echo()
        click.echo("Store this token securely — it will not be shown again.", err=True)


@token_group.command("list")
@click.pass_context
def token_list(ctx: click.Context) -> None:
    """List all your API tokens (active and revoked).

    Examples:

    \b
      docuelevate token list
      docuelevate --format json token list | jq '.[] | select(.is_active)'
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    fmt: str = ctx.obj["fmt"]
    timeout: int = ctx.obj["timeout"]

    resp = _api("GET", url, "/api/api-tokens/", token, timeout=timeout)
    payload = _require_ok(resp)

    if fmt == "json":
        _output(payload, fmt)
    else:
        if not isinstance(payload, list):
            raise click.ClickException("Unexpected API response format.")
        rows = [
            {
                "id": t.get("id"),
                "name": t.get("name"),
                "prefix": t.get("token_prefix"),
                "active": t.get("is_active"),
                "last_used": str(t.get("last_used_at") or "never")[:19],
                "created": str(t.get("created_at") or "")[:19],
            }
            for t in payload
        ]
        _output(rows, fmt)


@token_group.command("revoke")
@click.argument("token_id", type=int)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
@click.pass_context
def token_revoke(ctx: click.Context, token_id: int, yes: bool) -> None:
    """Revoke an API token by its numeric ID.

    The token is soft-deleted (kept for audit) but immediately invalidated.

    Examples:

    \b
      docuelevate token revoke 3
      docuelevate token revoke 3 --yes
    """
    token = _get_token(ctx)
    url: str = ctx.obj["url"]
    timeout: int = ctx.obj["timeout"]

    if not yes:
        click.confirm(f"Revoke token {token_id}?", abort=True)

    resp = _api("DELETE", url, f"/api/api-tokens/{token_id}", token, timeout=timeout)
    _require_ok(resp)
    click.echo(f"Token {token_id} revoked.")


# ---------------------------------------------------------------------------
# Local operator commands
# ---------------------------------------------------------------------------


@cli.group("db", help=translate("cli.db_help"))
def db_group() -> None:
    """Local database operations."""


@db_group.command("copy", help=translate("cli.copy_help"))
@click.option("--from", "source_url", required=True, metavar="URL", help=translate("cli.copy_from"))
@click.option(
    "--to",
    "target_url",
    required=True,
    metavar="URL",
    envvar="DOCUELEVATE_DB_COPY_TO",
    show_envvar=True,
    help=translate("cli.copy_to"),
)
@click.option("--force", is_flag=True, allow_from_autoenv=False, help=translate("cli.copy_force"))
@click.option("--dry-run", is_flag=True, help=translate("cli.copy_dry_run"))
@click.pass_context
def db_copy_command(ctx: click.Context, source_url: str, target_url: str, force: bool, dry_run: bool) -> None:
    """Copy the whole installation using operator-supplied database connections."""
    from pydantic import ValidationError

    from app.utils.db_copy import CopyError, copy_database

    def report(counts: dict[str, tuple[int, int]]) -> None:
        rows = [
            {
                translate("cli.copy_table"): name,
                translate("cli.copy_source"): source,
                translate("cli.copy_target"): target,
            }
            for name, (source, target) in counts.items()
        ]
        _output(rows, ctx.obj["fmt"])

    try:
        copy_database(source_url, target_url, force=force, dry_run=dry_run, report=report)
    except CopyError as exc:
        raise click.ClickException(str(exc)) from None
    except ValidationError:
        raise click.ClickException(translate("cli.copy_config")) from None
    except Exception as exc:
        # A driver error can include the connection URL, SQL parameters or an entire document.
        raise click.ClickException(translate("cli.copy_failed", error=type(exc).__name__)) from None


@cli.command("mislabelled-files", help=translate("cli.mislabelled_help"))
@click.option("--owner", help=translate("cli.mislabelled_owner"))
@click.option(
    "--limit", type=click.IntRange(min=1), default=50, show_default=True, help=translate("cli.mislabelled_limit")
)
@click.option("--json-output", is_flag=True, help=translate("cli.mislabelled_json"))
@click.option("--apply", "apply_", is_flag=True, allow_from_autoenv=False, help=translate("cli.mislabelled_apply"))
@click.pass_context
def mislabelled_files_command(
    ctx: click.Context, owner: str | None, limit: int, json_output: bool, apply_: bool
) -> None:
    """Inspect stored PDFs locally and optionally queue a bounded slice for one owner."""
    if apply_ and not (owner and owner.strip()):
        raise click.UsageError(translate("cli.mislabelled_require_owner"))

    from app.utils.mislabelled_files import scan

    json_output = json_output or ctx.obj["fmt"] == "json"
    warning = translate("cli.mislabelled_warning") if apply_ else None
    if not json_output:
        click.echo(warning or translate("cli.mislabelled_dry_run"))
    files, queued = scan(owner, queue_limit=limit if apply_ else 0)
    if json_output:
        _output(
            {
                "dry_run": not apply_,
                "counts": {kind: len(ids) for kind, ids in files.items()},
                "file_ids": files,
                "queued": queued,
                "warning": warning,
            },
            "json",
        )
        return
    _print_table(
        [
            {
                translate("cli.mislabelled_kind"): kind,
                translate("cli.mislabelled_count"): len(ids),
                translate("cli.mislabelled_ids"): ", ".join(map(str, ids)),
            }
            for kind, ids in files.items()
        ]
    )
    if apply_:
        click.echo(f"{translate('cli.mislabelled_queued')}: {', '.join(map(str, queued))}")


@cli.command("relink-files", help=translate("cli.relink_help"))
@click.option("--owner", required=True, help=translate("cli.relink_owner"))
@click.option("--limit", type=click.IntRange(min=1), default=50, show_default=True, help=translate("cli.relink_limit"))
@click.option("--json-output", is_flag=True, help=translate("cli.relink_json"))
@click.option("--apply", "apply_", is_flag=True, allow_from_autoenv=False, help=translate("cli.relink_apply"))
@click.option("--process", is_flag=True, allow_from_autoenv=False, help=translate("cli.relink_process"))
@click.pass_context
def relink_files_command(
    ctx: click.Context, owner: str, limit: int, json_output: bool, apply_: bool, process: bool
) -> None:
    """Relink old records to originals that are still in the work directory (#1780)."""
    if process and not apply_:
        raise click.UsageError(translate("cli.relink_require_apply"))

    from app.utils.relink_files import relink

    json_output = json_output or ctx.obj["fmt"] == "json"
    if not json_output and (process or not apply_):
        click.echo(translate("cli.relink_warning") if process else translate("cli.relink_dry_run"))
    report = relink(owner, limit=limit if apply_ else 0, process=process)
    if json_output:
        _output(
            {"dry_run": not apply_, "counts": {key: len(ids) for key, ids in report.items()}, "file_ids": report},
            "json",
        )
        return
    _print_table(
        [
            {
                translate("cli.relink_result"): key,
                translate("cli.mislabelled_count"): len(ids),
                translate("cli.mislabelled_ids"): ", ".join(map(str, ids)),
            }
            for key, ids in report.items()
        ]
    )


@cli.command("renew-stamps", help=translate("cli.renew_help"))
@click.option("--json-output", is_flag=True, help=translate("cli.relink_json"))
@click.option("--apply", "apply_", is_flag=True, allow_from_autoenv=False, help=translate("cli.renew_apply"))
@click.pass_context
def renew_stamps_command(ctx: click.Context, json_output: bool, apply_: bool) -> None:
    """Show which time stamps run out within a year, and renew them with --apply (#2108)."""
    from app import database
    from app.utils import stamp_renewal

    json_output = json_output or ctx.obj["fmt"] == "json"
    covered, problem = 0, None
    if apply_:
        stamp_renewal.note_expiry()
        try:
            for _ in range(stamp_renewal.MAX_TREES):
                if not (done := stamp_renewal.renew()):
                    break
                covered += done
        except stamp_renewal.NotRenewed as exc:
            problem = str(exc)
    with database.SessionLocal() as db:
        status = stamp_renewal.status(db)
    first = status["first_expiry"]
    report = {"dry_run": not apply_, "covered_now": covered, **status, "first_expiry": first and first.isoformat()}
    if json_output:
        _output(report, "json")
    else:
        if not apply_:
            click.echo(translate("cli.renew_dry_run"))
        for name in ("stamps", "renewed", "unread", "due", "lost", "requests"):
            click.echo(f"{translate(f'cli.renew_{name}')}: {status[name]}")
        click.echo(f"{translate('cli.renew_first')}: {first.date() if first else '-'}")
        if apply_:
            click.echo(f"{translate('cli.renew_covered')}: {covered}")
    if problem:
        raise click.ClickException(problem)


@cli.command("received-files", help=translate("cli.received_help"))
@click.option("--json-output", is_flag=True, help=translate("cli.relink_json"))
@click.option("--apply", "apply_", is_flag=True, allow_from_autoenv=False, help=translate("cli.received_apply"))
@click.pass_context
def received_files_command(ctx: click.Context, json_output: bool, apply_: bool) -> None:
    """Show uploaded files that were left in the work directory, and remove the useless ones with --apply (#2170)."""
    from app import database
    from app.utils.received_files import leftovers

    with database.SessionLocal() as db:
        report = leftovers(db, apply=apply_)
    if json_output or ctx.obj["fmt"] == "json":
        _output({"dry_run": not apply_, **report}, "json")
        return
    if not apply_:
        click.echo(translate("cli.received_dry_run"))
    _print_table(
        [
            {
                translate("cli.received_group"): translate(f"cli.received_{name}"),
                translate("cli.received_files"): counts["files"],
                "MB": round(counts["bytes"] / 1_000_000, 1),
            }
            for name, counts in report.items()
        ]
    )


@cli.command("restore-check", help=translate("cli.restore_help"))
@click.option("--database-at", required=True, metavar="TIME", help=translate("cli.restore_database_at"))
@click.option("--files-from", required=True, metavar="TIME", help=translate("cli.restore_files_from"))
@click.option("--files-until", required=True, metavar="TIME", help=translate("cli.restore_files_until"))
@click.option(
    "--workdir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help=translate("cli.restore_workdir"),
)
@click.option("--expected-documents", type=click.IntRange(min=0), help=translate("cli.restore_expected"))
@click.option(
    "--ids-from", type=click.Path(exists=True, dir_okay=False, path_type=Path), help=translate("cli.restore_ids")
)
@click.option("--no-hashes", is_flag=True, help=translate("cli.restore_no_hashes"))
@click.pass_context
def restore_check_command(
    ctx: click.Context,
    database_at: str,
    files_from: str,
    files_until: str,
    workdir: Path | None,
    expected_documents: int | None,
    ids_from: Path | None,
    no_hashes: bool,
) -> None:
    """Compare a restored database with the restored files (#1663). Exit code 0: match, 3: time gap, 1: different."""
    from app.config import settings
    from app.utils.restore_check import DIFFERENT, TIME_GAP, RecoveryPoint, check_restore

    try:
        point = RecoveryPoint(*(datetime.fromisoformat(value) for value in (database_at, files_from, files_until)))
        ids = {int(value) for value in ids_from.read_text("utf-8").split()} if ids_from else None
    except ValueError as exc:
        raise click.UsageError(translate("cli.restore_bad_input", error=str(exc))) from None
    stored_workdir = Path(settings.workdir)
    report = check_restore(
        point,
        workdir or stored_workdir,
        stored_workdir,
        expected_documents=expected_documents,
        ids=ids,
        hashes=not no_hashes,
    )
    result = {
        "outcome": report.outcome,
        "documents": report.documents,
        "files_read": report.files,
        "hashes_compared": report.hashes,
        "count_checked": expected_documents is not None and ids is None,
    }
    if ctx.obj["fmt"] == "json":
        counts = {name: len(found) for name, found in report.findings.items()}
        _output({**result, "counts": counts, "file_ids": report.findings}, "json")
    else:
        rows = [*result.items(), *((name, len(found)) for name, found in report.findings.items())]
        _print_table([{translate("cli.relink_result"): k, translate("cli.mislabelled_count"): v} for k, v in rows])
        click.echo(translate(f"cli.restore_{report.outcome}"))
    ctx.exit({DIFFERENT: 1, TIME_GAP: 3}.get(report.outcome, 0))


@cli.command("restore-originals", help=translate("cli.originals_help"))
@click.option("--apply", "apply_changes", is_flag=True, help=translate("cli.originals_apply"))
@click.pass_context
def restore_originals_command(ctx: click.Context, apply_changes: bool) -> None:
    """Fetch missing originals from their external copies (#1829). Exit code 1: some could not be restored."""
    from app.utils.original_copy import restore_missing

    result = restore_missing(apply=apply_changes)
    if ctx.obj["fmt"] == "json":
        _output({"applied": apply_changes, **result}, "json")
    else:
        _print_table(
            [{translate("cli.relink_result"): k, translate("cli.mislabelled_count"): v} for k, v in result.items()]
        )
        if not apply_changes:
            click.echo(translate("cli.originals_dry_run"))
    ctx.exit(1 if result["failed"] else 0)


@cli.command("tribe-departures", help=translate("cli.departures_help"))
@click.option("--undo", "departure_id", type=int, metavar="ID", help=translate("cli.departures_undo"))
@click.option("--apply", "apply_", is_flag=True, allow_from_autoenv=False, help=translate("cli.departures_apply"))
@click.pass_context
def tribe_departures_command(ctx: click.Context, departure_id: int | None, apply_: bool) -> None:
    """List who was removed from a Tribe with how many documents, or move such documents back (#2113)."""
    from app.database import SessionLocal
    from app.models import TribeDeparture
    from app.utils import tribe_departure

    with SessionLocal() as db:
        if departure_id is None:
            rows = [
                {
                    "id": row.id,
                    "tribe_id": row.tribe_id,
                    "user_id": row.user_id,
                    "documents": len(tribe_departure.moved_ids(row)),
                    "created_at": row.created_at.isoformat(),
                    "undone_at": row.undone_at.isoformat() if row.undone_at else None,
                }
                for row in db.query(TribeDeparture).order_by(TribeDeparture.id.desc())
            ]
            _output(rows, ctx.obj["fmt"])
            return
        departure = db.get(TribeDeparture, departure_id)
        if departure is None:
            raise click.ClickException(translate("cli.departures_unknown"))
        try:
            # The dry run does the same work and throws it away, so it finds the same obstacles.
            file_ids = tribe_departure.take_back(db, departure)
        except tribe_departure.DepartureError as exc:
            raise click.ClickException(translate(f"cli.departures_{exc.code}")) from None
        if apply_:
            db.commit()
            tribe_departure.refresh_search(db, departure, file_ids)
        else:
            db.rollback()
    if ctx.obj["fmt"] == "json":
        _output({"applied": apply_, "file_ids": file_ids}, "json")
    else:
        click.echo(translate("cli.departures_done" if apply_ else "cli.departures_dry_run", count=str(len(file_ids))))


@cli.command("emergency-login", help=translate("cli.emergency_help"))
@click.option("--account", help=translate("cli.emergency_account"))
@click.option("--yes", is_flag=True, allow_from_autoenv=False, help=translate("cli.emergency_yes"))
def emergency_login_command(account: str | None, yes: bool) -> None:
    """Create a one-time password for an existing admin while single sign-on is unreachable (#1827)."""
    from app.database import SessionLocal
    from app.services.emergency_login import (
        SESSION_HOURS,
        VALID_MINUTES,
        EmergencyLoginError,
        admin_accounts,
        find_admin,
        issue,
    )

    with SessionLocal() as db:
        if not account:
            rows = admin_accounts(db)
            if not rows:
                raise click.ClickException(translate("cli.emergency_no_admin"))
            _print_table(
                [
                    {
                        translate("cli.emergency_id"): row.owner_id,
                        translate("cli.emergency_name"): row.name,
                        translate("cli.emergency_documents"): row.documents,
                    }
                    for row in rows
                ]
            )
            click.echo(translate("cli.emergency_choose"))
            return
        try:
            admin = find_admin(db, account)
            if not yes:
                question = translate("cli.emergency_confirm", name=admin.name, count=str(admin.documents))
                click.confirm(question, abort=True)
            password = issue(db, admin)
        except EmergencyLoginError as exc:
            raise click.ClickException(translate(f"cli.emergency_{exc.code}")) from None
    click.echo(translate("cli.emergency_open"))
    click.echo(f"  {translate('cli.emergency_user')}: {admin.owner_id}")
    click.echo(f"  {translate('cli.emergency_password')}: {password}")
    click.echo(translate("cli.emergency_valid", minutes=str(VALID_MINUTES), hours=str(SESSION_HOURS)))


@cli.command("repair-text")
@click.option("--owner", required=True, help="Account whose own files should be checked.")
@click.option("--limit", type=click.IntRange(min=1))
@click.option("--dry-run", is_flag=True)
@click.pass_context
def repair_text_command(ctx: click.Context, owner: str, limit: int | None, dry_run: bool) -> None:
    """Inspect or repair unusable OCR text locally on a configured application host."""
    import time

    from fastapi import Request

    from app.api.queue import read_queue_depths
    from app.database import SessionLocal
    from app.models import FileRecord
    from app.tasks.repair_text import repair_backlog_document
    from app.utils.text_quality import assess_text
    from app.utils.user_scope import apply_owner_filter, get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    count = 0
    last_id = 0
    while limit is None or count < limit:
        with SessionLocal() as db:
            rows = (
                apply_owner_filter(db.query(FileRecord.id, FileRecord.ocr_text, FileRecord.ai_metadata), request)
                .filter(FileRecord.owner_id == owner, FileRecord.id > last_id, FileRecord.ocr_text.isnot(None))
                .order_by(FileRecord.id)
                .limit(50)
                .all()
            )
        if not rows:
            return
        for file_id, text, stored in rows:
            last_id = file_id
            if '"text_repair"' in (stored or "") or assess_text(text).usable:
                continue
            click.echo(str(file_id))
            if not dry_run:
                deadline = time.monotonic() + 1800
                while True:
                    queues = read_queue_depths()["queues"]
                    depths = [
                        depth for queue, depth in queues.items() if queue.split("\x06")[0] == "document_processor"
                    ]
                    if depths and None not in depths and sum(depths) <= 20:
                        break
                    if time.monotonic() >= deadline:
                        raise click.ClickException("Document queue unavailable or busy for 30 minutes.")
                    time.sleep(10)
                task = repair_backlog_document.apply_async(args=(file_id, owner), priority=9)
                click.echo(task.get(timeout=420))
            count += 1
            if limit is not None and count >= limit:
                return


@cli.command("rescan-report")
@click.option("--owner", required=True, help="Account whose own files should be checked.")
@click.option("--limit", type=click.IntRange(min=1), help="Check only the newest N files.")
@click.pass_context
def rescan_report_command(ctx: click.Context, owner: str, limit: int | None) -> None:
    """Dry run (#1399): list incomplete scans and the rescans that would replace them. Changes nothing."""
    from fastapi import Request
    from pypdf.errors import PyPdfError

    from app.database import SessionLocal
    from app.tasks.page_completeness import pdf_path
    from app.utils.document_boundaries import extract_page_texts
    from app.utils.page_completeness import rescan_report
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")

    def page_texts(record: Any) -> list[str] | None:
        path = pdf_path(record)
        if not path:
            return None
        try:
            return extract_page_texts(path)
        except (ValueError, OSError, PyPdfError):  # broken or truncated PDFs count as not readable
            return None

    with SessionLocal() as db:
        report = rescan_report(db, owner, page_texts, limit=limit)
        db.rollback()
    _output(report, "json")


@cli.command("pdf-guess-batch")
@click.option("--owner", required=True, help="Account whose own locked PDFs should be tried.")
@click.option("--limit", type=click.IntRange(min=1), help="Try at most this many documents.")
@click.option(
    "--per-file-seconds",
    type=click.FloatRange(min=1),
    help="Hard time budget per document (default: PDF_PASSWORD_GUESS_BUDGET_SECONDS).",
)
@click.option(
    "--total-seconds",
    type=click.FloatRange(min=1),
    default=900.0,
    show_default=True,
    help="Hard overall time budget for the whole run.",
)
@click.option("--bruteforce", is_flag=True, help="Also run pdfcrack after the common-password list.")
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    help="Actually unlock. Without it the run only lists the candidates and changes nothing.",
)
@click.pass_context
def pdf_guess_batch_command(
    ctx: click.Context,
    owner: str,
    limit: int | None,
    per_file_seconds: float | None,
    total_seconds: float,
    bruteforce: bool,
    apply_changes: bool,
) -> None:
    """Guess unknown passwords for an account's own locked PDFs (UPPPDF), one document at a time.

    Runs only against the given account's own documents, tries the common-password list (and
    pdfcrack with --bruteforce), waits out a busy processing queue, and stops at the overall
    budget so the workers keep running. A found password is never printed or stored. The run
    is a dry run (lists the candidate file IDs) unless --apply is given.
    """
    import tempfile
    import time
    from pathlib import Path

    from app.api.queue import read_queue_depths
    from app.config import settings
    from app.database import SessionLocal
    from app.models import FileRecord, ProcessingLog
    from app.utils import pdf_unlock
    from app.utils.pdf_password_worker import PdfNotEncryptedError
    from app.utils.pdf_security import ENCRYPTED_PDF_ERROR_CODE
    from app.utils.pdf_unlock import UNLOCKED_SUFFIX, guess_for_request, unlocked_target
    from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role

    token = _get_token(ctx)
    request = _owner_scope_request(token)
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")

    per_file = per_file_seconds if per_file_seconds is not None else settings.pdf_password_guess_budget_seconds
    original_root = Path(settings.workdir).resolve() / "original"
    run_deadline = time.monotonic() + total_seconds
    checked = unlocked = timed_out = skipped = 0
    stopped_early = False

    def busy() -> bool:
        queues = read_queue_depths()["queues"]
        depths = [d for q, d in queues.items() if q.split("\x06")[0] == "document_processor"]
        return not depths or None in depths or sum(depths) > 20

    last_id = 0
    done = False
    while not done and (limit is None or checked < limit):
        if time.monotonic() >= run_deadline:
            stopped_early = True
            break
        with SessionLocal() as db:
            rows = (
                apply_owner_filter(
                    db.query(FileRecord.id, FileRecord.original_file_path).join(
                        ProcessingLog, ProcessingLog.file_id == FileRecord.id
                    ),
                    request,
                )
                .filter(
                    FileRecord.owner_id == owner,
                    FileRecord.id > last_id,
                    FileRecord.original_file_path.isnot(None),
                    ProcessingLog.detail == ENCRYPTED_PDF_ERROR_CODE,
                )
                .order_by(FileRecord.id)
                .distinct()
                .limit(50)
                .all()
            )
        if not rows:
            break
        for file_id, original_path in rows:
            last_id = file_id
            if limit is not None and checked >= limit:
                done = True
                break
            if time.monotonic() >= run_deadline:
                stopped_early = done = True
                break
            source = Path(original_path)
            if (
                original_path.endswith(UNLOCKED_SUFFIX)
                or source.parent.resolve() != original_root
                or not source.is_file()
                or source.stat().st_size > settings.pdf_password_guess_max_mb * 1024 * 1024
            ):
                skipped += 1
                continue
            target = unlocked_target(source)
            if target.exists():
                skipped += 1
                continue
            checked += 1
            click.echo(str(file_id))
            if not apply_changes:
                continue
            while busy():
                if time.monotonic() >= run_deadline:
                    break
                time.sleep(10)
            if time.monotonic() >= run_deadline:
                stopped_early = done = True
                break
            deadline = min(run_deadline, time.monotonic() + per_file)
            with tempfile.TemporaryDirectory(dir=target.parent) as archive:
                staged = Path(archive) / "original.pdf"
                try:
                    found = guess_for_request(source, staged, bruteforce=bruteforce, deadline=deadline)
                except PdfNotEncryptedError:
                    skipped += 1
                    continue
                except TimeoutError:
                    timed_out += 1
                    continue
                except Exception:
                    # Never echo parser or child diagnostics; they can carry secrets.
                    skipped += 1
                    continue
                if not found:
                    continue
                with SessionLocal() as db:
                    record = (
                        db.query(FileRecord)
                        .filter_by(id=file_id, owner_id=owner)
                        .populate_existing()
                        .with_for_update(nowait=True)
                        .one_or_none()
                    )
                    if (
                        not record
                        or not has_file_role(record, owner, db, minimum_role="owner")
                        or record.original_file_path != original_path
                        or target.exists()
                    ):
                        skipped += 1
                        continue
                    try:
                        pdf_unlock.publish_staged_unlock(
                            db, record, staged, target, batch=True, continue_processing=True
                        )
                    except Exception:
                        db.rollback()
                        skipped += 1
                        continue
                    unlocked += 1

    _output(
        {
            "owner": owner,
            "checked": checked,
            "unlocked": unlocked,
            "timed_out": timed_out,
            "skipped": skipped,
            "stopped_early": stopped_early,
            "dry_run": not apply_changes,
            "bruteforce": bruteforce,
        },
        "json",
    )


@cli.group("facts")
def facts_group() -> None:
    """Dates and payments found in documents (#1523)."""


@facts_group.command("backfill")
@click.option("--owner", required=True, help="Account whose own older documents should be read.")
@click.option(
    "--since",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Only documents created on or after this day (default: the last 12 months).",
)
@click.option("--dry-run", is_flag=True, help="Only show how many documents a run would read; start nothing.")
@click.pass_context
def facts_backfill_command(ctx: click.Context, owner: str, since: Any, dry_run: bool) -> None:
    """Look for dates in older documents of one account (#1528). Metadata is never changed."""
    import datetime as dt

    from fastapi import Request

    from app.database import SessionLocal
    from app.tasks.fact_backfill import queue_fact_backfill
    from app.utils.fact_backfill import DEFAULT_DAYS, estimate, job_to_dict, start_job
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    day = since.date() if since else dt.date.today() - dt.timedelta(days=DEFAULT_DAYS)
    with SessionLocal() as db:
        if dry_run:
            _output(estimate(db, owner, day), "json")
            return
        job = start_job(db, owner, day)
        if job.status == "running":
            queue_fact_backfill(job.id)
        _output(job_to_dict(job), "json")


@cli.command("accounts-detect")
@click.option("--owner", required=True, help="Account whose own statements should be read.")
@click.option("--days", type=click.IntRange(min=1, max=3650), default=90, show_default=True)
@click.option("--apply", "apply_", is_flag=True, help="Store the accounts as suggestions (default: dry run).")
@click.pass_context
def accounts_detect_command(ctx: click.Context, owner: str, days: int, apply_: bool) -> None:
    """Backfill (#1629): propose accounts from filed statements. A dry run unless --apply is given."""
    from fastapi import Request

    from app.database import SessionLocal
    from app.utils.financial_accounts import apply_proposals, candidate_files, detect
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    with SessionLocal() as db:
        proposals = detect(candidate_files(db, owner, days))
        result: dict[str, Any] = {"dry_run": not apply_, "proposals": [p.as_dict() for p in proposals]}
        if apply_:
            result.update(apply_proposals(db, owner, proposals))
        else:
            db.rollback()
    _output(result, "json")


@cli.command("matters-link")
@click.option("--owner", required=True, help="Account whose own older letters should be linked.")
@click.option("--days", type=click.IntRange(min=1, max=36500), default=90, show_default=True)
@click.option("--apply", "apply_", is_flag=True, help="Link the letters (default: only show what would happen).")
@click.pass_context
def matters_link_command(ctx: click.Context, owner: str, days: int, apply_: bool) -> None:
    """Link older letters that share a number into matters (#1936). A trial run unless --apply is given; no AI."""
    import datetime as dt

    from fastapi import Request

    from app.config import settings
    from app.database import SessionLocal
    from app.services.matters import link_older
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    if apply_ and not settings.matters_backfill_enabled:
        raise click.ClickException("Switch MATTERS_BACKFILL_ENABLED on first.")
    since = dt.date.today() - dt.timedelta(days=days)
    with SessionLocal() as db:
        _output(link_older(db, owner if settings.multi_user_enabled else None, since=since, apply=apply_), "json")


@cli.command("contracts-review")
@click.option("--owner", required=True, help="Account whose own letters should be looked at.")
@click.option("--sender", "senders", multiple=True, help="Only this sender, for a first sample. Can be repeated.")
@click.option("--apply", "apply_", is_flag=True, help="Ask the AI and store the contracts (default: only count).")
@click.pass_context
def contracts_review_command(ctx: click.Context, owner: str, senders: tuple[str, ...], apply_: bool) -> None:
    """Find contracts in older letters. Without --apply it only counts letters and AI calls, and asks no AI."""
    import datetime as dt

    from fastapi import Request

    from app.config import settings
    from app.database import SessionLocal
    from app.services import contract_reviews
    from app.tasks.contract_reviews import review_contracts
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    account = owner if settings.multi_user_enabled else None
    with SessionLocal() as db:
        planned = contract_reviews.plan(db, account, dt.date.today(), senders=senders)
        result = {"dry_run": not apply_, "letters": planned["letters"], "senders": planned["groups"]}
        result["ai_calls"] = len(planned["todo"])
        if apply_:
            if not contract_reviews.available(db, account):
                raise click.ClickException("Switch CONTRACT_REVIEW_AI_ENABLED on first.")
            review = contract_reviews.start(db, account, senders=senders)
            if review is None:
                raise click.ClickException("A run is going on, or there is nothing to look at.")
            review_contracts.delay(int(review.id))
            result["review_id"] = review.id
    _output(result, "json")


@cli.command("addresses-read")
@click.option("--owner", required=True, help="Account whose own older letters should be read.")
@click.option("--days", type=click.IntRange(min=1, max=36500), default=90, show_default=True)
@click.option("--apply", "apply_", is_flag=True, help="Store the addresses (default: only show how many there are).")
@click.pass_context
def addresses_read_command(ctx: click.Context, owner: str, days: int, apply_: bool) -> None:
    """Fill the address book from older letters (#2063). A trial run unless --apply is given; no AI."""
    import datetime as dt

    from fastapi import Request

    from app.config import settings
    from app.database import SessionLocal
    from app.services.address_book import read_older
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    since = dt.date.today() - dt.timedelta(days=days)
    with SessionLocal() as db:
        _output(read_older(db, owner if settings.multi_user_enabled else None, since=since, apply=apply_), "json")


@cli.command("text-layer")
@click.option("--owner", required=True, help="Account whose own documents should be handled.")
@click.option("--file-id", "file_ids", type=int, multiple=True, help="Only this document. Can be repeated.")
@click.option("--limit", type=click.IntRange(min=1), default=20, show_default=True, help="At most this many documents.")
@click.option("--lanes", type=click.IntRange(min=1, max=8), default=1, show_default=True, help="Documents at a time.")
@click.option("--apply", "apply_", is_flag=True, help="Change the PDFs (default: only list the documents).")
@click.option("--take-back", is_flag=True, help="With --apply and --file-id: put the PDFs without the layer back.")
@click.option("--results", is_flag=True, help="Show the results so far, for all accounts, and do nothing else.")
@click.option("--stop", is_flag=True, help="End a running backfill after the current documents.")
def text_layer_command(
    owner: str,
    file_ids: tuple[int, ...],
    limit: int,
    lanes: int,
    apply_: bool,
    take_back: bool,
    results: bool,
    stop: bool,
) -> None:
    """Add the recognized text to scans processed without it and replace their delivered copies. No AI."""
    from itertools import islice

    from app.config import settings
    from app.tasks.text_layer_backfill import start
    from app.utils import text_layer_backfill as backfill

    if take_back and not (apply_ and file_ids):
        raise click.UsageError("--take-back needs --apply and --file-id.")
    if stop:
        backfill.results_root().mkdir(parents=True, exist_ok=True)
        (backfill.results_root() / backfill.STOP_FILE).touch()
        click.echo("The backfill ends after the current documents.")
        return
    if results:
        _output(backfill.report(), "json")
        return
    if apply_ and not settings.text_layer_backfill_enabled:
        raise click.ClickException("Switch TEXT_LAYER_BACKFILL_ENABLED on first.")
    ids = list(file_ids) or list(islice(backfill.candidates(owner), limit))
    queued = start(owner, ids, lanes=lanes, take_back=take_back) if apply_ else 0
    _output({"dry_run": not apply_, "count": len(ids), "file_ids": ids, "queued": queued}, "json")


@cli.command("versions")
@click.option("--owner", required=True, help="Account whose own documents should be handled.")
@click.option(
    "--limit", type=click.IntRange(min=1), default=100, show_default=True, help="At most this many documents."
)
@click.option("--apply", "apply_", is_flag=True, help="Write the rows (default: only count the documents).")
def versions_command(owner: str, limit: int, apply_: bool) -> None:
    """Note the received and the present file of older documents as versions 0 and 1. Changes no file. No AI."""
    from app.database import SessionLocal
    from app.utils.document_versions import record_older

    with SessionLocal() as db:
        _output(record_older(db, owner, limit=limit, apply=apply_), "json")


@cli.command("signed-pdfs")
@click.option("--owner", required=True, help="Account whose own documents should be handled.")
@click.option("--file-id", "file_ids", type=int, multiple=True, help="Only this document. Can be repeated.")
@click.option("--limit", type=click.IntRange(min=1), default=10, show_default=True, help="At most this many documents.")
@click.option("--apply", "apply_", is_flag=True, help="Replace the copies (default: only list the documents).")
@click.option("--take-back", is_flag=True, help="With --apply and --file-id: put the copies from before back.")
@click.option("--results", is_flag=True, help="With --file-id: show what happened at the destinations.")
def signed_pdfs_command(
    owner: str, file_ids: tuple[int, ...], limit: int, apply_: bool, take_back: bool, results: bool
) -> None:
    """Put signed originals in the place of older copies whose signature was broken by filing them. No AI."""
    from itertools import islice

    from app.tasks.signed_letters import replace_signed_copy
    from app.utils import signed_restore
    from app.utils import text_layer_backfill as copies

    if take_back and not (apply_ and file_ids):
        raise click.UsageError("--take-back needs --apply and --file-id.")
    if results:
        if not file_ids:
            raise click.UsageError("--results needs --file-id.")
        _output(signed_restore.results(list(file_ids)), "json")
        return
    ids = list(file_ids) or list(islice(signed_restore.candidates(owner), limit))
    done: dict[int, str] = {}
    queued = 0
    for file_id in ids if apply_ else []:
        change = copies.take_back_layer if take_back else signed_restore.restore
        done[file_id] = change(file_id, owner)
        if done[file_id] == "skipped":
            continue
        for integration_id in copies.open_destinations(file_id):
            replace_signed_copy.delay(file_id, integration_id)
            queued += 1
    _output({"dry_run": not apply_, "count": len(ids), "file_ids": ids, "documents": done, "queued": queued}, "json")


@cli.command("signatures")
@click.option("--owner", required=True, help="Account whose own documents should be read.")
@click.option("--file-id", "file_ids", type=int, multiple=True, help="Only this document. Can be repeated.")
@click.option("--limit", type=click.IntRange(min=1), help="At most this many documents.")
def signatures_command(owner: str, file_ids: tuple[int, ...], limit: int | None) -> None:
    """Read who signed the documents that came in earlier. Only this information is stored, no file changes. No AI."""
    from collections import Counter
    from functools import cache
    from itertools import islice

    from app.database import SessionLocal
    from app.services import document_signatures as signatures
    from app.services.signed_letter import trusted_lists

    found: Counter[str] = Counter()
    lists = cache(trusted_lists)
    for file_id in islice(signatures.unread(owner, list(file_ids)), limit):
        with SessionLocal() as db:
            found[signatures.note(db, file_id, lists) or "none"] += 1
    _output({"count": sum(found.values()), "levels": dict(found)}, "json")


@cli.command("payments-close")
@click.option("--owner", required=True, help="Account whose own paid invoices should be closed.")
@click.option("--apply", "apply_", is_flag=True, help="Close the reminders (default: only show what would happen).")
@click.pass_context
def payments_close_command(ctx: click.Context, owner: str, apply_: bool) -> None:
    """Close reminders of invoices whose payment was linked earlier (#1970). A trial run unless --apply is given."""
    from fastapi import Request

    from app.config import settings
    from app.database import SessionLocal
    from app.services.payment_matching import close_linked_earlier
    from app.utils.user_scope import get_current_owner_id

    token = _get_token(ctx)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())], "session": {}})
    if get_current_owner_id(request) != owner:
        raise click.ClickException("The API token must belong to the requested account.")
    if apply_ and not settings.paid_invoices_backfill_enabled:
        raise click.ClickException("Switch PAID_INVOICES_BACKFILL_ENABLED on first.")
    with SessionLocal() as db:
        result = close_linked_earlier(db, owner, apply=apply_)
        if apply_:
            db.commit()
        _output(result, "json")


@cli.command("metadata-pilot")
@click.option("--limit", type=click.IntRange(min=1, max=1000), default=200, show_default=True)
@click.option("--max-usd", type=click.FloatRange(min=0.01, max=50), required=True, help="Hard ceiling for all calls.")
@click.option("--price-in", type=click.FloatRange(min=0), required=True, help="USD per million input tokens.")
@click.option("--price-out", type=click.FloatRange(min=0), required=True, help="USD per million output tokens.")
@click.option("--samples", type=click.IntRange(min=0, max=100), default=20, show_default=True)
@click.option("--check-model", default=None, help="Stronger model for the sample check (default: top quality level).")
@click.option("--check-price-in", type=click.FloatRange(min=0), default=None, help="USD/M input of the check model.")
@click.option("--check-price-out", type=click.FloatRange(min=0), default=None, help="USD/M output of the check model.")
@click.option("--check-share", type=click.FloatRange(min=0, max=0.9), default=0.4, show_default=True)
@click.option("--out", "out_path", type=click.Path(dir_okay=False), required=True, help="JSON Lines result file.")
@click.option("--ocr-first", is_flag=True, help="PDFs without text: Azure OCR on a copy first, then metadata.")
@click.option("--ocr-price-per-1k-pages", type=click.FloatRange(min=0), default=None, help="USD per 1,000 OCR pages.")
@click.option("--ocr-share", type=click.FloatRange(min=0.05, max=0.9), default=0.3, show_default=True)
@click.option("--ocr-max-pages", type=click.IntRange(min=1, max=200), default=20, show_default=True)
@click.option(
    "--exclude-ids",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="JSON file; every list of integers in it names documents to leave out.",
)
def metadata_pilot_command(
    limit: int,
    max_usd: float,
    price_in: float,
    price_out: float,
    samples: int,
    check_model: str | None,
    check_price_in: float | None,
    check_price_out: float | None,
    check_share: float,
    out_path: str,
    ocr_first: bool,
    ocr_price_per_1k_pages: float | None,
    ocr_share: float,
    ocr_max_pages: int,
    exclude_ids: str | None,
) -> None:
    """Operator pilot (#1604): metadata for documents without it, into a file only. Runs on the server.

    Nothing in the database changes and nothing is delivered. The ceiling covers the pilot, the check calls
    and, with --ocr-first, the OCR pages.
    """
    from app.config import settings
    from app.database import SessionLocal
    from app.utils.ai_provider import get_ai_provider
    from app.utils.ai_quality import default_level, levels, model_for
    from app.utils.config_loader import reload_settings_from_db
    from app.utils.metadata_pilot import (
        Budget,
        PilotCandidate,
        PilotResult,
        azure_ocr,
        candidates,
        ocr_candidates,
        run,
        to_json,
    )

    reload_settings_from_db(settings)  # models and keys as the running service uses them
    model = model_for(default_level())
    if samples and not check_model:
        check_model = list(levels().values())[-1]
    if not samples or check_model == model:
        check_model = None
    if ocr_first and ocr_price_per_1k_pages is None:
        raise click.ClickException("--ocr-price-per-1k-pages is needed with --ocr-first.")
    ocr_budget = Budget(max_usd * ocr_share, 0.0, 0.0) if ocr_first else None
    ai_usd = max_usd - (ocr_budget.max_usd if ocr_budget else 0.0)
    share = check_share if check_model else 0.0
    budget = Budget(ai_usd * (1 - share), price_in, price_out)
    check_budget = None
    if check_model:
        if check_price_in is None or check_price_out is None:
            raise click.ClickException("--check-price-in and --check-price-out are needed for the check model.")
        check_budget = Budget(ai_usd * share, check_price_in, check_price_out)
    # Release the selection transaction before potentially long OCR and AI calls.
    with SessionLocal() as db:
        if ocr_first:
            records = ocr_candidates(db, limit, _ids_in_file(exclude_ids) if exclude_ids else None)
        else:
            records = candidates(db, limit)
    with open(out_path, "a", encoding="utf-8") as out:

        def write_result(result: PilotResult) -> None:
            out.write(to_json(result) + "\n")
            out.flush()

        ocr = None
        if ocr_budget is not None and ocr_price_per_1k_pages is not None:
            price, cap, ocr_cost = ocr_price_per_1k_pages, ocr_max_pages, ocr_budget

            def ocr(record: PilotCandidate) -> tuple[str, int]:
                return azure_ocr(record, ocr_cost, price, cap)

        summary = run(
            records,
            get_ai_provider(),
            model,
            budget,
            check_model=check_model,
            check_budget=check_budget,
            samples=samples,
            max_input_tokens=settings.metadata_max_input_tokens,
            write=write_result,
            ocr=ocr,
        )
    if ocr_budget is not None:
        summary["ocr_usd"] = round(ocr_budget.reserved_usd, 4)
        summary["ocr_calls"] = ocr_budget.calls
        summary["reserved_usd"] = round(summary["reserved_usd"] + ocr_budget.reserved_usd, 4)
    click.echo(json.dumps({"candidates": len(records), **summary}, indent=2))


def _ids_in_file(path: str) -> set[int]:
    """Every integer inside a list anywhere in the JSON file at *path*."""
    found: set[int] = set()

    def walk(value: object) -> None:
        if isinstance(value, list):
            for item in value:
                if isinstance(item, int) and not isinstance(item, bool):
                    found.add(item)
                else:
                    walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    with open(path, encoding="utf-8") as handle:
        walk(json.load(handle))
    return found


@cli.command("goldset-export")
@click.option("--owner", required=True, help="Account whose own marked documents are exported.")
@click.option("--tag", default="goldset", show_default=True, help="Tag that marks a checked document.")
@click.option("--out", "out_path", type=click.Path(dir_okay=False), required=True, help="JSON Lines case file.")
@click.option("--s3-url", default=None, help="Also upload to this private s3://bucket/key (uses the AWS environment).")
def goldset_export_command(owner: str, tag: str, out_path: str, s3_url: str | None) -> None:
    """Export the owner's marked documents as a private evaluation case file (#880). Runs on the server.

    The file contains document text: keep it in a private bucket and never commit it to the repository.
    """
    from app.database import SessionLocal
    from app.utils.golden_set import export_cases

    with SessionLocal() as db:
        cases, skipped = export_cases(db, owner, tag)
    with open(out_path, "w", encoding="utf-8") as out:
        for case in cases:
            out.write(json.dumps(case, ensure_ascii=False) + "\n")
    if s3_url:
        import boto3

        if not s3_url.startswith("s3://") or "/" not in s3_url[5:]:
            raise click.ClickException("--s3-url must look like s3://bucket/key")
        bucket, key = s3_url[5:].split("/", 1)
        boto3.client("s3").upload_file(out_path, bucket, key, ExtraArgs={"ServerSideEncryption": "AES256"})
    click.echo(json.dumps({"cases": len(cases), "skipped_without_text": skipped, "file": out_path}))


@cli.group("eval")
def eval_group() -> None:
    """Measure the quality of the AI models."""


@eval_group.command("quality-set")
@click.option("--model", required=True, help="Model or alias that names the letters; model?key=value adds parameters.")
@click.option("--split-model", default=None, help="Model that divides the stacks (default: the same model).")
@click.option("--set", "set_path", type=click.Path(exists=True, dir_okay=False), default=None, help="Another test set.")
@click.option("--limit", type=click.IntRange(min=1), default=None, help="Only the first N stacks, as a cheap trial.")
@click.option("--base-url", default=None, help="Call this OpenAI-compatible gateway directly and report the cost.")
@click.option("--api-key-env", default="EVAL_AI_API_KEY", show_default=True, help="Variable with the gateway key.")
@click.option("--output", type=click.Path(dir_okay=False), default=None, help="Also write the full report as JSON.")
@click.option("--markdown", type=click.Path(dir_okay=False), default=None, help="Also write the report as Markdown.")
def quality_set_command(
    model: str,
    split_model: str | None,
    set_path: str | None,
    limit: int | None,
    base_url: str | None,
    api_key_env: str,
    output: str | None,
    markdown: str | None,
) -> None:
    """Split and name the open test set of 100 invented letters (#1535). Costs AI calls; reads no user data."""
    import os

    from app.utils.extraction_evaluation import default_chat, gateway_chat
    from app.utils.quality_set import DEFAULT_SET, load_set, render_markdown, run_quality_set

    path = Path(set_path) if set_path else DEFAULT_SET
    if not path.exists():
        raise click.ClickException("The test set is part of the source code, not of the image. Name it with --set.")
    if base_url:
        api_key = os.environ.get(api_key_env)
        if not api_key:
            raise click.ClickException(f"Set the environment variable {api_key_env} to the gateway key.")
        chat = gateway_chat(base_url, api_key)
    else:
        chat = default_chat()
    try:
        report = run_quality_set(load_set(path)[:limit], chat, model, split_model)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc
    if output:
        Path(output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    text = render_markdown(report)
    if markdown:
        Path(markdown).write_text(text, encoding="utf-8")
    click.echo(text)
    if report["failed_calls"]:
        raise click.ClickException("Some AI calls failed, so the number does not count. The report names the errors.")


def main() -> None:
    """Entry point for the ``docuelevate`` console script."""
    cli(auto_envvar_prefix="DOCUELEVATE")  # type: ignore[call-arg]


if __name__ == "__main__":
    main()
