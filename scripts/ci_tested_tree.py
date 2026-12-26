#!/usr/bin/env python3
"""Tell CI whether this exact code has already passed the full test suite.

A pull request is tested as "main plus the pull request". When main has not moved since,
the merge commit holds the same files, and so does the release commit that only writes the
version files. This script reduces a commit to a fingerprint that leaves those version files
out, and looks for a marker that an earlier, successful CI run left for the same fingerprint.

The marker is a workflow artifact called ``tested-tree-<fingerprint>``. Whenever anything is
unclear (API error, marker from a fork, marker from another workflow) the answer is "not
tested", so that the tests run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess  # noqa: S404
import sys
from typing import Any

# Written by the release workflow only (see AGENTS.md, "Do not edit by hand").
RELEASE_FILES = frozenset({"VERSION", "CHANGELOG.md", "BUILD_DATE", "GIT_SHA", "RUNTIME_INFO"})
# The release workflow changes one line of this file. The rest of it counts.
HELM_CHART = "helm/docuelevate/Chart.yaml"
CI_WORKFLOW = ".github/workflows/ci.yml"


def _run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout  # noqa: S603


def tree_fingerprint(ref: str = "HEAD") -> str:
    """Return a hash of all files of *ref* except what the release workflow writes."""
    digest = hashlib.sha256()
    for entry in _run("git", "ls-tree", "-r", "-z", "--full-tree", ref).split("\0"):
        if not entry:
            continue
        path = entry.split("\t", 1)[1]
        if path in RELEASE_FILES:
            continue
        if path == HELM_CHART:
            chart = _run("git", "show", f"{ref}:{path}")
            line = path + "\t" + re.sub(r"(?m)^appVersion:.*$", "appVersion:", chart)
        else:
            line = entry
        digest.update(line.encode("utf-8", "surrogateescape") + b"\0")
    return digest.hexdigest()


def _api(path: str) -> Any:
    return json.loads(_run("gh", "api", path))


def was_tested(fingerprint: str, repository: str) -> bool:
    """Return whether a run of the CI workflow in *repository* itself left a marker."""
    listing = _api(f"repos/{repository}/actions/artifacts?name=tested-tree-{fingerprint}&per_page=20")
    for artifact in listing["artifacts"]:
        run = artifact.get("workflow_run") or {}
        # A fork can run a changed workflow and leave any marker it likes.
        if artifact["expired"] or not run.get("id") or run["repository_id"] != run["head_repository_id"]:
            continue
        details = _api(f"repos/{repository}/actions/runs/{run['id']}")
        if details["path"].split("@")[0] == CI_WORKFLOW:
            print(f"Already tested by {details['html_url']}")
            return True
    return False


def main() -> int:
    """Write ``fingerprint`` and ``tested`` to the step output."""
    fingerprint = tree_fingerprint()
    tested = False
    # A pull request always runs its tests.
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        try:
            tested = was_tested(fingerprint, os.environ["GITHUB_REPOSITORY"])
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
            print(f"::warning::Could not look for an earlier test run, so the tests run: {exc}")
    lines = f"fingerprint={fingerprint}\ntested={str(tested).lower()}\n"
    print(lines, end="")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
