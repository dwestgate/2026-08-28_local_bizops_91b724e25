"""Coding-agent plugin and lifecycle-roster qualification probes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from ananta.core.plugins.profile_manifest import load_manifest_plugin_set

from .installation_doctor import _boolean_probe, _call_payload, _evidence, _solet_call, blocked
from .setup_adapter_contract import AdapterRequest, JsonObject, JsonValue, result
from .setup_adapter_runtime import CommandOutcome, Runtime, read_json_object


def plugin_visible(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    cli = "claude" if "claude" in request.operation_ref else "codex"
    selector = f"coordination-hooks@{request.name.replace('_', '-')}"
    root = _installed_plugin_root(request, runtime, cli, selector)
    manifest = _hook_manifest(request, cli, root)
    bound = _manifest_absolute(manifest, request.target)
    return _boolean_probe(
        request,
        evidence_id=f"{cli}_plugin_visible",
        ok=root is not None and bound,
        observed=root is not None and bound,
        source=str(manifest),
        repair=f"Install {selector} and bind its Python hooks to target Python 3.13.",
    )


def hook_behavior(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    cli = "claude" if "claude" in request.operation_ref else "codex"
    selector = f"coordination-hooks@{request.name.replace('_', '-')}"
    root = _installed_plugin_root(request, runtime, cli, selector)
    if root is None:
        return blocked(
            request,
            f"{cli}_plugin_cache_missing",
            f"Install {selector} through the supported {cli} plugin route.",
        )
    manifest = _hook_manifest(request, cli, root)
    hook_name = "step_zero_reminder.py" if cli == "claude" else "step_zero_reminder.js"
    hook = manifest.parent / hook_name
    if cli == "claude":
        vector = (str(request.target / ".venv/bin/python3"), str(hook))
    else:
        vector = ("node", str(hook))
    outcome = runtime.run(
        vector,
        timeout_seconds=10,
        extra_env={"AGENT_SESSION_LABEL": "Doctor-Fixture", "SOLET_NAME": request.name},
        input_text="{}",
    )
    active = outcome.ok and bool(outcome.stdout.strip())
    return _boolean_probe(
        request,
        evidence_id=f"{cli}_hook_behavior",
        ok=active,
        observed=active,
        source=str(hook),
        repair=f"Repair {cli} plugin cache and prove the Step Zero hook behaviorally.",
    )


def _hook_manifest(request: AdapterRequest, cli: str, root: Path | None = None) -> Path:
    if root is not None:
        return root / "hooks/hooks.json"
    return (
        request.target
        / f"plugins/github_midwife_plugin/{cli}_plugin/coordination-hooks/hooks/hooks.json"
    )


def _installed_plugin_root(
    request: AdapterRequest,
    runtime: Runtime,
    cli: str,
    selector: str,
) -> Path | None:
    if cli == "claude":
        listed = runtime.run((cli, "plugin", "list"), timeout_seconds=10)
        return _claude_plugin_root(runtime.home, selector) if listed.ok else None
    listed = runtime.run((cli, "plugin", "list", "--json"), timeout_seconds=10)
    return _codex_plugin_root(listed, selector, request.target)


def _claude_plugin_root(home: Path, selector: str) -> Path | None:
    registry = read_json_object(home / ".claude/plugins/installed_plugins.json")
    plugins = registry.get("plugins") if registry is not None else None
    rows = plugins.get(selector) if isinstance(plugins, dict) else None
    if not isinstance(rows, list):
        return None
    for row in cast(list[JsonValue], rows):
        install_path = row.get("installPath") if isinstance(row, dict) else None
        if isinstance(install_path, str) and Path(install_path).is_dir():
            return Path(install_path)
    return None


def _codex_plugin_root(
    outcome: CommandOutcome,
    selector: str,
    target: Path,
) -> Path | None:
    if not outcome.ok:
        return None
    try:
        payload: object = json.loads(outcome.stdout)
    except json.JSONDecodeError:
        return None
    installed = payload.get("installed") if isinstance(payload, dict) else None
    if not isinstance(installed, list):
        return None
    expected = target / "plugins/github_midwife_plugin/codex_plugin/coordination-hooks"
    for row in installed:
        if _codex_plugin_row_matches(row, selector, expected):
            return expected
    return None


def _codex_plugin_row_matches(row: object, selector: str, expected: Path) -> bool:
    if not isinstance(row, dict):
        return False
    source = row.get("source")
    source_path = source.get("path") if isinstance(source, dict) else None
    return (
        row.get("pluginId") == selector
        and row.get("installed") is True
        and row.get("enabled") is True
        and source_path == str(expected)
        and expected.is_dir()
    )


def _manifest_absolute(path: Path, target: Path) -> bool:
    manifest = read_json_object(path)
    if manifest is None:
        return False
    expected = str(target / ".venv/bin/python3")
    commands = _manifest_commands(manifest)
    python_commands = [command for command in commands if "python3" in command]
    return bool(python_commands) and all(
        command.startswith(expected) for command in python_commands
    )


def _manifest_commands(manifest: JsonObject) -> list[str]:
    hooks = manifest.get("hooks")
    if not isinstance(hooks, dict):
        return []
    commands: list[str] = []
    for event_entries in hooks.values():
        commands.extend(_event_commands(event_entries))
    return commands


def _event_commands(event_entries: JsonValue) -> list[str]:
    if not isinstance(event_entries, list):
        return []
    commands: list[str] = []
    for entry in event_entries:
        nested = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(nested, list):
            continue
        commands.extend(
            str(hook["command"])
            for hook in nested
            if isinstance(hook, dict) and isinstance(hook.get("command"), str)
        )
    return commands


def selected_plugins(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    for reference in ("hydration::codex.probe_plugin", "hydration::claude.probe_plugin"):
        child = AdapterRequest(
            request.request_id,
            request.operation_id,
            reference,
            request.phase,
            request.probe_purpose,
            request.attempt,
            request.name,
            request.target,
            request.flow_source_revision,
            request.answers_fingerprint,
            request.approval_fingerprint,
            request.dry_run,
            request.timeout_seconds,
            request.public_inputs,
        )
        if plugin_visible(child, runtime)["checkpoint_status"] != "verified":
            return blocked(
                request, "coding_agent_plugin_missing", "Repair selected coding-agent plugins."
            )
    return _boolean_probe(request, "coding_agent_plugins", True, True, str(request.target), "")


def selected_hooks(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    for reference in (
        "hydration::codex.probe_fresh_session",
        "hydration::claude.probe_fresh_session",
    ):
        child = AdapterRequest(
            request.request_id,
            request.operation_id,
            reference,
            request.phase,
            request.probe_purpose,
            request.attempt,
            request.name,
            request.target,
            request.flow_source_revision,
            request.answers_fingerprint,
            request.approval_fingerprint,
            request.dry_run,
            request.timeout_seconds,
            request.public_inputs,
        )
        if hook_behavior(child, runtime)["checkpoint_status"] != "verified":
            return blocked(request, "fresh_session_hook_failed", "Repair fresh-session hooks.")
    return _boolean_probe(request, "fresh_session_hooks", True, True, str(request.target), "")


def plugin_roster(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    desired = _desired_plugins(request)
    if desired is None:
        return blocked(
            request,
            "plugin_manifest_invalid",
            "Repair the generated profile/config/manifest.yaml before resuming.",
        )
    outcome = _solet_call(
        request, runtime, "service_interface::lifecycle_management_service::list_plugins", {}
    )
    payload = _call_payload(outcome)
    observed = _observed_plugins(payload.get("plugins"))
    if observed is None:
        return blocked(
            request,
            "plugin_roster_invalid",
            "Repair lifecycle plugin inventory until it returns a complete typed roster.",
        )
    actual, unready = observed
    exact = actual == desired and not unready
    error_kind = "plugin_roster_unready" if unready else "plugin_roster_mismatch"
    return result(
        request,
        status="verified" if exact else "blocked",
        error_kind=None if exact else error_kind,
        retry_safe=True,
        evidence_items=[
            _evidence(
                "plugin_roster",
                exact,
                "profile/config/manifest.yaml + lifecycle_management_service::list_plugins",
                cast(JsonValue, sorted(actual)),
                cast(JsonValue, sorted(desired)),
            )
        ],
        repair=None if exact else "Apply the generated manifest and repair every unready plugin.",
    )


def _desired_plugins(request: AdapterRequest) -> set[str] | None:
    try:
        desired = load_manifest_plugin_set(request.target / "profile")
    except (OSError, ValueError):
        return None
    return desired if desired else None


def _observed_plugins(value: JsonValue) -> tuple[set[str], set[str]] | None:
    if not isinstance(value, list) or not value:
        return None
    actual: set[str] = set()
    unready: set[str] = set()
    for row in value:
        normalized = _plugin_row(row)
        if normalized is None or normalized[0] in actual:
            return None
        name, ready = normalized
        actual.add(name)
        if not ready:
            unready.add(name)
    return actual, unready


def _plugin_row(value: JsonValue) -> tuple[str, bool] | None:
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    status = value.get("status")
    enabled = value.get("enabled")
    lifecycle_managed = value.get("lifecycle_managed")
    is_running = value.get("is_running")
    if not _valid_plugin_identity(name, status):
        return None
    flags = (enabled, lifecycle_managed, is_running)
    if not _boolean_flags(flags):
        return None
    enabled_flag, managed_flag, running_flag = cast(tuple[bool, bool, bool], flags)
    ready = enabled_flag and status == "ready" and (not managed_flag or running_flag)
    return cast(str, name), ready


def _valid_plugin_identity(name: object, status: object) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and status
        in {
            "ready",
            "uninitialized",
            "error",
        }
    )


def _boolean_flags(flags: tuple[object, object, object]) -> bool:
    return all(isinstance(flag, bool) for flag in flags)
