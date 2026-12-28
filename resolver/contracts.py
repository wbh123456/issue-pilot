"""Frozen resolver contracts, profile loading, and explicit JSON codecs."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Literal, Mapping, Sequence

FILTER_RULES_VERSION = "1"
SCHEMA_VERSION = 1
REPRO_RELATIVE_PATH = "tests/_resolver/test_repro.py"
VIEW_LOCAL = "local"
VIEW_ASSISTED = "assisted"
VIEW_AUTONOMOUS = "autonomous"
_PUBLIC_VIEWS = frozenset({VIEW_LOCAL, VIEW_ASSISTED, VIEW_AUTONOMOUS})

Outcome = Literal["PASS", "FAIL", "REVIEW", "ERROR"]
HostStatus = Literal["VERIFIED", "FAILED", "NEEDS_HUMAN", "INFRA_ERROR"]
ReplayStatus = Literal["REPLAY_PASS", "REPLAY_FAIL", "NEEDS_HUMAN", "INFRA_ERROR"]
ViewName = Literal["local", "assisted", "autonomous"]
NodeStatus = Literal["PASS", "FAIL", "ERROR", "SKIP", "XFAIL", "XPASS"]

HOST_STATUS: dict[str, HostStatus] = {
    "PASS": "VERIFIED",
    "FAIL": "FAILED",
    "REVIEW": "NEEDS_HUMAN",
    "ERROR": "INFRA_ERROR",
}
REPLAY_STATUS: dict[str, tuple[ReplayStatus, int]] = {
    "PASS": ("REPLAY_PASS", 0),
    "FAIL": ("REPLAY_FAIL", 1),
    "REVIEW": ("NEEDS_HUMAN", 2),
    "ERROR": ("INFRA_ERROR", 3),
}

_PROFILE_KEYS = frozenset(
    {
        "schema_version",
        "image",
        "source_roots",
        "test_roots",
        "python_paths",
        "regression_argv",
        "lint_argv",
        "budget",
    }
)
_BUDGET_KEYS = frozenset(
    {
        "model_calls",
        "total_tokens",
        "wall_seconds",
        "command_seconds",
        "repro_submissions",
        "patch_attempts",
    }
)
_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


class ResolverError(RuntimeError):
    """Base error for resolver input, workspace, or bundle failures."""


class ProfileError(ResolverError):
    """Raised when a repository profile is missing or invalid."""


class WorkspaceError(ResolverError):
    """Raised when a snapshot or patch cannot be created safely."""


class BundleError(ResolverError):
    """Raised when a run bundle is incomplete, damaged, or untrusted."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def freeze_mapping(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if value is None:
        return MappingProxyType({})
    return MappingProxyType({str(key): item for key, item in dict(value).items()})


