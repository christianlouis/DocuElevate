"""Split the test suite over several CI machines (``TEST_SHARD=2/4``)."""

import zlib


def shard(names: list[str], spec: str) -> list[int]:
    """Return the positions of the *names* that belong to a *spec* such as ``2/4``.

    The name of a test alone decides on its machine. A new test therefore does not move the others, so a test that
    depends on its neighbours cannot start to fail in an unrelated pull request.

    Raises:
        ValueError: If *spec* is not ``<index>/<total>`` with 1 <= index <= total.
    """
    index, _, total = spec.partition("/")
    if not (index.isdigit() and total.isdigit() and 1 <= int(index) <= int(total)):
        raise ValueError(f"TEST_SHARD must look like 2/4, got {spec!r}")
    return [i for i, name in enumerate(names) if zlib.crc32(name.encode()) % int(total) == int(index) - 1]
