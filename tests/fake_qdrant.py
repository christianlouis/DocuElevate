"""A small in-memory Qdrant for tests: the requests DocuElevate sends, with real filter semantics."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit


def _matches(condition: dict[str, Any], payload: dict[str, Any]) -> bool:
    if "is_null" in condition:
        key = condition["is_null"]["key"]
        return key in payload and payload[key] is None
    if "key" not in condition:
        return matches_filter(condition, payload)
    value = payload.get(condition["key"])
    if value is None:
        return False
    if "range" in condition:
        bounds = condition["range"]
        checks = {"gt": value > bounds.get("gt", value), "gte": value >= bounds.get("gte", value)}
        return all(checks[name] for name in bounds)
    match = condition["match"]
    return value in match["any"] if "any" in match else value == match["value"]


def matches_filter(query_filter: dict[str, Any] | None, payload: dict[str, Any]) -> bool:
    """Evaluate ``must``, ``should`` and ``must_not`` the way Qdrant does."""
    query_filter = query_filter or {}
    should = query_filter.get("should")
    return (
        all(_matches(condition, payload) for condition in query_filter.get("must", []))
        and not any(_matches(condition, payload) for condition in query_filter.get("must_not", []))
        and (not should or any(_matches(condition, payload) for condition in should))
    )


class FakeQdrant:
    """Takes the place of ``QdrantVectorIndex._request``."""

    def __init__(self, score: Callable[[list[float], list[float]], float] = lambda _query, _vector: 0.9) -> None:
        self.score = score
        self.points: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []

    def request(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, expected: Any = (200,)
    ) -> SimpleNamespace:
        """Answer one request."""
        path = urlsplit(path).path
        self.requests.append((method, path, body))
        result: Any = {}
        if method == "PUT" and path.endswith("/points"):
            self.points.update({point["id"]: point for point in (body or {})["points"]})
        elif path.endswith("/points/count"):
            result = {"count": len(self._select(body))}
        elif path.endswith("/points/delete"):
            for point in self._select(body):
                del self.points[point["id"]]
        elif path.endswith("/points/payload"):
            for point in self._select(body):
                point["payload"].update((body or {})["payload"])
        elif path.endswith("/points/query"):
            query = (body or {})["query"]
            hits = [
                {"score": self.score(query, point["vector"]), "payload": point["payload"]}
                for point in self._select(body)
            ]
            result = {"points": sorted(hits, key=lambda hit: -hit["score"])}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    def _select(self, body: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [point for point in self.points.values() if matches_filter((body or {}).get("filter"), point["payload"])]
