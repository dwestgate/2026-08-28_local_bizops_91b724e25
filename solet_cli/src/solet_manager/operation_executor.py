"""Resumable operation execution after a preview fingerprint is approved."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .adapters import AdapterRegistry, OperationResult, invoke_adapter, resolve_long_lived_python
from .completion_verifier import run_completion_probes
from .config import CreateConfig
from .contracts import ContractBundle
from .errors import StateConflictError
from .flow import (
    PlannedOperation,
    SetupPlan,
    build_setup_plan,
    current_frontier_stage_ids,
    reconcile_stage_probe_activation,
)
from .models import CheckpointStatus, CommandResult, ExitCode, InstanceRecord, JsonValue
from .operation_records import (
    attempt_record,
    next_attempt,
    normalize_apply_result,
    operation_request,
)
from .paths import ManagerPaths
from .registry import InstanceRegistry
from .resume_rules import (
    assert_decision_revision_allowed,
    read_only_auto_advance_is_pure,
)
from .stage_boundaries import run_stage_boundaries, stage_stop_result
from .transaction import Transaction, write_transaction


@dataclass(frozen=True)
class OperationOutcome:
    """Updated durable state and an optional terminal command result."""

    transaction: Transaction
    terminal_result: CommandResult | None


def run_operations(
    *,
    bundle: ContractBundle,
    plan: SetupPlan,
    transaction: Transaction,
    approved_actions: dict[str, list[JsonValue]],
    config: CreateConfig,
    paths: ManagerPaths,
    instance_registry: InstanceRegistry,
    refresh_preview: Callable[[], CommandResult],
) -> CommandResult:
    registry = AdapterRegistry(
        target=Path(transaction.target),
        base_python=resolve_long_lived_python(),
    )
    current = transaction
    for operation in plan.operations:
        outcome = _run_operation(
            bundle=bundle,
            operation=operation,
            transaction=current,
            approved_actions=approved_actions,
            registry=registry,
            paths=paths,
            refresh_preview=refresh_preview,
        )
        current = outcome.transaction
        if outcome.terminal_result is not None:
            return outcome.terminal_result
    boundary_outcome = _finish_operation_stages(
        bundle=bundle,
        plan=plan,
        transaction=current,
        registry=registry,
        paths=paths,
    )
    if boundary_outcome.terminal_result is not None:
        return boundary_outcome.terminal_result
    frontier_outcome = _advance_read_only_frontiers(
        bundle=bundle,
        transaction=boundary_outcome.transaction,
        registry=registry,
        config=config,
        paths=paths,
    )
    if frontier_outcome.terminal_result is not None:
        return frontier_outcome.terminal_result
    return _complete_create(
        bundle=bundle,
        transaction=frontier_outcome.transaction,
        registry=registry,
        paths=paths,
        instance_registry=instance_registry,
    )


def _run_operation(
    *,
    bundle: ContractBundle,
    operation: PlannedOperation,
    transaction: Transaction,
    approved_actions: dict[str, list[JsonValue]],
    registry: AdapterRegistry,
    paths: ManagerPaths,
    refresh_preview: Callable[[], CommandResult],
) -> OperationOutcome:
    status = transaction.operation_statuses.get(operation.operation_id)
    if status is CheckpointStatus.VERIFIED:
        return OperationOutcome(transaction, None)
    if status is CheckpointStatus.APPLIED:
        return _resume_applied_operation(
            bundle=bundle,
            operation=operation,
            transaction=transaction,
            registry=registry,
            paths=paths,
        )
    return _run_pending_operation(
        bundle=bundle,
        operation=operation,
        transaction=transaction,
        approved_actions=approved_actions,
        registry=registry,
        paths=paths,
        refresh_preview=refresh_preview,
    )


def _resume_applied_operation(
    *,
    bundle: ContractBundle,
    operation: PlannedOperation,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
) -> OperationOutcome:
    attempt = next_attempt(transaction, operation.operation_id)
    result = _invoke_operation_probe(
        bundle=bundle,
        operation=operation,
        transaction=transaction,
        registry=registry,
        purpose="post_apply",
        attempt=attempt,
    )
    updated = _record_operation_result(
        transaction,
        operation,
        result,
        phase="post_probe",
        attempt=attempt,
        paths=paths,
    )
    terminal = None
    if result.checkpoint_status is not CheckpointStatus.VERIFIED:
        terminal = adapter_stop_result(operation.operation_id, result.to_dict(), updated)
    return OperationOutcome(updated, terminal)


def _run_pending_operation(
    *,
    bundle: ContractBundle,
    operation: PlannedOperation,
    transaction: Transaction,
    approved_actions: dict[str, list[JsonValue]],
    registry: AdapterRegistry,
    paths: ManagerPaths,
    refresh_preview: Callable[[], CommandResult],
) -> OperationOutcome:
    attempt = next_attempt(transaction, operation.operation_id)
    probe = _invoke_operation_probe(
        bundle=bundle,
        operation=operation,
        transaction=transaction,
        registry=registry,
        purpose="pre_apply",
        attempt=attempt,
    )
    updated = _record_operation_result(
        transaction,
        operation,
        probe,
        phase="pre_probe",
        attempt=attempt,
        paths=paths,
    )
    drift = _planned_action_drift(
        operation,
        probe,
        approved_actions.get(operation.operation_id, []),
    )
    if drift:
        return _probe_drift_outcome(
            operation,
            updated,
            paths,
            refresh_preview,
        )
    stop = _pre_apply_stop(operation, probe, updated)
    if stop is not None or probe.checkpoint_status in {
        CheckpointStatus.VERIFIED,
        CheckpointStatus.DECLINED,
        CheckpointStatus.NOT_APPLICABLE,
    }:
        return OperationOutcome(updated, stop)
    return _apply_operation(
        bundle=bundle,
        operation=operation,
        transaction=updated,
        registry=registry,
        paths=paths,
        attempt=attempt,
    )


def _invoke_operation_probe(
    *,
    bundle: ContractBundle,
    operation: PlannedOperation,
    transaction: Transaction,
    registry: AdapterRegistry,
    purpose: str,
    attempt: int,
) -> OperationResult:
    request = operation_request(
        transaction,
        bundle,
        operation,
        phase="probe",
        probe_purpose=purpose,
        approval=None,
        attempt=attempt,
    )
    return invoke_adapter(registry, runner=operation.runner, request=request)


def _record_operation_result(
    transaction: Transaction,
    operation: PlannedOperation,
    result: OperationResult,
    *,
    phase: str,
    attempt: int,
    paths: ManagerPaths,
) -> Transaction:
    updated = transaction.with_operation_status(
        operation.operation_id,
        result.checkpoint_status,
        attempt=attempt_record(
            result,
            stage_id=operation.stage_id,
            phase=phase,
            attempt=attempt,
        ),
    )
    write_transaction(paths.transaction_path(updated.name), updated)
    return updated


def _planned_action_drift(
    operation: PlannedOperation,
    probe: OperationResult,
    approved: list[JsonValue],
) -> bool:
    observed: list[JsonValue] = [
        {"operation_id": operation.operation_id, **action.to_dict()}
        for action in probe.planned_actions
    ]
    return observed != approved


def _probe_drift_outcome(
    operation: PlannedOperation,
    transaction: Transaction,
    paths: ManagerPaths,
    refresh_preview: Callable[[], CommandResult],
) -> OperationOutcome:
    updated = transaction.with_operation_status(
        operation.operation_id,
        CheckpointStatus.AWAITING_USER,
    ).with_result_kind("probe_drift")
    write_transaction(paths.transaction_path(updated.name), updated)
    terminal = probe_drift_preview(
        refresh_preview(),
        f"Host actions changed before {operation.operation_id!r}; no action ran.",
    )
    return OperationOutcome(updated, terminal)


def _pre_apply_stop(
    operation: PlannedOperation,
    probe: OperationResult,
    transaction: Transaction,
) -> CommandResult | None:
    incomplete = {
        CheckpointStatus.AWAITING_USER,
        CheckpointStatus.BLOCKED,
        CheckpointStatus.FAILED,
    }
    if probe.checkpoint_status not in incomplete:
        return None
    return adapter_stop_result(operation.operation_id, probe.to_dict(), transaction)


def _apply_operation(
    *,
    bundle: ContractBundle,
    operation: PlannedOperation,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
    attempt: int,
) -> OperationOutcome:
    applying = transaction.with_operation_status(
        operation.operation_id,
        CheckpointStatus.APPLYING,
    )
    write_transaction(paths.transaction_path(applying.name), applying)
    request = operation_request(
        applying,
        bundle,
        operation,
        phase="apply",
        probe_purpose=None,
        approval=applying.approval_fingerprint,
        attempt=attempt,
    )
    result = normalize_apply_result(
        invoke_adapter(registry, runner=operation.runner, request=request)
    )
    applied = _record_operation_result(
        applying,
        operation,
        result,
        phase="apply",
        attempt=attempt,
        paths=paths,
    )
    if result.checkpoint_status is not CheckpointStatus.APPLIED:
        return OperationOutcome(
            applied,
            adapter_stop_result(operation.operation_id, result.to_dict(), applied),
        )
    return _post_apply_probe(
        bundle=bundle,
        operation=operation,
        transaction=applied,
        registry=registry,
        paths=paths,
        attempt=attempt,
    )


def _post_apply_probe(
    *,
    bundle: ContractBundle,
    operation: PlannedOperation,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
    attempt: int,
) -> OperationOutcome:
    result = _invoke_operation_probe(
        bundle=bundle,
        operation=operation,
        transaction=transaction,
        registry=registry,
        purpose="post_apply",
        attempt=attempt,
    )
    updated = _record_operation_result(
        transaction,
        operation,
        result,
        phase="post_probe",
        attempt=attempt,
        paths=paths,
    )
    terminal = None
    if result.checkpoint_status is not CheckpointStatus.VERIFIED:
        terminal = adapter_stop_result(operation.operation_id, result.to_dict(), updated)
    return OperationOutcome(updated, terminal)


def _finish_operation_stages(
    *,
    bundle: ContractBundle,
    plan: SetupPlan,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
) -> OperationOutcome:
    stage_ids = tuple(dict.fromkeys(item.stage_id for item in plan.operations))
    updated, _observations, failures = run_stage_boundaries(
        bundle=bundle,
        transaction=transaction,
        registry=registry,
        stage_ids=stage_ids,
        boundary="exit",
        answers=transaction.answers,
        persist_path=paths.transaction_path(transaction.name),
    )
    terminal = stage_stop_result(failures[0], updated) if failures else None
    return OperationOutcome(updated, terminal)


def _advance_read_only_frontiers(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    registry: AdapterRegistry,
    config: CreateConfig,
    paths: ManagerPaths,
) -> OperationOutcome:
    current = transaction
    for _round in range(len(bundle.stages) + 1):
        frontier = current_frontier_stage_ids(bundle, current, current.answers)
        if not frontier:
            return OperationOutcome(current, None)
        plan = _read_only_frontier_plan(bundle, current, config, paths, frontier)
        if not read_only_auto_advance_is_pure(current.answers, plan):
            return _next_stage_preview_outcome(current, frontier, paths)
        outcome = _cross_read_only_frontier(
            bundle=bundle,
            transaction=current,
            plan=plan,
            frontier=frontier,
            registry=registry,
            paths=paths,
        )
        current = outcome.transaction
        if outcome.terminal_result is not None:
            return outcome
    raise StateConflictError("read-only stage frontier did not converge")


def _read_only_frontier_plan(
    bundle: ContractBundle,
    transaction: Transaction,
    config: CreateConfig,
    paths: ManagerPaths,
    frontier: tuple[str, ...],
) -> SetupPlan:
    frontier_set = set(frontier)
    return build_setup_plan(
        bundle=bundle,
        config=config,
        seed=transaction.seed,
        journal_path=paths.transaction_path(transaction.name),
        prospective_consents=False,
        decision_selections=config.decisions,
        recorded_answers=transaction.answers,
        decision_sources=config.decision_sources,
        resolution_stage_ids=frontier_set,
        operation_stage_ids=frontier_set,
    )


def _next_stage_preview_outcome(
    transaction: Transaction,
    frontier: tuple[str, ...],
    paths: ManagerPaths,
) -> OperationOutcome:
    updated = transaction.with_result_kind("next_stage_preview_required")
    write_transaction(paths.transaction_path(updated.name), updated)
    result = CommandResult(
        kind="create",
        status="awaiting_user",
        message="The current frontier verified; the next frontier requires a fresh preview.",
        exit_code=ExitCode.HUMAN_ACTION,
        error_kind="next_stage_preview_required",
        repair="Re-run create, review the newly reachable actions, and approve its new fingerprint.",
        data={"frontier": list(frontier), "transaction": updated.to_dict()},
    )
    return OperationOutcome(updated, result)


def _cross_read_only_frontier(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    plan: SetupPlan,
    frontier: tuple[str, ...],
    registry: AdapterRegistry,
    paths: ManagerPaths,
) -> OperationOutcome:
    assert_decision_revision_allowed(transaction, plan.answers, bundle)
    updated = reconcile_stage_probe_activation(
        bundle,
        transaction.with_answers(plan.answers),
        plan.answers,
    )
    for boundary in ("entry", "exit"):
        updated, _observations, failures = run_stage_boundaries(
            bundle=bundle,
            transaction=updated,
            registry=registry,
            stage_ids=frontier,
            boundary=boundary,
            answers=updated.answers,
            persist_path=paths.transaction_path(updated.name),
        )
        if failures:
            return OperationOutcome(updated, stage_stop_result(failures[0], updated))
    return OperationOutcome(updated, None)


def _complete_create(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
    instance_registry: InstanceRegistry,
) -> CommandResult:
    updated, checks = run_completion_probes(bundle, transaction, registry, paths)
    verified = updated.status.value == "verified"
    updated = updated.with_result_kind(
        "created" if verified else "created_needs_attention"
    )
    write_transaction(paths.transaction_path(updated.name), updated)
    if verified:
        ensure_registry(instance_registry, updated)
    return CommandResult(
        kind="create",
        status=updated.status.value,
        message=(
            "Installation and every required completion probe verified."
            if verified
            else "Manager-owned setup operations completed, but required completion remains unresolved."
        ),
        exit_code=ExitCode.OK if verified else ExitCode.HUMAN_ACTION,
        error_kind=None if verified else "created_needs_attention",
        repair=(
            None
            if verified
            else "Repair the listed completion checks and resume."
        ),
        data={"transaction": updated.to_dict(), "completion_checks": checks},
    )


def ensure_registry(registry: InstanceRegistry, transaction: Transaction) -> None:
    record = InstanceRecord(
        name=transaction.name,
        target=transaction.target,
        launcher=str(Path(transaction.target) / "client" / "bin" / transaction.name),
        seed_repository=transaction.seed.repository,
        seed_tag=transaction.seed.release_tag,
        seed_commit=transaction.seed.commit,
        seed_tree_hash=transaction.seed.tree_hash,
        profile=transaction.seed.profile,
        flow_id=transaction.flow_id,
        flow_source_revision=transaction.flow_source_revision,
        flow_contract_digest=transaction.flow_contract_digest,
        created_at=transaction.created_at,
        updated_at=transaction.created_at,
    )
    registry.add(record)


def adapter_stop_result(
    operation_id: str,
    adapter_result: dict[str, JsonValue],
    transaction: Transaction,
) -> CommandResult:
    status = str(adapter_result["checkpoint_status"])
    return CommandResult(
        kind="create",
        status=transaction.status.value,
        message=f"Setup stopped at operation {operation_id!r}.",
        exit_code=ExitCode.FAILED if status == "failed" else ExitCode.HUMAN_ACTION,
        error_kind=str(adapter_result.get("error_kind") or "adapter_incomplete"),
        repair=str(
            adapter_result.get("repair")
            or "Repair the target-local adapter result and resume."
        ),
        data={
            "operation_id": operation_id,
            "adapter_result": adapter_result,
            "transaction": transaction.to_dict(),
        },
    )


def probe_drift_preview(preview: CommandResult, message: str) -> CommandResult:
    return CommandResult(
        kind=preview.kind,
        status="awaiting_user",
        message=message,
        exit_code=ExitCode.HUMAN_ACTION,
        error_kind="probe_drift",
        repair="Review the newly rendered preview and rerun with its new approval fingerprint.",
        data=preview.data,
    )
