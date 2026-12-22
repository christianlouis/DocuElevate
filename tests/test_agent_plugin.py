"""The assistant plugin in integrations/agent-plugin must match what the MCP server offers (#1582)."""

import json
import re
from pathlib import Path

import pytest

from app.services import mcp_actions, mcp_tools
from app.utils.context_profile import OBJECT_KINDS, REIMBURSEMENTS
from app.utils.tax_categories import CATEGORIES, PURPOSES, TRAVEL_KINDS

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "integrations" / "agent-plugin"
SKILLS = sorted(PLUGIN.glob("skills/*/SKILL.md"))
TOOLS = {tool.__name__ for tool in (*mcp_tools.TOOLS, *mcp_actions.READ_TOOLS, *mcp_actions.WRITE_TOOLS)}
TOOL_LIKE = re.compile(r"`((?:find|get|search|similar|list|ask|answer|suggest|update|mark)_[a-z_]+)`")


@pytest.mark.unit
def test_marketplace_points_to_the_plugin():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    entry = market["plugins"][0]
    assert (ROOT / entry["source"]).resolve() == PLUGIN
    assert entry["name"] == manifest["name"]


@pytest.mark.unit
def test_plugin_has_only_the_connector_and_no_programs():
    servers = json.loads((PLUGIN / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {"docuelevate": {"type": "http", "url": "${user_config.server_url}"}}
    assert {path.suffix for path in PLUGIN.rglob("*") if path.is_file()} <= {".md", ".json"}


@pytest.mark.unit
@pytest.mark.parametrize("skill", SKILLS, ids=lambda path: path.parent.name)
def test_skills_name_only_existing_tools(skill: Path):
    text = skill.read_text(encoding="utf-8")
    assert re.match(rf"---\nname: {skill.parent.name}\ndescription: .+\n---\n", text)
    used = set(TOOL_LIKE.findall(text))
    assert used and used <= TOOLS


@pytest.mark.unit
def test_skills_use_the_values_the_app_knows():
    assert [path.parent.name for path in SKILLS] == ["context-onboarding", "monthly-tax-sorting"]
    onboarding, tax = (path.read_text(encoding="utf-8") for path in SKILLS)
    assert all(f"`{value}`" in onboarding for value in (*REIMBURSEMENTS, *OBJECT_KINDS))
    assert all(f"`{value}`" in tax for value in (*PURPOSES, *TRAVEL_KINDS))
    known = {category for names in CATEGORIES.values() for category in names}
    assert set(re.findall(r"category `([a-z_]+)`", tax)) <= known
    assert "keine\nSteuerberatung" in tax and "not tax advice" in tax
