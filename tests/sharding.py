"""Split the test suite over several CI machines (``TEST_SHARD=2/4``)."""

from typing import TypeVar

T = TypeVar("T")


def shard(items: list[T], spec: str) -> list[T]:
    """Return every n-th item for a *spec* such as ``2/4``.

    Neighbours go to different machines, because slow tests usually sit next to each other.

    Raises:
        ValueError: If *spec* is not ``<index>/<total>`` with 1 <= index <= total.
    """
    index, _, total = spec.partition("/")
    if not (index.isdigit() and total.isdigit() and 1 <= int(index) <= int(total)):
        raise ValueError(f"TEST_SHARD must look like 2/4, got {spec!r}")
    return items[int(index) - 1 :: int(total)]
