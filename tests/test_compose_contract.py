"""Contracts for the zero-configuration Docker Compose installation."""

from pathlib import Path

import yaml

COMPOSE_FILE = Path(__file__).parents[1] / "docker-compose.yaml"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def test_fresh_install_includes_complete_runtime_stack():
    services = set(_compose()["services"])

    assert {
        "api",
        "worker",
        "beat",
        "knowledge-research-worker",
        "search-index-worker",
        "postgres",
        "redis",
        "gotenberg",
        "meilisearch",
        "qdrant",
    } <= services


def test_api_port_and_public_urls_follow_canary_port():
    compose = _compose()
    environment = compose["x-docuelevate-service"]["environment"]

    assert compose["services"]["api"]["ports"] == ["${DOCUELEVATE_PORT:-8000}:8000"]
    assert environment["EXTERNAL_HOSTNAME"] == "localhost:${DOCUELEVATE_PORT:-8000}"
    assert environment["PUBLIC_BASE_URL"] == "http://localhost:${DOCUELEVATE_PORT:-8000}"


def test_fresh_install_uses_named_workdir_volume_by_default():
    compose = _compose()

    assert "workdir-data" in compose["volumes"]
    assert "${DOCUELEVATE_WORKDIR:-workdir-data}:/workdir" in compose["x-docuelevate-service"]["volumes"]


def test_all_application_processes_share_one_image_built_once():
    compose = _compose()
    service_defaults = compose["x-docuelevate-service"]

    assert service_defaults["image"] == "${DOCUELEVATE_IMAGE:-docuelevate:local}"
    assert "build" not in service_defaults
    assert compose["services"]["api"]["build"] == {"context": ".", "dockerfile": "Dockerfile"}


def test_default_worker_concurrency_fits_small_fresh_install_hosts():
    command = _compose()["services"]["worker"]["command"]

    assert "--concurrency=${DOCUELEVATE_WORKER_CONCURRENCY:-1}" in command


def test_default_worker_consumes_all_queues_without_optional_scale_workers():
    compose = _compose()
    command = compose["services"]["worker"]["command"]
    queues = command[command.index("-Q") + 1].split(",")

    assert {
        "document_processor",
        "default",
        "celery",
        "knowledge_research",
        "search_index",
    } <= set(queues)
    assert compose["services"]["knowledge-research-worker"]["profiles"] == ["scale"]
    assert compose["services"]["search-index-worker"]["profiles"] == ["scale"]


def test_celery_redis_routes_keep_local_defaults_and_allow_operator_overrides():
    environment = _compose()["x-docuelevate-service"]["environment"]

    assert environment["REDIS_URL"] == "redis://redis:6379/0"
    assert environment["CELERY_BROKER_URL"] == "${CELERY_BROKER_URL:-redis://redis:6379/0}"
    assert environment["CELERY_RESULT_BACKEND"] == "${CELERY_RESULT_BACKEND:-redis://redis:6379/0}"


def test_upload_control_plane_processes_have_health_contracts():
    compose = _compose()["services"]

    assert "healthcheck" in compose["beat"]
    assert "SCHEDULER_KEY" in str(compose["beat"]["healthcheck"])
    assert "--hostname=upload-maintenance@%h" in compose["upload-maintenance-worker"]["command"]
    assert "inspect ping" in str(compose["upload-maintenance-worker"]["healthcheck"])
    assert "DISPATCHER_KEY" in str(compose["upload-maintenance-worker"]["healthcheck"])


def test_pdf_tools_worker_has_its_own_queue_and_shares_the_workdir() -> None:
    """Ghostscript has one process, one CPU and one GiB outside the upload workers."""
    services = _compose()["services"]
    worker = services["worker-pdf-tools"]
    assert "profiles" not in worker
    for key in ("image", "environment", "volumes"):
        assert worker[key] == services["worker"][key]
    assert worker["cpus"] == 1
    assert worker["mem_limit"] == "1g"
    command = worker["command"]
    assert command[command.index("-Q") + 1] == "pdf_tools"
    assert "--concurrency=1" in command
    for name in ("worker", "upload-delivery-worker"):
        assert "pdf_tools" not in " ".join(services[name]["command"])


def test_imap_worker_has_dedicated_queue_and_single_prefork_consumer():
    service = _compose()["services"]["imap-worker"]
    assert "--concurrency=1" in service["command"]
    assert service["command"][service["command"].index("-Q") + 1] == "imap_polling"
    assert "inspect ping" in str(service["healthcheck"])
    assert service["depends_on"]["postgres"]["condition"] == "service_healthy"


def test_a_household_can_switch_the_short_setup_on():
    """The defaults stay as they were; ``.env`` decides, and the guide and the sample file name both switches (#1151)."""
    environment = _compose()["x-docuelevate-service"]["environment"]

    assert environment["HOME_MODE"] == "${HOME_MODE:-false}"
    assert environment["ALLOW_LOCAL_SIGNUP"] == "${ALLOW_LOCAL_SIGNUP:-true}"
    for name in ("docs/DeploymentGuide.md", ".env.demo"):
        text = (COMPOSE_FILE.parent / name).read_text(encoding="utf-8")
        assert "HOME_MODE=" in text and "ALLOW_LOCAL_SIGNUP=" in text, name
