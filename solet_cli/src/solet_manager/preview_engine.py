"""No-write create preview orchestration."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from .adapters import (
    AdapterRegistry,
    OperationResult,
    invoke_adapter,
    resolve_long_lived_python,
)
from .config import CreateConfig
from .contracts import (
    ContractBundle,
    target_contract_directory,
    validate_normalized_answers,
)
from .decision_discovery import (
    discover_and_qualify_decisions,
    eligible_discovered_decision_ids,
)
from .errors import ContractError, StateConflictError, StateError
from .flow import (
    SetupPlan,
    active_discovered_decision_ids,
    approval_fingerprint,
    build_setup_plan,
    canonical_planned_actions,
    current_frontier_stage_ids,
    order_decision_prompts,
    reconcile_stage_probe_activation,
    render_consents,
    render_decisions,
    static_decision_prompts,
    validate_stage_probe_state,
)
from .models import CheckpointStatus, CommandResult, ExitCode, JsonValue
from .operation_records import next_attempt, operation_request
from .paths import ManagerPaths
from .registry import InstanceRegistry
from .release_lock import SeedLock, load_seed_lock
from .resume_rules import (
    assert_decision_revision_allowed,
    merge_decision_inputs,
    render_recorded_decisions,
)
from .stage_boundaries import (
    canonical_stage_probe_observation,
    run_stage_boundaries,
    stage_probe_status_dict,
)
from .transaction import (
    Transaction,
    assert_resume_identity,
    canonical_sha256,
    load_transaction,
)


@dataclass(frozen=True)
class PreviewRound:
    """One prospective frontier evaluation and its no-write observations."""

    transaction: Transaction
    answers: dict[str, JsonValue]
    frontier: tuple[str, ...]
    plan: SetupPlan | None
    stage_observations: dict[str, JsonValue]
    decision_observations: dict[str, JsonValue]
    decision_prompts: list[JsonValue]
    decision_errors: list[JsonValue]
    unresolved_actions: list[str]
    operation_results: dict[str, OperationResult]
    terminal: bool


def preview_create(
    *,
    paths: ManagerPaths,
    contract_directory: Path | None,
    seed_lock_path: Path,
    registry: InstanceRegistry,
    config: CreateConfig,
    decision_selections: dict[str, JsonValue] | None = None,
    decision_source: str = "flag",
    decision_sources: dict[str, str] | None = None,
) -> CommandResult:
    """Return the exact no-write preview currently knowable by the manager."""

    selections, sources = merge_decision_inputs(
        config,
        decision_selections,
        decision_source,
        decision_sources,
    )
    transaction = load_transaction(paths.transaction_path(config.name))
    if transaction is not None:
        return _resume_preview(
            paths=paths,
            registry=registry,
            config=config,
            transaction=transaction,
            selections=selections,
            decision_source=decision_source,
            sources=sources,
        )
    return _new_preview(
        paths=paths,
        contract_directory=contract_directory,
        seed_lock_path=seed_lock_path,
        config=config,
        selections=selections,
        decision_source=decision_source,
        sources=sources,
    )


def _resume_preview(
    *,
    paths: ManagerPaths,
    registry: InstanceRegistry,
    config: CreateConfig,
    transaction: Transaction,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> CommandResult:
    assert_resume_identity(
        transaction,
        name=config.name,
        target=config.target,
        input_fingerprint=canonical_sha256(config.to_identity_dict()),
    )
    if not config.target.exists():
        return acquisition_preview(
            config=config,
            seed=transaction.seed,
            flow_id=transaction.flow_id,
            flow_source_revision=transaction.flow_source_revision,
            flow_contract_digest=transaction.flow_contract_digest,
            deferred_decisions=(),
            rendered_decisions=render_recorded_decisions(transaction.answers),
            unresolved_decisions=(),
            decision_prompts=[],
        )
    bundle = ContractBundle.load(
        source_revision=transaction.flow_source_revision,
        directory=target_contract_directory(config.target),
        expected_digest=transaction.flow_contract_digest,
    )
    return setup_preview(
        paths=paths,
        registry=registry,
        config=config,
        bundle=bundle,
        decision_selections=selections,
        decision_source=decision_source,
        decision_sources=sources,
    )


def _new_preview(
    *,
    paths: ManagerPaths,
    contract_directory: Path | None,
    seed_lock_path: Path,
    config: CreateConfig,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> CommandResult:
    if config.target.exists():
        if _is_empty_directory(config.target):
            quoted_target = shlex.quote(str(config.target))
            raise StateConflictError(
                "new create expected a target path that does not exist; found "
                f"an empty directory at {config.target}",
                repair=(
                    f"Run `rmdir -- {quoted_target}`, then rerun the same create "
                    "command; or choose a target path that does not exist."
                ),
            )
        raise StateConflictError(
            "new create expected a target path that does not exist; found an "
            f"existing non-empty or non-directory path at {config.target}",
            repair=(
                "Choose a target path that does not exist. To diagnose this path "
                f"without changing it, run `solet inspect --target "
                f"{shlex.quote(str(config.target))}`."
            ),
        )
    seed = load_seed_lock(seed_lock_path)
    bundle = ContractBundle.load(
        source_revision=seed.commit,
        directory=contract_directory,
    )
    plan = build_setup_plan(
        bundle=bundle,
        config=config,
        seed=seed,
        journal_path=paths.transaction_path(config.name),
        prospective_consents=False,
        decision_selections=selections,
        decision_source=decision_source,
        decision_sources=sources,
    )
    decisions = cast(dict[str, JsonValue], plan.answers["decisions"])
    deferred = active_discovered_decision_ids(bundle, decisions)
    unresolved_static = tuple(
        decision_id
        for decision_id in plan.unresolved_decisions
        if decision_id not in deferred
    )
    return acquisition_preview(
        config=config,
        seed=seed,
        flow_id=bundle.flow_id,
        flow_source_revision=bundle.source_revision,
        flow_contract_digest=bundle.contract_digest,
        deferred_decisions=deferred,
        rendered_decisions=render_decisions(bundle, plan),
        unresolved_decisions=unresolved_static,
        decision_prompts=static_decision_prompts(bundle, plan),
    )


def _is_empty_directory(target: Path) -> bool:
    if not target.is_dir():
        return False
    try:
        return next(target.iterdir(), None) is None
    except OSError:
        return False


def acquisition_preview(
    *,
    config: CreateConfig,
    seed: SeedLock,
    flow_id: str,
    flow_source_revision: str,
    flow_contract_digest: str,
    deferred_decisions: tuple[str, ...],
    rendered_decisions: list[JsonValue],
    unresolved_decisions: tuple[str, ...],
    decision_prompts: list[JsonValue],
) -> CommandResult:
    action: dict[str, JsonValue] = {
        "id": "manager.acquire_locked_seed",
        "title": f"Materialize locked seed {seed.release_tag}",
        "mutation_kind": "directory_create",
        "target": str(config.target),
        "requires_confirmation": True,
        "condition_or_evidence_ref": "target_absent",
    }
    resolved_config = config.to_public_dict()
    resolved_config["decisions"] = {
        decision_id: value
        for decision_id, value in config.decisions.items()
        if decision_id not in deferred_decisions
    }
    fingerprint = canonical_sha256(
        {
            "flow_id": flow_id,
            "flow_source_revision": flow_source_revision,
            "flow_contract_digest": flow_contract_digest,
            "seed_identity": seed.identity_dict(),
            "name": config.name,
            "target": str(config.target),
            "resolved_config": resolved_config,
            "manager_actions": [action],
        }
    )
    blocking = bool(unresolved_decisions)
    data = _acquisition_data(
        config=config,
        seed=seed,
        flow_contract_digest=flow_contract_digest,
        action=action,
        rendered_decisions=rendered_decisions,
        unresolved_decisions=unresolved_decisions,
        deferred_decisions=deferred_decisions,
        decision_prompts=decision_prompts,
    )
    if not blocking:
        data["approval_fingerprint"] = fingerprint
    return CommandResult(
        kind="create_preview",
        status="awaiting_user" if blocking else "preview_ready",
        message=f'Create Solet "{config.name}" at {config.target}',
        exit_code=ExitCode.HUMAN_ACTION if blocking else ExitCode.OK,
        error_kind="decisions_required" if blocking else None,
        repair=(
            "Add these exact [decisions] keys: "
            + ", ".join(unresolved_decisions)
            + "; or use interactive selection."
            if blocking
            else None
        ),
        data=data,
    )


def _acquisition_data(
    *,
    config: CreateConfig,
    seed: SeedLock,
    flow_contract_digest: str,
    action: dict[str, JsonValue],
    rendered_decisions: list[JsonValue],
    unresolved_decisions: tuple[str, ...],
    deferred_decisions: tuple[str, ...],
    decision_prompts: list[JsonValue],
) -> dict[str, JsonValue]:
    return {
        "name": config.name,
        "target": str(config.target),
        "source": seed.identity_dict(),
        "flow_contract_digest": flow_contract_digest,
        "autostart": config.autostart,
        "operations": [],
        "manager_actions": [action],
        "planned_actions": [],
        "consents": [],
        "decisions": rendered_decisions,
        "unresolved_decisions": list(unresolved_decisions),
        "deferred_setup_decisions": list(deferred_decisions),
        "unresolved_consents": [],
        "unresolved_actions": [],
        "decision_prompts": decision_prompts,
        "decision_errors": [
            {
                "id": decision_id,
                "error_kind": "decision_selection_required",
            }
            for decision_id in unresolved_decisions
        ],
        "probe_observations": {"target_state": "absent"},
        "dry_run_writes": 0,
    }


def setup_preview(
    *,
    paths: ManagerPaths,
    registry: InstanceRegistry,
    config: CreateConfig,
    bundle: ContractBundle,
    decision_selections: dict[str, JsonValue] | None,
    decision_source: str,
    decision_sources: dict[str, str] | None,
) -> CommandResult:
    transaction = _load_setup_transaction(paths, config, bundle)
    initial = PreviewRound(
        transaction=reconcile_stage_probe_activation(
            bundle,
            transaction,
            transaction.answers,
        ),
        answers=transaction.answers,
        frontier=(),
        plan=None,
        stage_observations={},
        decision_observations={},
        decision_prompts=[],
        decision_errors=[],
        unresolved_actions=[],
        operation_results={},
        terminal=False,
    )
    adapter_registry = AdapterRegistry(
        target=config.target,
        base_python=resolve_long_lived_python(),
    )
    evaluated = _converge_preview(
        paths=paths,
        config=config,
        bundle=bundle,
        durable=transaction,
        registry=adapter_registry,
        initial=initial,
        decision_selections=decision_selections,
        decision_source=decision_source,
        decision_sources=decision_sources,
    )
    plan = evaluated.plan or _empty_frontier_plan(
        paths,
        config,
        bundle,
        transaction,
        evaluated.answers,
    )
    return _render_setup_preview(
        registry=registry,
        config=config,
        bundle=bundle,
        transaction=transaction,
        evaluated=evaluated,
        plan=plan,
    )


def _load_setup_transaction(
    paths: ManagerPaths,
    config: CreateConfig,
    bundle: ContractBundle,
) -> Transaction:
    transaction = load_transaction(paths.transaction_path(config.name))
    if transaction is None:
        raise StateConflictError("materialized target lacks its manager transaction")
    try:
        validate_normalized_answers(bundle, transaction.answers)
    except ContractError as exc:
        raise StateError(
            f"recorded normalized answers are corrupt: {exc}",
            repair="Restore the pinned transaction journal from a trusted copy.",
        ) from exc
    validate_stage_probe_state(bundle, transaction, transaction.answers)
    return transaction


def _converge_preview(
    *,
    paths: ManagerPaths,
    config: CreateConfig,
    bundle: ContractBundle,
    durable: Transaction,
    registry: AdapterRegistry,
    initial: PreviewRound,
    decision_selections: dict[str, JsonValue] | None,
    decision_source: str,
    decision_sources: dict[str, str] | None,
) -> PreviewRound:
    current = initial
    for _round in range(len(bundle.stages) + 1):
        current = _evaluate_frontier(
            paths=paths,
            config=config,
            bundle=bundle,
            durable=durable,
            registry=registry,
            previous=current,
            decision_selections=decision_selections,
            decision_source=decision_source,
            decision_sources=decision_sources,
        )
        if current.terminal:
            return current
    raise StateConflictError("stage frontier did not converge")


def _evaluate_frontier(
    *,
    paths: ManagerPaths,
    config: CreateConfig,
    bundle: ContractBundle,
    durable: Transaction,
    registry: AdapterRegistry,
    previous: PreviewRound,
    decision_selections: dict[str, JsonValue] | None,
    decision_source: str,
    decision_sources: dict[str, str] | None,
) -> PreviewRound:
    frontier = current_frontier_stage_ids(bundle, previous.transaction, previous.answers)
    if not frontier:
        return _empty_round(previous, frontier)
    plan = build_setup_plan(
        bundle=bundle,
        config=config,
        seed=durable.seed,
        journal_path=paths.transaction_path(config.name),
        prospective_consents=True,
        decision_selections=(
            config.decisions if decision_selections is None else decision_selections
        ),
        recorded_answers=previous.answers,
        decision_source=decision_source,
        decision_sources=(
            config.decision_sources if decision_sources is None else decision_sources
        ),
        resolution_stage_ids=set(frontier),
        operation_stage_ids=set(frontier),
    )
    # Required-decision blocking remains scoped to this frontier. Discovery is
    # separately eligible only for an exact ID whose own runner is available;
    # never widen the complete decision closure by stage.
    eligible_discovery_ids = eligible_discovered_decision_ids(
        bundle=bundle,
        plan=plan,
        registry=registry,
        frontier_stage_ids=set(frontier),
    )
    assert_decision_revision_allowed(durable, plan.answers, bundle)
    working = reconcile_stage_probe_activation(
        bundle,
        previous.transaction,
        plan.answers,
    )
    discovered, decision_errors, decision_observations = (
        discover_and_qualify_decisions(
            bundle=bundle,
            transaction=durable,
            plan=plan,
            registry=registry,
            eligible_decision_ids=eligible_discovery_ids,
        )
    )
    decision_prompts = order_decision_prompts(
        bundle,
        static_decision_prompts(bundle, plan),
        discovered,
    )
    working, observations, entry_failures = run_stage_boundaries(
        bundle=bundle,
        transaction=working,
        registry=registry,
        stage_ids=frontier,
        boundary="entry",
        answers=plan.answers,
        persist_path=None,
    )
    unresolved = list(entry_failures)
    if _frontier_is_blocked(plan, decision_errors, entry_failures):
        unresolved.extend(operation.operation_id for operation in plan.operations)
        return _round_result(
            working,
            plan,
            frontier,
            observations,
            decision_observations,
            decision_prompts,
            decision_errors,
            unresolved,
            {},
            terminal=True,
        )
    if plan.operations:
        results, operation_failures = _probe_operations(
            durable,
            bundle,
            plan,
            registry,
        )
        unresolved.extend(operation_failures)
        return _round_result(
            working,
            plan,
            frontier,
            observations,
            decision_observations,
            decision_prompts,
            decision_errors,
            unresolved,
            results,
            terminal=True,
        )
    working, exit_observations, exit_failures = run_stage_boundaries(
        bundle=bundle,
        transaction=working,
        registry=registry,
        stage_ids=frontier,
        boundary="exit",
        answers=plan.answers,
        persist_path=None,
    )
    observations.update(exit_observations)
    unresolved.extend(exit_failures)
    return _round_result(
        working,
        plan,
        frontier,
        observations,
        decision_observations,
        decision_prompts,
        decision_errors,
        unresolved,
        {},
        terminal=bool(exit_failures),
    )


def _empty_round(previous: PreviewRound, frontier: tuple[str, ...]) -> PreviewRound:
    return PreviewRound(
        transaction=previous.transaction,
        answers=previous.answers,
        frontier=frontier,
        plan=previous.plan,
        stage_observations={},
        decision_observations={},
        decision_prompts=[],
        decision_errors=[],
        unresolved_actions=[],
        operation_results={},
        terminal=True,
    )


def _round_result(
    transaction: Transaction,
    plan: SetupPlan,
    frontier: tuple[str, ...],
    stage_observations: dict[str, JsonValue],
    decision_observations: dict[str, JsonValue],
    decision_prompts: list[JsonValue],
    decision_errors: list[JsonValue],
    unresolved_actions: list[str],
    operation_results: dict[str, OperationResult],
    *,
    terminal: bool,
) -> PreviewRound:
    return PreviewRound(
        transaction=transaction,
        answers=plan.answers,
        frontier=frontier,
        plan=plan,
        stage_observations=stage_observations,
        decision_observations=decision_observations,
        decision_prompts=decision_prompts,
        decision_errors=decision_errors,
        unresolved_actions=unresolved_actions,
        operation_results=operation_results,
        terminal=terminal,
    )


def _frontier_is_blocked(
    plan: SetupPlan,
    decision_errors: list[JsonValue],
    entry_failures: list[str],
) -> bool:
    return bool(
        plan.unresolved_decisions
        or plan.unresolved_consents
        or decision_errors
        or entry_failures
    )


def _probe_operations(
    transaction: Transaction,
    bundle: ContractBundle,
    plan: SetupPlan,
    registry: AdapterRegistry,
) -> tuple[dict[str, OperationResult], list[str]]:
    results: dict[str, OperationResult] = {}
    failures: list[str] = []
    for operation in plan.operations:
        request = operation_request(
            transaction,
            bundle,
            operation,
            phase="probe",
            probe_purpose="preview",
            approval=None,
            attempt=next_attempt(transaction, operation.operation_id),
            answers_fingerprint=canonical_sha256(plan.answers),
        )
        result = invoke_adapter(registry, runner=operation.runner, request=request)
        results[operation.operation_id] = result
        if _operation_probe_blocks(operation.requires_confirmation, result):
            failures.append(operation.operation_id)
    return results, failures


def _operation_probe_blocks(
    requires_confirmation: bool,
    result: OperationResult,
) -> bool:
    if result.checkpoint_status in {
        CheckpointStatus.AWAITING_USER,
        CheckpointStatus.BLOCKED,
        CheckpointStatus.FAILED,
    }:
        return True
    return bool(
        requires_confirmation
        and result.checkpoint_status is not CheckpointStatus.VERIFIED
        and not result.planned_actions
    )


def _empty_frontier_plan(
    paths: ManagerPaths,
    config: CreateConfig,
    bundle: ContractBundle,
    transaction: Transaction,
    answers: dict[str, JsonValue],
) -> SetupPlan:
    return build_setup_plan(
        bundle=bundle,
        config=config,
        seed=transaction.seed,
        journal_path=paths.transaction_path(config.name),
        prospective_consents=False,
        recorded_answers=answers,
        resolution_stage_ids=set(),
        operation_stage_ids=set(),
    )


def _render_setup_preview(
    *,
    registry: InstanceRegistry,
    config: CreateConfig,
    bundle: ContractBundle,
    transaction: Transaction,
    evaluated: PreviewRound,
    plan: SetupPlan,
) -> CommandResult:
    probes = _manager_probe_observations(registry, config, plan)
    probes["stage_boundaries"] = evaluated.stage_observations
    probes["discovered_decisions"] = evaluated.decision_observations
    probes["operation_results"] = {
        operation_id: canonical_stage_probe_observation(result)
        for operation_id, result in sorted(evaluated.operation_results.items())
    }
    planned_actions = canonical_planned_actions(evaluated.operation_results)
    consent_states = _consent_states(bundle, plan)
    blocking = _preview_is_blocked(
        plan,
        evaluated.decision_errors,
        evaluated.unresolved_actions,
        consent_states,
    )
    fingerprint = approval_fingerprint(
        bundle=bundle,
        seed=transaction.seed,
        name=config.name,
        target=config.target,
        plan=plan,
        probe_observations=probes,
        consent_states=consent_states,
        planned_actions=planned_actions,
    )
    data = _setup_preview_data(
        config=config,
        bundle=bundle,
        transaction=transaction,
        evaluated=evaluated,
        plan=plan,
        probes=probes,
        planned_actions=planned_actions,
    )
    if not blocking:
        data["approval_fingerprint"] = fingerprint
    return _setup_preview_result(
        config=config,
        evaluated=evaluated,
        plan=plan,
        blocking=blocking,
        data=data,
    )


def _manager_probe_observations(
    registry: InstanceRegistry,
    config: CreateConfig,
    plan: SetupPlan,
) -> dict[str, JsonValue]:
    record = registry.get(config.name)
    return {
        "target_state": "present" if config.target.exists() else "absent",
        "registry_state": "managed" if record is not None else "vacant",
        "long_lived_python": str(resolve_long_lived_python() or "unavailable"),
        "planned_operation_ids": [
            operation.operation_id for operation in plan.operations
        ],
    }


def _consent_states(
    bundle: ContractBundle,
    plan: SetupPlan,
) -> dict[str, JsonValue]:
    raw = plan.answers.get("consents")
    if not isinstance(raw, dict):
        raise StateConflictError("normalized consent answers are not an object")
    current_ids = {
        consent_id
        for operation in plan.operations
        for consent_id in _string_refs(
            bundle.operations[operation.operation_id].get("consent_refs")
        )
    }
    return {key: value for key, value in raw.items() if key in current_ids}


def _string_refs(value: JsonValue) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise StateConflictError("flow reference list is invalid")
    return tuple(item for item in value if isinstance(item, str))


def _preview_is_blocked(
    plan: SetupPlan,
    decision_errors: list[JsonValue],
    unresolved_actions: list[str],
    consent_states: dict[str, JsonValue],
) -> bool:
    return bool(
        plan.unresolved_decisions
        or plan.unresolved_consents
        or decision_errors
        or unresolved_actions
        or any(value is not True for value in consent_states.values())
        or not plan.operations
    )


def _setup_preview_data(
    *,
    config: CreateConfig,
    bundle: ContractBundle,
    transaction: Transaction,
    evaluated: PreviewRound,
    plan: SetupPlan,
    probes: dict[str, JsonValue],
    planned_actions: list[JsonValue],
) -> dict[str, JsonValue]:
    return cast(
        dict[str, JsonValue],
        {
        "name": config.name,
        "target": str(config.target),
        "source": transaction.seed.identity_dict(),
        "flow_contract_digest": bundle.contract_digest,
        "autostart": config.autostart,
        "frontier": list(evaluated.frontier),
        "operations": [operation.to_dict() for operation in plan.operations],
        "manager_actions": [],
        "planned_actions": planned_actions,
        "consents": render_consents(bundle, plan, planned_actions),
        "decisions": render_decisions(bundle, plan),
        "unresolved_decisions": list(plan.unresolved_decisions),
        "unresolved_consents": list(plan.unresolved_consents),
        "unresolved_actions": sorted(set(evaluated.unresolved_actions)),
        "decision_prompts": evaluated.decision_prompts,
        "decision_errors": evaluated.decision_errors,
        "probe_observations": probes,
        "stage_probe_statuses": stage_probe_status_dict(evaluated.transaction),
        "stage_statuses": {
            stage_id: status.value
            for stage_id, status in evaluated.transaction.stages.items()
        },
        "adapter_probe_statuses": {
            operation_id: result.checkpoint_status.value
            for operation_id, result in sorted(evaluated.operation_results.items())
        },
        "dry_run_writes": 0,
            "normalized_answers": plan.answers,
        },
    )


def _setup_preview_result(
    *,
    config: CreateConfig,
    evaluated: PreviewRound,
    plan: SetupPlan,
    blocking: bool,
    data: dict[str, JsonValue],
) -> CommandResult:
    verified = not evaluated.frontier and evaluated.transaction.status.value == "verified"
    decision_required = _decision_is_required(plan, evaluated.decision_errors)
    keys = _required_decision_keys(plan, evaluated.decision_errors)
    return CommandResult(
        kind="create_preview",
        status="verified" if verified else "awaiting_user" if blocking else "preview_ready",
        message=_preview_message(config, evaluated.decision_errors),
        exit_code=(ExitCode.OK if verified or not blocking else ExitCode.HUMAN_ACTION),
        error_kind=(
            "decisions_required"
            if decision_required
            else "setup_preview_unresolved"
            if blocking
            else None
        ),
        repair=_preview_repair(
            decision_required,
            blocking,
            keys,
            evaluated.decision_errors,
        ),
        data=data,
    )


def _decision_is_required(
    plan: SetupPlan,
    errors: list[JsonValue],
) -> bool:
    blocking_error_kinds = {
        "decision_selection_required",
        "candidate_set_empty",
        "decision_qualification_failed",
    }
    return bool(plan.unresolved_decisions) or any(
        isinstance(item, dict) and item.get("error_kind") in blocking_error_kinds
        for item in errors
    )


def _required_decision_keys(
    plan: SetupPlan,
    errors: list[JsonValue],
) -> list[str]:
    return sorted(
        {
            *plan.unresolved_decisions,
            *(
                str(item["id"])
                for item in errors
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            ),
        }
    )


def _preview_repair(
    decision_required: bool,
    blocking: bool,
    keys: list[str],
    errors: list[JsonValue],
) -> str | None:
    if _decision_error_ids(errors, "decision_qualification_failed"):
        return (
            "No repair is available by adding a decision value: zero candidates "
            "passed qualification. Correct the failures listed in "
            "data.decision_errors so every required qualification probe returns "
            "verified for at least one candidate, then rerun preview."
        )
    if _decision_error_ids(errors, "candidate_set_empty"):
        return _candidate_set_empty_repair(errors)
    if decision_required:
        return "Add these exact [decisions] keys: " + ", ".join(keys) + "; then re-run preview."
    if blocking:
        return "Resolve every listed consent, adapter probe, and host action before approval."
    return None


def _candidate_set_empty_repair(errors: list[JsonValue]) -> str:
    for error in errors:
        if (
            isinstance(error, dict)
            and error.get("error_kind") == "candidate_set_empty"
            and isinstance(error.get("repair"), str)
        ):
            return str(error["repair"])
    return (
        "No repair is available by adding a decision value: discovery returned "
        "zero candidates. Make a required candidate available, then rerun preview."
    )


def _preview_message(config: CreateConfig, errors: list[JsonValue]) -> str:
    qualification_ids = _decision_error_ids(
        errors,
        "decision_qualification_failed",
    )
    if qualification_ids:
        decisions = ", ".join(repr(item) for item in qualification_ids)
        return (
            f"Required decision {decisions} expected at least one permitted "
            "candidate after qualification; found zero. No decision value can be "
            "supplied until at least one candidate passes every required "
            "qualification probe."
        )
    empty_ids = _decision_error_ids(errors, "candidate_set_empty")
    if empty_ids:
        decisions = ", ".join(repr(item) for item in empty_ids)
        return (
            f"Required decision {decisions} expected discovery to return at least "
            "one candidate; found zero. No decision value can be supplied until "
            "the declared provider returns a candidate."
        )
    return f'Resume Solet "{config.name}" at {config.target}'


def _decision_error_ids(errors: list[JsonValue], error_kind: str) -> list[str]:
    return sorted(
        str(item["id"])
        for item in errors
        if isinstance(item, dict)
        and item.get("error_kind") == error_kind
        and isinstance(item.get("id"), str)
    )
