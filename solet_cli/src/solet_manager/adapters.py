"""Fail-closed target-local adapter registry and subprocess transport."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .adapter_protocol import (
    DiscoveredCandidate,
    OperationRequest,
    OperationResult,
    PlannedAction,
)
from .adapter_validation import FORMULA_MARKER, bounded_redacted
from .errors import AdapterProtocolError
from .models import CheckpointStatus

__all__ = [
    "AdapterRegistry",
    "DiscoveredCandidate",
    "OperationRequest",
    "OperationResult",
    "PlannedAction",
    "invoke_adapter",
    "resolve_long_lived_python",
]


class AdapterRegistry:
    """Closed mapping from reviewed flow runners to target-local vectors."""

    def __init__(self, *, target: Path, base_python: Path | None = None) -> None:
        self.target = target
        self.base_python = base_python

    def command_for(self, runner: str) -> tuple[str, ...] | None:
        if runner == "bootstrap":
            bootstrap = self.target / "bootstrap.py"
            if self.base_python is not None and bootstrap.is_file():
                return (str(self.base_python), str(bootstrap), "--operation-adapter")
            return None
        adapter_module = (
            self.target
            / "plugins"
            / "github_midwife_plugin"
            / "src"
            / "github_midwife_plugin"
            / "setup_adapter.py"
        )
        target_python = self.target / ".venv" / "bin" / "python3"
        target_runners = {
            "external_cli",
            "genesis",
            "hydration",
            "platform_process",
            "system",
            "system_settings",
        }
        if (
            runner in target_runners
            and target_python.is_file()
            and adapter_module.is_file()
        ):
            return (
                str(target_python),
                "-m",
                "github_midwife_plugin.setup_adapter",
            )
        return None


def invoke_adapter(
    registry: AdapterRegistry,
    *,
    runner: str,
    request: OperationRequest,
) -> OperationResult:
    request.validate()
    command = registry.command_for(runner)
    if command is None:
        return OperationResult.blocked(
            request,
            error_kind="adapter_missing",
            repair=f"Install the reviewed {runner!r} target-local adapter and resume.",
        )
    started = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - vector comes from closed registry
            list(command),
            input=json.dumps(request.to_dict(), sort_keys=True, separators=(",", ":")),
            capture_output=True,
            check=False,
            text=True,
            timeout=request.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        elapsed = int((time.monotonic() - started) * 1000)
        return _timeout_result(request, elapsed)
    elapsed = int((time.monotonic() - started) * 1000)
    if completed.returncode != 0:
        return _exit_result(request, completed, elapsed)
    try:
        raw: object = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AdapterProtocolError(
            f"adapter stdout is not one JSON result: {exc}"
        ) from exc
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        raise AdapterProtocolError("adapter stdout must be one JSON object")
    return OperationResult.from_dict(raw, request)


def _timeout_result(request: OperationRequest, elapsed: int) -> OperationResult:
    return OperationResult(
        request.request_id,
        request.operation_id,
        request.phase,
        request.probe_purpose,
        CheckpointStatus.FAILED,
        "adapter_timeout",
        False,
        None,
        True,
        elapsed,
        "",
        "",
        (),
        (),
        (),
        "Inspect the target-local adapter and retry after resolving the timeout.",
    )


def _exit_result(
    request: OperationRequest,
    completed: subprocess.CompletedProcess[str],
    elapsed: int,
) -> OperationResult:
    return OperationResult(
        request.request_id,
        request.operation_id,
        request.phase,
        request.probe_purpose,
        CheckpointStatus.FAILED,
        "adapter_exit_error",
        False,
        completed.returncode,
        False,
        elapsed,
        bounded_redacted(completed.stdout),
        bounded_redacted(completed.stderr),
        (),
        (),
        (),
        "Inspect the redacted adapter diagnostics and repair the target-local operation.",
    )


def resolve_long_lived_python() -> Path | None:
    """Resolve Python 3.13 outside the manager formula keg and execute it."""

    candidates = [
        Path("/opt/homebrew/bin/python3.13"),
        Path("/usr/local/bin/python3.13"),
    ]
    discovered = shutil.which("python3.13")
    if discovered:
        candidates.append(Path(discovered))
    manager_prefix = Path(sys.prefix).resolve(strict=False)
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if not _eligible_python(candidate, resolved, manager_prefix):
            continue
        if _is_python_313(candidate):
            return candidate
    return None


def _eligible_python(candidate: Path, resolved: Path, manager_prefix: Path) -> bool:
    return (
        candidate.is_file()
        and FORMULA_MARKER not in str(candidate)
        and manager_prefix not in resolved.parents
    )


def _is_python_313(candidate: Path) -> bool:
    try:
        result = subprocess.run(
            [str(candidate), "--version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = f"{result.stdout} {result.stderr}".strip()
    return result.returncode == 0 and output.startswith("Python 3.13")
