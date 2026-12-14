"""Fail-closed static review of the Kubernetes deployment assets.

The manifests are review-ready, not approved. This checker enforces the
mechanical invariants a human reviewer should never have to re-check: no
``:latest`` image, no privileged or host-namespace pod, restricted Pod Security,
read-only roots, no privilege escalation, every referenced resource present and
a default-deny egress NetworkPolicy.

It is intentionally conservative and dependency-free beyond PyYAML.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import yaml


class ManifestError(Exception):
    """A deployment manifest violates a required invariant."""


def _load(path: Path) -> list[dict[str, Any]]:
    try:
        documents = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        msg = f"{path.name} is not valid YAML: {exc}"
        raise ManifestError(msg) from exc
    return [item for item in documents if isinstance(item, dict)]


def _pod_spec(document: dict[str, Any]) -> dict[str, Any] | None:
    kind = document.get("kind")
    spec = document.get("spec")
    if not isinstance(spec, dict):
        return None
    if kind == "CronJob":
        job = spec.get("jobTemplate")
        if not isinstance(job, dict):
            return None
        job_spec = job.get("spec")
        if not isinstance(job_spec, dict):
            return None
        template = job_spec.get("template")
    elif kind in {"Deployment", "StatefulSet", "DaemonSet", "Job", "ReplicaSet"}:
        template = spec.get("template")
    else:
        return None
    if not isinstance(template, dict):
        return None
    pod = template.get("spec")
    return pod if isinstance(pod, dict) else None


def check_directory(root: Path) -> list[str]:
    """Return a list of reviewed facts; raise on the first violation."""

    if not root.is_dir():
        msg = f"manifest directory does not exist: {root}"
        raise ManifestError(msg)
    files = sorted(root.glob("*.yaml"))
    if not files:
        msg = f"no YAML manifests found in {root}"
        raise ManifestError(msg)

    parsed = {path.name: _load(path) for path in files}
    facts: list[str] = []

    kustomization = parsed.get("kustomization.yaml", [])
    if len(kustomization) != 1:
        msg = "kustomization.yaml must contain exactly one document"
        raise ManifestError(msg)
    resources = kustomization[0].get("resources")
    if not isinstance(resources, list) or not resources:
        msg = "kustomization.yaml must list resources"
        raise ManifestError(msg)
    names = {path.name for path in files}
    for resource in resources:
        if not isinstance(resource, str):
            msg = "kustomization resources must be file name strings"
            raise ManifestError(msg)
        if resource not in names:
            msg = f"kustomization references a missing file: {resource}"
            raise ManifestError(msg)
        if "example" in resource:
            msg = f"example manifests must not be part of kustomization: {resource}"
            raise ManifestError(msg)
    facts.append(f"kustomization references {len(resources)} existing resources")

    for filename, documents in parsed.items():
        for document in documents:
            name = (document.get("metadata") or {}).get("name", filename)
            pod = _pod_spec(document)
            if pod is None:
                continue
            if pod.get("hostNetwork") or pod.get("hostPID") or pod.get("hostIPC"):
                msg = f"{filename}:{name} must not use host namespaces"
                raise ManifestError(msg)
            security = pod.get("securityContext")
            if not isinstance(security, dict) or security.get("runAsNonRoot") is not True:
                msg = f"{filename}:{name} must run as non-root"
                raise ManifestError(msg)
            containers = list(pod.get("containers") or []) + list(pod.get("initContainers") or [])
            if not containers:
                msg = f"{filename}:{name} has no containers"
                raise ManifestError(msg)
            for container in containers:
                if not isinstance(container, dict):
                    continue
                image = container.get("image")
                if not isinstance(image, str) or not image:
                    msg = f"{filename}:{name} has a container without an image"
                    raise ManifestError(msg)
                if image.endswith(":latest"):
                    msg = f"{filename}:{name} must not use a floating :latest tag"
                    raise ManifestError(msg)
                context = container.get("securityContext")
                if not isinstance(context, dict):
                    msg = f"{filename}:{name} container has no securityContext"
                    raise ManifestError(msg)
                if context.get("allowPrivilegeEscalation") is not False:
                    msg = f"{filename}:{name} must disable privilege escalation"
                    raise ManifestError(msg)
                if context.get("readOnlyRootFilesystem") is not True:
                    msg = f"{filename}:{name} must use a read-only root filesystem"
                    raise ManifestError(msg)
                if context.get("privileged") is True:
                    msg = f"{filename}:{name} must not be privileged"
                    raise ManifestError(msg)
            facts.append(f"{filename}:{name} pod security checked")

    namespace = parsed.get("namespace.yaml", [])
    if not namespace:
        msg = "namespace.yaml is required"
        raise ManifestError(msg)
    labels = (namespace[0].get("metadata") or {}).get("labels") or {}
    if labels.get("pod-security.kubernetes.io/enforce") != "restricted":
        msg = "namespace must enforce the restricted Pod Security Standard"
        raise ManifestError(msg)
    facts.append("namespace enforces restricted Pod Security")

    network_policies = [
        document
        for documents in parsed.values()
        for document in documents
        if document.get("kind") == "NetworkPolicy"
    ]
    if not network_policies:
        msg = "a NetworkPolicy is required"
        raise ManifestError(msg)
    if not any(
        (policy.get("spec") or {}).get("podSelector") == {}
        and "Egress" in ((policy.get("spec") or {}).get("policyTypes") or [])
        for policy in network_policies
    ):
        msg = "a default-deny egress NetworkPolicy is required"
        raise ManifestError(msg)
    facts.append(f"{len(network_policies)} network policies including default-deny egress")

    return facts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("deploy/kubernetes"))
    args = parser.parse_args(argv)
    try:
        facts = check_directory(args.root)
    except ManifestError as exc:
        sys.stderr.write(f"deployment manifest check FAILED: {exc}\n")
        return 1
    for fact in facts:
        sys.stdout.write(f"ok: {fact}\n")
    sys.stdout.write(f"deployment manifest check PASSED ({len(facts)} invariants)\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
