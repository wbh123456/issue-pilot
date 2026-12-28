"""Task selection and the trusted test-file mapping for resolve-bench.

The resolver never imports this module. Issue text is the only task field that
may be shown to a model.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any, Sequence

from eval.matrix import VALID_SPLITS
from eval.runner import GOLD_DIR, gold_file_name


class TaskMapError(ValueError):
    """The dataset command does not map to one trusted test file."""


@dataclass(frozen=True)
class MappedTask:
    task: dict[str, Any]
    target_file: str
    gold_file: str
    gold_relative: str
    gold_node: str

    @property
    def task_id(self) -> str:
        return str(self.task["id"])

    @property
    def issue(self) -> str:
        return str(self.task["issue"])


def unique_target_file(test_command: str, test_roots: Sequence[str]) -> str:
    """Return the single pytest file named by a dataset command."""
    try:
        parts = shlex.split(test_command, posix=True)
    except ValueError as exc:
        raise TaskMapError(f"test_command cannot be parsed: {test_command}") from exc
    files: list[str] = []
    for part in parts:
        if not part or part.startswith("-") or part == "pytest":
            continue
        normalized = part.replace("\\", "/")
        if normalized.endswith(".py"):
            files.append(normalized)
    if len(files) != 1:
        raise TaskMapError(f"test_command must name exactly one file: {test_command}")
    target = files[0]
    if not any(target == root or target.startswith(root.rstrip("/") + "/") for root in test_roots):
        raise TaskMapError(f"target file is outside test roots: {target}")
    return target


def map_task(task: dict[str, Any], test_roots: Sequence[str]) -> MappedTask:
    target = unique_target_file(str(task.get("test_command") or ""), test_roots)
    filename = gold_file_name(task)
    gold_test = str(task.get("gold_test") or "")
    if not gold_test.isidentifier() or not gold_test.startswith("test_"):
        raise TaskMapError(f"gold_test is missing for {task.get('id')}")
    gold_path = GOLD_DIR / filename
    if not gold_path.is_file():
        raise TaskMapError(f"gold file is missing: {filename}")
    relative = f"tests/_gold/{filename}"
    return MappedTask(
        task=task,
        target_file=target,
        gold_file=filename,
        gold_relative=relative,
        gold_node=f"{relative}::{gold_test}",
    )


def select_tasks(
    dataset: Sequence[dict[str, Any]],
    *,
    split: str | None,
    task_ids: Sequence[str] | None,
) -> list[dict[str, Any]]:
    """Select tasks across splits, or inside one split including ``all``."""
    if split is None and not task_ids:
        raise TaskMapError("pass --tasks or --split")
    if split is not None and split != "all" and split not in VALID_SPLITS:
        known = ", ".join(("all", *VALID_SPLITS))
        raise TaskMapError(f"split must be one of {known}")
    chosen = list(dataset)
    if split is not None and split != "all":
        chosen = [task for task in chosen if task.get("split") == split]
        if not chosen:
            raise TaskMapError(f"no tasks in split {split!r}")
    if not task_ids:
        return chosen
    by_id = {str(task.get("id")): task for task in chosen}
    missing = [task_id for task_id in task_ids if task_id not in by_id]
    if missing:
        where = f"split {split!r}" if split else "dataset"
        raise TaskMapError(f"tasks not in {where}: {', '.join(missing)}")
    return [by_id[task_id] for task_id in task_ids]
