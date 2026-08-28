"""Claude and Codex plugin installation operations."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import cast

from .setup_adapter_contract import AdapterRequest, JsonObject, JsonValue, planned_action, result
from .setup_adapter_runtime import Runtime, read_json_object
from .setup_operations import (
    _CLAUDE_HOOKS,
    _CODEX_HOOKS,
    _apply_outcome,
    _blocked,
    _failed_outcome,
    _verified,
)


def plugin_install(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    is_claude = request.operation_ref == "hydration::claude.install_plugin"
    cli = "claude" if is_claude else "codex"
    marketplace = request.name.replace("_", "-")
    manifest = request.target / (_CLAUDE_HOOKS if is_claude else _CODEX_HOOKS)
    selector = f"coordination-hooks@{marketplace}"
    listed = runtime.run((cli, "plugin", "list"), timeout_seconds=10)
    interpreter_ok = _manifest_has_absolute_python(manifest, request.target)
    satisfied = listed.ok and selector in listed.stdout and interpreter_ok
    if request.phase == "probe":
        if satisfied:
            return _verified(
                request, f"{cli}_plugin", f"{cli} plugin is visible and bound", str(manifest)
            )
        actions = [
            planned_action(
                action_id=f"{cli}.patch_hook_interpreter",
                title=f"Bind every {cli} Python hook to target Python 3.13",
                mutation_kind="plugin_manifest_write",
                target=str(manifest),
                evidence_ref="hook_interpreter_not_absolute",
            ),
            planned_action(
                action_id=f"{cli}.register_marketplace",
                title=f"Register the {cli} coordination marketplace",
                mutation_kind="plugin_marketplace_write",
                target=str(request.target),
                evidence_ref="plugin_not_visible",
            ),
            planned_action(
                action_id=f"{cli}.install_coordination_hooks",
                title=f"Install and enable {selector}",
                mutation_kind="plugin_install",
                target=selector,
                evidence_ref="plugin_not_visible",
            ),
        ]
        return result(
            request, status="pending", actions=actions, repair=f"Approve the {cli} CLI changes."
        )
    patch_error = _patch_hook_manifest(manifest, request.target, runtime)
    if patch_error is not None:
        return _blocked(request, "hook_manifest_invalid", patch_error)
    add = runtime.run(
        (cli, "plugin", "marketplace", "add", str(request.target)),
        timeout_seconds=request.timeout_seconds,
        cwd=request.target,
    )
    if not add.ok:
        return _failed_outcome(request, add, f"{cli}_marketplace_failed")
    install_vector = (
        (cli, "plugin", "install", selector) if is_claude else (cli, "plugin", "add", selector)
    )
    installed = runtime.run(
        install_vector, timeout_seconds=request.timeout_seconds, cwd=request.target
    )
    return _apply_outcome(request, installed, f"{cli}_plugin_install_failed")


def _manifest_has_absolute_python(path: Path, target: Path) -> bool:
    manifest = read_json_object(path)
    if manifest is None:
        return False
    expected = str(target / ".venv/bin/python3")
    commands = _hook_commands(manifest)
    python_commands = [
        command for command in commands if command.endswith("python3") or "python3 " in command
    ]
    return bool(python_commands) and all(
        command.startswith(expected) for command in python_commands
    )


def _patch_hook_manifest(path: Path, target: Path, runtime: Runtime) -> str | None:
    manifest = read_json_object(path)
    if manifest is None:
        return f"hook manifest is absent or invalid: {path}"
    expected = str(target / ".venv/bin/python3")
    if not isinstance(manifest.get("hooks"), dict):
        return "hook manifest lacks the hooks object"
    changed = False
    for hook in _hook_records(manifest):
        command = cast(str, hook["command"])
        replacement = _absolute_python_command(command, expected)
        if replacement is not None:
            hook["command"] = replacement
            changed = True
    if changed:
        runtime.atomic_write(path, json.dumps(manifest, indent=2) + "\n", mode=0o644)
    return None


def _hook_commands(manifest: JsonObject) -> list[str]:
    return [cast(str, hook["command"]) for hook in _hook_records(manifest)]


def _hook_records(manifest: JsonObject) -> list[JsonObject]:
    hooks = manifest.get("hooks")
    records: list[JsonObject] = []
    if not isinstance(hooks, dict):
        return records
    for event_entries in hooks.values():
        if not isinstance(event_entries, list):
            continue
        for entry in event_entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                continue
            for hook in cast(list[JsonValue], entry["hooks"]):
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    records.append(hook)
    return records


def _absolute_python_command(command: str, expected: str) -> str | None:
    if command == "python3":
        return expected
    if command.startswith("python3 "):
        return shlex.quote(expected) + command[len("python3") :]
    return None
