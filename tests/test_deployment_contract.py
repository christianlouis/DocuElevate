"""Regression tests for Helm, Terraform, and agentic deployment contracts."""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "helm" / "docuelevate"
TERRAFORM = ROOT / "examples" / "terraform" / "kubernetes"


def test_helm_app_version_matches_product_version():
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))
    assert str(chart["appVersion"]) == (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def test_release_automation_keeps_helm_app_version_in_sync():
    metadata_script = (ROOT / "scripts" / "generate_build_metadata.sh").read_text(encoding="utf-8")
    release_workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert 'HELM_CHART="helm/docuelevate/Chart.yaml"' in metadata_script
    assert 'appVersion: "{os.environ["VERSION"]}"' in metadata_script
    assert "helm/docuelevate/Chart.yaml" in release_workflow


def test_release_automation_builds_the_finalized_release_commit():
    ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    ci_text = ci_path.read_text(encoding="utf-8")
    ci_workflow = yaml.safe_load(ci_text)
    release_workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))

    # PyYAML 1.1 parses the unquoted GitHub Actions key `on` as boolean True.
    ci_triggers = ci_workflow.get("on", ci_workflow.get(True, {}))
    assert "workflow_dispatch" in ci_triggers
    assert (
        "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'))"
        in " ".join(ci_workflow["jobs"]["build"]["if"].split())
    )
    assert "update-k8s-manifest" not in ci_workflow["jobs"]
    assert "k8s-cluster-state" not in ci_text
    assert "GH_PAT" not in ci_text

    assert release_workflow["permissions"]["actions"] == "write"
    release_steps = release_workflow["jobs"]["release"]["steps"]
    metadata_index = next(
        index
        for index, step in enumerate(release_steps)
        if step.get("name") == "Update build metadata files if changed"
    )
    dispatch_index, dispatch_step = next(
        (index, step)
        for index, step in enumerate(release_steps)
        if step.get("name") == "Build and deploy the finalized release commit"
    )
    assert metadata_index < dispatch_index
    assert dispatch_step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert dispatch_step["run"] == "gh workflow run ci.yml --ref main"


def test_helm_processes_use_the_configurable_runtime_secret():
    templates = [
        "api-deployment.yaml",
        "worker-deployment.yaml",
        "worker-pdf-tools-deployment.yaml",
        "knowledge-research-worker-deployment.yaml",
        "search-index-worker-deployment.yaml",
        "beat-deployment.yaml",
        "upload-maintenance-worker-deployment.yaml",
        "migration-job.yaml",
    ]
    for template in templates:
        content = (CHART / "templates" / template).read_text(encoding="utf-8")
        assert 'include "docuelevate.secretName"' in content
        assert 'include "docuelevate.fullname" . }}-secret' not in content


def test_helm_upload_control_plane_has_configurable_resources_and_health_checks():
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    beat = (CHART / "templates" / "beat-deployment.yaml").read_text(encoding="utf-8")
    maintenance = (CHART / "templates" / "upload-maintenance-worker-deployment.yaml").read_text(encoding="utf-8")

    assert values["beat"]["resources"]["limits"]["memory"] == "512Mi"
    assert values["uploadMaintenanceWorker"]["resources"]["limits"]["memory"] == "512Mi"
    assert ".Values.imagePullSecrets" in beat and ".Values.beat.podSecurityContext" in beat
    assert ".Values.beat.livenessProbe" in beat
    assert ".Values.uploadMaintenanceWorker.readinessProbe" in maintenance
    assert "--hostname=upload-maintenance@%h" in maintenance


def test_helm_pdf_tools_worker_is_isolated_and_shares_the_persistent_workdir() -> None:
    """The PDF worker uses the same workdir and image as the processor."""
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["pdfToolsWorker"]
    template = (CHART / "templates/worker-pdf-tools-deployment.yaml").read_text(encoding="utf-8")
    assert values["enabled"] is True
    assert values["replicaCount"] == values["concurrency"] == 1
    assert values["resources"]["limits"] == {"cpu": "1", "memory": "1Gi"}
    assert "- pdf_tools" in template and "--concurrency={{ .Values.pdfToolsWorker.concurrency }}" in template
    assert 'include "docuelevate.image"' in template and ".Values.workdir.persistence.existingClaim" in template
    assert "pdf_tools" not in (CHART / "templates/worker-deployment.yaml").read_text(encoding="utf-8")


