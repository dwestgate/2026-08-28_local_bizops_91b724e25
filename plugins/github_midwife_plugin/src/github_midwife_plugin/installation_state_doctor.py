"""Session, router, peer, knowledge, and journal qualification probes."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TypeGuard

from .installation_doctor import (
    _boolean_probe,
    _call_payload,
    _solet_call,
    _uid,
    nonempty_process_probe,
)
from .setup_adapter_contract import AdapterRequest, JsonObject, JsonValue
from .setup_adapter_runtime import Runtime, read_json_object


def session_roots(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    roots = (
        [runtime.home / ".codex/sessions"]
        if "codex" in request.operation_ref
        else [
            runtime.home / ".claude/projects",
            runtime.home / ".claude/history.jsonl",
            runtime.home / ".claude/tasks",
        ]
    )
    readable = all(path.exists() and path.stat().st_uid == _uid() for path in roots)
    return _boolean_probe(
        request,
        "session_roots",
        readable,
        [str(path) for path in roots],
        "filesystem:approved_roots",
        "Approve and expose only readable current-user session roots.",
    )


def session_retrieval(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    outcome = _solet_call(
        request,
        runtime,
        "service_interface::session_ledger_service::qualify_selected_sources",
        {
            "target": str(request.target),
            "name": request.name,
            "answers_fingerprint": request.answers_fingerprint,
        },
    )
    payload = _call_payload(outcome)
    valid = _selected_sources_qualification_valid(payload)
    return _boolean_probe(
        request,
        "selected_session_sources",
        valid,
        _selected_sources_observation(payload),
        "service_interface::session_ledger_service::qualify_selected_sources",
        "Repair manager-answer identity, source registration, backfill, and retrieval proof.",
    )


def _selected_sources_qualification_valid(payload: JsonObject) -> bool:
    if payload.get("target_identity_matched") is not True:
        return False
    if payload.get("answers_fingerprint_matched") is not True:
        return False
    sources = payload.get("sources")
    return isinstance(sources, list) and bool(sources) and all(
        _selected_source_row_valid(source) for source in sources
    )


def _selected_source_row_valid(source: JsonValue) -> bool:
    """Require measured registration and retrieval for each consented selection."""

    if not isinstance(source, dict):
        return False
    selected = source.get("selected")
    consented = source.get("consented")
    if not isinstance(selected, bool) or not isinstance(consented, bool):
        return False
    if not (selected and consented):
        return True
    backfill_count = source.get("backfill_count")
    return (
        source.get("registered") is True
        and isinstance(backfill_count, int)
        and backfill_count > 0
        and source.get("retrieval_ok") is True
    )


def _selected_sources_observation(payload: JsonObject) -> JsonObject:
    sources = payload.get("sources")
    bounded_sources: list[JsonValue] = []
    if isinstance(sources, list):
        for source in sources:
            if not isinstance(source, dict):
                continue
            name = source.get("source")
            if not isinstance(name, str):
                continue
            bounded_sources.append(
                {
                    "source": name,
                    "selected": source.get("selected") is True,
                    "consented": source.get("consented") is True,
                    "registered": source.get("registered") is True,
                    "backfill_count": source.get("backfill_count")
                    if isinstance(source.get("backfill_count"), int)
                    else 0,
                    "retrieval_ok": source.get("retrieval_ok") is True,
                }
            )
    return {
        "record_source": payload.get("record_source")
        if isinstance(payload.get("record_source"), str)
        else "unknown",
        "target_identity_matched": payload.get("target_identity_matched") is True,
        "answers_fingerprint_matched": payload.get("answers_fingerprint_matched") is True,
        "qualification_reason": payload.get("qualification_reason")
        if isinstance(payload.get("qualification_reason"), str)
        else None,
        "sources": bounded_sources,
    }


def router(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    outcome = _solet_call(
        request,
        runtime,
        "service_interface::local_self_deployment_service::swap_status",
        {},
    )
    payload = _call_payload(outcome)
    router = payload.get("router_status")
    active = router.get("active_instance_id") if isinstance(router, dict) else None
    valid = _router_identity_valid(router)
    return _boolean_probe(
        request,
        "router_identity",
        valid,
        _bounded_router_instance_id(active),
        "service_interface::local_self_deployment_service::swap_status",
        "Repair router activation until the active identity belongs to this target.",
    )


def _router_identity_valid(router: object) -> bool:
    """Validate the router's canonical active binding without target-name matching."""

    if not isinstance(router, dict):
        return False
    active_color = router.get("active_color")
    active_instance_id = router.get("active_instance_id")
    colors = router.get("colors")
    if not isinstance(active_color, str) or not isinstance(active_instance_id, str):
        return False
    if not _router_active_values_valid(active_color, active_instance_id):
        return False
    if not isinstance(colors, list):
        return False
    return _router_active_roster_matches(colors, active_color, active_instance_id)


