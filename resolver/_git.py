"""Trusted host Git operations for resolver snapshots.

Only fixed argv is issued. Callers cannot pass arbitrary Git commands.
The input repository is never checked out, reset, cleaned, or used as a
work tree for edits.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from resolver.contracts import WorkspaceError

_GIT_CANDIDATES = (
    "git",
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
)
_REDIRECT_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)


def find_host_git() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for candidate in _GIT_CANDIDATES[1:]:
        if Path(candidate).is_file():
            return candidate
    return None


def sanitized_git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _REDIRECT_VARS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    return env


def _git_exe() -> str:
    git = find_host_git()
    if git is None:
        raise WorkspaceError("git executable not found")
    return git


def run_git(
    repo: Path | None,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    check: bool = True,
    timeout: float = 60,
) -> subprocess.CompletedProcess[bytes]:
    argv = [_git_exe()]
    if repo is not None:
        argv.extend(["-C", str(repo)])
    argv.extend(str(part) for part in args)
    try:
        proc = subprocess.run(
            argv,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=sanitized_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError(f"git {' '.join(args)} timed out") from exc
    except FileNotFoundError as exc:
        raise WorkspaceError("git executable not found") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
        raise WorkspaceError(
            f"git {' '.join(args)} failed: {detail or f'exit {proc.returncode}'}"
        )
    return proc


def resolve_commit(repo: Path, rev: str) -> str:
    proc = run_git(
        repo,
        ["rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}"],
    )
    sha = proc.stdout.decode("ascii", "replace").strip()
    if len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        raise WorkspaceError(f"could not resolve commit: {rev!r}")
    return sha


def read_head(repo: Path) -> str:
    proc = run_git(repo, ["rev-parse", "HEAD"])
    return proc.stdout.decode("ascii", "replace").strip()


def ls_tree(repo: Path, sha: str) -> list[tuple[str, str, str, str]]:
    proc = run_git(repo, ["ls-tree", "-rz", "--full-tree", sha])
    entries: list[tuple[str, str, str, str]] = []
    payload = proc.stdout
    if not payload:
        return entries
    for raw in payload.split(b"\0"):
        if not raw:
            continue
        try:
            meta, path_bytes = raw.split(b"\t", 1)
            mode, obj_type, oid = meta.decode("ascii").split(" ")
            path = path_bytes.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise WorkspaceError("git ls-tree produced an unreadable entry") from exc
        entries.append((mode, obj_type, oid, path))
    return entries


def cat_file_blob(repo: Path, oid: str) -> bytes:
    proc = run_git(repo, ["cat-file", "blob", oid])
    return proc.stdout


def init_temp_repo(path: Path) -> None:
    run_git(path, ["init"])
    run_git(path, ["config", "core.autocrlf", "false"])
    run_git(path, ["config", "core.filemode", "false"])
    run_git(path, ["config", "core.safecrlf", "false"])


def add_paths(repo: Path, paths: Sequence[str]) -> None:
    if not paths:
        return
    run_git(repo, ["add", "-f", "--", *paths])


def write_tree(repo: Path) -> str:
    proc = run_git(repo, ["write-tree"])
    tree = proc.stdout.decode("ascii", "replace").strip()
    if len(tree) != 40:
        raise WorkspaceError("git write-tree did not return a tree id")
    return tree


def ls_files_stage(repo: Path) -> list[tuple[str, str, str]]:
    proc = run_git(repo, ["ls-files", "--stage", "-z"])
    entries: list[tuple[str, str, str]] = []
    for raw in proc.stdout.split(b"\0"):
        if not raw:
            continue
        try:
            meta, path_bytes = raw.split(b"\t", 1)
            mode, oid, stage = meta.decode("ascii").split(" ")
            path = path_bytes.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise WorkspaceError("git ls-files produced an unreadable entry") from exc
        if stage != "0":
            raise WorkspaceError(f"unmerged index entry: {path}")
        entries.append((mode, oid, path))
    return entries


def hash_object_file(repo: Path, relative: str) -> str:
    proc = run_git(repo, ["hash-object", "--no-filters", "--", relative])
    return proc.stdout.decode("ascii", "replace").strip()


def diff_raw(repo: Path, base_tree: str) -> bytes:
    proc = run_git(
        repo,
        ["diff", "--raw", "-z", "--no-renames", "--no-ext-diff", base_tree, "--"],
    )
    return proc.stdout


def diff_numstat(repo: Path, base_tree: str) -> bytes:
    proc = run_git(
        repo,
        ["diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", base_tree, "--"],
    )
    return proc.stdout


def diff_patch(repo: Path, base_tree: str) -> bytes:
    proc = run_git(
        repo,
        [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--full-index",
            "--binary",
            base_tree,
            "--",
        ],
    )
    return proc.stdout


def diff_cached_quiet(repo: Path, base_tree: str) -> bool:
    proc = run_git(
        repo,
        ["diff", "--cached", "--quiet", base_tree, "--"],
        check=False,
    )
    return proc.returncode == 0


def status_porcelain(repo: Path) -> bytes:
    proc = run_git(repo, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    return proc.stdout


def apply_patch(repo: Path, patch: bytes, *, check_only: bool) -> None:
    args = ["apply", "--index"]
    if check_only:
        args.append("--check")
    args.append("-")
    run_git(repo, args, input_bytes=patch)


def ls_files_stage_input(repo: Path) -> bytes:
    proc = run_git(repo, ["ls-files", "--stage", "-z"])
    return proc.stdout
