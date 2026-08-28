"""Required completion-probe execution for create and doctor."""

from __future__ import annotations

import uuid

from .adapters import AdapterRegistry, OperationRequest, invoke_adapter
from .contracts import ContractBundle, startup_readiness_budget
from .models import JsonValue
from .operation_records import attempt_record, next_attempt
from .paths import ManagerPaths
from .transaction import Transaction, write_transaction


def run_completion_probes(
    bundle: ContractBundle,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
) -> tuple[Transaction, list[JsonValue]]:
    checks: list[JsonValue] = []
    updated = transaction
    for probe_id in bundle.completion_probe_ids:
        updated, check = _run_completion_probe(
            bundle=bundle,
            transaction=updated,
            registry=registry,
            paths=paths,
            probe_id=probe_id,
        )
        checks.append(check)
    return updated, checks


def _run_completion_probe(
    *,
    bundle: ContractBundle,
    transaction: Transaction,
    registry: AdapterRegistry,
    paths: ManagerPaths,
    probe_id: str,
) -> tuple[Transaction, JsonValue]:
    definition = bundle.probes[probe_id]
    attempt = next_attempt(transaction, probe_id)
    readiness = startup_readiness_budget(bundle)
    readiness_inputs: dict[str, JsonValue] = {}
    timeout_seconds = 30
    if probe_id in readiness.consumer_probe_refs:
        timeout_seconds = readiness.parent_budget_seconds
        readiness_inputs = readiness.public_inputs(
            consumer_probe_purpose="completion",
            consumer_probe_ref=probe_id,
        )
    request = OperationRequest(
        request_id=str(uuid.uuid4()),
        operation_id=probe_id,
        operation_ref=str(definition["probe_ref"]),
        phase="probe",
        probe_purpose="completion",
        attempt=attempt,
        name=transaction.name,
        target=transaction.target,
        flow_id=bundle.flow_id,
        flow_source_revision=bundle.source_revision,
        answers_fingerprint=transaction.answers_fingerprint,
        approval_fingerprint=None,
        dry_run=True,
        timeout_seconds=timeout_seconds,
        public_inputs=readiness_inputs,
    )
    result = invoke_adapter(
        registry,
        runner=str(definition["runner"]),
        request=request,
    )
    updated = transaction.with_completion_result(
        probe_id,
        result.checkpoint_status,
        attempt=attempt_record(
            result,
            stage_id="completion",
            phase="completion_probe",
            attempt=attempt,
        ),
    )
    write_transaction(paths.transaction_path(updated.name), updated)
    return updated, {
        "id": probe_id,
        "status": result.checkpoint_status.value,
        "expected": definition.get("expectation"),
        "repair": result.repair,
    }