def _as_plain(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return {key: _as_plain(item) for key, item in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _as_plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, tuple):
        return [_as_plain(item) for item in value]
    if isinstance(value, list):
        return [_as_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _as_plain(item) for key, item in value.items()}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def to_json_dict(value: Any) -> Any:
    return _as_plain(value)


@dataclass(frozen=True)
class Budget:
    model_calls: int
    total_tokens: int
    wall_seconds: int
    command_seconds: int
    repro_submissions: int
    patch_attempts: int


@dataclass(frozen=True)
class RepoProfile:
    schema_version: int
    image: str
    source_roots: tuple[str, ...]
    test_roots: tuple[str, ...]
    python_paths: tuple[str, ...]
    regression_argv: tuple[str, ...]
    lint_argv: tuple[str, ...] | None
    budget: Budget
    raw_bytes: bytes = b""


@dataclass(frozen=True)
class ResolveRequest:
    issue: str
    base_sha: str
    profile: RepoProfile
    view: ViewName


@dataclass(frozen=True)
class PublicView:
    """Public file view. ``referenced`` hashes files removed before the snapshot."""

    name: ViewName
    excluded: tuple[str, ...] = ()
    referenced: Mapping[str, str] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(self, "excluded", tuple(self.excluded))
        object.__setattr__(self, "referenced", freeze_mapping(self.referenced))


def build_public_view(name: str, excluded: Sequence[str] = ()) -> PublicView:
    """Return a view description. Autonomous mode excludes exactly one test file."""
    if name not in _PUBLIC_VIEWS:
        raise WorkspaceError(f"unsupported view: {name}")
    paths = tuple(str(item) for item in excluded)
    if len(set(paths)) != len(paths):
        raise WorkspaceError("duplicate excluded paths")
    for path in paths:
        if (
            not path
            or "\\" in path
            or path.startswith("/")
            or ".." in PurePosixPath(path).parts
            or not path.endswith(".py")
        ):
            raise WorkspaceError(f"illegal excluded path: {path}")
    if name == VIEW_LOCAL and paths:
        raise WorkspaceError("local view cannot exclude files")
    if name == VIEW_ASSISTED and paths:
        raise WorkspaceError("assisted view keeps public tests")
    if name == VIEW_AUTONOMOUS and len(paths) != 1:
        raise WorkspaceError("autonomous view excludes exactly one target file")
    return PublicView(name=name, excluded=paths)  # type: ignore[arg-type]


@dataclass(frozen=True)
class FailureMarker:
    phase: str = "call"
    type: str = "AssertionError"
    message: str | None = None
    line: int | None = None
    file: str | None = None


@dataclass(frozen=True)
class ReproSpec:
    source: str | None
    targets: tuple[str, ...]
    controls: tuple[str, ...]
    evidence: Mapping[str, str]
    markers: Mapping[str, FailureMarker] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", freeze_mapping(self.evidence))
        markers = {
            key: value if isinstance(value, FailureMarker) else FailureMarker(**value)
            for key, value in dict(self.markers).items()
        }
        object.__setattr__(self, "markers", MappingProxyType(markers))
        object.__setattr__(self, "targets", tuple(self.targets))
        object.__setattr__(self, "controls", tuple(self.controls))


@dataclass(frozen=True)
class PhaseRecord:
    outcome: str
    type: str | None = None
    message: str | None = None
    line: int | None = None
    file: str | None = None
    wasxfail: str | None = None


@dataclass(frozen=True)
class NodeReport:
    nodeid: str
    setup: PhaseRecord
    call: PhaseRecord | None = None
    teardown: PhaseRecord | None = None


@dataclass(frozen=True)
class FailureFingerprint:
    phase: str
    type: str
    location: str
    summary: str

    def as_text(self) -> str:
        return f"{self.phase}|{self.type}|{self.location}|{self.summary}"


@dataclass(frozen=True)
class LintFinding:
    path: str
    code: str
    message: str
    line: int
    column: int
    anchor: str = ""
    raw_path: str = ""


@dataclass(frozen=True)
class CheckResult:
    nodes: Mapping[str, str]
    failures: Mapping[str, str]
    lint: tuple[LintFinding, ...]
    complete: bool
    collected: tuple[str, ...] = ()
    reports: tuple[NodeReport, ...] = ()
    collection_errors: tuple[str, ...] = ()
    exit_code: int | None = None
    error: str | None = None
    check_id: str | None = None
    kind: str = ""
    fingerprints: Mapping[str, str] = MappingProxyType({})
    imported_modules: Mapping[str, str] = MappingProxyType({})
    lint_configured: bool = True
    stdout: str = ""
    stderr: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "nodes", freeze_mapping(self.nodes))
        object.__setattr__(self, "failures", freeze_mapping(self.failures))
        object.__setattr__(self, "fingerprints", freeze_mapping(self.fingerprints))
        object.__setattr__(self, "imported_modules", freeze_mapping(self.imported_modules))
        object.__setattr__(self, "lint", tuple(self.lint))
        object.__setattr__(self, "collected", tuple(self.collected))
        object.__setattr__(self, "reports", tuple(self.reports))
        object.__setattr__(self, "collection_errors", tuple(self.collection_errors))


@dataclass(frozen=True)
class FrozenRepro:
    spec: ReproSpec
    source_sha256: str
    failures: Mapping[str, FailureFingerprint]

    def __post_init__(self) -> None:
        frozen = {
            key: value if isinstance(value, FailureFingerprint) else FailureFingerprint(**value)
            for key, value in dict(self.failures).items()
        }
        object.__setattr__(self, "failures", MappingProxyType(frozen))


