"""Mechanical compaction of resolver conversation history."""

from __future__ import annotations

import json
from typing import Any

from resolver.budget import estimate_tokens
from resolver.contracts import sha256_bytes

COMPACT_SOFT_CAP = 48_000
COMPACT_WORKING_SET_WINDOWS = 6
COMPACT_WORKING_SET_TOKENS = 12_000
COMPACTABLE_TOOLS = ("read_file", "run_tests", "grep_code")
_TOOL_RANK = {name: index for index, name in enumerate(COMPACTABLE_TOOLS)}
_STUB_PREFIX = "[compacted "


def compact_messages(
    messages: list[dict[str, Any]],
    tool_schemas: list,
    budget: Any | None = None,
) -> None:
    """Rewrite older bulky tool results in place. Latest turn and working set stay intact."""
    events = _tool_events(messages)
    _stub_duplicates(messages, events)
    events = _tool_events(messages)
    if not _needs_unique_compaction(messages, tool_schemas, budget, use_last_prompt=True):
        return
    while True:
        candidate = _next_candidate(events)
        if candidate is None:
            break
        _write_stub(messages, candidate)
        events = _tool_events(messages)


def _needs_unique_compaction(
    messages: list[dict[str, Any]],
    tool_schemas: list,
    budget: Any | None,
    *,
    use_last_prompt: bool,
) -> bool:
    estimate = estimate_tokens(messages, tool_schemas)
    if estimate > COMPACT_SOFT_CAP:
        return True
    if budget is None:
        return False
    cost = estimate
    if use_last_prompt:
        cost = max(cost, int(getattr(budget, "last_prompt_tokens", 0) or 0))
    remaining_calls = max(1, int(budget.limits.model_calls) - int(budget.model_calls))
    return int(budget.tokens) + cost * remaining_calls > int(budget.limits.total_tokens)


def _tool_events(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    turn = -1
    call_meta: dict[str, tuple[str, Any]] = {}
    last_tool_turn: int | None = None
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            turn += 1
            call_meta = {}
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                call_meta[str(call.get("id") or "")] = (
                    str(function.get("name") or ""),
                    function.get("arguments"),
                )
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            name, raw_args = call_meta.get(call_id, ("", {}))
            content = message.get("content")
            text = content if isinstance(content, str) else "" if content is None else str(content)
            events.append(
                {
                    "index": index,
                    "turn": turn,
                    "name": name,
                    "args": _normalize_args(raw_args),
                    "content": text,
                    "latest": False,
                }
            )
            last_tool_turn = turn
    if last_tool_turn is not None:
        for event in events:
            event["latest"] = event["turn"] == last_tool_turn
    return events


def _stub_duplicates(messages: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
    newest: dict[tuple[str, str, str], int] = {}
    for event in events:
        if not _eligible(event, allow_latest=True):
            continue
        key = (event["name"], _canonical_args(event["args"]), _digest(event["content"]))
        newest[key] = event["index"]
    for event in events:
        if event["latest"] or not _eligible(event, allow_latest=True):
            continue
        key = (event["name"], _canonical_args(event["args"]), _digest(event["content"]))
        if newest.get(key) != event["index"]:
            _write_stub(messages, event)


def _next_candidate(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    protected = _working_set_indexes(events) | _protected_test_indexes(events)
    eligible = [
        event
        for event in events
        if _eligible(event, allow_latest=False) and event["index"] not in protected
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda event: (_TOOL_RANK.get(event["name"], 99), event["turn"], -len(event["content"]), event["index"]))
    return eligible[0]


def _working_set_indexes(events: list[dict[str, Any]]) -> set[int]:
    """Keep the newest unique read_file windows that fit the working-set budget."""
    chosen: set[int] = set()
    seen: set[tuple[str, int, int]] = set()
    tokens = 0
    for event in reversed(events):
        if event["name"] != "read_file" or not _eligible(event, allow_latest=True):
            continue
        key = _window_key(event)
        if key in seen:
            continue
        cost = max(1, (len(event["content"]) + 3) // 4)
        if chosen and (
            len(chosen) >= COMPACT_WORKING_SET_WINDOWS
            or tokens + cost > COMPACT_WORKING_SET_TOKENS
        ):
            break
        seen.add(key)
        chosen.add(event["index"])
        tokens += cost
    return chosen


def _protected_test_indexes(events: list[dict[str, Any]]) -> set[int]:
    """Keep the newest public and frozen test logs in full."""
    chosen: set[int] = set()
    seen: set[str] = set()
    for event in reversed(events):
        if event["name"] != "run_tests" or not _eligible(event, allow_latest=True):
            continue
        selector = str(event["args"].get("selector") or "")
        if selector not in {"public", "frozen"} or selector in seen:
            continue
        seen.add(selector)
        chosen.add(event["index"])
        if seen == {"public", "frozen"}:
            break
    return chosen


def _window_key(event: dict[str, Any]) -> tuple[str, int, int]:
    args = event["args"]
    path = str(args.get("path") or "")
    offset = args.get("offset", 1)
    limit = args.get("limit", 100)
    try:
        offset_n = int(offset)
    except (TypeError, ValueError):
        offset_n = 1
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = 100
    return path, offset_n, limit_n


def _eligible(event: dict[str, Any], *, allow_latest: bool) -> bool:
    if event["name"] not in _TOOL_RANK:
        return False
    if event["latest"] and not allow_latest:
        return False
    text = event["content"]
    if not text or text.startswith(_STUB_PREFIX) or text.startswith("Error:"):
        return False
    return True


def _write_stub(messages: list[dict[str, Any]], event: dict[str, Any]) -> None:
    messages[event["index"]]["content"] = _stub_text(event)


def _stub_text(event: dict[str, Any]) -> str:
    locator = _locator(event)
    digest = _digest(event["content"])[:8]
    hint = _reread_hint(event)
    return f"[compacted {event['name']} {locator} sha256={digest}; {hint}]"


def _locator(event: dict[str, Any]) -> str:
    name = event["name"]
    args = event["args"]
    content = event["content"]
    if name == "read_file":
        header = content.splitlines()[0] if content else ""
        if " lines " in header:
            return header
        path = str(args.get("path") or "")
        offset = args.get("offset", 1)
        limit = args.get("limit", 100)
        return f"{path} offset={offset} limit={limit}".strip()
    if name == "run_tests":
        return f"selector={args.get('selector') or ''}"
    if name == "grep_code":
        return f"query={args.get('query') or ''}"
    path = args.get("path", ".")
    return f"path={path}"


def _reread_hint(event: dict[str, Any]) -> str:
    name = event["name"]
    args = event["args"]
    if name == "read_file":
        path = str(args.get("path") or "")
        offset = args.get("offset", 1)
        limit = args.get("limit", 100)
        return (
            "read again only if the needed text is not visible; "
            f"read_file path={path} offset={offset} limit={limit}"
        )
    if name == "run_tests":
        return (
            "run again only if the needed log is not visible; "
            f"run_tests selector={args.get('selector') or ''}"
        )
    if name == "grep_code":
        return (
            "search again only if the needed hits are not visible; "
            f"grep_code query={args.get('query') or ''}"
        )
    return f"list again only if needed; list_files path={args.get('path', '.')}"


def _normalize_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _canonical_args(args: dict[str, Any]) -> str:
    return json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))
