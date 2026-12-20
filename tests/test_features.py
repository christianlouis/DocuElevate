"""Optional features use the same live setting for links, pages and API calls."""

from collections.abc import Callable

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.config import settings
from app.utils.features import feature_enabled, require_feature
from app.views.base import templates

pytestmark = pytest.mark.unit


def test_unknown_feature_is_disabled() -> None:
    assert feature_enabled("undeclared_test_feature") is False


def test_require_feature_checks_current_setting(set_feature: Callable[[str, bool], None]) -> None:
    check = require_feature("example")
    set_feature("example", False)
    with pytest.raises(HTTPException) as exc:
        check()
    assert exc.value.status_code == 404

    set_feature("example", True)
    assert settings.feature_example is True
    assert check() is None


def test_template_link_tracks_feature(set_feature: Callable[[str, bool], None]) -> None:
    template = templates.env.from_string('{% if feature_enabled("example") %}<a href="/example">Example</a>{% endif %}')
    set_feature("example", True)
    assert template.render() == '<a href="/example">Example</a>'
    set_feature("example", False)
    assert template.render() == ""


def test_page_and_mounted_api_follow_same_switch(set_feature: Callable[[str, bool], None]) -> None:
    app = FastAPI()
    api = APIRouter()

    @app.get("/example", dependencies=[Depends(require_feature("example"))])
    @api.get("/example")
    def example() -> str:
        return "available"

    app.include_router(api, prefix="/api", dependencies=[Depends(require_feature("example"))])
    with TestClient(app) as client:
        for enabled in (False, True, False):
            set_feature("example", enabled)
            for path in ("/example", "/api/example"):
                response = client.get(path)
                assert response.status_code == (200 if enabled else 404)
                if enabled:
                    assert response.json() == "available"
