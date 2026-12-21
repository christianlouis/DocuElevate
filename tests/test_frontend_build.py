"""Tests for frontend build configuration and Docker build consistency.

Validates that the frontend build toolchain (Tailwind CSS) is correctly
configured in package.json and that the Dockerfile installs all required
dependencies for the build step.
"""

import json
import re
from pathlib import Path

import pytest

# Resolve the project root from the test file location
PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"
DOCKERFILE_PATH = PROJECT_ROOT / "Dockerfile"
SETTINGS_TEMPLATE_PATH = FRONTEND_DIR / "templates" / "settings.html"


@pytest.mark.unit
class TestFrontendPackageJson:
    """Validate frontend/package.json structure and scripts."""

    def test_package_json_exists(self) -> None:
        """package.json must exist in the frontend directory."""
        pkg_path = FRONTEND_DIR / "package.json"
        assert pkg_path.exists(), "frontend/package.json not found"

    def test_package_json_is_valid_json(self) -> None:
        """package.json must be parseable JSON."""
        pkg_path = FRONTEND_DIR / "package.json"
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict), "package.json must be a JSON object"

    def test_build_script_defined(self) -> None:
        """A 'build' script must be defined in package.json."""
        pkg_path = FRONTEND_DIR / "package.json"
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
        scripts = data.get("scripts", {})
        assert "build" in scripts, "Missing 'build' script in package.json"

    def test_build_script_uses_tailwindcss(self) -> None:
        """The build script must invoke the tailwindcss CLI."""
        pkg_path = FRONTEND_DIR / "package.json"
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
        build_cmd = data["scripts"]["build"]
        assert "tailwindcss" in build_cmd, f"Build script does not reference tailwindcss: {build_cmd}"

    def test_tailwindcss_listed_as_dependency(self) -> None:
        """tailwindcss must be listed in dependencies or devDependencies."""
        pkg_path = FRONTEND_DIR / "package.json"
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
        deps = data.get("dependencies", {})
        dev_deps = data.get("devDependencies", {})
        all_deps = {**deps, **dev_deps}
        assert "tailwindcss" in all_deps, "tailwindcss is not listed in dependencies or devDependencies"


@pytest.mark.unit
class TestFrontendBuildAssets:
    """Validate that required frontend build source files exist."""

    def test_input_css_exists(self) -> None:
        """The Tailwind CSS input file must exist."""
        input_css = FRONTEND_DIR / "input.css"
        assert input_css.exists(), "frontend/input.css not found"

    def test_input_css_has_tailwind_directives(self) -> None:
        """input.css must include Tailwind CSS directives."""
        input_css = FRONTEND_DIR / "input.css"
        content = input_css.read_text(encoding="utf-8")
        # Tailwind v4 uses a single import instead of the v3 layer directives.
        assert '@import "tailwindcss"' in content, "Missing Tailwind v4 import"
        assert '@config "./tailwind.config.js"' in content, "Missing Tailwind v4 config directive"

    def test_tailwind_config_exists(self) -> None:
        """tailwind.config.js must exist in the frontend directory."""
        config_path = FRONTEND_DIR / "tailwind.config.js"
        assert config_path.exists(), "frontend/tailwind.config.js not found"

    def test_package_lock_exists(self) -> None:
        """package-lock.json must exist for reproducible installs."""
        lock_path = FRONTEND_DIR / "package-lock.json"
        assert lock_path.exists(), "frontend/package-lock.json not found"

    def test_settings_keyboard_handlers_avoid_duplicate_prevent_attributes(self) -> None:
        """Alpine keyboard handlers must remain valid for the HTML accessibility linter."""
        content = SETTINGS_TEMPLATE_PATH.read_text(encoding="utf-8")

        assert "@keydown.arrow-down.prevent=" not in content
        assert "@keydown.arrow-up.prevent=" not in content
        assert "@keydown.enter.prevent=" not in content
        assert content.count('@keydown.arrow-down="$event.preventDefault(); highlightNext()"') == 2
        assert content.count('@keydown.arrow-up="$event.preventDefault(); highlightPrev()"') == 2
        assert content.count('@keydown.enter="$event.preventDefault(); selectHighlighted()"') == 2


