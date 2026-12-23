"""Refuse manifests that could touch anything outside the namespace of the drill (#1664).

    check_manifests.py docuelevate-restore-test docuelevate-prod isolation.yaml restore-pods.yaml app.yaml

The first name is the test namespace, the second is production. Exit code 0: nothing found, 1: refused.
Needs PyYAML. The check reads only and does not talk to the cluster.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

INSIDE = {"Pod", "Service", "Secret", "ConfigMap", "NetworkPolicy", "PersistentVolumeClaim"}
THROWAWAY_VOLUMES = {"emptyDir", "configMap", "secret", "projected", "downwardAPI"}
HOST_ACCESS = ("hostNetwork", "hostPID", "hostIPC")
# Any of these ties a new claim to storage that already exists.
EXISTING_STORAGE = ("volumeName", "dataSource", "dataSourceRef", "selector")


def pod_problems(spec: dict[str, Any], new_claims: set[str]) -> Iterator[str]:
    """Yield what would give a pod access to the node, the cluster or existing storage."""
    for key in HOST_ACCESS:
        if spec.get(key):
            yield f"uses {key}"
    if spec.get("automountServiceAccountToken") is not False:
        yield "gets a token for the cluster (set automountServiceAccountToken: false)"
    for container in (spec.get("initContainers") or []) + (spec.get("containers") or []):
        if (container.get("securityContext") or {}).get("privileged"):
            yield "runs a privileged container"
    for volume in spec.get("volumes") or []:
        claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
        kinds = set(volume) - {"name"}
        if claim is not None:
            if claim not in new_claims:
                yield f"mounts the claim {claim}, which these files do not create"
        elif not kinds <= THROWAWAY_VOLUMES:
            yield f"mounts existing storage ({', '.join(sorted(kinds - THROWAWAY_VOLUMES))})"


def restore_problems(spec: dict[str, Any], namespace: str, production: str) -> Iterator[str]:
    """Yield what a Velero restore would do besides copying secrets into the test namespace."""
    if spec.get("includedNamespaces") != [production] or spec.get("namespaceMapping") != {production: namespace}:
        yield "does not map production, and only production, to the test namespace"
    if spec.get("includedResources") != ["secrets"]:
        yield "restores more than secrets"
    if spec.get("includeClusterResources") is not False:
        yield "may restore cluster-wide objects"
    if spec.get("existingResourcePolicy", "none") != "none":
        yield "may change existing objects"


def check(documents: list[dict[str, Any]], namespace: str, production: str) -> list[str]:
    """Return one line per problem."""
    if namespace == production:
        return ["the test namespace is production"]
    problems = []
    new_claims = {d["metadata"]["name"] for d in documents if d["kind"] == "PersistentVolumeClaim"}
    for document in documents:
        kind, metadata, spec = document["kind"], document["metadata"], document.get("spec") or {}
        found: list[str] = []
        if kind == "Namespace":
            if metadata.get("name") != namespace:
                found.append("is not the test namespace")
        elif kind == "Restore":
            found += restore_problems(spec, namespace, production)
        elif kind not in INSIDE:
            found.append("is a kind that the drill does not need")
        elif metadata.get("namespace") != namespace:
            found.append(f"is meant for the namespace {metadata.get('namespace') or 'of the current context'}")
        if kind == "Pod":
            found += pod_problems(spec, new_claims)
        if kind == "PersistentVolumeClaim":
            found += [f"points to existing storage ({key})" for key in EXISTING_STORAGE if spec.get(key)]
        problems += [f"{kind} {metadata.get('name')}: {text}" for text in found]
    return problems


def main(arguments: list[str]) -> int:
    """Check all files together and print the result."""
    if len(arguments) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    namespace, production, *paths = arguments
    documents = [d for path in paths for d in yaml.safe_load_all(Path(path).read_text("utf-8")) if d]
    problems = check(documents, namespace, production) if documents else ["the files contain nothing"]
    print("\n".join(problems) or f"ok, {len(documents)} objects, all inside {namespace}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
