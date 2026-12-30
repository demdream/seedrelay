#!/usr/bin/env python3
"""Deterministic fail-closed validation for SeedRelay V2 beta promotion."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path
from typing import Any

APPROVED_REPO = "demdream/seedrelay"
APPROVED_WORKFLOW_PATH = ".github/workflows/publish-v2-beta.yml"
APPROVED_IMAGE_SOURCE = "https://github.com/demdream/seedrelay"
APPROVED_USER = "99:100"
APPROVED_ARCH = "amd64"
STAGED_ARTIFACT_NAME = "seedrelay-v2-staged-image"

IMAGE_TAG_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_PREFIXED_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA256_LINE_RE = re.compile(r"^([0-9a-f]{64})  seedrelay-v2-amd64\.tar$")


class PromotionValidationError(RuntimeError):
    """Raised when workflow provenance or staged OCI image metadata fails checks."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PromotionValidationError(message)


def expected_branch_for_ref(ref: str) -> str:
    if ref == "refs/heads/main":
        return "main"
    if ref.startswith("refs/tags/v") and len(ref) > len("refs/tags/v"):
        branch = ref[len("refs/tags/") :]
        if not any(ch.isspace() for ch in branch):
            return branch
    raise PromotionValidationError(f"Unapproved ref: {ref!r}")


def verify_source_run(
    *,
    run_payload: dict[str, Any],
    jobs_payload: dict[str, Any],
    artifacts_payload: dict[str, Any],
    source_run_id: str,
    current_run_id: str | None,
    expected_repo: str,
    expected_ref: str,
    expected_sha: str,
) -> dict[str, Any]:
    _require(expected_repo == APPROVED_REPO, f"Unapproved repository: {expected_repo!r}")
    _require(
        isinstance(source_run_id, str) and bool(re.fullmatch(r"[1-9][0-9]*", source_run_id)),
        f"Invalid source_run_id: {source_run_id!r}",
    )
    run_id = int(source_run_id)
    if current_run_id:
        _require(
            bool(re.fullmatch(r"[1-9][0-9]*", current_run_id)),
            f"Invalid current_run_id: {current_run_id!r}",
        )
        _require(run_id != int(current_run_id), "source_run_id cannot reference current run")

    expected_branch = expected_branch_for_ref(expected_ref)
    _require(
        isinstance(expected_sha, str) and SHA40_RE.fullmatch(expected_sha) is not None,
        f"Invalid expected_sha: {expected_sha!r}",
    )

    _require(isinstance(run_payload, dict), "Invalid workflow run payload")
    _require(run_payload.get("id") == run_id, "Workflow run ID mismatch")
    _require(
        run_payload.get("path") == APPROVED_WORKFLOW_PATH,
        f"Unexpected source workflow: {run_payload.get('path')!r}",
    )
    _require(
        run_payload.get("event") == "workflow_dispatch",
        f"Unexpected source workflow event: {run_payload.get('event')!r}",
    )
    _require(
        run_payload.get("status") == "completed",
        f"Source workflow run not completed: {run_payload.get('status')!r}",
    )
    _require(
        run_payload.get("conclusion") == "success",
        f"Source workflow run conclusion is not success: {run_payload.get('conclusion')!r}",
    )
    for repo_key in ("repository", "head_repository"):
        repo_obj = run_payload.get(repo_key)
        if repo_obj is not None:
            _require(
                isinstance(repo_obj, dict) and repo_obj.get("full_name") == expected_repo,
                f"Repository mismatch in {repo_key}: {repo_obj!r}",
            )
    _require(
        run_payload.get("head_branch") == expected_branch,
        f"Source run branch/tag {run_payload.get('head_branch')!r} != {expected_branch!r}",
    )
    _require(
        run_payload.get("head_sha") == expected_sha,
        f"Source run SHA {run_payload.get('head_sha')!r} != {expected_sha!r}",
    )

    _require(isinstance(jobs_payload, dict), "Invalid workflow jobs payload")
    jobs = jobs_payload.get("jobs")
    _require(isinstance(jobs, list), "Missing jobs list in workflow jobs payload")
    stage_jobs = [j for j in jobs if isinstance(j, dict) and j.get("name") == "stage-and-verify"]
    _require(len(stage_jobs) == 1, "Expected exactly one stage-and-verify job in source run")
    stage_job = stage_jobs[0]
    _require(
        stage_job.get("status") == "completed" and stage_job.get("conclusion") == "success",
        f"stage-and-verify job did not succeed: {stage_job!r}",
    )

    _require(isinstance(artifacts_payload, dict), "Invalid workflow artifacts payload")
    artifacts = artifacts_payload.get("artifacts")
    _require(isinstance(artifacts, list), "Missing artifacts list in workflow artifacts payload")
    matching_artifacts = [
        a for a in artifacts if isinstance(a, dict) and a.get("name") == STAGED_ARTIFACT_NAME
    ]
    _require(len(matching_artifacts) == 1, "Expected exactly one staged image artifact")
    artifact = matching_artifacts[0]
    _require(artifact.get("expired") is False, "Staged image artifact is expired")
    wf_run = artifact.get("workflow_run")
    if wf_run is not None:
        _require(
            isinstance(wf_run, dict) and wf_run.get("id") == run_id,
            "Staged artifact workflow_run.id mismatch",
        )

    return {
        "source_run_id": run_id,
        "workflow_path": APPROVED_WORKFLOW_PATH,
        "head_branch": expected_branch,
        "head_sha": expected_sha,
    }


