"""Live Docker checks for resolver read-only mounts and observer reports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from resolver.checks import parse_pytest_report
from sandbox.image import run_docker
from sandbox.runner import SandboxRunner, SandboxUnusableError

pytestmark = pytest.mark.docker


def _container_exists(name: str) -> bool:
    proc = run_docker(["inspect", name], timeout=30)
    return proc.returncode == 0


@pytest.fixture
def resolver_workspace(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    results = tmp_path / "results"
    project.mkdir()
    results.mkdir()
    (project / "app").mkdir()
    (project / "app" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_probe.py").write_text(
        "from pathlib import Path\n"
        "\n"
        "def test_cannot_write_source():\n"
        "    path = Path('/workspace/app/mod.py')\n"
        "    try:\n"
        "        path.write_text('VALUE = 2\\n')\n"
        "    except OSError:\n"
        "        Path('/results/probe.txt').write_text('wrote-results\\n')\n"
        "        return\n"
        "    raise AssertionError('source write succeeded')\n"
        "\n"
        "def test_sleep():\n"
        "    import time\n"
        "    time.sleep(120)\n",
        encoding="utf-8",
    )
    return project, results


class TestResolverDocker:
    def test_readonly_source_and_writable_results(
        self, docker_preflight, resolver_workspace: tuple[Path, Path]
    ) -> None:
        project, results = resolver_workspace
        source_before = (project / "app" / "mod.py").read_bytes()
        with SandboxRunner(
            project,
            task_id="resolver-ro",
            workspace_read_only=True,
            results_host=results,
            check_id="live-1",
            pythonpath="/workspace",
            pull_never=True,
        ) as sandbox:
            command = sandbox.run(
                [
                    "pytest",
                    "-p",
                    "issue_pilot_observer",
                    "-p",
                    "no:cacheprovider",
                    "tests/test_probe.py::test_cannot_write_source",
                    "-q",
                ]
            )
        assert command.exit_code == 0, command.stdout + command.stderr
        assert (project / "app" / "mod.py").read_bytes() == source_before
        assert (results / "probe.txt").read_text(encoding="utf-8") == "wrote-results\n"
        payload = json.loads((results / "pytest.json").read_text(encoding="utf-8"))
        parsed = parse_pytest_report(
            payload, check_id="live-1", exit_code=command.exit_code, kind="regression"
        )
        assert parsed.complete
        assert parsed.nodes["tests/test_probe.py::test_cannot_write_source"] == "PASS"

    def test_second_check_does_not_see_previous_results(
        self, docker_preflight, resolver_workspace: tuple[Path, Path], tmp_path: Path
    ) -> None:
        project, results = resolver_workspace
        (results / "stale.txt").write_text("old\n", encoding="utf-8")
        fresh = tmp_path / "results-2"
        fresh.mkdir()
        with SandboxRunner(
            project,
            task_id="resolver-iso",
            workspace_read_only=True,
            results_host=fresh,
            check_id="live-2",
            pythonpath="/workspace",
            pull_never=True,
        ) as sandbox:
            sandbox.run(
                [
                    "pytest",
                    "-p",
                    "issue_pilot_observer",
                    "-p",
                    "no:cacheprovider",
                    "tests/test_probe.py::test_cannot_write_source",
                    "-q",
                ]
            )
        assert not (fresh / "stale.txt").exists()
        assert (fresh / "pytest.json").is_file()

    def test_timeout_destroys_container(
        self, docker_preflight, resolver_workspace: tuple[Path, Path]
    ) -> None:
        project, results = resolver_workspace
        with SandboxRunner(
            project,
            task_id="resolver-timeout",
            command_timeout=3,
            workspace_read_only=True,
            results_host=results,
            check_id="live-3",
            pull_never=True,
        ) as sandbox:
            name = sandbox.meta.container_name
            result = sandbox.run(
                ["pytest", "tests/test_probe.py::test_sleep", "-q"]
            )
            assert result.timed_out
            with pytest.raises(SandboxUnusableError):
                sandbox.run(["pytest", "tests/test_probe.py::test_cannot_write_source", "-q"])
        assert name
        assert not _container_exists(name)
