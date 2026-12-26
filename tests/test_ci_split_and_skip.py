"""CI splits the tests over machines and does not test the same code twice."""

import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import ci_tested_tree
from tests.sharding import shard

ROOT = Path(__file__).parents[1]


@pytest.fixture
def workflow() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A small repository with the files that a release writes."""

    def git(*args: str) -> None:
        subprocess.run(  # noqa: S603, S607
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],  # noqa: S607
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    def commit(**files: str) -> str:
        for name, content in files.items():
            path = tmp_path / {"chart": ci_tested_tree.HELM_CHART}.get(name, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("add", "-A")
        git("commit", "-m", "change")
        return ci_tested_tree.tree_fingerprint()

    git("init")
    monkeypatch.chdir(tmp_path)
    return commit


@pytest.mark.unit
class TestShard:
    def test_every_test_runs_exactly_once(self):
        names = [f"tests/test_a.py::test_{number}" for number in range(4000)]
        parts = [shard(names, f"{index}/4") for index in range(1, 5)]
        assert sorted(sum(parts, [])) == list(range(4000))
        assert all(900 < len(part) < 1100 for part in parts)

    def test_a_new_test_does_not_move_the_others(self):
        names = [f"tests/test_a.py::test_{number}" for number in range(100)]
        before = {names[i] for i in shard(names, "2/4")}
        longer = ["tests/test_a.py::test_new", *names]
        assert {longer[i] for i in shard(longer, "2/4")} - {"tests/test_a.py::test_new"} == before

    @pytest.mark.parametrize("spec", ["", "0/4", "5/4", "1", "a/b", "1/0"])
    def test_a_wrong_setting_is_refused(self, spec):
        with pytest.raises(ValueError, match="TEST_SHARD"):
            shard(["a"], spec)

    def test_the_workflow_runs_all_parts(self, workflow):
        job = workflow["jobs"]["run-tests"]
        parts = job["strategy"]["matrix"]["shard"]
        assert parts == list(range(1, len(parts) + 1))
        step = next(step for step in job["steps"] if step.get("name") == "Run Tests")
        assert step["env"]["TEST_SHARD"] == f"${{{{ matrix.shard }}}}/{len(parts)}"
        codecov = yaml.safe_load((ROOT / "codecov.yml").read_text(encoding="utf-8"))
        assert codecov["codecov"]["notify"]["after_n_builds"] == len(parts)


@pytest.mark.unit
class TestFingerprint:
    def test_a_release_commit_counts_as_the_same_code(self, repo):
        before = repo(code="1", VERSION="1.0.0", chart='name: x\nappVersion: "1.0.0"\n')
        after = repo(VERSION="1.0.1", **{"CHANGELOG.md": "new"}, chart='name: x\nappVersion: "1.0.1"\n')
        assert after == before

    def test_any_other_change_counts_as_new_code(self, repo):
        seen = {repo(code="1", chart="name: x\nappVersion: 1\n")}
        seen.add(repo(code="2"))
        seen.add(repo(chart="name: y\nappVersion: 1\n"))
        seen.add(repo(other="1"))
        assert len(seen) == 4


@pytest.mark.unit
class TestLookup:
    def _answers(self, monkeypatch, *, expired=False, head_repository=1, path=ci_tested_tree.CI_WORKFLOW):
        run = {"id": 7, "repository_id": 1, "head_repository_id": head_repository}
        answers = {
            "artifacts": {"artifacts": [{"expired": expired, "workflow_run": run}]},
            "runs": {"path": path, "html_url": "https://example.com/7"},
        }
        monkeypatch.setattr(ci_tested_tree, "_api", lambda url: answers[url.split("/")[4].split("?")[0]])

    def test_marker_of_an_earlier_run_is_found(self, monkeypatch):
        self._answers(monkeypatch)
        assert ci_tested_tree.was_tested("abc", "o/r")

    @pytest.mark.parametrize(
        "marker", [{"expired": True}, {"head_repository": 2}, {"path": ".github/workflows/other.yml"}]
    )
    def test_other_markers_do_not_count(self, monkeypatch, marker):
        self._answers(monkeypatch, **marker)
        assert not ci_tested_tree.was_tested("abc", "o/r")

    @pytest.mark.parametrize(
        ("event", "answer", "expected"),
        [("push", True, "true"), ("push", None, "false"), ("pull_request", True, "false")],
    )
    def test_output(self, monkeypatch, tmp_path, event, answer, expected):
        def lookup(*_args):
            if answer is None:
                raise subprocess.CalledProcessError(1, "gh")
            return answer

        output = tmp_path / "output"
        monkeypatch.setattr(ci_tested_tree, "was_tested", lookup)
        monkeypatch.setattr(ci_tested_tree, "tree_fingerprint", lambda: "abc")
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        assert ci_tested_tree.main() == 0
        assert output.read_text(encoding="utf-8") == f"fingerprint=abc\ntested={expected}\n"


@pytest.mark.unit
class TestWorkflow:
    def test_an_image_needs_passed_tests_or_a_marker(self, workflow):
        condition = " ".join(workflow["jobs"]["build"]["if"].split())
        assert "!cancelled() && !failure()" in condition
        for job in ("run-tests", "mypy"):
            assert f"needs.{job}.result == 'success'" in condition
        assert "needs.already-tested.outputs.tested == 'true'" in condition

    def test_the_marker_is_left_only_after_every_check(self, workflow):
        marker = workflow["jobs"]["mark-tested"]
        assert "if" not in marker
        gates = set(workflow["jobs"]["build"]["needs"])
        assert set(marker["needs"]) == gates
        assert {"run-tests", "mypy", "dependency-scan", "html-lint", "migration-chain"} <= gates
