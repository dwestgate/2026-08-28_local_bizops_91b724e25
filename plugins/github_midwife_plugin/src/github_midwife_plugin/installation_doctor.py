"""Typed target-local probes consumed by create, start, and ``solet doctor``."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from .setup_adapter_contract import (
    AdapterRequest,
    JsonObject,
    JsonValue,
    evidence,
    result,
)
from .setup_adapter_runtime import CommandOutcome, Runtime

type ProbeHandler = Callable[[AdapterRequest, Runtime], JsonObject]

_READINESS_GATED_PURPOSES = frozenset({"stage_exit", "completion"})
_READINESS_POLL_SECONDS = 0.5
_READINESS_PROBE_TIMEOUT_SECONDS = 2
_READINESS_INPUT_PREFIX = "startup_readiness_"
_READINESS_BUDGET_SOURCE = "executor_contracts.start_command.timeout_seconds"
_READINESS_BUDGET_UNIT = "seconds"
_READINESS_SEMANTIC_SCOPE = (
    "target_start_through_target_cli_health_status_healthy"
)
_READINESS_RELEASE_SIGNAL = "target_cli_health_top_level_status_healthy"
_READINESS_SOURCE_ARTIFACT = "macos_setup_flow.json"
_READINESS_CONSUMERS = ("stage_exit", "completion")
_READINESS_CONSUMER_PROBES = ("embedding_request_succeeds",)
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
READINESS_PUBLIC_INPUT_KEYS = frozenset(
    {
        "startup_readiness_contract_version",
        "startup_readiness_contract_digest",
        "startup_readiness_source_artifact",
        "startup_readiness_budget_source",
        "startup_readiness_budget_unit",
        "startup_readiness_semantic_scope",
        "startup_readiness_release_signal",
        "startup_readiness_consumer_probe_purposes",
        "startup_readiness_consumer_probe_purpose",
        "startup_readiness_consumer_probe_refs",
        "startup_readiness_consumer_probe_ref",
        "startup_readiness_parent_budget_seconds",
        "startup_readiness_governed_process_call_seconds",
    }
)


@dataclass(frozen=True, slots=True)
class _ReadinessBudget:
    contract_version: int
    contract_digest: str
    source_artifact: str
    budget_source: str
    budget_unit: str
    semantic_scope: str
    release_signal: str
    consumer_probe_purposes: tuple[str, ...]
    consumer_probe_refs: tuple[str, ...]
    parent_budget_seconds: int
    governed_process_call_seconds: int

    @property
    def effective_wait_seconds(self) -> int:
        return self.parent_budget_seconds - self.governed_process_call_seconds


@dataclass(frozen=True, slots=True)
class _ReadinessObservation:
    budget: _ReadinessBudget
    monotonic_origin: float
    monotonic_deadline: float
    observed_at: float
    last_status: str
    probe_count: int


def probe_handlers() -> dict[str, ProbeHandler]:
    """Return the closed registry of reviewed post-venv probes."""

    from .installation_model_doctor import (
        embedding_qualification,
        inference_qualification,
        model_discovery,
        ollama_discovery,
        shell_path,
        shell_python,
    )
    from .installation_plugin_doctor import (
        hook_behavior,
        plugin_roster,
        plugin_visible,
        selected_hooks,
        selected_plugins,
    )
    from .installation_state_doctor import (
        journal_resume,
        knowledge,
        peer_identity,
        router,
        session_retrieval,
        session_roots,
    )

    handlers: dict[str, ProbeHandler] = {
        "setup::tmux.probe": _tmux,
        "hydration::shell.probe_path": shell_path,
        "hydration::shell.probe_python": shell_python,
        "setup::models.discover_lm_studio": model_discovery,
        "setup::models.discover_ollama": ollama_discovery,
        "setup::models.discover_embeddings": model_discovery,
        "setup::models.discover_inference": model_discovery,
        "setup::models.qualify_embedding": embedding_qualification,
        "setup::models.qualify_structured_actions": inference_qualification,
        "setup::models.qualify_representative_inference": inference_qualification,
        "genesis::solet.verify": _genesis,
        "genesis::autostart.verify": _autostart,
        "hydration::codex.probe_auth": _cli_auth,
        "hydration::claude.probe_auth": _cli_auth,
        "hydration::codex.probe_plugin": plugin_visible,
        "hydration::claude.probe_plugin": plugin_visible,
        "hydration::codex.probe_fresh_session": hook_behavior,
        "hydration::claude.probe_fresh_session": hook_behavior,
        "setup::coding_agents.verify_plugins": selected_plugins,
        "setup::coding_agents.verify_hooks": selected_hooks,
        "service_interface::lifecycle_management_service.list_plugins": plugin_roster,
        "hydration::sessions.probe_codex_roots": session_roots,
        "hydration::sessions.probe_claude_roots": session_roots,
        "service_interface::session_ledger_service.qualify_selected_sources": session_retrieval,
        "service_interface::local_self_deployment_service.swap_status": router,
        "plugin::agent_messaging_plugin.peer_identity": peer_identity,
        "service_interface::knowledge_service.search": knowledge,
        "setup::journal.qualify_resume": journal_resume,
    }
    for reference in _GENERIC_PROCESS_REFS:
        handlers[reference] = _generic_process
    return handlers


_GENERIC_PROCESS_REFS = {
    "service_interface::embedding_service.get_embedding_dimension",
    "service_interface::inference_service.qualify",
    "plugin::macos_vault_plugin.check_keychain",
    "plugin::macos_vault_plugin.qualify",
    "plugin::agent_messaging_plugin.qualify_fleet",
    "plugin::codex_filesystem_session_source_plugin.qualify",
    "plugin::claude_code_filesystem_session_source_plugin.qualify",
    "plugin::g_suite_plugin.test_connection",
    "plugin::jira_plugin.test_connection",
    "plugin::marketo_plugin.check_setup",
    "plugin::salesforce_plugin.probe_cli",
    "plugin::salesforce_plugin.test_connection",
    "plugin::schwab_market_data_plugin.test_connection",
    "plugin::snowflake_plugin.test_connection",
    "plugin::zuora_plugin.test_connection",
    "plugin::external_postgres_plugin.test_connection",
}


def _tmux(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    outcome = runtime.run(("/usr/bin/which", "tmux"), timeout_seconds=5)
    return _command_probe(request, outcome, "tmux_available", "Install tmux and resume.")


def _genesis(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    del runtime
    marker = request.target / ".solet/genesis.json"
    return _boolean_probe(
        request,
        evidence_id="genesis_artifacts",
        ok=marker.is_file(),
        observed=marker.is_file(),
        source=str(marker),
        repair="Resume genesis until its final marker is valid.",
    )


def _autostart(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    outcome = runtime.run(
        ("/bin/launchctl", "print", f"gui/{_uid()}/local.solet.{request.name}"),
        timeout_seconds=10,
    )
    return _command_probe(
        request, outcome, "launchagent_running", "Install or repair the LaunchAgent."
    )


def _uid() -> int:
    import os

    return os.getuid()


def _cli_auth(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    cli = "claude" if "claude" in request.operation_ref else "codex"
    outcome = runtime.run((cli, "--version"), timeout_seconds=10)
    return _command_probe(request, outcome, f"{cli}_cli", f"Install and authenticate {cli}.")


def _generic_process(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    readiness: _ReadinessObservation | None = None
    if request.probe_purpose in _READINESS_GATED_PURPOSES:
        readiness_outcome = _wait_for_target_readiness(request, runtime)
        if isinstance(readiness_outcome, dict):
            return readiness_outcome
        readiness = readiness_outcome
    key = _callable_to_process_key(request.operation_ref)
    arguments = {
        key: value
        for key, value in request.public_inputs.items()
        if not key.startswith(_READINESS_INPUT_PREFIX)
    }
    outcome = _solet_call(
        request,
        runtime,
        key,
        arguments,
        timeout_seconds=(
            readiness.budget.governed_process_call_seconds
            if readiness is not None
            else None
        ),
    )
    valid = _call_succeeded(outcome)
    repair = (
        f"Expected {key} to complete; found no successful process result. "
        "Verify the embedding_service binding, configured endpoint, and model, then retry setup."
        if key == "service_interface::embedding_service::get_embedding_dimension"
        else (
            f"Expected {key} to complete; found no successful process result. "
            "Verify the declared provider is registered and ready, repair its configured "
            "dependency, then retry setup."
        )
    )
    return _boolean_probe(
        request,
        request.operation_id,
        valid,
        valid,
        key,
        repair,
        duration_ms=outcome.duration_ms,
        extra_evidence=(
            [_readiness_evidence(request, readiness, process_called=True)]
            if readiness is not None
            else None
        ),
    )


def _wait_for_target_readiness(
    request: AdapterRequest,
    runtime: Runtime,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> _ReadinessObservation | JsonObject:
    """Wait until the target's existing bridge health signal is fully ready."""

    identity_failure = _readiness_target_identity_failure(request)
    if identity_failure is not None:
        return identity_failure
    budget = _readiness_budget(request)
    if isinstance(budget, dict):
        return budget
    wait_seconds = budget.effective_wait_seconds
    started = monotonic()
    deadline = started + wait_seconds
    last_status = "unreachable"
    probe_count = 0
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return _readiness_timeout_result(
                request,
                budget=budget,
                monotonic_origin=started,
                monotonic_deadline=deadline,
                observed_at=monotonic(),
                last_status=last_status,
                probe_count=probe_count,
            )
        outcome = runtime.run(
            (str(request.target / ".venv/bin/solet-bridge"), "health"),
            timeout_seconds=max(
                1,
                min(_READINESS_PROBE_TIMEOUT_SECONDS, math.ceil(remaining)),
            ),
            cwd=request.target,
            extra_env={"SOLET_NAME": request.name},
        )
        probe_count += 1
        last_status = _bridge_health_status(outcome)
        observed_at = monotonic()
        if last_status == "healthy" and observed_at < deadline:
            return _ReadinessObservation(
                budget=budget,
                monotonic_origin=started,
                monotonic_deadline=deadline,
                observed_at=observed_at,
                last_status=last_status,
                probe_count=probe_count,
            )
        remaining = deadline - observed_at
        if remaining <= 0:
            continue
        sleep(min(_READINESS_POLL_SECONDS, remaining))


