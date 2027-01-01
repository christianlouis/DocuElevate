"""Tests for the shared work-directory free-space guard (#1348)."""

import importlib
import sys
from collections import namedtuple
from io import BytesIO
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.utils import workdir_capacity as wc

Usage = namedtuple("Usage", "total used free")
GB = 1024**3


class FakeRedis:
    """Minimal Redis stand-in for SET NX / DELETE."""

    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key, value, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.fixture
def threshold_5gb():
    with patch.object(wc.settings, "workdir_min_free_mb", 5120):
        yield


@pytest.mark.unit
class TestWorkdirCapacity:
    def test_enough_space(self, threshold_5gb):
        with patch.object(wc.shutil, "disk_usage", return_value=Usage(100 * GB, 10 * GB, 90 * GB)):
            cap = wc.workdir_capacity("/x")
        assert cap.ok
        assert cap.as_dict()["status"] == "ok"

    def test_low_space(self, threshold_5gb):
        with patch.object(wc.shutil, "disk_usage", return_value=Usage(60 * GB, 56 * GB, 4 * GB)):
            cap = wc.workdir_capacity("/x")
        assert not cap.ok
        assert cap.as_dict()["status"] == "intake_paused"

    def test_unknown_space_blocks(self, threshold_5gb):
        with patch.object(wc.shutil, "disk_usage", side_effect=OSError("gone")):
            assert wc.workdir_capacity("/x").ok is False

    def test_invalid_threshold_falls_back(self):
        with patch.object(wc.settings, "workdir_min_free_mb", "lots"):
            assert wc.min_free_bytes() == wc.DEFAULT_MIN_FREE_MB * 1024 * 1024


@pytest.mark.unit
class TestTransitions:
    def test_one_notification_per_pause_and_resume(self, threshold_5gb):
        redis = FakeRedis()
        with (
            patch.object(wc, "_redis", return_value=redis),
            patch.object(wc, "_notify") as notify,
            patch.object(wc.shutil, "disk_usage") as usage,
        ):
            usage.return_value = Usage(60 * GB, 56 * GB, 4 * GB)
            assert wc.intake_allowed() is False
            assert wc.intake_allowed() is False
            assert wc.intake_allowed() is False
            usage.return_value = Usage(150 * GB, 50 * GB, 100 * GB)
            assert wc.intake_allowed() is True
            assert wc.intake_allowed() is True

        assert [c.kwargs["paused"] for c in notify.call_args_list] == [True, False]

    def test_redis_unavailable_still_answers(self, threshold_5gb):
        with (
            patch.object(wc, "_redis", return_value=None),
            patch.object(wc.shutil, "disk_usage", return_value=Usage(60 * GB, 56 * GB, 4 * GB)),
        ):
            assert wc.intake_allowed() is False

    def test_ensure_intake_capacity_raises_retryable_503(self):
        low = wc.WorkdirCapacity(free_bytes=1, total_bytes=10, min_free_bytes=5)
        with patch.object(wc, "workdir_capacity", return_value=low), patch.object(wc, "_redis", return_value=None):
            with pytest.raises(HTTPException) as exc_info:
                wc.ensure_intake_capacity()
        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": str(wc.INTAKE_RETRY_AFTER_SECONDS)}


@pytest.mark.unit
def test_ensure_intake_capacity_allows_unknown_space():
    unknown = wc.WorkdirCapacity(free_bytes=None, total_bytes=None, min_free_bytes=5)
    with patch.object(wc, "workdir_capacity", return_value=unknown):
        wc.ensure_intake_capacity()


@pytest.mark.unit
def test_ui_upload_rejected_when_workdir_full(client, tmp_path):
    """No file is written and no task is queued while intake is paused."""
    with (
        patch(
            "app.utils.workdir_capacity.workdir_capacity",
            return_value=wc.WorkdirCapacity(free_bytes=1, total_bytes=10, min_free_bytes=5),
        ),
        patch("app.utils.workdir_capacity._redis", return_value=None),
        patch("app.tasks.process_document.process_document.delay") as delay,
        patch("app.config.settings.workdir", str(tmp_path)),
    ):
        response = client.post("/api/ui-upload", files={"file": ("a.pdf", BytesIO(b"%PDF-1.4\n"), "application/pdf")})

    assert response.status_code == 503
    assert response.headers.get("retry-after") == str(wc.INTAKE_RETRY_AFTER_SECONDS)
    delay.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.unit
@pytest.mark.parametrize("imported_again", [False, True])
def test_watch_folder_cycle_skipped_when_workdir_full(monkeypatch, imported_again):
    """Also after another test dropped the module: Celery then keeps the task of the first import (#2109)."""
    import app.tasks
    from app.tasks import watch_folder_tasks

    if imported_again:
        monkeypatch.setattr(app.tasks, "watch_folder_tasks", watch_folder_tasks)  # both are put back afterwards
        monkeypatch.delitem(sys.modules, "app.tasks.watch_folder_tasks")
        again = importlib.import_module("app.tasks.watch_folder_tasks")
        assert again is not watch_folder_tasks
        watch_folder_tasks = again

    task = watch_folder_tasks.scan_all_watch_folders
    lock, scan = Mock(), Mock()
    # Patch where the task looks. That is not always the module it was just imported from.
    names = {"intake_allowed": lambda: False, "_acquire_lock": lock, "scan_local_watch_folders": scan}
    with patch.dict(task.run.__globals__, names):
        result = task()

    assert result == {"status": "skipped", "reason": "workdir_low_space"}
    lock.assert_not_called()
    scan.assert_not_called()


@pytest.mark.unit
def test_readiness_reports_workdir_without_failing(client):
    with patch(
        "app.api.diagnostic.workdir_capacity",
        return_value=wc.WorkdirCapacity(free_bytes=1, total_bytes=10, min_free_bytes=5),
    ):
        response = client.get("/api/diagnostic/healthz/ready")
    body = response.json()
    assert body["checks"]["workdir"]["status"] == "intake_paused"
