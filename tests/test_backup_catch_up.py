"""A daily or weekly backup that was cut off is made up by the next hourly run."""

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import BackupRecord
from app.tasks import backup_tasks
from app.tasks.backup_tasks import _already_made, _last_start, _missed_backup_type, create_backup

UTC = timezone.utc
SATURDAY_6 = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
SUNDAY_6 = datetime(2026, 12, 27, 6, 0, tzinfo=UTC)


@pytest.fixture
def record(db_session):
    """Store a backup record and let the task use the test database."""

    def add(backup_type: str, created_at: datetime, status: str = "ok") -> None:
        name = f"{backup_type}-{created_at.isoformat()}"
        db_session.add(BackupRecord(filename=name, backup_type=backup_type, status=status, created_at=created_at))
        db_session.commit()

    with patch.object(backup_tasks, "SessionLocal") as factory:
        factory.return_value.__enter__.return_value = db_session
        yield add


@pytest.mark.unit
class TestLastStart:
    @pytest.mark.parametrize(
        ("backup_type", "before", "expected"),
        [
            ("daily", datetime(2026, 12, 26, 2, 30, tzinfo=UTC), datetime(2026, 12, 26, 2, 30, tzinfo=UTC)),
            ("daily", datetime(2026, 12, 26, 2, 29, tzinfo=UTC), datetime(2026, 12, 25, 2, 30, tzinfo=UTC)),
            ("weekly", datetime(2026, 12, 27, 3, 10, tzinfo=UTC), datetime(2026, 12, 27, 3, 10, tzinfo=UTC)),
            ("weekly", datetime(2026, 12, 27, 3, 9, tzinfo=UTC), datetime(2026, 12, 20, 3, 10, tzinfo=UTC)),
            ("weekly", datetime(2026, 12, 26, 12, 0, tzinfo=UTC), datetime(2026, 12, 20, 3, 10, tzinfo=UTC)),
        ],
    )
    def test_last_start(self, backup_type, before, expected):
        assert _last_start(backup_type, before) == expected

    def test_the_schedule_uses_the_same_times(self):
        with patch("app.tasks.check_credentials.check_credentials.apply_async"):
            from app.celery_worker import celery

        schedule = celery.conf.beat_schedule
        daily, weekly = schedule["backup-daily"]["schedule"], schedule["backup-weekly"]["schedule"]
        assert (daily.hour, daily.minute) == ({2}, {30})
        assert (weekly.hour, weekly.minute, weekly.day_of_week) == ({3}, {10}, {0})
        assert schedule["backup-hourly"]["kwargs"] == {"backup_type": "hourly", "catch_up": True}
        assert schedule["backup-daily"]["kwargs"] == {"backup_type": "daily", "scheduled": True}
        assert schedule["backup-weekly"]["kwargs"] == {"backup_type": "weekly", "scheduled": True}


@pytest.mark.unit
class TestMissedBackup:
    def test_a_daily_backup_without_a_record_is_missed(self, record):
        record("daily", SATURDAY_6 - timedelta(days=1, hours=2))
        assert _missed_backup_type(SATURDAY_6) == "daily"

    @pytest.mark.parametrize("status", ["ok", "failed"])
    def test_a_finished_or_failed_run_is_not_repeated(self, record, status):
        record("daily", SATURDAY_6 - timedelta(days=1, hours=2))
        record("daily", SATURDAY_6 - timedelta(hours=1), status)
        assert _missed_backup_type(SATURDAY_6) is None

    def test_a_backup_that_may_still_run_is_not_missed(self, record):
        record("daily", SATURDAY_6 - timedelta(days=1, hours=2))
        assert _missed_backup_type(SATURDAY_6.replace(hour=4)) is None

    def test_the_weekly_backup_follows_after_the_daily_one(self, record):
        record("daily", SUNDAY_6 - timedelta(days=1))
        record("weekly", SUNDAY_6 - timedelta(days=7))
        assert _missed_backup_type(SUNDAY_6) == "daily"
        record("daily", SUNDAY_6)
        assert _missed_backup_type(SUNDAY_6 + timedelta(hours=1)) == "weekly"

    def test_a_new_installation_has_missed_nothing(self, record):
        assert _missed_backup_type(SATURDAY_6) is None


@pytest.mark.unit
class TestCreateBackup:
    """The unavailable directory ends the run early and shows which backup it was about to make."""

    def run(self, missed, **kwargs) -> str:
        with (
            patch.object(backup_tasks, "_missed_backup_type", **missed),
            patch.object(backup_tasks, "_backup_dir", side_effect=OSError("no disk")),
            patch.object(backup_tasks, "_record_backup_failure") as failure,
        ):
            create_backup("hourly", **kwargs)
        return failure.call_args.args[1]

    def test_the_hourly_run_makes_the_missed_backup(self):
        assert self.run({"return_value": "daily"}, catch_up=True) == "daily"

    def test_nothing_missed(self):
        assert self.run({"return_value": None}, catch_up=True) == "hourly"

    def test_a_backup_started_by_hand_stays_what_it_is(self):
        assert self.run({"return_value": "daily"}) == "hourly"

    def test_a_failed_check_does_not_stop_the_hourly_backup(self):
        assert self.run({"side_effect": RuntimeError("database")}, catch_up=True) == "hourly"


@pytest.mark.unit
class TestOnlyOnce:
    """Redis can deliver a waiting task twice (#2021)."""

    @pytest.fixture
    def archives(self, record, tmp_path, monkeypatch):
        """Make real dumps of a small SQLite database and return the folder they land in."""
        database = tmp_path / "app.db"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE t (id INTEGER)")
        folder = tmp_path / "backups"
        monkeypatch.setattr(settings, "database_url", f"sqlite:///{database}")
        monkeypatch.setattr(settings, "backup_dir", str(folder))
        monkeypatch.setattr(settings, "backup_enabled", True)
        monkeypatch.setattr(settings, "backup_remote_destination", None)
        return folder

    @pytest.mark.parametrize("backup_type", ["daily", "weekly"])
    def test_the_same_task_twice_makes_one_dump(self, archives, backup_type):
        first = create_backup(backup_type, scheduled=True)
        second = create_backup(backup_type, scheduled=True)
        assert (first["status"], second["status"]) == ("ok", "skipped")
        assert len(list(archives.glob("backup_*"))) == 1

    def test_by_hand_always_makes_one(self, archives):
        assert [create_backup("daily")["status"] for _ in range(2)] == ["ok", "ok"]

    def test_the_late_task_is_skipped_after_the_hourly_run_made_it_up(self, archives, record):
        record("daily", datetime.now(UTC) - timedelta(days=5))
        made_up = create_backup("hourly", catch_up=True)
        assert made_up["filename"].startswith("backup_daily_")
        assert create_backup("daily", scheduled=True)["status"] == "skipped"

    def test_yesterdays_or_a_failed_dump_does_not_count(self, record):
        record("daily", SATURDAY_6 - timedelta(days=1))
        record("daily", SATURDAY_6 - timedelta(hours=1), "failed")
        assert not _already_made("daily", SATURDAY_6)
        record("daily", SATURDAY_6 - timedelta(hours=2))
        assert _already_made("daily", SATURDAY_6)
        assert not _already_made("daily", SATURDAY_6 + timedelta(days=1))

    def test_a_failed_check_does_not_stop_the_dump(self, archives):
        with patch.object(backup_tasks, "_already_made", side_effect=RuntimeError("database")):
            assert create_backup("daily", scheduled=True)["status"] == "ok"
