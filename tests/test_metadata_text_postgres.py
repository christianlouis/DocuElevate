"""PostgreSQL-only: reading a value from stored metadata never fails because of one odd document."""

import json
import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import FileRecord
from app.utils.file_queries import contains_text, metadata_text

URL = os.environ.get("IMAP_PIPELINE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="IMAP_PIPELINE_TEST_DATABASE_URL is not configured")

NUL = "\x00"


@pytest.fixture
def pg():
    """A session with a temporary ``files`` table, gone when the connection closes."""
    engine = create_engine(URL, poolclass=StaticPool)
    with engine.connect() as connection:
        connection.exec_driver_sql(
            "CREATE TEMP TABLE files (id integer PRIMARY KEY, ai_metadata text, deleted_at timestamptz)"
        )
        with Session(bind=connection) as session:
            yield session
    engine.dispose()


@pytest.mark.parametrize(
    ("stored", "sender"),
    [
        (json.dumps({"absender": "Stadtwerke"}), "Stadtwerke"),
        (json.dumps({"absender": "Stadtwerke", "text_before_repair": NUL + "old" + NUL}), "Stadtwerke"),
        (json.dumps({"absender": "Stadt" + NUL + "werke"}), "Stadtwerke"),
        ('{"absender": "Stadtwerke", "other": "\\ud800"}', None),
        ('{"absender": "Stadtwerke"', None),
        ("", None),
        (None, None),
    ],
)
def test_one_odd_document_does_not_break_the_search(pg: Session, stored: str | None, sender: str | None) -> None:
    """The other document is found whatever the odd one holds, and a NUL character does not hide a sender."""
    good = json.dumps({"absender": "Stadtwerke Nord"})
    for number, metadata in ((1, good), (2, stored)):
        pg.connection().exec_driver_sql("INSERT INTO files (id, ai_metadata) VALUES (%s, %s)", (number, metadata))
    value = metadata_text(pg, "absender")
    assert dict(pg.query(FileRecord.id, value).all()) == {1: "Stadtwerke Nord", 2: sender}
    matches = {row.id for row in pg.query(FileRecord.id).filter(contains_text(value, "stadtwerke"))}
    assert matches == ({1, 2} if sender else {1})
