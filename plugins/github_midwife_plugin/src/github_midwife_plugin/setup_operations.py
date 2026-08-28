"""Executable, idempotent setup operations behind the frozen adapter protocol."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

from .setup_adapter_contract import (
    AdapterRequest,
    JsonObject,
    evidence,
    planned_action,
    public_string,
    result,
)
from .setup_adapter_runtime import CommandOutcome, Runtime, read_json_object

type OperationHandler = Callable[[AdapterRequest, Runtime], JsonObject]

_TEMPLATES = Path(__file__).resolve().parents[2] / "knowledge_base" / "hydration_templates"
_CLAUDE_HOOKS = Path(
    "plugins/github_midwife_plugin/claude_plugin/coordination-hooks/hooks/hooks.json"
)
_CODEX_HOOKS = Path(
    "plugins/github_midwife_plugin/codex_plugin/coordination-hooks/hooks/hooks.json"
)
_MODEL_CONFIGS = {
    "setup::models.configure_lm_studio_embeddings": Path(
        "profile/config/plugins/openai_embeddings_plugin.json"
    ),
    "setup::models.configure_lm_studio_inference": Path(
        "profile/config/plugins/default_inference_plugin.json"
    ),
}
_SESSION_ROOTS = {
    "hydration::sessions.register_codex_filesystem": (("codex_local", Path(".codex/sessions")),),
    "hydration::sessions.register_claude_filesystem": (
        ("claude_code_local", Path(".claude/projects")),
        ("claude_code_history", Path(".claude/history.jsonl")),
        ("claude_code_tasks", Path(".claude/tasks")),
    ),
}
_SETTINGS_URLS = {
    "macos::settings.background_items": "x-apple.systempreferences:com.apple.LoginItems-Settings.extension",
    "macos::settings.files_and_folders": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
}


def operation_handlers() -> dict[str, OperationHandler]:
    """Return the closed registry of target-local mutation handlers."""

    from .setup_plugin_operations import plugin_install
    from .setup_session_operations import session_source
    from .setup_shell_operations import shell

    return {
        "setup::tmux.install": _tmux,
        "genesis::solet.run": _genesis,
        "hydration::shell.install": shell,
        "genesis::autostart.install": _genesis,
        "macos::settings.background_items": _settings,
        "macos::settings.files_and_folders": _settings,
        "setup::models.configure_lm_studio_embeddings": _model_config,
        "setup::models.configure_lm_studio_inference": _model_config,
        "hydration::codex.install_plugin": plugin_install,
        "hydration::claude.install_plugin": plugin_install,
        "hydration::sessions.register_codex_filesystem": session_source,
        "hydration::sessions.register_claude_filesystem": session_source,
        "lifecycle::start": _start,
        "plugin::g_suite_plugin.configure": _manual_connector,
        "plugin::marketo_plugin.configure": _manual_connector,
        "plugin::salesforce_plugin.configure": _manual_connector,
        "plugin::schwab_market_data_plugin.configure": _manual_connector,
        "plugin::snowflake_plugin.configure": _manual_connector,
        "plugin::zuora_plugin.configure": _manual_connector,
        "plugin::external_postgres_plugin.configure_connection": _manual_connector,
    }


def _tmux(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    present = runtime.run(("/usr/bin/which", "tmux"), timeout_seconds=5).ok
    if request.phase == "probe":
        if present:
            return _verified(request, "tmux_available", "tmux is available", "command:tmux")
        return result(
            request,
            status="pending",
            actions=[
                planned_action(
                    action_id="tmux.install_homebrew_package",
                    title="Install tmux with Homebrew",
                    mutation_kind="package_install",
                    target="homebrew:tmux",
                    evidence_ref="tmux_missing",
                )
            ],
            evidence_items=[_boolean_evidence("tmux_available", present, "command:tmux")],
            repair="Approve the exact Homebrew tmux installation action.",
        )
    outcome = runtime.run(("brew", "install", "tmux"), timeout_seconds=request.timeout_seconds)
    return _apply_outcome(request, outcome, "tmux_install_failed")


def _genesis(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    marker = request.target / ".solet" / "genesis.json"
    plist = runtime.home / "Library" / "LaunchAgents" / f"local.solet.{request.name}.plist"
    satisfied = marker.is_file() and plist.is_file()
    if request.phase == "probe":
        if satisfied:
            return _verified(
                request, "genesis_artifacts", "genesis artifacts are present", str(marker)
            )
        actions = _genesis_actions(request, runtime, marker, plist)
        return result(
            request, status="pending", actions=actions, repair="Approve genesis materialization."
        )
    python = request.target / ".venv" / "bin" / "python3"
    if not python.is_file():
        return _blocked(request, "dependency_closure_missing", "Complete the target venv first.")
    outcome = runtime.run(
        (str(python), "-m", "github_midwife_plugin.genesis"),
        timeout_seconds=request.timeout_seconds,
        cwd=request.target,
        extra_env={
            "SOLET_NAME": request.name,
            "SOLET_ASSUME_YES": "1",
            "SOLET_PROFILE": cast(str, public_string(request, "setup_profile")),
        },
    )
    return _apply_outcome(request, outcome, "genesis_failed")


def _genesis_actions(
    request: AdapterRequest,
    runtime: Runtime,
    marker: Path,
    plist: Path,
) -> list[JsonObject]:
    if request.operation_ref == "genesis::autostart.install":
        return [_genesis_action("install_launchagent", "LaunchAgent", "launchagent_install", plist)]
    targets: tuple[tuple[str, str, str, Path | str], ...] = (
        (
            "install_allowlisted_plugins",
            "allowlisted target plugins",
            "plugin_install",
            request.target / ".venv",
        ),
        (
            "materialize_configuration",
            "target configuration",
            "config_write",
            request.target / "profile/config",
        ),
        (
            "seed_keychain_credential",
            "target database credential",
            "keychain_write",
            f"keychain:{request.name}-postgres",
        ),
        (
            "seed_vault_passphrase",
            "target vault passphrase",
            "secret_file_create",
            request.target / "profile/data/vault",
        ),
        (
            "materialize_knowledge_links",
            "knowledge-base links",
            "symlink_write",
            request.target / "knowledge_bases",
        ),
        ("install_launchagent", "LaunchAgent", "launchagent_install", plist),
        (
            "install_router",
            "identity-aware blue-green router",
            "service_install",
            f"launchagent:local.solet.{request.name}.router",
        ),
        (
            "install_named_launcher",
            "named no-MCP launcher",
            "symlink_write",
            runtime.home / ".local/bin" / request.name,
        ),
        ("finalize_genesis_marker", "genesis transaction marker", "state_write", marker),
    )
    return [
        _genesis_action(action_id, title, mutation_kind, target)
        for action_id, title, mutation_kind, target in targets
    ]


def _genesis_action(
    action_id: str,
    title: str,
    mutation_kind: str,
    target: Path | str,
) -> JsonObject:
    return planned_action(
        action_id=f"genesis.{action_id}",
        title=f"Ensure {title}",
        mutation_kind=mutation_kind,
        target=str(target),
        evidence_ref="genesis_artifacts_missing",
    )


def _settings(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    url = _SETTINGS_URLS[request.operation_ref]
    if request.phase == "probe":
        return result(
            request,
            status="awaiting_user",
            actions=[
                planned_action(
                    action_id="settings.open_reviewed_pane",
                    title="Open the reviewed macOS Settings pane",
                    mutation_kind="settings_open",
                    target=url,
                    evidence_ref="permission_not_positive",
                )
            ],
            error_kind="permission_not_positive",
            repair="Approve opening Settings, then grant access and resume; opening is not verification.",
        )
    outcome = runtime.run(("/usr/bin/open", url), timeout_seconds=10)
    if not outcome.ok:
        return _failed_outcome(request, outcome, "settings_open_failed")
    return result(
        request,
        status="awaiting_user",
        error_kind="permission_not_positive",
        retry_safe=True,
        repair="Grant access in the opened pane, then resume for a positive probe.",
    )


def _model_config(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    base_url = public_string(request, "lm_studio_base_url")
    model = public_string(request, "model")
    if base_url is None or model is None:
        return _blocked(
            request,
            "operation_input_missing",
            "The reviewed lm_studio_base_url and qualified model are both required.",
        )
    path = request.target / _MODEL_CONFIGS[request.operation_ref]
    current = read_json_object(path) or {}
    satisfied = current.get("base_url") == base_url and current.get("model") == model
    if request.phase == "probe":
        if satisfied:
            return _verified(request, "model_config", "qualified model is configured", str(path))
        return result(
            request,
            status="pending",
            actions=[
                planned_action(
                    action_id="models.write_qualified_selection",
                    title="Write the qualified model selection",
                    mutation_kind="config_write",
                    target=str(path),
                    evidence_ref="model_config_drift",
                )
            ],
            repair="Approve the exact non-secret model configuration shown.",
        )
    updated = dict(current)
    updated.update({"base_url": base_url, "model": model})
    runtime.atomic_write(path, json.dumps(updated, indent=2, sort_keys=True) + "\n", mode=0o600)
    return result(request, status="applied", retry_safe=True)


def _start(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    if request.phase == "probe":
        return _blocked(request, "protocol_error", "lifecycle::start is apply-only.")
    outcome = _kickstart(request, runtime)
    return _apply_outcome(request, outcome, "lifecycle_start_failed")


def _kickstart(request: AdapterRequest, runtime: Runtime) -> CommandOutcome:
    return runtime.run(
        ("/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/local.solet.{request.name}"),
        timeout_seconds=min(request.timeout_seconds, 60),
    )


def _manual_connector(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    del runtime
    actions = []
    if request.phase == "probe":
        actions = [
            planned_action(
                action_id="connector.capture_agent_blind_credential",
                title="Capture the connector credential through its agent-blind broker",
                mutation_kind="keychain_write",
                target=f"keychain:{request.operation_ref.rsplit('.', maxsplit=1)[0]}",
                evidence_ref="operator_secret_required",
            )
        ]
    return result(
        request,
        status="awaiting_user",
        error_kind="operator_secret_required",
        actions=actions,
        repair="Complete the connector's reviewed agent-blind credential flow, then resume.",
    )


def solet_call(
    request: AdapterRequest,
    runtime: Runtime,
    process_key: str,
    arguments: JsonObject,
) -> CommandOutcome:
    cli = request.target / ".venv/bin/solet-bridge"
    return runtime.run(
        (str(cli), "call", process_key, json.dumps(arguments, separators=(",", ":"))),
        timeout_seconds=min(request.timeout_seconds, 60),
        cwd=request.target,
        extra_env={"SOLET_NAME": request.name},
    )


def solet_call_succeeded(outcome: CommandOutcome) -> bool:
    payload = _solet_result(outcome)
    return payload is not None and payload.get("success") is True and payload.get("error") is None


def solet_data_string(outcome: CommandOutcome, key: str) -> str | None:
    payload = _solet_result(outcome)
    data = payload.get("data") if payload is not None else None
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def _solet_result(outcome: CommandOutcome) -> JsonObject | None:
    if not outcome.ok:
        return None
    try:
        raw: object = json.loads(outcome.stdout)
    except json.JSONDecodeError:
        return None
    outer = raw.get("result") if isinstance(raw, dict) else None
    return cast(JsonObject, outer) if isinstance(outer, dict) else None


def _verified(request: AdapterRequest, evidence_id: str, summary: str, source: str) -> JsonObject:
    return result(
        request,
        status="verified",
        evidence_items=[
            evidence(
                evidence_id=evidence_id,
                kind="behavior",
                status="verified",
                summary=summary,
                observed=True,
                expected=True,
                source=source,
            )
        ],
    )


def _boolean_evidence(evidence_id: str, observed: bool, source: str) -> JsonObject:
    return evidence(
        evidence_id=evidence_id,
        kind="behavior",
        status="verified" if observed else "blocked",
        summary=f"{evidence_id}={'true' if observed else 'false'}",
        observed=observed,
        expected=True,
        source=source,
    )


def _apply_outcome(request: AdapterRequest, outcome: CommandOutcome, error_kind: str) -> JsonObject:
    if outcome.ok:
        return result(request, status="applied", duration_ms=outcome.duration_ms, retry_safe=True)
    return _failed_outcome(request, outcome, error_kind)


def _failed_outcome(
    request: AdapterRequest,
    outcome: CommandOutcome,
    error_kind: str,
) -> JsonObject:
    return result(
        request,
        status="failed",
        error_kind="adapter_timeout" if outcome.timed_out else error_kind,
        retry_safe=False,
        exit_code=outcome.returncode,
        timed_out=outcome.timed_out,
        duration_ms=outcome.duration_ms,
        repair="Inspect the target-local public diagnostics and repair before resuming.",
    )


def _blocked(request: AdapterRequest, error_kind: str, repair: str) -> JsonObject:
    return result(
        request,
        status="blocked",
        error_kind=error_kind,
        retry_safe=True,
        repair=repair,
    )


def read_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


__all__ = ["OperationHandler", "operation_handlers"]