def _read_regular_file(path: Path) -> bytes:
    _require(not path.is_symlink() and path.is_file(), f"Unsafe or missing file: {path}")
    return path.read_bytes()


def _verified_manifest_id(
    outer: tarfile.TarFile, entry: dict[str, Any], config_id: str, config_size: int
) -> str:
    """Bind a containerd manifest ID to the same config and layers in the Docker tar."""
    try:
        index_member = outer.getmember("index.json")
    except KeyError:
        raise PromotionValidationError("Containerd image ID requires an OCI index") from None
    _require(index_member.isfile(), "Invalid OCI index")
    index = json.loads(outer.extractfile(index_member).read())
    manifests = index.get("manifests") if isinstance(index, dict) else None
    _require(isinstance(manifests, list) and len(manifests) == 1, "Expected one OCI manifest")
    descriptor = manifests[0]
    _require(isinstance(descriptor, dict), "Invalid OCI manifest descriptor")
    digest = descriptor.get("digest")
    _require(
        isinstance(digest, str) and SHA256_PREFIXED_RE.fullmatch(digest) is not None,
        "Invalid OCI manifest digest",
    )
    _require(
        descriptor.get("mediaType")
        in (
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ),
        "Unsupported OCI manifest media type",
    )
    try:
        member = outer.getmember("blobs/sha256/" + digest.split(":", 1)[1])
    except KeyError:
        raise PromotionValidationError("Missing OCI manifest blob") from None
    _require(member.isfile(), "Invalid OCI manifest blob")
    raw = outer.extractfile(member).read()
    _require(
        len(raw) == descriptor.get("size")
        and "sha256:" + hashlib.sha256(raw).hexdigest() == digest,
        "OCI manifest digest or size mismatch",
    )
    manifest = json.loads(raw)
    _require(isinstance(manifest, dict), "Invalid OCI manifest")
    config = manifest.get("config")
    _require(
        isinstance(config, dict)
        and config.get("digest") == config_id
        and config.get("size") == config_size,
        "OCI manifest does not reference the verified image config",
    )
    layers = manifest.get("layers")
    _require(isinstance(layers, list), "Missing OCI manifest layers")
    paths = []
    for layer in layers:
        digest_layer = layer.get("digest") if isinstance(layer, dict) else None
        _require(
            isinstance(digest_layer, str)
            and SHA256_PREFIXED_RE.fullmatch(digest_layer) is not None,
            "Invalid OCI layer digest",
        )
        paths.append("blobs/sha256/" + digest_layer.split(":", 1)[1])
    _require(paths == entry.get("Layers"), "OCI manifest layer list differs from Docker manifest")
    return digest