def _readiness_target_identity_failure(request: AdapterRequest) -> JsonObject | None:
    target = request.target
    executable = target / ".venv/bin/solet-bridge"
    expected_shebang = f"#!{target}/.venv/bin/python3"
    try:
        target_valid = (
            target.is_dir()
            and not target.is_symlink()
            and target.resolve(strict=True) == target
        )
        executable_valid = executable.is_file() and not executable.is_symlink()
        with executable.open(encoding="utf-8") as stream:
            first_line = stream.readline().rstrip("\n")
    except (OSError, UnicodeError):
        target_valid = False
        executable_valid = False
        first_line = "unavailable"
    if target_valid and executable_valid and first_line == expected_shebang:
        return None
    return result(
        request,
        status="blocked",
        error_kind="target_readiness_identity_invalid",
        retry_safe=False,
        evidence_items=[
            evidence(
                evidence_id="target_readiness_identity",
                kind="readiness",
                status="blocked",
                summary="target-local health executable identity is invalid",
                observed="noncanonical_or_foreign",
                expected=expected_shebang,
                source=str(executable),
            )
        ],
        repair=(
            f"Restore the canonical non-symlink target at {target} and its target-bound "
            f"launcher {executable}; the governed process was not called."
        ),
    )


def _bridge_health_status(outcome: CommandOutcome) -> str:
    if outcome.timed_out:
        return "unreachable_timeout"
    if not outcome.ok:
        return "unreachable"
    try:
        payload: object = json.loads(outcome.stdout)
    except json.JSONDecodeError:
        return "invalid_response"
    if not isinstance(payload, dict):
        return "invalid_response"
    status = payload.get("status")
    return status if isinstance(status, str) and status else "invalid_response"


