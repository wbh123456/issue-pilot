"""Independent workspaces built from a frozen Git commit.

The input repository is inspected with read-only Git commands. Snapshots are
written to temporary directories outside that repository.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping

from resolver import _git
from resolver.contracts import (
    FILTER_RULES_VERSION,
    REPRO_RELATIVE_PATH,
    VIEW_LOCAL,
    Patch,
    PublicView,
    RepoProfile,
    WorkspaceError,
    build_public_view,
    canonical_json,
    host_cannot_represent,
    is_credential_path,
    path_is_under_root,
    sha256_bytes,
)

_REGULAR_MODES = {"100644": "100644", "100755": "100755"}
_GIT_DIRNAME = ".git"


def _rmtree(path: Path) -> None:
    def _onerror(func: Callable, target: str, _exc: object) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_onerror)


def resolve_base(repo: Path, rev: str) -> str:
    root = _require_repo_root(repo)
    return _git.resolve_commit(root, rev)


def _require_repo_root(repo: Path) -> Path:
    path = Path(repo)
    if not path.exists() or not path.is_dir():
        raise WorkspaceError(f"repository is not a directory: {path}")
    real = path.resolve()
    git_dir = real / ".git"
    if not git_dir.exists():
        raise WorkspaceError(f"not a git repository root: {real}")
    return real


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _validate_out(repo: Path, out: Path | None) -> Path | None:
    if out is None:
        return None
    target = Path(out)
    if target.exists():
        real = target.resolve()
        if not target.is_dir():
            raise WorkspaceError(f"output path is not a directory: {target}")
        if any(target.iterdir()):
            raise WorkspaceError(f"output directory is not empty: {target}")
    else:
        real = target.parent.resolve() / target.name
    if _is_relative_to(real, repo) or real == repo.resolve():
        raise WorkspaceError("output directory must be outside the input repository")
    return real


def _validate_entry_path(path: str) -> str:
    if not path or path.startswith("/") or path.startswith("\\"):
        raise WorkspaceError(f"illegal tree path: {path!r}")
    if "\\" in path or ":" in path:
        raise WorkspaceError(f"illegal tree path: {path!r}")
    parts = PurePosixPath(path).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise WorkspaceError(f"path escapes snapshot: {path!r}")
    for part in parts:
        if host_cannot_represent(part):
            raise WorkspaceError(f"host cannot represent path: {path!r}")
    return path


def _collect_visible_entries(
    repo: Path,
    sha: str,
    excluded: tuple[str, ...] = (),
) -> tuple[list[dict[str, str]], dict[str, bytes], dict[str, str]]:
    """Collect tracked blobs. Excluded paths are hashed and then omitted."""
    raw_entries = _git.ls_tree(repo, sha)
    excluded_set = set(excluded)
    seen_lower: dict[str, str] = {}
    visible: list[dict[str, str]] = []
    blobs: dict[str, bytes] = {}
    referenced: dict[str, str] = {}
    for mode, obj_type, oid, path in raw_entries:
        _validate_entry_path(path)
        lowered = path.lower()
        previous = seen_lower.get(lowered)
        if previous is not None:
            raise WorkspaceError(f"case-colliding paths: {previous!r} and {path!r}")
        seen_lower[lowered] = path
        if mode == "120000" or obj_type == "link":
            raise WorkspaceError(f"symbolic links are not supported: {path}")
        if mode == "160000" or obj_type == "commit":
            raise WorkspaceError(f"submodules are not supported: {path}")
        if obj_type != "blob" or mode not in _REGULAR_MODES:
            raise WorkspaceError(f"unsupported git entry {mode} {obj_type} {path}")
        data = _git.cat_file_blob(repo, oid)
        digest = sha256_bytes(data)
        if path in excluded_set:
            if is_credential_path(path):
                raise WorkspaceError(f"excluded path is not a public test file: {path}")
            referenced[path] = digest
            continue
        if is_credential_path(path):
            continue
        visible.append({"path": path, "git_mode": mode, "sha256": digest, "oid": oid})
        blobs[path] = data
    missing = sorted(excluded_set - set(referenced))
    if missing:
        raise WorkspaceError(f"excluded path is not a tracked file: {', '.join(missing)}")
    visible.sort(key=lambda item: item["path"])
    if REPRO_RELATIVE_PATH in blobs or any(
        item["path"] == "tests/_resolver" or item["path"].startswith("tests/_resolver/")
        for item in visible
    ):
        raise WorkspaceError("reserved reproduction path already exists in the snapshot")
    return visible, blobs, referenced


def _manifest_digest(entries: Iterable[dict[str, str]]) -> tuple[list[list[str]], str]:
    rows = [[item["path"], item["git_mode"], item["sha256"]] for item in entries]
    return rows, sha256_bytes(canonical_json(rows))


def _write_snapshot(dest: Path, entries: list[dict[str, str]], blobs: dict[str, bytes]) -> None:
    dest.mkdir(parents=True, exist_ok=False)
    for item in entries:
        relative = item["path"]
        target = dest.joinpath(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise WorkspaceError(f"refusing to overwrite snapshot path: {relative}")
        target.write_bytes(blobs[relative])
        if item["git_mode"] == "100755":
            try:
                target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass
        written = target.read_bytes()
        if written != blobs[relative]:
            raise WorkspaceError(f"snapshot write distorted bytes: {relative}")


def _copy_tree_bytes(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=False)
    for root, dirs, files in os.walk(src):
        dirs[:] = [name for name in dirs if name != _GIT_DIRNAME]
        rel_root = Path(root).relative_to(src)
        for name in dirs:
            (dest / rel_root / name).mkdir(parents=True, exist_ok=True)
        for name in files:
            source = Path(root) / name
            if source.is_symlink():
                raise WorkspaceError(f"symbolic link in snapshot: {source}")
            target = dest / rel_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            try:
                shutil.copymode(source, target)
            except OSError:
                pass


def _init_index(tree: Path, entries: list[dict[str, str]], blobs: dict[str, bytes]) -> str:
    _git.init_temp_repo(tree)
    _git.add_paths(tree, [item["path"] for item in entries])
    staged = {(path, mode, oid) for mode, oid, path in _git.ls_files_stage(tree)}
    expected = {(item["path"], item["git_mode"], item["oid"]) for item in entries}
    staged_paths = {(path, mode) for path, mode, _oid in staged}
    expected_paths = {(item["path"], item["git_mode"]) for item in entries}
    if staged_paths != expected_paths:
        raise WorkspaceError("temporary index paths or modes do not match the snapshot")
    for item in entries:
        disk = (tree.joinpath(*PurePosixPath(item["path"]).parts)).read_bytes()
        if disk != blobs[item["path"]]:
            raise WorkspaceError(f"working tree bytes drifted: {item['path']}")
        hashed = _git.hash_object_file(tree, item["path"])
        if hashed != item["oid"]:
            raise WorkspaceError(
                f"git conversion distorted {item['path']}: {hashed} != {item['oid']}"
            )
    return _git.write_tree(tree)


def _iter_project_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != _GIT_DIRNAME]
        current = Path(dirpath)
        if current.is_symlink():
            raise WorkspaceError(f"symbolic link in workspace: {current}")
        for name in filenames:
            path = current / name
            yield path


def scan_project_tree(root: Path) -> list[list[str]]:
    rows: list[list[str]] = []
    for path in _iter_project_files(root):
        if path.is_symlink() or not path.is_file():
            raise WorkspaceError(f"unsupported file type: {path}")
        relative = path.relative_to(root).as_posix()
        mode = "100755" if os.access(path, os.X_OK) and os.name != "nt" else "100644"
        rows.append([relative, mode, sha256_bytes(path.read_bytes())])
    rows.sort(key=lambda item: item[0])
    return rows


def tree_sha256(root: Path, baseline: list[dict[str, str]] | None = None) -> str:
    rows = scan_project_tree(root)
    if baseline is not None and os.name == "nt":
        modes = {item["path"]: item["git_mode"] for item in baseline}
        rows = [[path, modes.get(path, mode), digest] for path, mode, digest in rows]
    return sha256_bytes(canonical_json(rows))


def _ensure_profile_roots(snapshot: Path, profile: RepoProfile) -> None:
    for root in (*profile.source_roots, *profile.test_roots):
        path = snapshot.joinpath(*PurePosixPath(root).parts)
        if not path.is_dir():
            raise WorkspaceError(f"profile root is missing from snapshot: {root}")
    for item in profile.python_paths:
        if item == ".":
            continue
        path = snapshot.joinpath(*PurePosixPath(item).parts)
        if not path.exists():
            raise WorkspaceError(f"python_paths entry is missing from snapshot: {item}")


def _parse_raw_diff(payload: bytes) -> list[tuple[str, str, str, str]]:
    if not payload:
        return []
    parts = payload.split(b"\0")
    changes: list[tuple[str, str, str, str]] = []
    i = 0
    while i < len(parts):
        chunk = parts[i]
        if not chunk:
            i += 1
            continue
        if not chunk.startswith(b":"):
            raise WorkspaceError("git diff --raw produced an unexpected record")
        meta = chunk[1:].decode("ascii", "replace")
        fields = meta.split(" ")
        if len(fields) < 5:
            raise WorkspaceError("git diff --raw record is incomplete")
        old_mode, new_mode, _old, _new, status = fields[:5]
        i += 1
        if i >= len(parts):
            raise WorkspaceError("git diff --raw is missing a path")
        path = parts[i].decode("utf-8")
        changes.append((old_mode, new_mode, status, path))
        i += 1
    return changes


def _numstat_has_binary(payload: bytes) -> bool:
    for raw in payload.split(b"\0"):
        if not raw:
            continue
        text = raw.decode("utf-8", "replace")
        if text.startswith("-\t-\t") or text.startswith("-\t-"):
            return True
    return False


class Workspace:
    def __init__(
        self,
        *,
        repo: Path,
        base_sha: str,
        profile: RepoProfile,
        temp_root: Path,
        base: Path,
        edit: Path,
        entries: list[dict[str, str]],
        blobs: dict[str, bytes],
        view_sha256: str,
        base_tree: str,
        out: Path | None,
        public_view: PublicView | None = None,
    ) -> None:
        self.repo = repo
        self.base_sha = base_sha
        self.profile = profile
        self.temp_root = temp_root
        self.base = base
        self.edit = edit
        self.entries = entries
        self.blobs = blobs
        self.view_sha256 = view_sha256
        self.base_tree = base_tree
        self.out = out
        self.public_view = public_view or build_public_view(VIEW_LOCAL)
        self.filter_rules_version = FILTER_RULES_VERSION
        self._copies: list[Path] = []

    def _baseline_map(self) -> dict[str, dict[str, str]]:
        return {item["path"]: item for item in self.entries}

    def _scan_edit(self) -> dict[str, tuple[str, bytes]]:
        found: dict[str, tuple[str, bytes]] = {}
        for path in _iter_project_files(self.edit):
            if path.is_symlink() or not path.is_file():
                raise WorkspaceError(f"unsupported file type in edit tree: {path}")
            relative = path.relative_to(self.edit).as_posix()
            found[relative] = ("100644", path.read_bytes())
        return found

    def _require_clean_index(self) -> None:
        if not _git.diff_cached_quiet(self.edit, self.base_tree):
            raise WorkspaceError("edit index changed; staged files are not allowed")

    def _changed_paths(self) -> tuple[str, ...]:
        baseline = self._baseline_map()
        current = self._scan_edit()
        extra = sorted(set(current) - set(baseline))
        missing = sorted(set(baseline) - set(current))
        if extra:
            raise WorkspaceError(f"candidate adds files: {extra}")
        if missing:
            raise WorkspaceError(f"candidate deletes files: {missing}")
        changed: list[str] = []
        for path, item in baseline.items():
            data = current[path][1]
            if sha256_bytes(data) != item["sha256"]:
                changed.append(path)
            disk_mode_exec = False
            file_path = self.edit.joinpath(*PurePosixPath(path).parts)
            if os.name != "nt":
                disk_mode_exec = bool(file_path.stat().st_mode & stat.S_IXUSR)
                expected_exec = item["git_mode"] == "100755"
                if disk_mode_exec != expected_exec:
                    raise WorkspaceError(f"candidate changes file mode: {path}")
        return tuple(sorted(changed))

    def _validate_changed_paths(self, paths: tuple[str, ...]) -> None:
        if not paths:
            raise WorkspaceError("candidate diff is empty")
        for path in paths:
            if not path.endswith(".py"):
                raise WorkspaceError(f"candidate changes a non-Python file: {path}")
            if not path_is_under_root(path, self.profile.source_roots):
                raise WorkspaceError(f"candidate path is outside source roots: {path}")
            data = self.edit.joinpath(*PurePosixPath(path).parts).read_bytes()
            if b"\0" in data:
                raise WorkspaceError(f"candidate file is binary: {path}")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WorkspaceError(f"candidate file is not UTF-8 text: {path}") from exc

    def export_checked_diff(self) -> Patch:
        self._require_clean_index()
        changed = self._changed_paths()
        self._validate_changed_paths(changed)
        raw = _git.diff_raw(self.edit, self.base_tree)
        parsed = _parse_raw_diff(raw)
        raw_paths = tuple(sorted(item[3] for item in parsed))
        if raw_paths != changed:
            raise WorkspaceError("git diff paths do not match the scanned edit tree")
        for old_mode, new_mode, status, path in parsed:
            if status != "M":
                raise WorkspaceError(f"candidate change is not a modification: {path} ({status})")
            if old_mode != new_mode:
                raise WorkspaceError(f"candidate changes file mode: {path}")
            baseline_mode = self._baseline_map()[path]["git_mode"]
            if old_mode.lstrip("0") != baseline_mode.lstrip("0") and old_mode != baseline_mode:
                if old_mode != baseline_mode:
                    raise WorkspaceError(f"candidate mode does not match baseline: {path}")
        if _numstat_has_binary(_git.diff_numstat(self.edit, self.base_tree)):
            raise WorkspaceError("candidate diff is binary")
        data = _git.diff_patch(self.edit, self.base_tree)
        if not data.strip():
            raise WorkspaceError("candidate diff is empty")
        digest = tree_sha256(self.edit, self.entries)
        return Patch(
            data=data,
            sha256=sha256_bytes(data),
            paths=changed,
            tree_sha256=digest,
        )

    def _materialize_git_copy(self) -> Path:
        dest = Path(tempfile.mkdtemp(prefix="copy-", dir=self.temp_root))
        dest.rmdir()
        _write_snapshot(dest, self.entries, self.blobs)
        _init_index(dest, self.entries, self.blobs)
        self._copies.append(dest)
        return dest

    def _project_copy_without_git(self, src: Path) -> Path:
        dest = Path(tempfile.mkdtemp(prefix="check-", dir=self.temp_root))
        dest.rmdir()
        _copy_tree_bytes(src, dest)
        self._copies.append(dest)
        return dest

    @contextmanager
    def fresh_copy(self) -> Iterator[Path]:
        dest = Path(tempfile.mkdtemp(prefix="fresh-", dir=self.temp_root))
        dest.rmdir()
        _copy_tree_bytes(self.base, dest)
        self._copies.append(dest)
        try:
            yield dest
        finally:
            _rmtree(dest)
            if dest in self._copies:
                self._copies.remove(dest)

    @contextmanager
    def apply_checked(self, patch: Patch, *, require_tree_digest: bool = True) -> Iterator[Path]:
        """Apply a candidate. Scoring sets ``require_tree_digest`` false on a full tree.

        A patch exported from a masked view carries that view's whole-tree digest.
        Replaying it on the same masked view still checks the digest. Scoring applies
        the same bytes to an unmasked tree and checks paths plus source bytes instead.
        """
        if sha256_bytes(patch.data) != patch.sha256:
            raise WorkspaceError("patch hash does not match patch bytes")
        git_copy = self._materialize_git_copy()
        try:
            try:
                _git.apply_patch(git_copy, patch.data, check_only=True)
                _git.apply_patch(git_copy, patch.data, check_only=False)
            except WorkspaceError as exc:
                raise WorkspaceError(f"patch could not be applied: {exc}") from exc
            staged = {path: mode for mode, _oid, path in _git.ls_files_stage(git_copy)}
            baseline = self._baseline_map()
            if set(staged) != set(baseline):
                raise WorkspaceError("applied patch changed the tracked path set")
            for path, item in baseline.items():
                if staged[path] != item["git_mode"]:
                    raise WorkspaceError(f"applied patch changed mode: {path}")
            current_paths = []
            for path in _iter_project_files(git_copy):
                if path.is_symlink() or not path.is_file():
                    raise WorkspaceError(f"applied tree has unsupported file: {path}")
                current_paths.append(path.relative_to(git_copy).as_posix())
            if sorted(current_paths) != sorted(baseline):
                raise WorkspaceError("applied tree file list does not match baseline")
            changed = []
            for path, item in baseline.items():
                data = git_copy.joinpath(*PurePosixPath(path).parts).read_bytes()
                if sha256_bytes(data) != item["sha256"]:
                    changed.append(path)
            if tuple(sorted(changed)) != tuple(patch.paths):
                raise WorkspaceError("applied path set does not match the candidate")
            if require_tree_digest:
                digest = tree_sha256(git_copy, self.entries)
                if digest != patch.tree_sha256:
                    raise WorkspaceError("applied tree digest does not match the candidate")
            check_root = self._project_copy_without_git(git_copy)
            try:
                yield check_root
            finally:
                _rmtree(check_root)
                if check_root in self._copies:
                    self._copies.remove(check_root)
        finally:
            _rmtree(git_copy)
            if git_copy in self._copies:
                self._copies.remove(git_copy)

    def check_copy_from_base(self) -> Path:
        return self._project_copy_without_git(self.base)


@contextmanager
def open_workspace(
    repo: Path,
    base_sha: str,
    profile: RepoProfile,
    *,
    out: Path | None,
    view: PublicView | None = None,
) -> Iterator[Workspace]:
    root = _require_repo_root(repo)
    if len(base_sha) != 40 or any(ch not in "0123456789abcdef" for ch in base_sha):
        raise WorkspaceError("base_sha must be a resolved 40-character commit id")
    resolved = _git.resolve_commit(root, base_sha)
    if resolved != base_sha:
        raise WorkspaceError("base_sha does not match the repository object")
    out_path = _validate_out(root, out)
    selected = view or build_public_view(VIEW_LOCAL)
    for path in selected.excluded:
        if not path_is_under_root(path, profile.test_roots):
            raise WorkspaceError(f"excluded path is outside test roots: {path}")
    entries, blobs, referenced = _collect_visible_entries(root, base_sha, selected.excluded)
    selected = PublicView(name=selected.name, excluded=selected.excluded, referenced=referenced)
    _rows, view_sha256 = _manifest_digest(entries)

    temp_parent = Path(tempfile.gettempdir()).resolve()
    if _is_relative_to(temp_parent, root):
        temp_parent = root.parent.resolve()
    temp_root = Path(tempfile.mkdtemp(prefix="resolver-work-", dir=str(temp_parent)))
    if _is_relative_to(temp_root, root) or (
        out_path is not None and _is_relative_to(temp_root, out_path)
    ):
        _rmtree(temp_root)
        raise WorkspaceError("temporary workspace root must sit outside the repo and bundle")

    try:
        if out_path is not None and not out_path.exists():
            out_path.mkdir(parents=True, exist_ok=False)
        base = temp_root / "base"
        edit = temp_root / "edit"
        _write_snapshot(base, entries, blobs)
        for relative in selected.excluded:
            parent = PurePosixPath(relative).parent
            if str(parent) != ".":
                base.joinpath(*parent.parts).mkdir(parents=True, exist_ok=True)
        _ensure_profile_roots(base, profile)
        base_tree = _init_index(base, entries, blobs)
        _copy_tree_bytes(base, edit)
        edit_tree = _init_index(edit, entries, blobs)
        if edit_tree != base_tree:
            raise WorkspaceError("edit snapshot tree does not match base")
        work = Workspace(
            repo=root,
            base_sha=base_sha,
            profile=profile,
            temp_root=temp_root,
            base=base,
            edit=edit,
            entries=entries,
            blobs=blobs,
            view_sha256=view_sha256,
            base_tree=base_tree,
            out=out_path,
            public_view=selected,
        )
        yield work
    finally:
        _rmtree(temp_root)


def assert_sealed_view(work: Workspace, manifest: Mapping[str, object]) -> None:
    """Fail closed when a replay view does not match the sealed rules and hashes."""
    name = str(manifest.get("view") or VIEW_LOCAL)
    if name != work.public_view.name:
        raise WorkspaceError("public view name does not match the bundle")
    raw_excluded = manifest.get("excluded_paths") or ()
    if not isinstance(raw_excluded, (list, tuple)) or any(not isinstance(item, str) for item in raw_excluded):
        raise WorkspaceError("excluded paths are malformed")
    if tuple(raw_excluded) != work.public_view.excluded:
        raise WorkspaceError("excluded paths do not match the bundle")
    if str(manifest.get("view_sha256") or "") != work.view_sha256:
        raise WorkspaceError("public view hash does not match the bundle")
    sealed = manifest.get("excluded_hashes") or {}
    if not isinstance(sealed, Mapping):
        raise WorkspaceError("excluded hashes are malformed")
    actual = {str(key): str(value) for key, value in work.public_view.referenced.items()}
    recorded = {str(key): str(value) for key, value in sealed.items()}
    if recorded != actual:
        raise WorkspaceError("referenced test hashes do not match the bundle")
    rows = manifest.get("referenced_tests") or []
    if not isinstance(rows, list):
        raise WorkspaceError("referenced tests are malformed")
    for row in rows:
        if not isinstance(row, Mapping):
            raise WorkspaceError("referenced tests are malformed")
        path = str(row.get("path") or "")
        digest = str(row.get("sha256") or "")
        blob = work.blobs.get(path)
        if blob is None or sha256_bytes(blob) != digest:
            raise WorkspaceError("referenced test content hash mismatch")
