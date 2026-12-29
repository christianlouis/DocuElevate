"""TEMPORARY, removed before this branch is merged: the tests of #2047 many times in CI conditions."""

import pytest

from tests.test_receipt_programs_browser import *  # noqa: F403
from tests.test_receipt_programs_browser import browser, page  # noqa: F401


@pytest.fixture(params=range(40), autouse=True)
def again(request):
    return request.param
