"""The templates for Unraid, TrueNAS and CasaOS start the lite image with one data folder (#1956)."""

from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml

ROOT = Path(__file__).parents[1]
IMAGE = "ghcr.io/christianlouis/docuelevate:lite"


def _compose(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "user"),
    [
        ("examples/lite/docker-compose.yaml", "1000"),
        ("examples/truenas/docker-compose.yaml", "568"),
        ("examples/casaos/docker-compose.yml", "1000"),
    ],
)
def test_compose_templates(path, user):
    compose = _compose(path)
    service = compose["services"]["docuelevate"]
    assert service["image"] == IMAGE
    assert service["environment"]["PUID"] == user
    assert service["environment"]["EXTERNAL_HOSTNAME"].endswith(":8000")
    targets = [v["target"] if isinstance(v, dict) else v.split(":")[1] for v in service["volumes"]]
    assert targets == ["/data"]
    assert service["restart"] == "unless-stopped"


@pytest.mark.unit
def test_casaos_block_names_the_service_and_its_port():
    compose = _compose("examples/casaos/docker-compose.yml")
    store = compose["x-casaos"]
    assert store["main"] in compose["services"]
    assert store["port_map"] == compose["services"][store["main"]]["ports"][0]["published"]
    assert set(store["title"]) >= {"en_US"}


@pytest.mark.unit
def test_unraid_template():
    root = ElementTree.parse(ROOT / "examples/unraid/docuelevate.xml").getroot()  # noqa: S314 - our own file
    assert (root.tag, root.get("version"), root.findtext("Repository")) == ("Container", "2", IMAGE)
    config = {entry.get("Target"): entry for entry in root.findall("Config")}
    assert {"8000", "/data", "EXTERNAL_HOSTNAME", "PUID", "PGID"} <= set(config)
    assert config["8000"].get("Type") == "Port"
    assert "[PORT:8000]" in root.findtext("WebUI")
    for entry in config.values():
        assert (entry.text or "") == entry.get("Default")


@pytest.mark.unit
def test_the_docs_link_to_each_template():
    docs = (ROOT / "docs/SingleContainer.md").read_text(encoding="utf-8")
    for path in ("unraid/docuelevate.xml", "truenas/docker-compose.yaml", "casaos/docker-compose.yml"):
        assert f"examples/{path}" in docs
