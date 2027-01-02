"""The vector index keeps a compressed copy of the vectors in memory, so a search does not wait for the disk."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.config import settings
from app.utils.vector_index import IN_MEMORY_COPY, QdrantVectorIndex, VectorIndexError

OWN = {"scalar": {"type": "int8", "quantile": 0.99, "always_ram": False}}


def _run(config: dict[str, Any] | None, *, switched_on: bool, fails: bool = False) -> list[tuple[str, str, Any]]:
    """Ensure a collection with *config* (``None``: there is none yet) and return the requests that were sent."""
    sent = []

    def request(method: str, path: str, body: Any = None, *, expected: Any = (200,)) -> SimpleNamespace:
        sent.append((method, path, body))
        if method == "PATCH" and fails:
            raise VectorIndexError("no")
        result = {"config": {"params": {"vectors": {"size": 3}}, **(config or {})}}
        return SimpleNamespace(
            status_code=404 if method == "GET" and config is None else 200, json=lambda: {"result": result}
        )

    index = QdrantVectorIndex()
    with patch.object(index, "_request", request), patch.object(settings, "vector_index_in_memory", switched_on):
        index.ensure_collection(3)
    assert sum(path.endswith("/index?wait=true") for _method, path, _body in sent) == 6  # always gets to the end
    return [one for one in sent if not one[1].endswith("/index?wait=true")]


@pytest.mark.unit
@pytest.mark.parametrize("switched_on", [True, False])
def test_new_collection(switched_on: bool) -> None:
    created = _run(None, switched_on=switched_on)[1]
    assert created[0] == "PUT"
    assert created[2].get("quantization_config") == (IN_MEMORY_COPY if switched_on else None)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("current", "switched_on", "wanted"),
    [
        (None, True, IN_MEMORY_COPY),
        (IN_MEMORY_COPY, True, None),
        (IN_MEMORY_COPY, False, "Disabled"),
        (None, False, None),
        (OWN, True, None),
        (OWN, False, None),
    ],
)
def test_existing_collection_changes_only_when_needed(current: Any, switched_on: bool, wanted: Any) -> None:
    changes = _run({"quantization_config": current}, switched_on=switched_on)[1:]
    path = f"/collections/{QdrantVectorIndex().collection}"
    assert changes == ([("PATCH", path, {"quantization_config": wanted})] if wanted else [])


@pytest.mark.unit
def test_failed_change_does_not_stop_the_indexing() -> None:
    assert _run({"quantization_config": None}, switched_on=True, fails=True)[1][0] == "PATCH"