def _readiness_budget(request: AdapterRequest) -> _ReadinessBudget | JsonObject:
    values = request.public_inputs
    present_keys = {key for key in values if key.startswith(_READINESS_INPUT_PREFIX)}
    if present_keys != set(READINESS_PUBLIC_INPUT_KEYS):
        return _readiness_configuration_failure(
            request,
            "startup readiness lineage has a missing or unknown field",
        )
    contract_version = values["startup_readiness_contract_version"]
    digest = values["startup_readiness_contract_digest"]
    source_artifact = values["startup_readiness_source_artifact"]
    budget_source = values["startup_readiness_budget_source"]
    budget_unit = values["startup_readiness_budget_unit"]
    semantic_scope = values["startup_readiness_semantic_scope"]
    release_signal = values["startup_readiness_release_signal"]
    raw_consumers = values["startup_readiness_consumer_probe_purposes"]
    consumer = values["startup_readiness_consumer_probe_purpose"]
    raw_consumer_probes = values["startup_readiness_consumer_probe_refs"]
    consumer_probe = values["startup_readiness_consumer_probe_ref"]
    parent = values["startup_readiness_parent_budget_seconds"]
    reserve = values["startup_readiness_governed_process_call_seconds"]
    scalars_valid = _readiness_identity_valid(
        request=request,
        contract_version=contract_version,
        digest=digest,
        source_artifact=source_artifact,
        budget_source=budget_source,
        budget_unit=budget_unit,
        semantic_scope=semantic_scope,
        release_signal=release_signal,
        raw_consumers=raw_consumers,
        consumer=consumer,
        raw_consumer_probes=raw_consumer_probes,
        consumer_probe=consumer_probe,
    )
    arithmetic_valid = _readiness_arithmetic_valid(
        request=request,
        parent=parent,
        reserve=reserve,
    )
    if not scalars_valid or not arithmetic_valid:
        return _readiness_configuration_failure(
            request,
            "startup readiness lineage contradicts its released source",
        )
    return _ReadinessBudget(
        contract_version=cast(int, contract_version),
        contract_digest=cast(str, digest),
        source_artifact=cast(str, source_artifact),
        budget_source=cast(str, budget_source),
        budget_unit=cast(str, budget_unit),
        semantic_scope=cast(str, semantic_scope),
        release_signal=cast(str, release_signal),
        consumer_probe_purposes=tuple(_READINESS_CONSUMERS),
        consumer_probe_refs=tuple(_READINESS_CONSUMER_PROBES),
        parent_budget_seconds=cast(int, parent),
        governed_process_call_seconds=cast(int, reserve),
    )


