"""Start DocuElevate the way the one-container image does, on an empty folder: web app, one worker, SQLite and Redis."""

import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import redis

ROOT = Path(__file__).resolve().parents[1]
START_PASSWORD = "start-password-of-this-test"
#: The queues of docker/lite/entrypoint.sh that the first documents need.
QUEUES = "document_processor,default,celery,pdf_tools,upload_delivery,upload_maintenance"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@contextmanager
def _redis_url() -> Iterator[str]:
    """Yield an own Redis server, or an empty database of the one that CI runs. Without both the test is skipped."""
    program = shutil.which("redis-server")
    if program:
        port = _free_port()
        command = [program, "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no"]
        server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
        try:
            yield f"redis://127.0.0.1:{port}/0"
        finally:
            _stop(server)
        return
    # tests/conftest.py gives the first databases to the pytest workers and the last one to another test.
    urls = [f"redis://localhost:6379/{number}" for number in range(14, 7, -1)]
    try:
        url = next(url for url in urls if redis.Redis.from_url(url).dbsize() == 0)
    except (redis.exceptions.ConnectionError, StopIteration) as exc:
        if os.environ.get("CI"):
            raise RuntimeError("No Redis with an empty database") from exc
        pytest.skip("No Redis with an empty database")
    try:
        yield url
    finally:
        redis.Redis.from_url(url).flushdb()


def _wait_until_ready(address: str, web: subprocess.Popen, log: Path) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and web.poll() is None:
        try:
            if httpx.get(f"{address}/api/diagnostic/healthz/ready", timeout=5, trust_env=False).is_success:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    pytest.fail("The installation did not start:\n" + log.read_text(encoding="utf-8")[-4000:])


@contextmanager
def fresh_installation(folder: Path, **settings: str) -> Iterator[str]:
    """Yield the address of an installation at home that nobody has used yet. *folder* must be empty.

    *settings* are environment variables that replace or add to those of an installation at home.
    """
    port = _free_port()
    address = f"http://127.0.0.1:{port}"
    workdir = folder / "workdir"
    workdir.mkdir()
    with _redis_url() as redis_url:
        # Nothing of the test environment is passed on, above all no key of an AI provider.
        environment = {key: os.environ[key] for key in ("PATH", "LANG", "TESSDATA_PREFIX") if key in os.environ} | {
            "HOME": str(folder),
            "PYTHONPATH": str(ROOT),
            "DATABASE_URL": f"sqlite:///{folder}/docuelevate.db",
            "WORKDIR": str(workdir),
            "WORKDIR_MIN_FREE_MB": "0",
            "REDIS_URL": redis_url,
            "SESSION_SECRET": "a-session-secret-that-only-this-test-uses",
            "ADMIN_USERNAME": "admin",
            "ADMIN_PASSWORD": START_PASSWORD,
            "AUTH_ENABLED": "true",
            "MULTI_USER_ENABLED": "true",
            "UNOWNED_DOCS_VISIBLE_TO_ALL": "false",
            "ENABLE_SEARCH": "false",
            "VECTOR_INDEX_ENABLED": "false",
            "GOTENBERG_URL": "",
            "EXTERNAL_HOSTNAME": f"127.0.0.1:{port}",
            "PUBLIC_BASE_URL": address,
            "HOME_MODE": "true",
            "DOCUELEVATE_EDITION": "lite",
        }
        environment |= settings
        python = [sys.executable, "-m"]
        prepare = "import app.models\nfrom app.database import init_db\ninit_db()"
        subprocess.run([sys.executable, "-c", prepare], cwd=workdir, env=environment, check=True, timeout=120)  # noqa: S603
        log = folder / "log.txt"
        with log.open("w", encoding="utf-8") as output:
            options = {"cwd": workdir, "env": environment, "stdout": output, "stderr": subprocess.STDOUT}
            web = subprocess.Popen([*python, "uvicorn", "app.main:app", "--port", str(port)], **options)  # noqa: S603
            worker = subprocess.Popen(  # noqa: S603
                # The timer hands uploads on to the worker, as in docker/lite/supervisord.conf.
                [*python, "celery", "-A", "app.celery_worker", "worker", "--beat", "--concurrency=1", "-Q", QUEUES]
                + ["--scheduler=app.scheduler:HeartbeatScheduler"],
                **options,
            )
            try:
                _wait_until_ready(address, web, log)
                yield address
            finally:
                _stop(worker)
                _stop(web)