@dataclass(frozen=True)
class Patch:
    data: bytes
    sha256: str
    paths: tuple[str, ...]
    tree_sha256: str


@dataclass(frozen=True)
class Delta:
    outcome: Outcome
    reason: str
    details: Mapping[str, Any] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", freeze_mapping(self.details))


@dataclass(frozen=True)
class CollectedChecks:
    repro: CheckResult
    regression: CheckResult
    lint: CheckResult


@dataclass(frozen=True)
class ResolveResult:
    status: str
    reason: str
    bundle_dir: Path
    candidate_sha256: str | None
    counters: Mapping[str, Any]
    exit_code: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "counters", freeze_mapping(self.counters))


@dataclass(frozen=True)
class Verification:
    outcome: Outcome
    reason: str
    delta: Mapping[str, Any]
    checks: Mapping[str, Any]
    status: str = ""
    exit_code: int = 3

    def __post_init__(self) -> None:
        object.__setattr__(self, "delta", freeze_mapping(self.delta))
        object.__setattr__(self, "checks", freeze_mapping(self.checks))


def host_status_for(outcome: str) -> HostStatus:
    try:
        return HOST_STATUS[outcome]
    except KeyError as exc:
        raise ResolverError(f"unknown outcome: {outcome}") from exc


def replay_status_for(outcome: str) -> tuple[ReplayStatus, int]:
    try:
        return REPLAY_STATUS[outcome]
    except KeyError as exc:
        raise ResolverError(f"unknown outcome: {outcome}") from exc


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProfileError(f"{label} must be a table")
    return value


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"{label} must be a non-empty string")
    return value


def _require_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ProfileError(f"{label} must be a positive integer")
    return value