def _readiness_identity_valid(
    *,
    request: AdapterRequest,
    contract_version: JsonValue,
    digest: JsonValue,
    source_artifact: JsonValue,
    budget_source: JsonValue,
    budget_unit: JsonValue,
    semantic_scope: JsonValue,
    release_signal: JsonValue,
    raw_consumers: JsonValue,
    consumer: JsonValue,
    raw_consumer_probes: JsonValue,
    consumer_probe: JsonValue,
) -> bool:
    version_valid = not isinstance(contract_version, bool) and contract_version == 1
    digest_valid = isinstance(digest, str) and _SHA256.fullmatch(digest) is not None
    source_valid = all(
        (
            source_artifact == _READINESS_SOURCE_ARTIFACT,
            budget_source == _READINESS_BUDGET_SOURCE,
            budget_unit == _READINESS_BUDGET_UNIT,
            semantic_scope == _READINESS_SEMANTIC_SCOPE,
            release_signal == _READINESS_RELEASE_SIGNAL,
        )
    )
    consumer_valid = all(
        (
            raw_consumers == list(_READINESS_CONSUMERS),
            consumer == request.probe_purpose,
            consumer in _READINESS_CONSUMERS,
            raw_consumer_probes == list(_READINESS_CONSUMER_PROBES),
            consumer_probe == request.operation_id,
            consumer_probe in _READINESS_CONSUMER_PROBES,
        )
    )
    return all((version_valid, digest_valid, source_valid, consumer_valid))