def _router_active_values_valid(active_color: object, active_instance_id: object) -> bool:
    if not isinstance(active_color, str) or active_color not in {"blue", "green"}:
        return False
    if not isinstance(active_instance_id, str):
        return False
    return active_instance_id == _canonical_router_instance_id(active_color, active_instance_id)


def _bounded_router_instance_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return _canonical_router_instance_id("blue", value) or _canonical_router_instance_id(
        "green", value
    )


def _canonical_router_instance_id(color: str, value: str) -> str | None:
    return value if re.fullmatch(rf"solet-{color}-[0-9a-f]{{8}}", value) is not None else None


def _router_active_roster_matches(
    colors: list[object], active_color: str, active_instance_id: str
) -> bool:
    active_rows: list[dict[str, object]] = []
    for entry in colors:
        if not _router_roster_row_valid(entry):
            return False
        if entry["status"] == "active":
            active_rows.append(entry)
    return len(active_rows) == 1 and (
        active_rows[0].get("color") == active_color
        and active_rows[0].get("instance_id") == active_instance_id
    )


def _router_roster_row_valid(entry: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(entry, dict):
        return False
    color = entry.get("color")
    instance_id = entry.get("instance_id")
    status = entry.get("status")
    return (
        isinstance(color, str)
        and isinstance(instance_id, str)
        and status in {"active", "inactive"}
        and _router_active_values_valid(color, instance_id)
    )


def peer_identity(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    outcome = _solet_call(request, runtime, "plugin::agent_messaging_plugin::peer_identity", {})
    payload = _call_payload(outcome)
    valid = (
        payload.get("caller_identity_available") is True
        and isinstance(payload.get("registered_bridge"), bool)
        and isinstance(payload.get("bridge_identity"), str)
        and _launcher_identity_valid(request)
        and _named_cli_valid(request, runtime)
    )
    return _boolean_probe(
        request,
        "peer_identity",
        valid,
        valid,
        "plugin::agent_messaging_plugin::peer_identity",
        "Repair the named CLI and stable-session launchers, then re-probe the bridge.",
    )


def _launcher_identity_valid(request: AdapterRequest) -> bool:
    launchers = {
        request.target / "client/bin" / f"claude-{request.name}": (
            f'SOLET_NAME="{request.name}"',
            "AGENT_SESSION_ID=",
        ),
        request.target / "client/bin" / f"codex-{request.name}": (
            f'export SOLET_NAME="{request.name}"',
            "export AGENT_SESSION_ID=",
        ),
    }
    return all(
        all(marker in _read_text(path) for marker in markers) for path, markers in launchers.items()
    )


def _named_cli_valid(request: AdapterRequest, runtime: Runtime) -> bool:
    launcher = runtime.home / ".local/bin" / request.name
    try:
        return launcher.resolve(strict=True) == (request.target / ".venv/bin/solet-bridge").resolve(
            strict=True
        )
    except OSError:
        return False


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def knowledge(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    outcome = _solet_call(
        request,
        runtime,
        "service_interface::knowledge_service::search",
        {"query": "session start orientation", "top_k": 1},
    )
    return nonempty_process_probe(request, outcome, "knowledge_retrieval")


def journal_resume(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    del runtime
    path = request.target / ".solet/install-state.json"
    state = read_json_object(path)
    valid = state is not None and all(
        (
            state.get("name") == request.name,
            state.get("target") == str(request.target),
            state.get("flow_id") == "macos.repository_setup",
            state.get("flow_source_revision") == request.flow_source_revision,
            state.get("answers_fingerprint") == request.answers_fingerprint,
        )
    )
    return _boolean_probe(
        request,
        "journal_resume",
        valid,
        valid,
        str(path),
        "Resume create once so the target completion projection is verified.",
    )