def verify_staged_image(
    *,
    staged_dir: Path,
    expected_sha: str,
    expected_version: str,
    expected_source: str = APPROVED_IMAGE_SOURCE,
    inspected_image: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _require(
        isinstance(expected_sha, str) and SHA40_RE.fullmatch(expected_sha) is not None,
        f"Invalid expected_sha: {expected_sha!r}",
    )
    _require(
        isinstance(expected_version, str)
        and expected_version != "latest"
        and IMAGE_TAG_RE.fullmatch(expected_version) is not None,
        f"Invalid expected_version: {expected_version!r}",
    )
    _require(
        expected_source == APPROVED_IMAGE_SOURCE,
        f"Invalid expected_source: {expected_source!r}",
    )

    staged_dir = Path(staged_dir)
    tar_path = staged_dir / "seedrelay-v2-amd64.tar"
    sha_path = staged_dir / "seedrelay-v2-amd64.tar.sha256"
    id_path = staged_dir / "seedrelay-v2-amd64.image-id"

    tar_bytes = _read_regular_file(tar_path)
    sha_line = _read_regular_file(sha_path).decode("utf-8").strip()
    m = SHA256_LINE_RE.fullmatch(sha_line)
    _require(m is not None, "Invalid seedrelay-v2-amd64.tar.sha256 format")
    actual_tar_sha = hashlib.sha256(tar_bytes).hexdigest()
    _require(actual_tar_sha == m.group(1), "Staged tar SHA256 mismatch")

    expected_image_id = _read_regular_file(id_path).decode("utf-8").strip()
    _require(
        SHA256_PREFIXED_RE.fullmatch(expected_image_id) is not None,
        "Invalid seedrelay-v2-amd64.image-id format",
    )

    with tarfile.open(tar_path, "r:*") as outer:
        manifest_member = outer.getmember("manifest.json")
        _require(manifest_member.isfile(), "Invalid manifest.json in staged tar")
        manifest = json.loads(outer.extractfile(manifest_member).read().decode("utf-8"))
        _require(isinstance(manifest, list) and len(manifest) == 1, "Expected single image in tar")
        entry = manifest[0]
        cfg_name = entry.get("Config")
        _require(isinstance(cfg_name, str) and bool(cfg_name), "Missing Config in tar manifest")
        cfg_member = outer.getmember(cfg_name)
        _require(cfg_member.isfile(), "Missing image config blob in staged tar")
        cfg_bytes = outer.extractfile(cfg_member).read()

        actual_config_id = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()
        if expected_image_id != actual_config_id:
            manifest_id = _verified_manifest_id(outer, entry, actual_config_id, len(cfg_bytes))
            _require(
                expected_image_id == manifest_id,
                f"Tar OCI manifest digest {manifest_id} != {expected_image_id}",
            )

    cfg_json = json.loads(cfg_bytes.decode("utf-8"))
    _require(
        cfg_json.get("architecture") == APPROVED_ARCH,
        f"Unexpected OCI architecture: {cfg_json.get('architecture')!r}",
    )
    cfg = cfg_json.get("config") or {}
    _require(cfg.get("User") == APPROVED_USER, f"Unexpected OCI User: {cfg.get('User')!r}")
    labels = cfg.get("Labels") or {}
    actual_rev = labels.get("org.opencontainers.image.revision")
    _require(
        actual_rev == expected_sha,
        f"OCI revision mismatch: {actual_rev!r} != {expected_sha!r}",
    )
    actual_ver = labels.get("org.opencontainers.image.version")
    _require(
        actual_ver == expected_version,
        f"OCI version mismatch: {actual_ver!r} != {expected_version!r}",
    )
    actual_src = labels.get("org.opencontainers.image.source")
    _require(
        actual_src == expected_source,
        f"OCI source mismatch: {actual_src!r} != {expected_source!r}",
    )

    if inspected_image is not None:
        _require(
            inspected_image.get("Id") == expected_image_id,
            f"Loaded image ID {inspected_image.get('Id')!r} != {expected_image_id!r}",
        )
        loaded_arch = inspected_image.get("Architecture")
        _require(
            loaded_arch == APPROVED_ARCH,
            f"Loaded image architecture {loaded_arch!r} != {APPROVED_ARCH!r}",
        )
        loaded_cfg = inspected_image.get("Config") or {}
        _require(
            loaded_cfg.get("User") == APPROVED_USER,
            f"Loaded image User {loaded_cfg.get('User')!r} != {APPROVED_USER!r}",
        )
        loaded_labels = loaded_cfg.get("Labels") or {}
        _require(
            loaded_labels.get("org.opencontainers.image.revision") == expected_sha,
            "Loaded OCI revision label mismatch",
        )
        _require(
            loaded_labels.get("org.opencontainers.image.version") == expected_version,
            "Loaded OCI version label mismatch",
        )
        _require(
            loaded_labels.get("org.opencontainers.image.source") == expected_source,
            "Loaded OCI source label mismatch",
        )

    return {
        "image_id": expected_image_id,
        "config_digest": actual_config_id,
        "tar_sha256": actual_tar_sha,
        "revision": labels["org.opencontainers.image.revision"],
        "version": labels["org.opencontainers.image.version"],
        "source": labels["org.opencontainers.image.source"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("verify-run")
    p_run.add_argument("--run-json", type=Path, required=True)
    p_run.add_argument("--jobs-json", type=Path, required=True)
    p_run.add_argument("--artifacts-json", type=Path, required=True)
    p_run.add_argument("--source-run-id", required=True)
    p_run.add_argument("--current-run-id", default="")
    p_run.add_argument("--expected-repo", required=True)
    p_run.add_argument("--expected-ref", required=True)
    p_run.add_argument("--expected-sha", required=True)

    p_img = sub.add_parser("verify-image")
    p_img.add_argument("--staged-dir", type=Path, required=True)
    p_img.add_argument("--inspect-json", type=Path, default=None)
    p_img.add_argument("--expected-sha", required=True)
    p_img.add_argument("--expected-version", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "verify-run":
            result = verify_source_run(
                run_payload=json.loads(args.run_json.read_text(encoding="utf-8")),
                jobs_payload=json.loads(args.jobs_json.read_text(encoding="utf-8")),
                artifacts_payload=json.loads(args.artifacts_json.read_text(encoding="utf-8")),
                source_run_id=args.source_run_id,
                current_run_id=args.current_run_id or None,
                expected_repo=args.expected_repo,
                expected_ref=args.expected_ref,
                expected_sha=args.expected_sha,
            )
        else:
            inspected = None
            if args.inspect_json is not None:
                raw_inspect = json.loads(args.inspect_json.read_text(encoding="utf-8"))
                inspected = raw_inspect[0] if isinstance(raw_inspect, list) else raw_inspect
            result = verify_staged_image(
                staged_dir=args.staged_dir,
                expected_sha=args.expected_sha,
                expected_version=args.expected_version,
                inspected_image=inspected,
            )
    except PromotionValidationError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1

    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
