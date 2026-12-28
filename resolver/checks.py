"""Collect structured pytest and Ruff evidence from isolated check copies."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from harness.limits import MAX_TOOL_OUTPUT
from resolver.contracts import (
    REPRO_RELATIVE_PATH,
    CheckResult,
    CollectedChecks,
    FrozenRepro,
    LintFinding,
    NodeReport,
    PhaseRecord,
    RepoProfile,
    ReproSpec,
    container_pythonpath,
    sha256_bytes,
)
from resolver.workspace import _rmtree
from sandbox.image import DEFAULT_IMAGE, DockerPreflightError, inspect_image
from sandbox.runner import SandboxError, SandboxRunner

RESULTS_PYTEST = "pytest.json"
RESULTS_RUFF = "ruff.json"
OBSERVER_PLUGIN = "issue_pilot_observer"
_ADDR_RE = re.compile(r" at 0x[0-9a-fA-F]+")


class CheckError(RuntimeError):
    """Infrastructure or incomplete-evidence failure while collecting checks."""


class BudgetClock:
    def __init__(self, wall_seconds: float, command_seconds: float) -> None:
        self.wall_seconds = float(wall_seconds)
        self.command_seconds = float(command_seconds)
        self.started = time.monotonic()

    def remaining(self) -> float:
        return self.wall_seconds - (time.monotonic() - self.started)

    def command_timeout(self) -> float:
        remaining = self.remaining()
        if remaining <= 0:
            raise CheckError("BUDGET_EXHAUSTED")
        return min(self.command_seconds, remaining)


def _is_regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _read_json_file(path: Path) -> Any:
    if not _is_regular_file(path):
        raise CheckError(f"missing result file: {path.name}")
    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckError(f"invalid result file {path.name}: {exc}") from exc


def _phase_from_payload(payload: Any) -> PhaseRecord | None:
    if not payload:
        return None
    if not isinstance(payload, dict):
        raise CheckError("phase record must be an object")
    line = payload.get("line")
    return PhaseRecord(
        outcome=str(payload.get("outcome") or ""),
        type=payload.get("type"),
        message=payload.get("message"),
        line=int(line) if isinstance(line, int) else None,
        file=payload.get("file"),
        wasxfail=payload.get("wasxfail"),
    )


def _relative_location(path: str | None, workspace_roots: tuple[str, ...]) -> str:
    if not path:
        return ""
    text = str(path).replace("\\", "/")
    for root in workspace_roots:
        prefix = root.rstrip("/") + "/"
        if text.startswith(prefix):
            return text[len(prefix) :]
        if text == root.rstrip("/"):
            return ""
    if "/workspace/" in text:
        return text.split("/workspace/", 1)[1]
    return Path(text).name


def normalize_summary(message: str | None, *, temp_roots: tuple[str, ...] = ()) -> str:
    text = " ".join(str(message or "").split())
    for root in temp_roots:
        if root:
            text = text.replace(root, "<tmp>")
            text = text.replace(root.replace("\\", "/"), "<tmp>")
    return _ADDR_RE.sub(" at 0xADDR", text)


def fingerprint_for(report: NodeReport, *, temp_roots: tuple[str, ...] = ()) -> str:
    phase = "call"
    record = report.call
    if report.setup.outcome != "passed":
        phase = "setup"
        record = report.setup
    elif report.call is None or report.call.outcome != "failed":
        if report.teardown is not None and report.teardown.outcome == "failed":
            phase = "teardown"
            record = report.teardown
    record = record or report.setup
    location = _relative_location(record.file, ("/workspace", *temp_roots))
    summary = normalize_summary(record.message, temp_roots=temp_roots)
    exc_type = record.type or ""
    return f"{phase}|{exc_type}|{location}|{summary}"


def classify_node(report: NodeReport) -> tuple[str, str | None]:
    setup = report.setup
    if setup.outcome == "skipped" or setup.wasxfail:
        status = "XFAIL" if setup.wasxfail and setup.outcome == "skipped" else "SKIP"
        if setup.wasxfail and setup.outcome == "failed":
            status = "XFAIL"
        return status, fingerprint_for(report)
    if setup.outcome == "failed":
        return "ERROR", fingerprint_for(report)
    if setup.outcome != "passed":
        return "ERROR", fingerprint_for(report)
    if report.call is None or report.teardown is None:
        raise CheckError(f"incomplete phases for {report.nodeid}")
    call = report.call
    teardown = report.teardown
    if call.wasxfail or setup.wasxfail:
        if call.outcome == "skipped" or call.outcome == "failed":
            return "XFAIL", fingerprint_for(report)
        if call.outcome == "passed":
            return "XPASS", None
    if call.outcome == "skipped":
        return "SKIP", fingerprint_for(report)
    if call.outcome == "failed":
        kind = "FAIL" if (call.type or "") == "AssertionError" else "ERROR"
        return kind, fingerprint_for(report)
    if call.outcome != "passed":
        return "ERROR", fingerprint_for(report)
    if teardown.outcome != "passed":
        return "ERROR", fingerprint_for(report)
    return "PASS", None


def parse_pytest_report(
    payload: Any,
    *,
    check_id: str,
    exit_code: int,
    kind: str,
    temp_roots: tuple[str, ...] = (),
    stdout: str = "",
    stderr: str = "",
) -> CheckResult:
    if not isinstance(payload, dict):
        return CheckResult(
            nodes={},
            failures={},
            lint=(),
            complete=False,
            error="pytest report is not an object",
            check_id=check_id,
            kind=kind,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )
    errors: list[str] = []
    if payload.get("schema_version") != 1:
        errors.append("unsupported pytest schema")
    if payload.get("check_id") != check_id:
        errors.append("check_id mismatch")
    if payload.get("finished") is not True:
        errors.append("pytest session did not finish")
    if int(payload.get("exitstatus", -1)) != int(exit_code):
        errors.append("exit code does not match report")
    collected = payload.get("collected") or []
    if not isinstance(collected, list) or any(not isinstance(item, str) for item in collected):
        errors.append("collected list is invalid")
        collected = []
    if len(collected) != len(set(collected)):
        errors.append("duplicate collected node ids")
    collection_errors = []
    for item in payload.get("collection_errors") or []:
        if isinstance(item, dict):
            collection_errors.append(str(item.get("nodeid") or item.get("message") or "error"))
        else:
            collection_errors.append(str(item))
    reports: list[NodeReport] = []
    seen: set[str] = set()
    for item in payload.get("reports") or []:
        if not isinstance(item, dict) or not item.get("nodeid"):
            errors.append("invalid node report")
            continue
        nodeid = str(item["nodeid"])
        if nodeid in seen:
            errors.append(f"duplicate report for {nodeid}")
        seen.add(nodeid)
        setup = _phase_from_payload(item.get("setup"))
        if setup is None:
            errors.append(f"missing setup for {nodeid}")
            continue
        reports.append(
            NodeReport(
                nodeid=nodeid,
                setup=setup,
                call=_phase_from_payload(item.get("call")),
                teardown=_phase_from_payload(item.get("teardown")),
            )
        )
    nodes: dict[str, str] = {}
    failures: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    try:
        for report in reports:
            status, fingerprint = classify_node(report)
            nodes[report.nodeid] = status
            if fingerprint and status != "PASS":
                fingerprints[report.nodeid] = fingerprint
                failures[report.nodeid] = fingerprint
    except CheckError as exc:
        errors.append(str(exc))
    if set(collected) != set(nodes) and not collection_errors:
        errors.append("reports do not cover the collected node list")
    failed_like = {node for node, status in nodes.items() if status in {"FAIL", "ERROR"}}
    if exit_code == 0 and failed_like:
        errors.append("pytest exit 0 contradicts failing nodes")
    if exit_code == 1 and not failed_like and not collection_errors:
        # xfail/skip-only suites can still exit 0; exit 1 needs a failure or collect error
        if not any(status in {"FAIL", "ERROR", "XPASS"} for status in nodes.values()):
            errors.append("pytest exit 1 without failing nodes")
    if exit_code not in {0, 1} and not collection_errors:
        errors.append(f"pytest exited {exit_code}")
    imported = payload.get("imported_modules") or {}
    if not isinstance(imported, dict):
        errors.append("imported_modules must be an object")
        imported = {}
    for name, path in imported.items():
        text = str(path).replace("\\", "/")
        if name == "app" or str(name).startswith("app."):
            if "/workspace/" not in f"/{text}" and not text.startswith("/workspace"):
                # Windows local observer tests use host paths; Docker uses /workspace.
                if "site-packages" in text or text.startswith("/usr/"):
                    errors.append(f"module {name} loaded from outside the snapshot: {path}")
    complete = not errors and not (exit_code not in {0, 1})
    if collection_errors:
        complete = not errors
    return CheckResult(
        nodes=nodes,
        failures=failures,
        lint=(),
        complete=complete and not errors,
        collected=tuple(collected),
        reports=tuple(reports),
        collection_errors=tuple(collection_errors),
        exit_code=exit_code,
        error="; ".join(errors) if errors else None,
        check_id=check_id,
        kind=kind,
        fingerprints=fingerprints,
        imported_modules={str(k): str(v) for k, v in imported.items()},
        stdout=stdout,
        stderr=stderr,
    )


def _anchor_for(root: Path, relative: str, line: int) -> str:
    path = root.joinpath(*PurePosixPath(relative).parts)
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    if line < 1 or line > len(lines):
        return lines[0].strip() if lines else ""
    window: list[str] = []
    start = max(0, line - 2)
    end = min(len(lines), line + 1)
    for item in lines[start:end]:
        stripped = item.strip()
        if stripped:
            window.append(stripped)
    return "\n".join(window)


def parse_ruff_report(
    payload: Any,
    *,
    exit_code: int,
    project_root: Path,
    check_id: str,
    stdout: str = "",
    stderr: str = "",
) -> CheckResult:
    if not isinstance(payload, list):
        return CheckResult(
            nodes={},
            failures={},
            lint=(),
            complete=False,
            error="ruff report is not an array",
            check_id=check_id,
            kind="lint",
            exit_code=exit_code,
            lint_configured=True,
            stdout=stdout,
            stderr=stderr,
        )
    findings: list[LintFinding] = []
    errors: list[str] = []
    root = project_root.resolve()
    for item in payload:
        if not isinstance(item, dict):
            errors.append("invalid ruff diagnostic")
            continue
        filename = str(item.get("filename") or "")
        raw_path = filename
        path = Path(filename)
        try:
            if path.is_absolute():
                relative = path.resolve().relative_to(root).as_posix()
            else:
                text = filename.replace("\\", "/")
                if text.startswith("/workspace/"):
                    relative = text[len("/workspace/") :]
                else:
                    relative = text
        except ValueError:
            errors.append(f"ruff path escapes project: {filename}")
            continue
        location = item.get("location") or {}
        line = int(location.get("row") or 0)
        column = int(location.get("column") or 0)
        code = str(item.get("code") or "")
        message = str(item.get("message") or "")
        findings.append(
            LintFinding(
                path=relative,
                code=code,
                message=message,
                line=line,
                column=column,
                anchor=_anchor_for(project_root, relative, line),
                raw_path=raw_path,
            )
        )
    if exit_code == 0 and findings:
        errors.append("ruff exit 0 with diagnostics")
    if exit_code == 1 and not findings:
        errors.append("ruff exit 1 without diagnostics")
    if exit_code not in {0, 1}:
        errors.append(f"ruff exited {exit_code}")
    return CheckResult(
        nodes={},
        failures={},
        lint=tuple(findings),
        complete=not errors,
        exit_code=exit_code,
        error="; ".join(errors) if errors else None,
        check_id=check_id,
        kind="lint",
        lint_configured=True,
        stdout=stdout,
        stderr=stderr,
    )


def not_configured_lint() -> CheckResult:
    return CheckResult(
        nodes={},
        failures={},
        lint=(),
        complete=True,
        kind="lint",
        lint_configured=False,
        error=None,
        exit_code=0,
    )


def incomplete_result(kind: str, reason: str, *, check_id: str | None = None) -> CheckResult:
    return CheckResult(
        nodes={},
        failures={},
        lint=(),
        complete=False,
        error=reason,
        check_id=check_id,
        kind=kind,
    )


def _copy_project(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=False)
    for root, dirs, files in os.walk(src):
        dirs[:] = [name for name in dirs if name != ".git"]
        rel = Path(root).relative_to(src)
        for name in dirs:
            (dest / rel / name).mkdir(parents=True, exist_ok=True)
        for name in files:
            source = Path(root) / name
            target = dest / rel / name
            target.write_bytes(source.read_bytes())


def _new_results_dir(parent: Path) -> Path:
    path = Path(tempfile.mkdtemp(prefix="results-", dir=parent))
    return path


def _regression_argv(profile: RepoProfile) -> list[str]:
    return [
        "pytest",
        "-p",
        OBSERVER_PLUGIN,
        "-p",
        "no:cacheprovider",
        *profile.test_roots,
        "-q",
    ]


def _repro_argv() -> list[str]:
    return [
        "pytest",
        "-p",
        OBSERVER_PLUGIN,
        "-p",
        "no:cacheprovider",
        REPRO_RELATIVE_PATH,
        "-q",
    ]


class CheckCollector:
    def __init__(
        self,
        profile: RepoProfile,
        *,
        image_id: str,
        clock: BudgetClock | None = None,
        docker: str | None = None,
        runner: Any = None,
        skip_preflight: bool = False,
        work_root: Path | None = None,
    ) -> None:
        self.profile = profile
        self.image_id = image_id
        self.clock = clock or BudgetClock(
            profile.budget.wall_seconds, profile.budget.command_seconds
        )
        self.docker = docker
        self.runner = runner
        self.skip_preflight = skip_preflight
        self.work_root = Path(work_root) if work_root is not None else Path(tempfile.gettempdir())
        self.pythonpath = container_pythonpath(profile)
        self.invocations: list[dict[str, Any]] = []

    def collect(
        self,
        source: Path,
        proof: FrozenRepro | ReproSpec | None,
        *,
        include_repro: bool = True,
    ) -> CollectedChecks:
        regression = self.run_regression(source)
        lint = self.run_lint(source)
        if include_repro and proof is not None:
            spec = proof.spec if isinstance(proof, FrozenRepro) else proof
            repro = self.run_repro(source, spec)
        else:
            repro = incomplete_result("repro", "repro not requested")
        return CollectedChecks(repro=repro, regression=regression, lint=lint)

    def run_regression(self, source: Path) -> CheckResult:
        return self._run_pytest(source, kind="regression", argv=_regression_argv(self.profile))

    def run_repro(self, source: Path, spec: ReproSpec) -> CheckResult:
        prefix = REPRO_RELATIVE_PATH + "::"
        declared = tuple(spec.targets) + tuple(spec.controls)
        generated_ids = tuple(node for node in declared if node.startswith(prefix))
        referenced = tuple(node for node in declared if not node.startswith(prefix))
        if generated_ids and not spec.source:
            return incomplete_result("repro", "independent repro source is missing")
        if not spec.source and not referenced:
            return incomplete_result("repro", "independent repro source is missing")
        parts: list[CheckResult] = []
        if spec.source:
            generated = self._run_pytest(
                source,
                kind="repro",
                argv=_repro_argv(),
                repro_source=spec.source,
            )
            if not referenced:
                return generated
            parts.append(generated)
        if referenced:
            public = self.run_regression(source)
            parts.append(slice_check(public, referenced))
        if len(parts) == 1:
            return parts[0]
        return merge_checks(parts, kind="repro")

    def run_explicit(
        self,
        source: Path,
        nodeids: Sequence[str],
        *,
        extra_files: Mapping[str, str] | None = None,
        kind: str = "explicit",
    ) -> CheckResult:
        """Run an explicit pytest path or node id in a fresh process."""
        if not nodeids:
            return incomplete_result(kind, "no explicit tests were requested")
        argv = [
            "pytest",
            "-p",
            OBSERVER_PLUGIN,
            "-p",
            "no:cacheprovider",
            *[str(node) for node in nodeids],
            "-q",
        ]
        return self._run_pytest(source, kind=kind, argv=argv, extra_files=extra_files)

    def run_lint(self, source: Path) -> CheckResult:
        if self.profile.lint_argv is None:
            return not_configured_lint()
        return self._run_ruff(source)

    def _prepare_copy(
        self,
        source: Path,
        repro_source: str | None,
        extra_files: Mapping[str, str] | None = None,
    ) -> tuple[Path, Path, Path]:
        parent = Path(tempfile.mkdtemp(prefix="check-", dir=self.work_root))
        project = parent / "project"
        _copy_project(source, project)
        if repro_source is not None:
            target = project.joinpath(*PurePosixPath(REPRO_RELATIVE_PATH).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(repro_source, encoding="utf-8", newline="\n")
        _write_extra_files(project, extra_files or {})
        results = _new_results_dir(parent)
        return parent, project, results

    def _run_pytest(
        self,
        source: Path,
        *,
        kind: str,
        argv: list[str],
        repro_source: str | None = None,
        extra_files: Mapping[str, str] | None = None,
    ) -> CheckResult:
        check_id = uuid.uuid4().hex
        parent = None
        try:
            timeout = self.clock.command_timeout()
            parent, project, results = self._prepare_copy(source, repro_source, extra_files)
            with SandboxRunner(
                project,
                task_id=f"resolver-{kind}",
                image=self.image_id,
                command_timeout=timeout,
                max_output=MAX_TOOL_OUTPUT,
                docker=self.docker,
                runner=self.runner,
                skip_preflight=self.skip_preflight,
                workspace_read_only=True,
                results_host=results,
                check_id=check_id,
                pythonpath=self.pythonpath,
                pull_never=True,
            ) as sandbox:
                command = sandbox.run(argv)
            self.invocations.append({"kind": kind, "check_id": check_id, "argv": argv})
            if command.timed_out:
                return incomplete_result(kind, "command timed out", check_id=check_id)
            report_path = results / RESULTS_PYTEST
            if not report_path.exists():
                return incomplete_result(
                    kind,
                    "pytest report missing",
                    check_id=check_id,
                )
            payload = _read_json_file(report_path)
            parsed = parse_pytest_report(
                payload,
                check_id=check_id,
                exit_code=command.exit_code,
                kind=kind,
                stdout=command.stdout,
                stderr=command.stderr,
            )
            if kind == "repro" and parsed.complete:
                expected = {
                    f"{REPRO_RELATIVE_PATH}::{name}"
                    for name in _function_names(repro_source or "")
                }
                collected = set(parsed.collected)
                if any(not node.startswith(REPRO_RELATIVE_PATH + "::") for node in collected):
                    return incomplete_result(
                        kind, "repro collected unexpected nodes", check_id=check_id
                    )
                if expected and not expected.issubset(collected):
                    return incomplete_result(
                        kind, "repro did not collect the declared tests", check_id=check_id
                    )
            return parsed
        except CheckError as exc:
            if str(exc) == "BUDGET_EXHAUSTED":
                return incomplete_result(kind, "BUDGET_EXHAUSTED", check_id=check_id)
            return incomplete_result(kind, str(exc), check_id=check_id)
        except (SandboxError, DockerPreflightError, OSError) as exc:
            return incomplete_result(kind, str(exc), check_id=check_id)
        finally:
            if parent is not None:
                _rmtree(parent)

    def _run_ruff(self, source: Path) -> CheckResult:
        check_id = uuid.uuid4().hex
        parent = None
        try:
            timeout = self.clock.command_timeout()
            parent, project, results = self._prepare_copy(source, None)
            argv = list(self.profile.lint_argv or ())
            with SandboxRunner(
                project,
                task_id="resolver-lint",
                image=self.image_id,
                command_timeout=timeout,
                docker=self.docker,
                runner=self.runner,
                skip_preflight=self.skip_preflight,
                workspace_read_only=True,
                results_host=results,
                check_id=check_id,
                pythonpath=self.pythonpath,
                pull_never=True,
            ) as sandbox:
                command = sandbox.run_ruff_report(argv)
            self.invocations.append({"kind": "lint", "check_id": check_id, "argv": argv})
            if command.timed_out:
                return incomplete_result("lint", "command timed out", check_id=check_id)
            report_path = results / RESULTS_RUFF
            if not report_path.exists():
                return incomplete_result("lint", "ruff report missing", check_id=check_id)
            payload = _read_json_file(report_path)
            return parse_ruff_report(
                payload,
                exit_code=command.exit_code,
                project_root=project,
                check_id=check_id,
                stdout=command.stdout,
                stderr=command.stderr,
            )
        except CheckError as exc:
            return incomplete_result("lint", str(exc), check_id=check_id)
        except (SandboxError, DockerPreflightError, OSError) as exc:
            return incomplete_result("lint", str(exc), check_id=check_id)
        finally:
            if parent is not None:
                _rmtree(parent)


def slice_check(result: CheckResult, nodeids: Sequence[str]) -> CheckResult:
    """Keep only the requested nodes so a public run can back a referenced repro."""
    wanted = tuple(dict.fromkeys(nodeids))
    missing = [node for node in wanted if node not in result.nodes]
    nodes = {node: result.nodes[node] for node in wanted if node in result.nodes}
    error = result.error
    if missing:
        text = "missing nodes: " + ", ".join(missing)
        error = f"{error}; {text}" if error else text
    complete = bool(result.complete and not missing and not result.collection_errors)
    return CheckResult(
        nodes=nodes,
        failures={key: result.failures[key] for key in nodes if key in result.failures},
        lint=(),
        complete=complete,
        collected=wanted if not missing else tuple(nodes),
        reports=tuple(item for item in result.reports if item.nodeid in nodes),
        collection_errors=result.collection_errors,
        exit_code=result.exit_code,
        error=error,
        check_id=result.check_id,
        kind="repro",
        fingerprints={key: result.fingerprints[key] for key in nodes if key in result.fingerprints},
        imported_modules=dict(result.imported_modules),
    )


def merge_checks(parts: Sequence[CheckResult], *, kind: str) -> CheckResult:
    if not parts:
        return incomplete_result(kind, "no check results to merge")
    if any(not part.complete for part in parts):
        errors = [part.error for part in parts if part.error]
        return incomplete_result(kind, "; ".join(errors) or "incomplete check")
    nodes: dict[str, str] = {}
    failures: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    reports: list[NodeReport] = []
    imported: dict[str, str] = {}
    for part in parts:
        overlap = set(nodes) & set(part.nodes)
        if overlap:
            return incomplete_result(kind, "duplicate nodes in merged checks")
        nodes.update(part.nodes)
        failures.update(part.failures)
        fingerprints.update(part.fingerprints)
        reports.extend(part.reports)
        imported.update(part.imported_modules)
    return CheckResult(
        nodes=nodes,
        failures=failures,
        lint=(),
        complete=True,
        collected=tuple(nodes),
        reports=tuple(reports),
        exit_code=0 if all(status == "PASS" for status in nodes.values()) else 1,
        kind=kind,
        fingerprints=fingerprints,
        imported_modules=imported,
    )


def _write_extra_files(project: Path, extra_files: Mapping[str, str]) -> None:
    for relative, text in extra_files.items():
        if (
            not isinstance(relative, str)
            or not isinstance(text, str)
            or not relative
            or "\\" in relative
            or relative.startswith("/")
            or ".." in PurePosixPath(relative).parts
        ):
            raise CheckError(f"illegal extra file: {relative}")
        target = project.joinpath(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def _function_names(source: str) -> list[str]:
    names: list[str] = []
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("def test_"):
            names.append(stripped[4:].split("(")[0])
    return names


def resolve_image_id(profile: RepoProfile, *, pinned: str | None = None) -> str:
    if pinned:
        identity = inspect_image(pinned)
        if identity.image_id != pinned and not identity.image_id.endswith(pinned):
            # inspect by id must succeed; missing id raises
            pass
        return identity.image_id
    identity = inspect_image(profile.image or DEFAULT_IMAGE)
    return identity.image_id


def source_digest(root: Path) -> str:
    rows: list[list[str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        for name in filenames:
            path = Path(dirpath) / name
            relative = path.relative_to(root).as_posix()
            rows.append([relative, sha256_bytes(path.read_bytes())])
    rows.sort()
    return sha256_bytes(json.dumps(rows, separators=(",", ":")).encode("utf-8"))