@pytest.mark.unit
class TestDockerfileFrontendBuilder:
    """Validate the Dockerfile frontend-builder stage installs build dependencies."""

    def test_dockerfile_exists(self) -> None:
        """Production Dockerfile must exist at the project root."""
        assert DOCKERFILE_PATH.exists(), "Dockerfile not found at project root"

    def test_dockerfile_has_frontend_builder_stage(self) -> None:
        """Dockerfile must define a frontend-builder stage."""
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")
        assert "AS frontend-builder" in content, "Dockerfile does not define a frontend-builder stage"

    def test_dockerfile_npm_ci_does_not_omit_dev(self) -> None:
        """npm ci must NOT use --omit=dev in the frontend-builder stage.

        The tailwindcss CLI is a devDependency required at build time.
        Using --omit=dev would skip installing it, causing the build to
        fail with 'tailwindcss: not found'.
        """
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")

        # Extract the frontend-builder stage content
        # Look for the stage start and the next stage (or end of file)
        stage_pattern = re.compile(
            r"FROM\s+(?:--platform=\S+\s+)?\S+\s+AS\s+frontend-builder\b(.*?)(?=FROM\s|\Z)",
            re.DOTALL,
        )
        match = stage_pattern.search(content)
        assert match is not None, "Could not find frontend-builder stage in Dockerfile"

        stage_content = match.group(1)
        assert "--omit=dev" not in stage_content, (
            "Dockerfile frontend-builder stage uses 'npm ci --omit=dev' which "
            "excludes tailwindcss (a devDependency) needed for the build step. "
            "Use 'npm ci' instead to install all dependencies."
        )

    def test_dockerfile_npm_install_is_resilient(self) -> None:
        """Fresh Docker builds must tolerate transient npm registry failures."""
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")

        stage_pattern = re.compile(
            r"FROM\s+(?:--platform=\S+\s+)?\S+\s+AS\s+frontend-builder\b(.*?)(?=FROM\s|\Z)",
            re.DOTALL,
        )
        match = stage_pattern.search(content)
        assert match is not None, "Could not find frontend-builder stage in Dockerfile"

        stage_content = match.group(1)
        assert "NPM_CONFIG_FETCH_RETRIES=" in stage_content
        assert "NPM_CONFIG_FETCH_RETRY_MINTIMEOUT=" in stage_content
        assert "NPM_CONFIG_FETCH_RETRY_MAXTIMEOUT=" in stage_content
        assert "NPM_CONFIG_MAXSOCKETS=" in stage_content
        assert "npm ci --no-audit --no-fund" in stage_content

    def test_dockerfile_runs_npm_build(self) -> None:
        """Dockerfile frontend-builder stage must run npm run build."""
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")

        stage_pattern = re.compile(
            r"FROM\s+(?:--platform=\S+\s+)?\S+\s+AS\s+frontend-builder\b(.*?)(?=FROM\s|\Z)",
            re.DOTALL,
        )
        match = stage_pattern.search(content)
        assert match is not None, "Could not find frontend-builder stage in Dockerfile"

        stage_content = match.group(1)
        assert "npm run build" in stage_content, "Dockerfile frontend-builder stage does not run 'npm run build'"

    def test_dockerfile_copies_compiled_css(self) -> None:
        """Dockerfile must copy the compiled styles.css from the frontend-builder stage."""
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")
        assert "COPY --from=frontend-builder" in content, (
            "Dockerfile does not copy assets from the frontend-builder stage"
        )
        assert "styles.css" in content, "Dockerfile does not reference the compiled styles.css"


@pytest.mark.unit
class TestDockerfileSystemPackages:
    """Validate that clean builds tolerate transient package mirror failures."""

    def test_apt_indexes_are_retried_and_fail_loudly(self) -> None:
        """Every apt index refresh must retry and reject partial index failures."""
        content = DOCKERFILE_PATH.read_text(encoding="utf-8")
        updates = re.findall(r"apt-get[^\n]*update[^\n]*", content)

        assert len(updates) == 3, "Expected builder, runtime and lite apt index refreshes"
        for command in updates:
            assert "Acquire::Retries=5" in command
            assert "--error-on=any" in command


@pytest.mark.unit
class TestLiteImageLayout:
    """Keep the one-container image small: three content layers, no unused packages."""

    @staticmethod
    def _content() -> str:
        return DOCKERFILE_PATH.read_text(encoding="utf-8")

    def test_lite_image_has_three_content_layers(self) -> None:
        """System, Python packages and app; every further COPY or RUN would add a layer."""
        match = re.search(r"^FROM scratch AS lite\n(.*?)(?=^FROM |\Z)", self._content(), re.MULTILINE | re.DOTALL)
        assert match is not None, "The lite stage must start from scratch"
        steps = re.findall(r"^(?:COPY|ADD|RUN)\b.*$", match.group(1), re.MULTILINE)
        assert steps == [
            "COPY --from=lite-system / /",
            "COPY --from=lite-venv /opt/venv /opt/venv",
            "COPY --from=lite-app /out/ /",
        ]

    def test_unpaper_is_not_installed(self) -> None:
        """unpaper pulls in about 120 MB of video libraries; only `ocrmypdf --clean` needs it."""
        packages = re.search(r'^ARG OCR_PACKAGES="([^"]+)"', self._content(), re.MULTILINE)
        assert packages is not None
        assert "unpaper" not in packages.group(1).split()

        app_sources = (PROJECT_ROOT / "app").rglob("*.py")
        offenders = [str(path) for path in app_sources if re.search(r'"--clean(-final)?"', path.read_text("utf-8"))]
        assert offenders == [], "ocrmypdf --clean needs unpaper in the image"

    def test_only_the_shipped_google_api_is_used(self) -> None:
        """The image keeps the Drive v3 description only; another API would need its file too."""
        calls: set[tuple[str, str]] = set()
        for path in (PROJECT_ROOT / "app").rglob("*.py"):
            source = path.read_text("utf-8")
            if "googleapiclient" in source:
                calls.update(re.findall(r'\bbuild\(\s*"(\w+)",\s*"(\w+)"', source))
        assert calls == {("drive", "v3")}