def _require_str_list(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ProfileError(f"{label} must be a non-empty array of strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ProfileError(f"{label} must be a non-empty array of strings")
        items.append(item)
    return tuple(items)


def validate_relpath(value: str, *, label: str, allow_dot: bool = False) -> str:
    if not isinstance(value, str) or not value:
        raise ProfileError(f"{label} must be a relative path")
    if "\\" in value:
        raise ProfileError(f"{label} must not contain backslashes: {value!r}")
    if value.startswith("/") or PureWindowsPath(value).drive or (
        len(value) >= 2 and value[1] == ":"
    ):
        raise ProfileError(f"{label} must not be absolute: {value!r}")
    if value == ".":
        if allow_dot:
            return value
        raise ProfileError(f"{label} must not be '.'")
    parts = PurePosixPath(value).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise ProfileError(f"{label} contains an illegal segment: {value!r}")
    if value.startswith("./"):
        raise ProfileError(f"{label} must be normalized: {value!r}")
    return value


def _roots_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    for a in left:
        for b in right:
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


def expected_regression_argv(test_roots: Sequence[str]) -> tuple[str, ...]:
    return ("pytest", *tuple(test_roots), "-q")


def expected_lint_argv(source_roots: Sequence[str]) -> tuple[str, ...]:
    return ("ruff", "check", *tuple(source_roots), "--output-format=json", "--no-cache")


def parse_profile_bytes(data: bytes) -> RepoProfile:
    try:
        payload = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"profile is not valid TOML: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProfileError("profile must be a TOML table")
    unknown = set(payload) - _PROFILE_KEYS
    if unknown:
        raise ProfileError(f"unknown profile fields: {sorted(unknown)}")
    missing = _PROFILE_KEYS - {"lint_argv"} - set(payload)
    if missing:
        raise ProfileError(f"missing profile fields: {sorted(missing)}")

    schema_version = payload.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ProfileError(f"unsupported profile schema_version: {schema_version!r}")

    image = _require_str(payload.get("image"), "image")
    source_roots = tuple(
        validate_relpath(item, label="source_roots")
        for item in _require_str_list(payload.get("source_roots"), "source_roots")
    )
    test_roots = tuple(
        validate_relpath(item, label="test_roots")
        for item in _require_str_list(payload.get("test_roots"), "test_roots")
    )
    python_paths = tuple(
        validate_relpath(item, label="python_paths", allow_dot=True)
        for item in _require_str_list(payload.get("python_paths"), "python_paths")
    )
    if _roots_overlap(source_roots, test_roots):
        raise ProfileError("source_roots and test_roots must not overlap")

    regression_argv = _require_str_list(payload.get("regression_argv"), "regression_argv")
    if regression_argv != expected_regression_argv(test_roots):
        raise ProfileError(
            "regression_argv must be the fixed template "
            f"{list(expected_regression_argv(test_roots))}"
        )

    lint_raw = payload.get("lint_argv")
    lint_argv: tuple[str, ...] | None
    if lint_raw is None:
        lint_argv = None
    else:
        lint_argv = _require_str_list(lint_raw, "lint_argv")
        if lint_argv != expected_lint_argv(source_roots):
            raise ProfileError(
                "lint_argv must be the fixed template "
                f"{list(expected_lint_argv(source_roots))}"
            )
        forbidden = {"--fix", "--output-file", "-p"}
        if any(
            token in forbidden or token.startswith("--output-file") or token.startswith("--fix")
            for token in lint_argv
        ):
            raise ProfileError("lint_argv must not include autofix, plugins, or output paths")

    budget_table = _require_mapping(payload.get("budget"), "budget")
    unknown_budget = set(budget_table) - _BUDGET_KEYS
    if unknown_budget:
        raise ProfileError(f"unknown budget fields: {sorted(unknown_budget)}")
    missing_budget = _BUDGET_KEYS - set(budget_table)
    if missing_budget:
        raise ProfileError(f"missing budget fields: {sorted(missing_budget)}")
    budget = Budget(
        model_calls=_require_positive_int(budget_table["model_calls"], "budget.model_calls"),
        total_tokens=_require_positive_int(budget_table["total_tokens"], "budget.total_tokens"),
        wall_seconds=_require_positive_int(budget_table["wall_seconds"], "budget.wall_seconds"),
        command_seconds=_require_positive_int(
            budget_table["command_seconds"], "budget.command_seconds"
        ),
        repro_submissions=_require_positive_int(
            budget_table["repro_submissions"], "budget.repro_submissions"
        ),
        patch_attempts=_require_positive_int(
            budget_table["patch_attempts"], "budget.patch_attempts"
        ),
    )
    return RepoProfile(
        schema_version=SCHEMA_VERSION,
        image=image,
        source_roots=source_roots,
        test_roots=test_roots,
        python_paths=python_paths,
        regression_argv=regression_argv,
        lint_argv=lint_argv,
        budget=budget,
        raw_bytes=data,
    )


def load_profile(path: Path) -> RepoProfile:
    return parse_profile_bytes(Path(path).read_bytes())


def container_pythonpath(profile: RepoProfile, workspace: str = "/workspace") -> str:
    entries: list[str] = []
    root = workspace.rstrip("/") or "/workspace"
    for item in profile.python_paths:
        if item == ".":
            entries.append(root)
        else:
            entries.append(f"{root}/{item}")
    return ":".join(entries)


def path_is_under_root(path: str, roots: Sequence[str]) -> bool:
    normalized = path.replace("\\", "/").lstrip("./")
    for root in roots:
        if normalized == root or normalized.startswith(root + "/"):
            return True
    return False


def host_cannot_represent(name: str) -> bool:
    if not name or name in {".", ".."}:
        return True
    if any(ord(ch) < 32 for ch in name):
        return True
    if any(ch in '<>:"|?*' for ch in name):
        return True
    if name.endswith(" ") or name.endswith("."):
        return True
    stem = name.split(".")[0].upper()
    return stem in _WINDOWS_RESERVED


def is_credential_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    name = PurePosixPath(normalized).name.lower()
    if name in {".env", ".env.local", ".env.production", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}:
        return True
    if name.endswith(".pem") or name.endswith(".key") or name.endswith(".p12"):
        return True
    parts = {part.lower() for part in PurePosixPath(normalized).parts}
    return ".ssh" in parts


def spec_to_dict(spec: ReproSpec) -> dict[str, Any]:
    return {
        "source": spec.source,
        "targets": list(spec.targets),
        "controls": list(spec.controls),
        "evidence": dict(spec.evidence),
        "markers": {
            key: {
                "phase": marker.phase,
                "type": marker.type,
                "message": marker.message,
                "line": marker.line,
                "file": marker.file,
            }
            for key, marker in spec.markers.items()
        },
    }


def spec_from_dict(payload: Mapping[str, Any]) -> ReproSpec:
    markers = {
        key: FailureMarker(
            phase=str(item.get("phase") or "call"),
            type=str(item.get("type") or "AssertionError"),
            message=item.get("message"),
            line=item.get("line"),
            file=item.get("file"),
        )
        for key, item in dict(payload.get("markers") or {}).items()
    }
    source = payload.get("source")
    if source is not None:
        source = str(source)
        if not source:
            source = None
    return ReproSpec(
        source=source,
        targets=tuple(payload.get("targets") or ()),
        controls=tuple(payload.get("controls") or ()),
        evidence=dict(payload.get("evidence") or {}),
        markers=markers,
    )


def frozen_to_dict(proof: FrozenRepro) -> dict[str, Any]:
    return {
        "spec": spec_to_dict(proof.spec),
        "source_sha256": proof.source_sha256,
        "failures": {
            key: {
                "phase": item.phase,
                "type": item.type,
                "location": item.location,
                "summary": item.summary,
            }
            for key, item in proof.failures.items()
        },
    }


def frozen_from_dict(payload: Mapping[str, Any]) -> FrozenRepro:
    failures = {
        key: FailureFingerprint(
            phase=str(item["phase"]),
            type=str(item["type"]),
            location=str(item["location"]),
            summary=str(item["summary"]),
        )
        for key, item in dict(payload.get("failures") or {}).items()
    }
    return FrozenRepro(
        spec=spec_from_dict(payload["spec"]),
        source_sha256=str(payload["source_sha256"]),
        failures=failures,
    )


def check_result_to_dict(result: CheckResult) -> dict[str, Any]:
    return to_json_dict(result)


def _phase_from_dict(payload: Mapping[str, Any] | None) -> PhaseRecord | None:
    if payload is None:
        return None
    return PhaseRecord(
        outcome=str(payload.get("outcome") or ""),
        type=payload.get("type"),
        message=payload.get("message"),
        line=payload.get("line"),
        file=payload.get("file"),
        wasxfail=payload.get("wasxfail"),
    )


def check_result_from_dict(payload: Mapping[str, Any]) -> CheckResult:
    reports = []
    for item in payload.get("reports") or ():
        setup = _phase_from_dict(item.get("setup") or {"outcome": ""})
        assert setup is not None
        reports.append(
            NodeReport(
                nodeid=str(item["nodeid"]),
                setup=setup,
                call=_phase_from_dict(item.get("call")),
                teardown=_phase_from_dict(item.get("teardown")),
            )
        )
    lint = tuple(
        LintFinding(
            path=str(item["path"]),
            code=str(item["code"]),
            message=str(item["message"]),
            line=int(item.get("line") or 0),
            column=int(item.get("column") or 0),
            anchor=str(item.get("anchor") or ""),
            raw_path=str(item.get("raw_path") or ""),
        )
        for item in payload.get("lint") or ()
    )
    return CheckResult(
        nodes=dict(payload.get("nodes") or {}),
        failures=dict(payload.get("failures") or {}),
        lint=lint,
        complete=bool(payload.get("complete")),
        collected=tuple(payload.get("collected") or ()),
        reports=tuple(reports),
        collection_errors=tuple(payload.get("collection_errors") or ()),
        exit_code=payload.get("exit_code"),
        error=payload.get("error"),
        check_id=payload.get("check_id"),
        kind=str(payload.get("kind") or ""),
        fingerprints=dict(payload.get("fingerprints") or {}),
        imported_modules=dict(payload.get("imported_modules") or {}),
        lint_configured=bool(payload.get("lint_configured", True)),
        stdout=str(payload.get("stdout") or ""),
        stderr=str(payload.get("stderr") or ""),
    )


def verification_to_dict(result: Verification) -> dict[str, Any]:
    return {
        "outcome": result.outcome,
        "reason": result.reason,
        "delta": to_json_dict(result.delta),
        "checks": to_json_dict(result.checks),
        "status": result.status,
        "exit_code": result.exit_code,
    }