def test_helm_imap_worker_is_enabled_and_consumes_dedicated_queue_with_workdir():
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    template = (CHART / "templates" / "imap-worker-deployment.yaml").read_text(encoding="utf-8")
    assert values["imapWorker"]["enabled"] is True
    assert values["imapWorker"]["concurrency"] == 1
    assert "imap_polling" in template
    assert "--hostname=imap@%h" in template
    assert ".Values.imapWorker.livenessProbe" in template
    assert ".Values.workdir.persistence.enabled" in template
    assert ".Values.imapWorker.podAnnotations" in template


def test_helm_resolves_broker_and_result_backend_to_a_primary_route():
    helpers = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    runtime_secret = (CHART / "templates" / "runtime-config.yaml").read_text(encoding="utf-8")

    assert 'define "docuelevate.celeryBrokerUrl"' in helpers
    assert 'define "docuelevate.celeryResultBackend"' in helpers
    assert 'include "docuelevate.redisUrl" .' in helpers
    assert 'CELERY_BROKER_URL: {{ include "docuelevate.celeryBrokerUrl" . | quote }}' in runtime_secret
    assert 'CELERY_RESULT_BACKEND: {{ include "docuelevate.celeryResultBackend" . | quote }}' in runtime_secret


def test_agentic_helm_hook_plans_before_apply_and_scopes_setup_credentials():
    template = (CHART / "templates" / "agentic-setup.yaml").read_text(encoding="utf-8")
    plan = "python -m app.agentic_setup plan /config/setup.json"
    apply = "python -m app.agentic_setup apply /config/setup.json"
    assert template.index(plan) < template.index(apply)
    assert '"helm.sh/hook": post-install,post-upgrade' in template
    assert ".Values.agenticSetup.existingSecret" in template

    for template_name in ("api-deployment.yaml", "worker-deployment.yaml"):
        long_running_template = (CHART / "templates" / template_name).read_text(encoding="utf-8")
        assert "agenticSetup.existingSecret" not in long_running_template


def test_terraform_accepts_secret_names_but_not_secret_values():
    variables = (TERRAFORM / "variables.tf").read_text(encoding="utf-8")
    main = (TERRAFORM / "main.tf").read_text(encoding="utf-8")
    assert 'variable "bootstrap_secret_name"' in variables
    assert 'variable "setup_secret_name"' in variables
    assert 'variable "database_url"' not in variables.lower()
    assert 'variable "session_secret"' not in variables.lower()
    assert "existingSecret = var.bootstrap_secret_name" in main
    assert "existingSecret = var.setup_secret_name" in main


def test_terraform_guards_environment_identity_and_agentic_secret_boundary():
    main = (TERRAFORM / "main.tf").read_text(encoding="utf-8")
    outputs = (TERRAFORM / "outputs.tf").read_text(encoding="utf-8")

    assert 'environment_name_pattern = "(^|-)${lower(var.environment)}(-|$)"' in main
    assert "can(regex(local.environment_name_pattern, lower(var.release_name)))" in main
    assert "can(regex(local.environment_name_pattern, lower(var.namespace)))" in main
    assert 'lower(var.image_tag) != "latest"' in main
    assert '!local.agentic_setup_enabled || trimspace(var.setup_secret_name) != ""' in main
    assert 'output "readiness_url"' in outputs
    assert 'output "deployed_image"' in outputs


def test_ci_runs_real_terraform_validation_before_building_images():
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    terraform_job = workflow["jobs"]["terraform-validate"]

    run_commands = [step.get("run", "") for step in terraform_job["steps"]]
    assert "terraform fmt -check -recursive examples/terraform" in run_commands
    assert "terraform -chdir=examples/terraform/kubernetes init -backend=false -input=false" in run_commands
    assert "terraform -chdir=examples/terraform/kubernetes validate" in run_commands
    checkout = terraform_job["steps"][0]
    assert checkout["with"]["persist-credentials"] is False
    assert "terraform-validate" in workflow["jobs"]["build"]["needs"]
