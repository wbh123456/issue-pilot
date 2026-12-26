"""R2 workspace isolation and profile validation."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from resolver.contracts import ProfileError, WorkspaceError, load_profile, parse_profile_bytes
from resolver.workspace import open_workspace, resolve_base

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input_bytes,
        capture_output=True,
        check=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "app").mkdir()
    (repo / "tests").mkdir()
    (repo / "app" / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env\nignored.txt\n", encoding="utf-8")
    _git(repo, "add", "app/calc.py", "tests/test_calc.py", ".gitignore")
    _git(repo, "commit", "-m", "base")
    return repo


def _dirty_worktree(repo: Path) -> None:
    (repo / "app" / "calc.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app/calc.py")
    (repo / "app" / "calc.py").write_text("VALUE = 3\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("scratch\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")


def _worktree_digest(repo: Path) -> str:
    hasher = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            relative = path.relative_to(repo).as_posix()
            hasher.update(relative.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()


def _repo_state(repo: Path) -> tuple[str, bytes, bytes, str]:
    head = _git(repo, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    index = _git(repo, "ls-files", "--stage", "-z").stdout
    status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    return head, index, status, _worktree_digest(repo)


def _profile():
    return load_profile(PROFILE_PATH)


class TestProfile:
    def test_benchmark_profile_loads(self) -> None:
        profile = _profile()
        assert profile.source_roots == ("app",)
        assert profile.test_roots == ("tests",)
        assert profile.python_paths == (".",)
        assert profile.regression_argv == ("pytest", "tests", "-q")
        assert profile.lint_argv is not None
        assert profile.budget.command_seconds == 60

    def test_rejects_unknown_and_illegal_paths(self) -> None:
        raw = PROFILE_PATH.read_bytes()
        with pytest.raises(ProfileError, match="unknown"):
            parse_profile_bytes(raw + b"\nextra = 1\n")
        bad = raw.replace(b'source_roots = ["app"]', b'source_roots = ["../app"]')
        with pytest.raises(ProfileError):
            parse_profile_bytes(bad)
        overlap = raw.replace(b'test_roots = ["tests"]', b'test_roots = ["app"]')
        with pytest.raises(ProfileError, match="overlap"):
            parse_profile_bytes(overlap)


class TestWorkspaceIsolation:
    def test_dirty_repo_snapshot_and_r2(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        _dirty_worktree(repo)
        before = _repo_state(repo)
        sha = resolve_base(repo, "HEAD")
        out = tmp_path / "bundle"
        profile = _profile()

        with pytest.raises(RuntimeError, match="injected"):
            with open_workspace(repo, sha, profile, out=out) as work:
                assert (work.base / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"
                assert (work.edit / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"
                (work.edit / "app" / "calc.py").write_text("VALUE = 9\n", encoding="utf-8")
                assert (work.base / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"
                assert not (work.base / "untracked.txt").exists()
                assert not (work.base / ".env").exists()
                temp_root = work.temp_root
                raise RuntimeError("injected")

        assert _repo_state(repo) == before
        assert out.is_dir()
        assert not temp_root.exists()

        with open_workspace(repo, sha, profile, out=None) as second:
            assert not (second.edit / "app" / "calc.py").read_text(encoding="utf-8").endswith("9\n")
            assert (second.edit / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert _repo_state(repo) == before

    def test_head_resolved_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = _init_repo(tmp_path)
        calls = {"n": 0}
        original = resolve_base

        def wrapped(path: Path, rev: str) -> str:
            calls["n"] += 1
            return original(path, rev)

        monkeypatch.setattr("resolver.workspace.resolve_base", wrapped)
        sha = wrapped(repo, "HEAD")
        with open_workspace(repo, sha, _profile(), out=None) as work:
            assert work.base_sha == sha
        assert calls["n"] == 1

    def test_rejects_nonempty_out_and_out_inside_repo(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        sha = resolve_base(repo, "HEAD")
        nonempty = tmp_path / "full"
        nonempty.mkdir()
        (nonempty / "keep.txt").write_text("x\n", encoding="utf-8")
        with pytest.raises(WorkspaceError, match="not empty"):
            with open_workspace(repo, sha, _profile(), out=nonempty):
                pass
        inside = repo / "out"
        with pytest.raises(WorkspaceError, match="outside"):
            with open_workspace(repo, sha, _profile(), out=inside):
                pass
        assert not inside.exists()

    def test_rejects_symlink_submodule_and_reserved_repro(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        blob = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"app/calc.py\n")
        oid = blob.stdout.decode("ascii").strip()
        _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},link.py")
        _git(repo, "commit", "-m", "link")
        sha = resolve_base(repo, "HEAD")
        with pytest.raises(WorkspaceError, match="symbolic"):
            with open_workspace(repo, sha, _profile(), out=None):
                pass

        (tmp_path / "sub").mkdir()
        repo2 = _init_repo(tmp_path / "sub")
        head = _git(repo2, "rev-parse", "HEAD").stdout.decode("ascii").strip()
        _git(repo2, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor")
        _git(repo2, "commit", "-m", "submodule")
        sha2 = resolve_base(repo2, "HEAD")
        with pytest.raises(WorkspaceError, match="submodule"):
            with open_workspace(repo2, sha2, _profile(), out=None):
                pass

        (tmp_path / "repro").mkdir()
        repo3 = _init_repo(tmp_path / "repro")
        reserved = repo3 / "tests" / "_resolver"
        reserved.mkdir()
        (reserved / "test_repro.py").write_text("def test_x():\n    assert False\n", encoding="utf-8")
        _git(repo3, "add", "-f", "tests/_resolver/test_repro.py")
        _git(repo3, "commit", "-m", "reserved")
        sha3 = resolve_base(repo3, "HEAD")
        with pytest.raises(WorkspaceError, match="reserved"):
            with open_workspace(repo3, sha3, _profile(), out=None):
                pass