def _readiness_arithmetic_valid(
    *,
    request: AdapterRequest,
    parent: JsonValue,
    reserve: JsonValue,
) -> bool:
    return (
        not isinstance(parent, bool)
        and isinstance(parent, int)
        and not isinstance(reserve, bool)
        and isinstance(reserve, int)
        and parent == request.timeout_seconds
        and reserve >= 1
        and reserve < parent
    )


def _readiness_configuration_failure(
    request: AdapterRequest,
    reason: str,
) -> JsonObject:
    source = f"{_READINESS_SOURCE_ARTIFACT}:{_READINESS_BUDGET_SOURCE}"
    return result(
        request,
        status="blocked",
        error_kind="target_readiness_configuration_invalid",
        retry_safe=False,
        evidence_items=[
            evidence(
                evidence_id="target_readiness_budget",
                kind="configuration",
                status="blocked",
                summary=reason,
                observed="invalid",
                expected="finite_positive_derived_budget",
                source=source,
            )
        ],
        repair=(
            f"Restore the validated startup readiness authority at {source}; "
            "the governed process was not called."
        ),
    )


def _readiness_timeout_result(
    request: AdapterRequest,
    *,
    budget: _ReadinessBudget,
    monotonic_origin: float,
    monotonic_deadline: float,
    observed_at: float,
    last_status: str,
    probe_count: int,
) -> JsonObject:
    health_command = f"{request.target}/.venv/bin/solet-bridge health"
    observation = _ReadinessObservation(
        budget=budget,
        monotonic_origin=monotonic_origin,
        monotonic_deadline=monotonic_deadline,
        observed_at=observed_at,
        last_status=last_status,
        probe_count=probe_count,
    )
    elapsed_seconds = max(0.0, observed_at - monotonic_origin)
    return result(
        request,
        status="blocked",
        error_kind="target_readiness_timeout",
        retry_safe=True,
        duration_ms=int(elapsed_seconds * 1000),
        evidence_items=[
            _readiness_evidence(request, observation, process_called=False)
        ],
        repair=(
            f"Waited {budget.effective_wait_seconds} seconds for {request.name!r} "
            f"target-local health status=healthy under {budget.source_artifact}:"
            f"{budget.budget_source}; last status was {last_status}. The governed "
            f"process was not called. Run `{health_command}`, inspect the target startup "
            "log if it remains non-healthy, then retry create."
        ),
    )


def _readiness_evidence(
    request: AdapterRequest,
    observation: _ReadinessObservation,
    *,
    process_called: bool,
) -> JsonObject:
    budget = observation.budget
    executable = str(request.target / ".venv/bin/solet-bridge")
    elapsed = max(0.0, observation.observed_at - observation.monotonic_origin)
    remaining = max(0.0, observation.monotonic_deadline - observation.observed_at)
    observed: JsonObject = {
        "target_name": request.name,
        "target_root": str(request.target),
        "target_executable": executable,
        "signal_source": "target-local-cli",
        "release_signal": budget.release_signal,
        "last_health_status": observation.last_status,
        "health_probe_count": observation.probe_count,
        "source_artifact": budget.source_artifact,
        "budget_source": budget.budget_source,
        "budget_unit": budget.budget_unit,
        "semantic_scope": budget.semantic_scope,
        "contract_version": budget.contract_version,
        "contract_fingerprint": budget.contract_digest,
        "parent_budget_seconds": budget.parent_budget_seconds,
        "governed_process_call_reservation_seconds": (
            budget.governed_process_call_seconds
        ),
        "derived_wait_seconds": budget.effective_wait_seconds,
        "monotonic_origin_seconds": observation.monotonic_origin,
        "monotonic_deadline_seconds": observation.monotonic_deadline,
        "observed_at_monotonic_seconds": observation.observed_at,
        "elapsed_seconds": elapsed,
        "remaining_margin_seconds": remaining,
        "governed_process_called": process_called,
    }
    return evidence(
        evidence_id="target_bridge_ready",
        kind="readiness",
        status="verified" if process_called else "blocked",
        summary=(
            "exact target-local health released the governed process"
            if process_called
            else "exact target-local health did not release the governed process"
        ),
        observed=observed,
        expected="healthy_before_absolute_deadline",
        source=f"command:{executable} health;SOLET_NAME={request.name}",
    )


