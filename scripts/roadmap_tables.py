#!/usr/bin/env python3
"""Fill the generated parts of ROADMAP.md from GitHub issues.

GitHub is the source of truth for scope and status. This script reads the open
issues of the repository and rewrites two blocks in ROADMAP.md:

* ``<!-- generated:waiting -->`` … ``<!-- /generated:waiting -->``: every issue
  labelled ``needs-decision``.
* ``<!-- generated:milestones -->`` … ``<!-- /generated:milestones -->``: one
  table per milestone, in roadmap order, with the status label of each issue.

Usage::

    python scripts/roadmap_tables.py            # rewrite ROADMAP.md
    python scripts/roadmap_tables.py --check    # exit 1 if ROADMAP.md is stale

It uses the ``gh`` CLI when present, otherwise the public REST API (set
``GITHUB_TOKEN`` to avoid the anonymous rate limit).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess  # noqa: S404 - fixed argument list, no shell
import sys
import urllib.request
from pathlib import Path
from typing import Any

REPO = "christianlouis/DocuElevate"
ROADMAP = Path(__file__).resolve().parent.parent / "ROADMAP.md"

# Roadmap order. A milestone that is missing here is listed last.
MILESTONE_ORDER = [
    "Kernjob",
    "Trennung",
    "Alltag",
    "Erste eigene Wohnung",
    "Vorgänge",
    "Vollständig",
    "Antworten",
    "Briefe schreiben",
    "Aktenablage",
    "Geld zurück",
    "Verbreiten",
    "Selbstbetrieb",
    "Kontext für Agenten",
    "Belege und Steuer",
    "Mitglieder an Bord",
    "Ohne Login",
    "Nach dem Ablegen",
    "Mobile",
    "Einstieg",
    "Oberfläche",
    "Neue Oberfläche",
    "SaaS",
    "Später",
]

# label -> (sort key, text shown in the table)
STATUS = {
    "in-progress": (0, "in progress"),
    "agentic-ready": (1, "ready"),
    "blocked": (2, "blocked"),
    "needs-decision": (3, "needs decision"),
    "needs-design": (4, "needs concept"),
    "epic": (9, "epic"),
}
PRIORITY = {"priority: critical": 0, "priority: high": 1, "priority: medium": 2, "priority: low": 3}


def _page(page: int) -> list[dict[str, Any]]:
    path = f"repos/{REPO}/issues?state=open&per_page=100&page={page}"
    if shutil.which("gh"):
        out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True).stdout  # noqa: S603, S607
        return json.loads(out)
    request = urllib.request.Request(f"https://api.github.com/{path}")  # noqa: S310 - fixed https URL
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read())


def fetch_issues() -> list[dict[str, Any]]:
    """Return every open issue (pull requests excluded)."""
    issues: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = _page(page)
        issues += [item for item in batch if "pull_request" not in item]
        if len(batch) < 100:
            return issues
        page += 1


def _labels(issue: dict[str, Any]) -> list[str]:
    return [label["name"] for label in issue["labels"]]


def _status(issue: dict[str, Any]) -> tuple[int, str]:
    found = [STATUS[name] for name in _labels(issue) if name in STATUS]
    return min(found) if found else (8, "parked")


def _priority(issue: dict[str, Any]) -> tuple[int, str]:
    for name in _labels(issue):
        if name in PRIORITY:
            return PRIORITY[name], name.split(": ")[1]
    return 4, ""


def _title(issue: dict[str, Any]) -> str:
    return re.sub(r"^\[Epic\]\s*", "", issue["title"]).replace("|", "/")


def render_waiting(issues: list[dict[str, Any]]) -> str:
    """List the issues that wait for a decision, most urgent first."""
    waiting = [i for i in issues if "needs-decision" in _labels(i) and "epic" not in _labels(i)]
    waiting.sort(key=lambda i: (_priority(i)[0], i["number"]))
    if not waiting:
        return "Nothing is waiting for a decision.\n"
    lines = ["| Issue | What is waiting | Milestone | Priority |", "|---|---|---|---|"]
    for issue in waiting:
        milestone = (issue.get("milestone") or {}).get("title", "")
        lines.append(f"| #{issue['number']} | {_title(issue)} | {milestone} | {_priority(issue)[1]} |")
    return "\n".join(lines) + "\n"


def render_milestones(issues: list[dict[str, Any]]) -> str:
    """One table per milestone in roadmap order."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for issue in issues:
        groups.setdefault((issue.get("milestone") or {}).get("title", "No milestone"), []).append(issue)
    names = [n for n in MILESTONE_ORDER if n in groups] + sorted(n for n in groups if n not in MILESTONE_ORDER)
    parts: list[str] = []
    for name in names:
        members = groups[name]
        epics = [i for i in members if "epic" in _labels(i)]
        work = [i for i in members if "epic" not in _labels(i)]
        work.sort(key=lambda i: (_status(i)[0], _priority(i)[0], i["number"]))
        counts: dict[str, int] = {}
        for issue in work:
            counts[_status(issue)[1]] = counts.get(_status(issue)[1], 0) + 1
        summary = ", ".join(f"{count} {text}" for text, count in counts.items()) or "only the epic"
        parts.append(f"### {name}\n")
        if epics:
            parts.append("Epic: " + ", ".join(f"#{i['number']}" for i in epics) + f". Open: {summary}.\n")
        else:
            parts.append(f"Open: {summary}.\n")
        if name == "Später":
            parts.append(", ".join(f"#{i['number']}" for i in sorted(members, key=lambda i: i["number"])) + "\n")
            continue
        if not work:
            continue
        parts.append("| Issue | What | Status | Priority |\n|---|---|---|---|")
        for issue in work:
            parts.append(f"| #{issue['number']} | {_title(issue)} | {_status(issue)[1]} | {_priority(issue)[1]} |")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def replace_block(text: str, name: str, content: str) -> str:
    """Replace the text between the two markers of ``name``."""
    pattern = re.compile(rf"(<!-- generated:{name} -->\n).*?(<!-- /generated:{name} -->)", re.S)
    if not pattern.search(text):
        raise SystemExit(f"Marker generated:{name} not found in {ROADMAP.name}")
    return pattern.sub(lambda match: match.group(1) + content + match.group(2), text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="do not write; exit 1 if ROADMAP.md would change")
    args = parser.parse_args()

    issues = fetch_issues()
    old = ROADMAP.read_text(encoding="utf-8")
    new = replace_block(old, "waiting", render_waiting(issues))
    new = replace_block(new, "milestones", render_milestones(issues))
    if args.check:
        if new != old:
            print("ROADMAP.md is stale. Run: python scripts/roadmap_tables.py")
            return 1
        return 0
    ROADMAP.write_text(new, encoding="utf-8")
    print(f"ROADMAP.md updated from {len(issues)} open issues.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
