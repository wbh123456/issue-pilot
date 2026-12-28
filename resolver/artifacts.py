"""Minimal run-bundle persistence and verified loading."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from resolver.contracts import (
    SCHEMA_VERSION,
    VIEW_ASSISTED,
    VIEW_AUTONOMOUS,
    VIEW_LOCAL,
    BundleError,
    FrozenRepro,
    Patch,
    RepoProfile,
    Verification,
    canonical_json,
    check_result_from_dict,
    frozen_from_dict,
    frozen_to_dict,
    parse_profile_bytes,
    sha256_bytes,
    spec_to_dict,
    to_json_dict,
)

REQUIRED_BASE_FILES = (
    "profile.toml",
    "repro/spec.json",
    "repro/test_repro.py",
)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _reject_links(path: Path) -> None:
    if path.is_symlink():
        raise BundleError(f"bundle path is a link: {path}")


def _safe_join(root: Path, relative: str) -> Path:
    if not relative or relative.startswith("/") or "\\" in relative or ".." in Path(relative).parts:
        raise BundleError(f"illegal bundle path: {relative!r}")
    target = (root / relative).resolve()
    if not _is_relative_to(target, root.resolve()) and target != root.resolve():
        raise BundleError(f"bundle path escapes root: {relative!r}")
    return root / relative


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _hash_file(path: Path) -> str:
    _reject_links(path)
    if not path.is_file():
        raise BundleError(f"missing bundle file: {path}")
    return sha256_bytes(path.read_bytes())


def save_attempt(bundle: Path, attempt: int, patch: Patch, checks: Mapping[str, Any]) -> None:
    bundle = Path(bundle)
    bundle.mkdir(parents=True, exist_ok=True)
    name = f"{attempt:02d}"
    _write_bytes(bundle / "attempts" / f"{name}.patch", patch.data)
    payload = canonical_json(to_json_dict(checks))
    _write_bytes(bundle / "attempts" / f"{name}.checks.json", payload)
    _write_bytes(bundle / "checks.json", payload)


def seal_bundle(
    bundle: Path,
    *,
    manifest: Mapping[str, Any],
    profile_bytes: bytes,
    proof: FrozenRepro | None,
    patch: Patch | None,
    verified: bool,
    extra_files: Mapping[str, bytes] | None = None,
) -> dict[str, Any]:
    bundle = Path(bundle)
    bundle.mkdir(parents=True, exist_ok=True)
    _write_bytes(bundle / "profile.toml", profile_bytes)
    if proof is not None:
        spec_payload = {
            **spec_to_dict(proof.spec),
            "source_sha256": proof.source_sha256,
            "failures": frozen_to_dict(proof)["failures"],
        }
        _write_bytes(bundle / "repro" / "spec.json", canonical_json(spec_payload))
        source = (proof.spec.source or "").encode("utf-8")
        _write_bytes(bundle / "repro" / "test_repro.py", source)
    elif verified:
        raise BundleError("verified bundle requires a frozen reproduction")
    for relative, data in dict(extra_files or {}).items():
        _write_bytes(_safe_join(bundle, relative), data)
    if verified:
        if patch is None:
            raise BundleError("verified bundle requires a patch")
        last = int(manifest.get("last_attempt") or 1)
        attempt_path = bundle / "attempts" / f"{last:02d}.patch"
        if not attempt_path.is_file() or attempt_path.read_bytes() != patch.data:
            raise BundleError("fix.patch must match the last verified candidate")
        _write_bytes(bundle / "fix.patch", patch.data)
    elif (bundle / "fix.patch").exists():
        (bundle / "fix.patch").unlink()

    files: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(bundle):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in filenames:
            path = Path(dirpath) / name
            if path.name == "manifest.json" or path.name.endswith(".tmp"):
                continue
            relative = path.relative_to(bundle).as_posix()
            files[relative] = _hash_file(path)
    sealed = dict(manifest)
    sealed["schema_version"] = SCHEMA_VERSION
    sealed["files"] = files
    sealed["view"] = sealed.get("view") or "local"
    _write_bytes(bundle / "manifest.json", canonical_json(sealed))
    return sealed


@dataclass(frozen=True)
class LoadedBundle:
    bundle: Path
    manifest: Mapping[str, Any]
    profile: RepoProfile
    proof: FrozenRepro
    patch: Patch
    base_sha: str
    view_sha256: str
    image_id: str
    baseline_semantic: Mapping[str, Any]
    candidate_semantic: Mapping[str, Any]


def load_verified_bundle(bundle: Path) -> LoadedBundle:
    root = Path(bundle)
    if not root.is_dir():
        raise BundleError(f"bundle directory is missing: {root}")
    _reject_links(root)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise BundleError("bundle is not sealed")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BundleError(f"manifest is unreadable: {exc}") from exc
    if not isinstance(manifest, dict):
        raise BundleError("manifest must be an object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise BundleError("unsupported bundle schema")
    _require_replay_view(manifest)
    if manifest.get("status") != "VERIFIED":
        raise BundleError("only delivered VERIFIED bundles can be replayed")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise BundleError("manifest file hash table is missing")

    required = list(REQUIRED_BASE_FILES) + ["fix.patch", "checks.json"]
    last = int(manifest.get("last_attempt") or 1)
    required.append(f"attempts/{last:02d}.patch")
    for relative in required:
        if relative not in files:
            raise BundleError(f"manifest is missing {relative}")

    for relative, expected in files.items():
        path = _safe_join(root, str(relative))
        actual = _hash_file(path)
        if actual != expected:
            raise BundleError(f"hash mismatch: {relative}")

    profile = parse_profile_bytes((root / "profile.toml").read_bytes())
    spec_payload = json.loads((root / "repro" / "spec.json").read_text(encoding="utf-8"))
    source = (root / "repro" / "test_repro.py").read_bytes()
    decoded = source.decode("utf-8")
    declared = spec_payload.get("source")
    if declared:
        if declared != decoded:
            raise BundleError("repro source does not match spec")
    elif decoded:
        raise BundleError("repro source does not match spec")
    source_sha = sha256_bytes(source)
    if spec_payload.get("source_sha256") != source_sha:
        raise BundleError("frozen repro source hash mismatch")
    spec_payload = dict(spec_payload)
    spec_payload["source"] = decoded or None
    proof = frozen_from_dict(
        {
            "spec": spec_payload,
            "source_sha256": source_sha,
            "failures": spec_payload.get("failures") or {},
        }
    )
    patch_bytes = (root / "fix.patch").read_bytes()
    attempt_bytes = (root / "attempts" / f"{last:02d}.patch").read_bytes()
    if patch_bytes != attempt_bytes:
        raise BundleError("fix.patch does not match the last candidate")
    patch = Patch(
        data=patch_bytes,
        sha256=sha256_bytes(patch_bytes),
        paths=tuple(manifest.get("changed_paths") or ()),
        tree_sha256=str(manifest.get("tree_sha256") or ""),
    )
    image_id = str(manifest.get("image_id") or "")
    if not image_id:
        raise BundleError("bundle is missing image_id")
    checks_payload = json.loads((root / "checks.json").read_text(encoding="utf-8"))
    baseline = {}
    candidate = {}
    if isinstance(checks_payload, dict):
        baseline_raw = (checks_payload.get("checks") or checks_payload).get("baseline") or {}
        candidate_raw = (checks_payload.get("checks") or checks_payload).get("candidate") or {}
        baseline = _semantic_from_stored(baseline_raw)
        candidate = _semantic_from_stored(candidate_raw)
    return LoadedBundle(
        bundle=root,
        manifest=manifest,
        profile=profile,
        proof=proof,
        patch=patch,
        base_sha=str(manifest.get("base_sha") or ""),
        view_sha256=str(manifest.get("view_sha256") or ""),
        image_id=image_id,
        baseline_semantic=baseline,
        candidate_semantic=candidate,
    )


def _require_replay_view(manifest: Mapping[str, Any]) -> None:
    view = manifest.get("view") or VIEW_LOCAL
    if view not in {VIEW_LOCAL, VIEW_ASSISTED, VIEW_AUTONOMOUS}:
        raise BundleError(f"unsupported view: {view}")
    excluded = manifest.get("excluded_paths") or []
    if not isinstance(excluded, list) or any(not isinstance(item, str) for item in excluded):
        raise BundleError("excluded paths are malformed")
    if view == VIEW_LOCAL and excluded:
        raise BundleError("local view cannot exclude files")
    if view == VIEW_ASSISTED and excluded:
        raise BundleError("assisted view cannot exclude files")
    if view == VIEW_AUTONOMOUS:
        hashes = manifest.get("excluded_hashes")
        if len(excluded) != 1 or not isinstance(hashes, dict) or set(hashes) != set(excluded):
            raise BundleError("autonomous view is missing excluded hashes")


def _semantic_from_stored(payload: Mapping[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {}
    for kind in ("repro", "regression", "lint"):
        item = payload.get(kind) or {}
        if not isinstance(item, dict):
            continue
        result = check_result_from_dict(item) if "nodes" in item or "lint" in item else None
        if result is None:
            continue
        view[kind] = {
            "nodes": dict(result.nodes),
            "fingerprints": dict(result.fingerprints),
            "lint": [
                {
                    "path": finding.path,
                    "code": finding.code,
                    "message": finding.message,
                    "anchor": finding.anchor,
                }
                for finding in result.lint
            ],
            "complete": result.complete,
            "collection_errors": list(result.collection_errors),
        }
    return view


def write_replay_verification(
    *,
    repo: Path,
    bundle: Path,
    result: Verification,
    replay_id: str,
) -> Path:
    bundle = Path(bundle).resolve()
    repo = Path(repo).resolve()
    parent = bundle.parent
    out_dir = parent / f"{bundle.name}.replay-{replay_id}"
    if _is_relative_to(out_dir, repo) or _is_relative_to(out_dir, bundle):
        raise BundleError("replay output must sit outside the repo and bundle")
    if out_dir.exists():
        raise BundleError(f"replay output already exists: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=False)
    payload = {
        "status": result.status,
        "reason": result.reason,
        "outcome": result.outcome,
        "exit_code": result.exit_code,
        "patch_sha256": (result.checks or {}).get("patch_sha256"),
        "checks": to_json_dict(result.checks),
        "delta": to_json_dict(result.delta),
    }
    (out_dir / "verification.json").write_bytes(canonical_json(payload))
    return out_dir / "verification.json"
