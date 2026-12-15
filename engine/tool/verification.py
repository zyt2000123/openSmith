"""Minimal evidence for the last directly observed test command.

Never infer a test verdict from assistant text, a command echo or a log line.
Only a simple, recognized invocation with a fresh process result qualifies.
"""

from __future__ import annotations

import re

_RUNNERS = {
    "pytest": "pytest",
    "python -m pytest": "pytest",
    "python3 -m pytest": "pytest",
    "python -m unittest": "unittest",
    "python3 -m unittest": "unittest",
    "node --test": "node --test",
    "npm test": "npm test",
    "npm run test": "npm test",
    "pnpm test": "pnpm test",
    "pnpm run test": "pnpm test",
    "yarn test": "yarn test",
    "bun test": "bun test",
    "go test": "go test",
    "cargo test": "cargo test",
}
# Deliberately small. A new option might select help, a dry run, list mode,
# a different executable, etc. Prefer an unknown result in ambiguous cases.
_TEST_ARG = re.compile(r"(?:-[qvxs]+|[A-Za-z0-9_./][A-Za-z0-9_./:-]*)")


def command_evidence(command: object, result: object) -> dict | None:
    code = getattr(result, "exit_code", None)
    if type(code) is not int or any(
        getattr(result, key, False)
        for key in ("timed_out", "error", "output_incomplete")
    ):
        return None
    if not isinstance(command, str) or not re.fullmatch(
        r"[A-Za-z0-9_./: \t-]{1,1024}", command
    ):
        return None
    words = command.split()
    if words[:2] == ["uv", "run"]:
        words = words[2:]
    for length in (3, 2, 1):
        runner = _RUNNERS.get(" ".join(words[:length]))
        if not runner:
            continue
        args = words[length:]
        if args and (
            runner not in {"pytest", "unittest", "node --test", "go test"}
            or not all(_TEST_ARG.fullmatch(word) for word in args)
        ):
            return None
        return {"runner": runner, "exit_code": code}
    return None


def validated_test_result(raw: object) -> dict | None:
    """Only persist the runner, process exit status and existing evidence digest."""
    if not isinstance(raw, dict):
        return None
    runner, code, digest = (
        raw.get("runner"),
        raw.get("exit_code"),
        raw.get("result_hash"),
    )
    if (
        runner not in _RUNNERS.values()
        or type(code) is not int
        or not -255 <= code <= 255
    ):
        return None
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    return {"runner": runner, "exit_code": code, "result_hash": digest}
