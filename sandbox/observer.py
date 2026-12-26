"""Trusted pytest plugin that writes a complete per-node JSON report.

Installed in the sandbox image as ``issue_pilot_observer``. The plugin must
not import the host harness. Results go to ``RESOLVER_RESULTS_DIR``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

SCHEMA_VERSION = 1

_STATE: dict[str, Any] = {
    "collected": [],
    "collection_errors": [],
    "reports": {},
    "imported_modules": {},
}


def _results_dir() -> Path:
    raw = os.environ.get("RESOLVER_RESULTS_DIR") or "/results"
    return Path(raw)


def _check_id() -> str:
    return os.environ.get("RESOLVER_CHECK_ID") or ""


def _excinfo_payload(excinfo: Any) -> dict[str, Any]:
    if excinfo is None:
        return {}
    typename = getattr(getattr(excinfo, "type", None), "__name__", None) or str(
        getattr(excinfo, "typename", "") or ""
    )
    message = ""
    try:
        message = str(excinfo.value)
    except Exception:
        message = str(excinfo)
    line = None
    file = None
    tb = getattr(excinfo, "tb", None)
    traceback = getattr(excinfo, "traceback", None)
    if traceback:
        try:
            entry = traceback[-1]
            path = getattr(entry, "path", None) or getattr(entry, "fspath", None)
            file = str(path) if path is not None else None
            lineno = getattr(entry, "lineno", None)
            if isinstance(lineno, int):
                line = lineno + 1 if lineno >= 0 else lineno
        except Exception:
            pass
    elif tb is not None:
        try:
            while tb.tb_next is not None:
                tb = tb.tb_next
            file = tb.tb_frame.f_code.co_filename
            line = tb.tb_lineno
        except Exception:
            pass
    return {"type": typename, "message": message, "line": line, "file": file}


def _record_modules() -> None:
    import sys

    recorded: dict[str, str] = {}
    for name, module in list(sys.modules.items()):
        if name == "app" or name.startswith("app."):
            path = getattr(module, "__file__", None)
            if path:
                recorded[name] = str(path)
    _STATE["imported_modules"] = recorded


def pytest_configure(config: Any) -> None:  # noqa: ARG001
    _STATE["collected"] = []
    _STATE["collection_errors"] = []
    _STATE["reports"] = {}
    _STATE["imported_modules"] = {}


def pytest_collectreport(report: Any) -> None:
    if getattr(report, "failed", False):
        _STATE["collection_errors"].append(
            {
                "nodeid": getattr(report, "nodeid", ""),
                "outcome": getattr(report, "outcome", "failed"),
                "message": str(getattr(report, "longrepr", "") or ""),
            }
        )


def pytest_collection_finish(session: Any) -> None:
    _STATE["collected"] = [item.nodeid for item in session.items]
    _record_modules()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    outcome = yield
    report = outcome.get_result()
    nodeid = report.nodeid
    bucket = _STATE["reports"].setdefault(nodeid, {"nodeid": nodeid})
    payload: dict[str, Any] = {"outcome": report.outcome}
    wasxfail = getattr(report, "wasxfail", None)
    if wasxfail:
        payload["wasxfail"] = str(wasxfail)
    if report.failed or report.outcome == "failed":
        payload.update(_excinfo_payload(getattr(call, "excinfo", None)))
        if "message" not in payload or not payload.get("message"):
            payload["message"] = str(getattr(report, "longrepr", "") or "")
        longrepr = getattr(report, "longrepr", None)
        reprcrash = getattr(longrepr, "reprcrash", None)
        if reprcrash is not None:
            payload["file"] = payload.get("file") or str(getattr(reprcrash, "path", "") or "")
            crash_line = getattr(reprcrash, "lineno", None)
            if payload.get("line") is None and isinstance(crash_line, int):
                payload["line"] = crash_line
            crash_message = getattr(reprcrash, "message", None)
            if crash_message:
                payload["message"] = str(crash_message)
    bucket[report.when] = payload
    _record_modules()


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:  # noqa: ARG001
    _record_modules()
    reports = []
    for nodeid in _STATE["collected"]:
        item = _STATE["reports"].get(nodeid) or {"nodeid": nodeid}
        reports.append(
            {
                "nodeid": nodeid,
                "setup": item.get("setup"),
                "call": item.get("call"),
                "teardown": item.get("teardown"),
            }
        )
    extra = [
        item
        for nodeid, item in _STATE["reports"].items()
        if nodeid not in set(_STATE["collected"])
    ]
    reports.extend(extra)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "check_id": _check_id(),
        "finished": True,
        "exitstatus": int(exitstatus),
        "collected": list(_STATE["collected"]),
        "collection_errors": list(_STATE["collection_errors"]),
        "reports": reports,
        "imported_modules": dict(_STATE["imported_modules"]),
    }
    directory = _results_dir()
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / "pytest.json.tmp"
    final = directory / "pytest.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(final)