def _callable_to_process_key(reference: str) -> str:
    prefix, remainder = reference.split("::", maxsplit=1)
    if "." not in remainder:
        return reference
    provider, function = remainder.rsplit(".", maxsplit=1)
    return f"{prefix}::{provider}::{function}"


def _solet_call(
    request: AdapterRequest,
    runtime: Runtime,
    process_key: str,
    arguments: JsonObject,
    *,
    timeout_seconds: int | None = None,
) -> CommandOutcome:
    return runtime.run(
        (
            str(request.target / ".venv/bin/solet-bridge"),
            "call",
            process_key,
            json.dumps(arguments, separators=(",", ":")),
        ),
        timeout_seconds=(
            min(request.timeout_seconds, 60)
            if timeout_seconds is None
            else timeout_seconds
        ),
        cwd=request.target,
        extra_env={"SOLET_NAME": request.name},
    )


def _call_payload(outcome: CommandOutcome) -> JsonObject:
    outer = _call_result(outcome)
    if outer is None or outer.get("success") is not True:
        return {}
    data = outer.get("data")
    return data if isinstance(data, dict) else {}


def _call_succeeded(outcome: CommandOutcome) -> bool:
    outer = _call_result(outcome)
    return outer is not None and outer.get("success") is True and outer.get("error") is None


def _call_result(outcome: CommandOutcome) -> JsonObject | None:
    if not outcome.ok:
        return None
    try:
        raw: object = json.loads(outcome.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    outer = raw.get("result")
    return cast(JsonObject, outer) if isinstance(outer, dict) else None


def nonempty_process_probe(
    request: AdapterRequest,
    outcome: CommandOutcome,
    evidence_id: str,
) -> JsonObject:
    payload = _call_payload(outcome)
    count = payload.get("count")
    results = payload.get("results")
    nonempty = (isinstance(count, int) and count > 0) or (
        isinstance(results, list) and bool(results)
    )
    return _boolean_probe(
        request,
        evidence_id,
        nonempty,
        nonempty,
        evidence_id,
        f"Repair {evidence_id.replace('_', ' ')} and require a non-empty result.",
    )


def _command_probe(
    request: AdapterRequest,
    outcome: CommandOutcome,
    evidence_id: str,
    repair: str,
) -> JsonObject:
    return _boolean_probe(
        request,
        evidence_id,
        outcome.ok,
        outcome.ok,
        f"command:{evidence_id}",
        repair,
        duration_ms=outcome.duration_ms,
    )


def _boolean_probe(
    request: AdapterRequest,
    evidence_id: str,
    ok: bool,
    observed: JsonValue,
    source: str,
    repair: str,
    *,
    duration_ms: int = 0,
    extra_evidence: list[JsonObject] | None = None,
) -> JsonObject:
    evidence_items = [_evidence(evidence_id, ok, source, observed, True)]
    if extra_evidence is not None:
        evidence_items.extend(extra_evidence)
    return result(
        request,
        status="verified" if ok else "blocked",
        error_kind=None if ok else f"{evidence_id}_failed",
        retry_safe=True,
        duration_ms=duration_ms,
        evidence_items=evidence_items,
        repair=None if ok else repair,
    )


def _evidence(
    evidence_id: str,
    ok: bool,
    source: str,
    observed: JsonValue,
    expected: JsonValue,
) -> JsonObject:
    return evidence(
        evidence_id=evidence_id,
        kind="behavior",
        status="verified" if ok else "blocked",
        summary=f"{evidence_id} {'verified' if ok else 'not verified'}",
        observed=observed,
        expected=expected,
        source=source,
    )


def blocked(request: AdapterRequest, error_kind: str, repair: str) -> JsonObject:
    return result(
        request,
        status="blocked",
        error_kind=error_kind,
        retry_safe=True,
        repair=repair,
    )


__all__ = ["ProbeHandler", "probe_handlers"]
