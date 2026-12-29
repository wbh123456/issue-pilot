"""Phase-scoped resolver tools. Policy checks run before any write."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from harness.limits import MAX_TOOL_OUTPUT, truncate_output
from resolver.contracts import (
    REPRO_RELATIVE_PATH,
    VIEW_ASSISTED,
    VIEW_LOCAL,
    CheckResult,
    FailureMarker,
    ProfileError,
    RepoProfile,
    ReproSpec,
    path_is_under_root,
    validate_relpath,
)
from resolver.workspace import Workspace, WorkspaceError

REPRO_TOOLS = (
    "list_files",
    "read_file",
    "grep_code",
    "run_tests",
    "submit_repro",
)
REPAIR_TOOLS = (
    "list_files",
    "read_file",
    "grep_code",
    "run_tests",
    "edit_file",
    "git_diff",
    "submit_patch",
)
MAX_SOURCE_CHARS = 20_000
MAX_TEXT_CHARS = 8_000
DEFAULT_READ_LIMIT = 100
_TEXT_SUFFIXES = {
    ".py",
    ".txt",
    ".md",
    ".json",
    ".toml",
    ".yml",
    ".yaml",
    ".ini",
    ".cfg",
}


class PolicyViolation(RuntimeError):
    """Unauthorized tool use. Direct dispatch raises; the controller returns it to the model."""


@dataclass
class ToolOutcome:
    text: str
    stop: bool = False
    skip_rest: bool = False
    fatal: str | None = None
    reason: str | None = None


def schemas_for(phase: str) -> list[dict[str, Any]]:
    names = REPRO_TOOLS if phase == "REPRODUCE" else REPAIR_TOOLS
    catalog = {item["function"]["name"]: item for item in _SCHEMAS}
    return [catalog[name] for name in names]


def allowed_tools(phase: str) -> tuple[str, ...]:
    return REPRO_TOOLS if phase == "REPRODUCE" else REPAIR_TOOLS


class ResolverTools:
    def __init__(
        self,
        work: Workspace,
        profile: RepoProfile,
        *,
        checks: Any,
        budget: Any,
        phase: str,
        frozen_spec: ReproSpec | None = None,
        public_nodes: tuple[str, ...] = (),
        view_name: str = VIEW_LOCAL,
    ) -> None:
        self.work = work
        self.profile = profile
        self.checks = checks
        self.budget = budget
        self.phase = phase
        self.frozen_spec = frozen_spec
        self.public_nodes = tuple(public_nodes)
        self.view_name = view_name
        self.pending_repro: dict[str, Any] | None = None
        self.repro_error: str | None = None
        self.patch_submitted = False
        self.visible = {item["path"] for item in work.entries}

    def root(self) -> Path:
        return self.work.base if self.phase == "REPRODUCE" else self.work.edit

    def dispatch(self, name: str, args: Any) -> ToolOutcome:
        if not isinstance(args, dict):
            return ToolOutcome("Error: tool arguments must be an object")
        if name not in allowed_tools(self.phase):
            raise PolicyViolation(f"tool {name!r} is not allowed in {self.phase}")
        handler = getattr(self, f"_tool_{name}")
        return handler(args)

    def _tool_list_files(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, {"path"})
        raw = args.get("path", ".")
        if raw in (None, "", "."):
            relative = "."
        else:
            relative = _require_relpath(str(raw), allow_dot=True)
        root = self.root()
        target = root if relative == "." else root.joinpath(*PurePosixPath(relative).parts)
        if not _is_visible_dir(relative, self.visible):
            return ToolOutcome(f"Error: path not found: {relative}")
        if not target.exists() or not target.is_dir():
            return ToolOutcome(f"Error: path not found: {relative}")
        entries: list[str] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            rel = child.relative_to(root).as_posix()
            if child.is_dir():
                if _is_visible_dir(rel, self.visible):
                    entries.append(f"{rel}/")
            elif rel in self.visible:
                entries.append(rel)
        return ToolOutcome(truncate_output("\n".join(entries) if entries else "(empty)"))

    def _tool_read_file(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, {"path", "offset", "limit"})
        relative = _require_relpath(_require_str(args, "path"))
        offset, offset_error = _optional_positive_int(args, "offset", 1)
        if offset_error:
            return ToolOutcome(offset_error)
        limit, limit_error = _optional_positive_int(args, "limit", DEFAULT_READ_LIMIT)
        if limit_error:
            return ToolOutcome(limit_error)
        if relative not in self.visible:
            return ToolOutcome(f"Error: file not found: {relative}")
        path = self.root().joinpath(*PurePosixPath(relative).parts)
        if path.is_symlink() or not path.is_file():
            return ToolOutcome(f"Error: not a regular file: {relative}")
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return ToolOutcome(f"Error: file is not valid UTF-8 text: {relative}")
        return ToolOutcome(_format_read_window(relative, text, offset=offset, limit=limit))

    def _tool_grep_code(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, {"query"})
        query = _require_str(args, "query")
        if not query:
            return ToolOutcome("Error: query is required")
        matches: list[str] = []
        root = self.root()
        for relative in sorted(self.visible):
            suffix = PurePosixPath(relative).suffix.lower()
            name = PurePosixPath(relative).name
            if suffix not in _TEXT_SUFFIXES and name not in {"Dockerfile", "Makefile", ".gitignore"}:
                continue
            path = root.joinpath(*PurePosixPath(relative).parts)
            try:
                content = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for index, line in enumerate(content.splitlines(), start=1):
                if query in line:
                    matches.append(f"{relative}:{index}:{line[:200]}")
                    if sum(len(item) + 1 for item in matches) >= 10_000:
                        return ToolOutcome("\n".join(matches))
        return ToolOutcome("\n".join(matches) if matches else "(no matches)")

    def _tool_run_tests(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, {"selector"})
        selector = _require_str(args, "selector")
        source = self.root()
        if selector == "public":
            result = self.checks.run_regression(source)
            return ToolOutcome(_format_check(result, executed="public suite"))
        if selector == "frozen":
            if self.phase != "REPAIR" or self.frozen_spec is None:
                raise PolicyViolation("frozen tests are not available yet")
            result = self.checks.run_repro(source, self.frozen_spec)
            return ToolOutcome(_format_check(result, executed="frozen module"))
        if selector in self.public_nodes:
            result = self.checks.run_regression(source)
            return ToolOutcome(
                _format_check(result, executed="public suite", only=selector)
            )
        frozen_ids = set()
        if self.frozen_spec is not None:
            frozen_ids.update(self.frozen_spec.targets)
            frozen_ids.update(self.frozen_spec.controls)
        if selector in frozen_ids:
            if self.phase != "REPAIR" or self.frozen_spec is None:
                raise PolicyViolation("frozen tests are not available yet")
            result = self.checks.run_repro(source, self.frozen_spec)
            return ToolOutcome(
                _format_check(result, executed="frozen module", only=selector)
            )
        raise PolicyViolation(f"unknown test selector: {selector}")

    def _tool_submit_repro(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, {"source", "targets", "controls", "evidence", "markers", "references"})
        self.budget.consume_repro_submission()
        try:
            spec = parse_repro_submission(
                args, allow_references=self.view_name == VIEW_ASSISTED
            )
        except (ValueError, ProfileError) as exc:
            self.repro_error = str(exc)
            return ToolOutcome(f"Error: invalid reproduction: {exc}", stop=True, skip_rest=True)
        self.pending_repro = {
            "spec": spec,
            "raw": args,
        }
        return ToolOutcome("reproduction submitted", stop=True, skip_rest=True)

    def _tool_edit_file(self, args: dict[str, Any]) -> ToolOutcome:
        if "content" in args:
            raise PolicyViolation("full-file writes are not allowed")
        _reject_extra(args, {"path", "old_str", "new_str"})
        relative = _require_relpath(_require_str(args, "path"))
        old_str = _require_str(args, "old_str")
        new_str = args.get("new_str")
        if not isinstance(new_str, str):
            return ToolOutcome("Error: `new_str` is required")
        if not old_str:
            return ToolOutcome("Error: old_str must not be empty")
        if relative not in self.visible:
            raise PolicyViolation(f"path is not a tracked public file: {relative}")
        if not relative.endswith(".py") or not path_is_under_root(relative, self.profile.source_roots):
            raise PolicyViolation(f"edits are limited to tracked source files: {relative}")
        path = self.work.edit.joinpath(*PurePosixPath(relative).parts)
        if path.is_symlink() or not path.is_file():
            raise PolicyViolation(f"not a regular source file: {relative}")
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PolicyViolation(f"source file is not UTF-8: {relative}") from exc
        count = text.count(old_str)
        if count == 0:
            return ToolOutcome(f"Error: old_str not found in {relative}")
        if count > 1:
            return ToolOutcome(
                f"Error: old_str found {count} times in {relative}; must match exactly once"
            )
        updated = text.replace(old_str, new_str, 1)
        path.write_bytes(updated.encode("utf-8"))
        return ToolOutcome(f"Updated {relative} ({len(old_str)} -> {len(new_str)} chars)")

    def _tool_git_diff(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, set())
        try:
            patch = self.work.export_checked_diff()
        except WorkspaceError as exc:
            if "empty" in str(exc):
                return ToolOutcome("暂无修改")
            return ToolOutcome(f"Error: {exc}")
        return ToolOutcome(truncate_output(patch.data.decode("utf-8", "replace")))

    def _tool_submit_patch(self, args: dict[str, Any]) -> ToolOutcome:
        _reject_extra(args, set())
        self.patch_submitted = True
        return ToolOutcome("patch submitted", stop=True, skip_rest=True)


def parse_repro_submission(args: Mapping[str, Any], *, allow_references: bool = False) -> ReproSpec:
    """Parse a generated module, assisted references to public nodes, or both."""
    references = _string_tuple(args.get("references") or [], "references")
    if references and not allow_references:
        raise ValueError("references are not available in this view")
    source_raw = args.get("source", "")
    if source_raw is None:
        source_raw = ""
    if not isinstance(source_raw, str):
        raise ValueError("source must be a string")
    if len(source_raw) > MAX_SOURCE_CHARS:
        raise ValueError("source is too long")
    source = source_raw if source_raw.strip() else None
    if source and ("assert False" in source or "assert 0" in source):
        raise ValueError("unconditional failures are not a reproduction")
    generated = _string_tuple(args.get("targets"), "targets")
    controls = _string_tuple(args.get("controls") or [], "controls")
    if not generated and not references:
        raise ValueError("targets must not be empty")
    if source is None and generated:
        raise ValueError("source must be a non-empty string")
    if source is None and not references:
        raise ValueError("source must be a non-empty string")
    targets = tuple(references) + tuple(generated)
    if len(set(targets)) != len(targets) or len(set(controls)) != len(controls):
        raise ValueError("duplicate test ids")
    if set(targets) & set(controls):
        raise ValueError("targets and controls overlap")
    for nodeid in references:
        _require_public_node(nodeid)
    for nodeid in generated:
        _require_repro_node(nodeid)
    for nodeid in controls:
        if nodeid.startswith(REPRO_RELATIVE_PATH + "::"):
            _require_repro_node(nodeid)
        elif allow_references:
            _require_public_node(nodeid)
        else:
            raise ValueError(f"test id must belong to {REPRO_RELATIVE_PATH}")
    evidence = args.get("evidence")
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    markers_raw = args.get("markers")
    if not isinstance(markers_raw, dict):
        raise ValueError("markers must be an object")
    markers: dict[str, FailureMarker] = {}
    seen_messages: set[str] = set()
    for nodeid in generated:
        text = str(evidence.get(nodeid) or "").strip()
        if not text:
            raise ValueError(f"missing evidence for {nodeid}")
        marker_payload = markers_raw.get(nodeid)
        if not isinstance(marker_payload, dict):
            raise ValueError(f"missing marker for {nodeid}")
        message = str(marker_payload.get("message") or "").strip()
        if not message:
            raise ValueError(f"marker message is required for {nodeid}")
        if message in seen_messages:
            raise ValueError("marker messages must be unique")
        seen_messages.add(message)
        if source is None or message not in source:
            raise ValueError(f"marker message is not present in source: {message}")
        markers[nodeid] = FailureMarker(
            phase="call",
            type="AssertionError",
            message=message,
            file="test_repro.py",
        )
    for nodeid in references:
        if not str(evidence.get(nodeid) or "").strip():
            raise ValueError(f"missing evidence for {nodeid}")
    extra_markers = set(markers_raw) - set(generated)
    if extra_markers:
        raise ValueError("markers may only name generated targets")
    return ReproSpec(
        source=source,
        targets=targets,
        controls=controls,
        evidence={key: str(evidence.get(key) or "") for key in targets},
        markers=markers,
    )


def _format_check(result: CheckResult, *, executed: str, only: str | None = None) -> str:
    lines = [f"executed: {executed}"]
    if only:
        lines.append(f"selected: {only}")
        lines.append("note: the host ran the whole group and filtered this node")
    if result.error:
        lines.append(f"error: {result.error}")
    nodes = result.nodes
    if only:
        nodes = {only: result.nodes.get(only, "MISSING")}
    for nodeid, status in nodes.items():
        detail = result.failures.get(nodeid) or ""
        lines.append(f"{nodeid}: {status}" + (f" {detail}" if detail else ""))
    if result.collection_errors:
        lines.append("collection_errors: " + "; ".join(result.collection_errors))
    return truncate_output("\n".join(lines))


def _require_repro_node(nodeid: str) -> None:
    prefix = REPRO_RELATIVE_PATH + "::"
    if not nodeid.startswith(prefix):
        raise ValueError(f"test id must belong to {REPRO_RELATIVE_PATH}")
    name = nodeid[len(prefix) :]
    if not name.startswith("test_") or "::" in name or not name.isidentifier():
        raise ValueError(f"test id must be a top-level function: {nodeid}")


def _require_public_node(nodeid: str) -> None:
    if nodeid.count("::") != 1:
        raise ValueError(f"public test id must be path::function: {nodeid}")
    path, name = nodeid.split("::", 1)
    if (
        not path.endswith(".py")
        or path.startswith("/")
        or ".." in PurePosixPath(path).parts
        or path.startswith("tests/_resolver")
        or "/_resolver/" in path
        or path.startswith("tests/_gold")
        or "/_gold/" in path
    ):
        raise ValueError(f"public test id is not an existing project test: {nodeid}")
    if not name.startswith("test_") or not name.isidentifier():
        raise ValueError(f"test id must be a top-level function: {nodeid}")


def _string_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of strings")
    return tuple(value)


def _require_str(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise PolicyViolation(f"{key} must be a string")
    if len(value) > MAX_TEXT_CHARS and key != "source":
        raise PolicyViolation(f"{key} is too long")
    return value


def _require_relpath(value: str, *, allow_dot: bool = False) -> str:
    try:
        return validate_relpath(value, label="path", allow_dot=allow_dot)
    except ProfileError as exc:
        raise PolicyViolation(str(exc)) from exc


def _reject_extra(args: Mapping[str, Any], allowed: set[str]) -> None:
    extra = set(args) - allowed
    if extra:
        raise PolicyViolation(f"unexpected arguments: {sorted(extra)}")


def _optional_positive_int(args: Mapping[str, Any], key: str, default: int) -> tuple[int | None, str | None]:
    if key not in args or args[key] is None:
        return default, None
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None, f"Error: {key} must be a positive integer"
    return value, None


def _format_read_window(relative: str, text: str, *, offset: int, limit: int) -> str:
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        if offset != 1:
            return f"Error: offset {offset} is past the end of {relative} (0 lines)"
        return f"{relative} lines 0-0 of 0"
    if offset > total:
        return f"Error: offset {offset} is past the end of {relative} ({total} lines)"
    end = min(total, offset + limit - 1)
    width = max(6, len(str(total)))
    numbered = [f"{index:>{width}}|{lines[index - 1]}" for index in range(offset, end + 1)]
    header = f"{relative} lines {offset}-{end} of {total}"
    body = "\n".join([header, *numbered])
    next_offset = end + 1 if end < total else None
    if len(body) <= MAX_TOOL_OUTPUT:
        if next_offset is None:
            return body
        hint = f"[more lines remain; read_file offset={next_offset}]"
        combined = f"{body}\n{hint}"
        if len(combined) <= MAX_TOOL_OUTPUT:
            return combined
        next_offset = end
    return _truncate_read_window(relative, lines, offset=offset, total=total, width=width)


def _truncate_read_window(
    relative: str,
    lines: list[str],
    *,
    offset: int,
    total: int,
    width: int,
) -> str:
    kept: list[str] = []
    last = offset - 1
    for index in range(offset, total + 1):
        candidate_last = index
        header = f"{relative} lines {offset}-{candidate_last} of {total}"
        hint = f"[more lines remain; read_file offset={index}]"
        numbered = f"{index:>{width}}|{lines[index - 1]}"
        trial_lines = kept + [numbered]
        trial = "\n".join([header, *trial_lines, hint])
        if len(trial) <= MAX_TOOL_OUTPUT:
            kept.append(numbered)
            last = index
            continue
        if not kept:
            prefix = f"{relative} lines {offset}-{offset} of {total}\n{offset:>{width}}|"
            remain = max(0, MAX_TOOL_OUTPUT - len(prefix) - len(hint) - 1)
            kept.append(f"{offset:>{width}}|{lines[offset - 1][:remain]}")
            last = offset
        break
    header = f"{relative} lines {offset}-{last} of {total}"
    next_offset = last + 1 if last < total else last
    hint = f"[more lines remain; read_file offset={next_offset}]"
    return "\n".join([header, *kept, hint])


def _is_visible_dir(relative: str, visible: set[str]) -> bool:
    if relative in {".", ""}:
        return True
    prefix = relative.rstrip("/") + "/"
    return any(path == relative or path.startswith(prefix) for path in visible)


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


_SCHEMAS = [
    _schema("list_files", "List public files under a relative path.", {"path": {"type": "string"}}, []),
    _schema(
        "read_file",
        "Read a public UTF-8 file by line range. Returns numbered lines. Default offset=1 and limit=100.",
        {
            "path": {"type": "string"},
            "offset": {"type": "integer", "description": "1-based start line. Default 1."},
            "limit": {"type": "integer", "description": "Maximum number of lines to return. Default 100."},
        },
        ["path"],
    ),
    _schema("grep_code", "Search public files for a literal query.", {"query": {"type": "string"}}, ["query"]),
    _schema(
        "run_tests",
        "Run public or frozen checks. selector is public, frozen, or a known node id.",
        {"selector": {"type": "string"}},
        ["selector"],
    ),
    _schema(
        "submit_repro",
        (
            "Submit a reproduction. The host stores source at "
            "tests/_resolver/test_repro.py. Generated targets use ids such as "
            "tests/_resolver/test_repro.py::test_name. In assisted mode, references "
            "may name already failing public node ids. evidence maps each target id "
            "to a public evidence string. markers maps each generated target to "
            "{\"message\": \"<exact assertion text>\"}."
        ),
        {
            "source": {
                "type": "string",
                "description": "Independent pytest module. Empty only when references cover every symptom.",
            },
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Generated node ids under tests/_resolver/test_repro.py.",
            },
            "references": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Assisted mode only: existing public node ids that already fail.",
            },
            "controls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional full node ids that must pass on the baseline.",
            },
            "evidence": {
                "type": "object",
                "description": "Map each target id to a non-empty public evidence string.",
            },
            "markers": {
                "type": "object",
                "description": "Map each target id to {\"message\": \"unique assertion text\"}.",
            },
        },
        ["source", "targets", "controls", "evidence", "markers"],
    ),
    _schema(
        "edit_file",
        "Replace exactly one occurrence of old_str in a tracked source file.",
        {
            "path": {"type": "string"},
            "old_str": {"type": "string"},
            "new_str": {"type": "string"},
        },
        ["path", "old_str", "new_str"],
    ),
    _schema("git_diff", "Show the current source diff against the baseline.", {}, []),
    _schema("submit_patch", "Signal that the current source edits are ready for verification.", {}, []),
]
