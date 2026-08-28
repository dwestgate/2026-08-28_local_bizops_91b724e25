"""Approved-preview locking and create transaction orchestration."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .adapters import AdapterRegistry, resolve_long_lived_python
from .config import CreateConfig
from .contracts import (
    ContractBundle,
    target_contract_directory,
    validate_normalized_answers,
)
from .errors import ProbeDriftError, StateConflictError
from .flow import (
    SetupPlan,
    build_setup_plan,
    current_frontier_stage_ids,
    initial_stage_probe_statuses,
    reconcile_stage_probe_activation,
)
from .models import CommandResult, ExitCode, JsonValue
from .operation_executor import probe_drift_preview, run_operations
from .operation_records import actions_by_operation
from .paths import ManagerPaths
from .preview_engine import setup_preview
from .registry import InstanceRegistry
from .release_lock import load_seed_lock
from .resume_rules import (
    assert_decision_revision_allowed,
    merge_decision_inputs,
    read_only_auto_advance_is_pure,
    static_decision_selections,
)
from .source_acquisition import materialize_locked_seed
from .stage_boundaries import run_stage_boundaries, stage_stop_result
from .state_io import instance_lock
from .transaction import (
    Transaction,
    assert_resume_identity,
    canonical_sha256,
    load_transaction,
    write_transaction,
)

PreviewCall = Callable[..., CommandResult]


def execute_create(
    *,
    paths: ManagerPaths,
    contract_directory: Path | None,
    seed_lock_path: Path,
    registry: InstanceRegistry,
    preview_call: PreviewCall,
    config: CreateConfig,
    approved_fingerprint: str,
    decision_selections: dict[str, JsonValue] | None = None,
    decision_source: str = "flag",
    decision_sources: dict[str, str] | None = None,
) -> CommandResult:
    """Start or resume only after the current exact preview was approved."""

    selections, sources = merge_decision_inputs(
        config,
        decision_selections,
        decision_source,
        decision_sources,
    )
    preview = preview_call(
        config,
        decision_selections=selections,
        decision_source=decision_source,
        decision_sources=sources,
    )
    rejected = _rejected_preview(
        preview,
        approved_fingerprint,
        "Approved preview fingerprint no longer matches current probes and answers.",
    )
    if rejected is not None:
        return rejected
    with instance_lock(paths.lock_path(config.name), create=True):
        locked_preview = preview_call(
            config,
            decision_selections=selections,
            decision_source=decision_source,
            decision_sources=sources,
        )
        rejected = _rejected_preview(
            locked_preview,
            approved_fingerprint,
            "Action-driving probes changed while acquiring the instance lock.",
        )
        if rejected is not None:
            return rejected
        return _execute_locked_create(
            paths=paths,
            contract_directory=contract_directory,
            seed_lock_path=seed_lock_path,
            registry=registry,
            config=config,
            locked_preview=locked_preview,
            approved_fingerprint=approved_fingerprint,
            selections=selections,
            decision_source=decision_source,
            sources=sources,
        )


def _rejected_preview(
    preview: CommandResult,
    approved_fingerprint: str,
    message: str,
) -> CommandResult | None:
    if preview.status != "preview_ready":
        return preview
    if str(preview.data["approval_fingerprint"]) != approved_fingerprint:
        return probe_drift_preview(preview, message)
    return None


def _execute_locked_create(
    *,
    paths: ManagerPaths,
    contract_directory: Path | None,
    seed_lock_path: Path,
    registry: InstanceRegistry,
    config: CreateConfig,
    locked_preview: CommandResult,
    approved_fingerprint: str,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> CommandResult:
    transaction = _load_or_create_transaction(
        paths=paths,
        contract_directory=contract_directory,
        seed_lock_path=seed_lock_path,
        registry=registry,
        config=config,
        approved_fingerprint=approved_fingerprint,
        selections=selections,
        decision_source=decision_source,
        sources=sources,
    )
    if not config.target.exists():
        return _materialize_target(paths, config, transaction)
    bundle = ContractBundle.load(
        source_revision=transaction.flow_source_revision,
        directory=target_contract_directory(config.target),
        expected_digest=transaction.flow_contract_digest,
    )
    approved_frontier = _approved_frontier(locked_preview)
    answers = _approved_answers(locked_preview, bundle)
    assert_decision_revision_allowed(transaction, answers, bundle)
    transaction = reconcile_stage_probe_activation(
        bundle,
        transaction.with_answers(answers),
        answers,
    )
    adapter_registry = AdapterRegistry(
        target=config.target,
        base_python=resolve_long_lived_python(),
    )
    transaction, stopped = _advance_to_approved_frontier(
        bundle=bundle,
        transaction=transaction,
        approved_frontier=approved_frontier,
        adapter_registry=adapter_registry,
        config=config,
        paths=paths,
        selections=selections,
        decision_source=decision_source,
        sources=sources,
    )
    if stopped is not None:
        return stopped
    plan, transaction, stopped = _approve_frontier(
        bundle=bundle,
        transaction=transaction,
        approved_frontier=approved_frontier,
        approved_fingerprint=approved_fingerprint,
        adapter_registry=adapter_registry,
        config=config,
        paths=paths,
        selections=selections,
        decision_source=decision_source,
        sources=sources,
    )
    if stopped is not None:
        return stopped
    return run_operations(
        bundle=bundle,
        plan=plan,
        transaction=transaction,
        approved_actions=actions_by_operation(
            locked_preview.data.get("planned_actions")
        ),
        config=config,
        paths=paths,
        instance_registry=registry,
        refresh_preview=lambda: setup_preview(
            paths=paths,
            registry=registry,
            config=config,
            bundle=bundle,
            decision_selections=config.decisions,
            decision_source="config",
            decision_sources=config.decision_sources,
        ),
    )


def _load_or_create_transaction(
    *,
    paths: ManagerPaths,
    contract_directory: Path | None,
    seed_lock_path: Path,
    registry: InstanceRegistry,
    config: CreateConfig,
    approved_fingerprint: str,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> Transaction:
    input_fingerprint = canonical_sha256(config.to_identity_dict())
    transaction = load_transaction(paths.transaction_path(config.name))
    if transaction is not None:
        assert_resume_identity(
            transaction,
            name=config.name,
            target=config.target,
            input_fingerprint=input_fingerprint,
        )
        return transaction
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
        decision_selections=static_decision_selections(bundle, selections),
        decision_source=decision_source,
        decision_sources=sources,
    )
    created = Transaction.create(
        name=config.name,
        target=config.target,
        input_fingerprint=input_fingerprint,
        answers=plan.answers,
        seed=seed,
        flow_id=bundle.flow_id,
        flow_source_revision=bundle.source_revision,
        flow_contract_digest=bundle.contract_digest,
        stage_ids=_ordered_stage_ids(bundle),
        completion_probe_ids=bundle.completion_probe_ids,
        stage_probe_statuses=initial_stage_probe_statuses(bundle, plan.answers),
    ).approve(approved_fingerprint)
    if registry.get(config.name) is not None:
        raise StateConflictError(
            f"verified registry entry {config.name!r} exists without its transaction"
        )
    write_transaction(paths.transaction_path(config.name), created)
    return created


def _ordered_stage_ids(bundle: ContractBundle) -> tuple[str, ...]:
    return tuple(
        stage_id
        for stage_id, _definition in sorted(
            bundle.stages.items(),
            key=lambda item: _stage_sequence(item[1]),
        )
    )


def _stage_sequence(definition: dict[str, JsonValue]) -> int:
    value = definition.get("sequence")
    if isinstance(value, bool) or not isinstance(value, int):
        raise StateConflictError("setup stage sequence must be an integer")
    return value


def _materialize_target(
    paths: ManagerPaths,
    config: CreateConfig,
    transaction: Transaction,
) -> CommandResult:
    materialize_locked_seed(
        transaction.seed,
        config.target,
        cache_dir=paths.acquisition_dir,
    )
    ContractBundle.load(
        source_revision=transaction.flow_source_revision,
        directory=target_contract_directory(config.target),
        expected_digest=transaction.flow_contract_digest,
    )
    return CommandResult(
        kind="create",
        status="awaiting_user",
        message="Locked seed materialized; target-local probes now require a fresh preview.",
        exit_code=ExitCode.HUMAN_ACTION,
        error_kind="probe_drift",
        repair="Run the same create command again, review the target-local preview, and approve it.",
        data={
            "name": config.name,
            "target": str(config.target),
            "transaction": str(paths.transaction_path(config.name)),
            "seed_commit": transaction.seed.commit,
            "flow_contract_digest": transaction.flow_contract_digest,
        },
    )


def _approved_frontier(preview: CommandResult) -> tuple[str, ...]:
    value = preview.data.get("frontier")
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(str(item) for item in value)
    return ()


def _approved_answers(
    preview: CommandResult,
    bundle: ContractBundle,
) -> dict[str, JsonValue]:
    value = preview.data.get("normalized_answers")
    if not isinstance(value, dict):
        raise StateConflictError("approved preview lacks normalized answers")
    validate_normalized_answers(bundle, value)
    return value


def _advance_to_approved_frontier(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    approved_frontier: tuple[str, ...],
    adapter_registry: AdapterRegistry,
    config: CreateConfig,
    paths: ManagerPaths,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> tuple[Transaction, CommandResult | None]:
    current_transaction = transaction
    for _round in range(len(bundle.stages) + 1):
        current = current_frontier_stage_ids(
            bundle,
            current_transaction,
            current_transaction.answers,
        )
        if current == approved_frontier:
            return current_transaction, None
        plan = _durable_read_only_plan(
            bundle=bundle,
            transaction=current_transaction,
            frontier=current,
            config=config,
            paths=paths,
            selections=selections,
            decision_source=decision_source,
            sources=sources,
        )
        if not read_only_auto_advance_is_pure(current_transaction.answers, plan):
            raise ProbeDriftError(
                "approved frontier differs from the durable read-only frontier"
            )
        current_transaction = current_transaction.with_answers(plan.answers)
        current_transaction, stopped = _cross_boundaries(
            bundle=bundle,
            transaction=current_transaction,
            registry=adapter_registry,
            stage_ids=current,
            paths=paths,
        )
        if stopped is not None:
            return current_transaction, stopped
    raise StateConflictError("durable stage frontier did not converge")


def _durable_read_only_plan(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    frontier: tuple[str, ...],
    config: CreateConfig,
    paths: ManagerPaths,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> SetupPlan:
    frontier_set = set(frontier)
    return build_setup_plan(
        bundle=bundle,
        config=config,
        seed=transaction.seed,
        journal_path=paths.transaction_path(config.name),
        prospective_consents=False,
        decision_selections=selections,
        recorded_answers=transaction.answers,
        decision_source=decision_source,
        decision_sources=sources,
        resolution_stage_ids=frontier_set,
        operation_stage_ids=frontier_set,
    )


def _cross_boundaries(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    registry: AdapterRegistry,
    stage_ids: tuple[str, ...],
    paths: ManagerPaths,
) -> tuple[Transaction, CommandResult | None]:
    updated = transaction
    for boundary in ("entry", "exit"):
        updated, _observations, failures = run_stage_boundaries(
            bundle=bundle,
            transaction=updated,
            registry=registry,
            stage_ids=stage_ids,
            boundary=boundary,
            answers=updated.answers,
            persist_path=paths.transaction_path(updated.name),
        )
        if failures:
            return updated, stage_stop_result(failures[0], updated)
    return updated, None


def _approve_frontier(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    approved_frontier: tuple[str, ...],
    approved_fingerprint: str,
    adapter_registry: AdapterRegistry,
    config: CreateConfig,
    paths: ManagerPaths,
    selections: dict[str, JsonValue],
    decision_source: str,
    sources: dict[str, str],
) -> tuple[SetupPlan, Transaction, CommandResult | None]:
    plan = build_setup_plan(
        bundle=bundle,
        config=config,
        seed=transaction.seed,
        journal_path=paths.transaction_path(config.name),
        prospective_consents=True,
        decision_selections=selections,
        recorded_answers=transaction.answers,
        decision_source=decision_source,
        decision_sources=sources,
        resolution_stage_ids=set(approved_frontier),
        operation_stage_ids=set(approved_frontier),
    )
    assert_decision_revision_allowed(transaction, plan.answers, bundle)
    updated = transaction.with_answers(plan.answers).approve(approved_fingerprint)
    updated, _observations, failures = run_stage_boundaries(
        bundle=bundle,
        transaction=updated,
        registry=adapter_registry,
        stage_ids=approved_frontier,
        boundary="entry",
        answers=updated.answers,
        persist_path=paths.transaction_path(config.name),
    )
    if failures:
        return plan, updated, stage_stop_result(failures[0], updated)
    updated = updated.bind_operations(
        {
            **updated.operation_stages,
            **{
                operation.operation_id: operation.stage_id
                for operation in plan.operations
            },
        }
    )
    write_transaction(paths.transaction_path(config.name), updated)
    return plan, updated, None
