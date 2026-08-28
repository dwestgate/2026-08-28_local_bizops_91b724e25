"""Durable installation journal and deterministic transaction roll-up."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Self, cast

from .errors import StateConflictError, StateError
from .journal_rollup import (
    StageProbeStatuses,
    derive_stage_statuses,
    roll_up_transaction,
)
from .journal_validation import (
    JournalTransaction,
    parse_transaction_fields,
    validate_attempt,
    validate_stage_probe_attempt,
    validate_transaction_state,
)
from .models import SCHEMA_VERSION, CheckpointStatus, JsonValue, TransactionStatus
from .release_lock import SeedLock
from .state_io import atomic_write_json, load_json_object

__all__ = [
    "StageProbeStatuses",
    "Transaction",
    "assert_resume_identity",
    "canonical_sha256",
    "load_transaction",
    "roll_up_transaction",
    "utc_now",
    "write_transaction",
]


def utc_now() -> str:
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")


def canonical_sha256(value: JsonValue) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True)
class Transaction:
    """Schema-versioned installation journal."""

    operation_id: str
    name: str
    target: str
    input_fingerprint: str
    answers: dict[str, JsonValue]
    answers_fingerprint: str
    approval_fingerprint: str | None
    approval_recorded_at: str | None
    seed: SeedLock
    flow_id: str
    flow_source_revision: str
    flow_contract_digest: str
    status: TransactionStatus
    stages: dict[str, CheckpointStatus]
    stage_probe_statuses: StageProbeStatuses
    stage_probe_attempts: tuple[dict[str, JsonValue], ...]
    operation_stages: dict[str, str]
    operation_statuses: dict[str, CheckpointStatus]
    operation_attempts: tuple[dict[str, JsonValue], ...]
    evidence: tuple[dict[str, JsonValue], ...]
    completion: dict[str, CheckpointStatus]
    result_kind: str | None
    created_at: str
    updated_at: str

    @classmethod
    def create(
        cls,
        *,
        name: str,
        target: Path,
        input_fingerprint: str,
        answers: dict[str, JsonValue],
        seed: SeedLock,
        flow_id: str,
        flow_source_revision: str,
        flow_contract_digest: str,
        stage_ids: tuple[str, ...],
        completion_probe_ids: tuple[str, ...],
        stage_probe_statuses: StageProbeStatuses | None = None,
    ) -> Transaction:
        now = utc_now()
        probes = _initial_stage_probe_statuses(stage_ids, stage_probe_statuses)
        return cls(
            operation_id=str(uuid.uuid4()),
            name=name,
            target=str(target),
            input_fingerprint=input_fingerprint,
            answers=answers,
            answers_fingerprint=canonical_sha256(answers),
            approval_fingerprint=None,
            approval_recorded_at=None,
            seed=seed,
            flow_id=flow_id,
            flow_source_revision=flow_source_revision,
            flow_contract_digest=flow_contract_digest,
            status=TransactionStatus.PENDING,
            stages=dict.fromkeys(stage_ids, CheckpointStatus.PENDING),
            stage_probe_statuses=probes,
            stage_probe_attempts=(),
            operation_stages={},
            operation_statuses={},
            operation_attempts=(),
            evidence=(),
            completion=dict.fromkeys(
                completion_probe_ids, CheckpointStatus.PENDING
            ),
            result_kind=None,
            created_at=now,
            updated_at=now,
        )

    def with_statuses(
        self,
        *,
        stages: dict[str, CheckpointStatus] | None = None,
        completion: dict[str, CheckpointStatus] | None = None,
    ) -> Transaction:
        next_stages = self.stages if stages is None else stages
        next_completion = self.completion if completion is None else completion
        return replace(
            self,
            stages=next_stages,
            completion=next_completion,
            status=roll_up_transaction(next_stages, next_completion),
            updated_at=utc_now(),
        )

    def approve(self, fingerprint: str) -> Transaction:
        now = utc_now()
        return replace(
            self,
            approval_fingerprint=fingerprint,
            approval_recorded_at=now,
            updated_at=now,
        )

    def with_answers(self, answers: dict[str, JsonValue]) -> Transaction:
        return replace(
            self,
            answers=answers,
            answers_fingerprint=canonical_sha256(answers),
            updated_at=utc_now(),
        )

    def bind_operations(self, operation_stages: dict[str, str]) -> Transaction:
        """Bind the selected graph and derive stages from selected operations."""

        unknown_stages = sorted(set(operation_stages.values()) - set(self.stages))
        if unknown_stages:
            raise StateError(
                f"operation graph references unknown stages: {unknown_stages}"
            )
        statuses = {
            operation_id: self.operation_statuses.get(
                operation_id, CheckpointStatus.PENDING
            )
            for operation_id in operation_stages
        }
        stages = derive_stage_statuses(
            self.stages,
            self.stage_probe_statuses,
            operation_stages,
            statuses,
        )
        return replace(
            self,
            operation_stages=dict(operation_stages),
            operation_statuses=statuses,
            stages=stages,
            status=roll_up_transaction(stages, self.completion),
            updated_at=utc_now(),
        )

    def with_operation_status(
        self,
        operation_id: str,
        status: CheckpointStatus,
        *,
        attempt: dict[str, JsonValue] | None = None,
    ) -> Transaction:
        if operation_id not in self.operation_stages:
            raise StateError(
                f"operation {operation_id!r} is not bound to the transaction"
            )
        statuses = {**self.operation_statuses, operation_id: status}
        attempts, evidence = _append_operation_attempt(
            self,
            operation_id,
            status,
            attempt,
        )
        stages = derive_stage_statuses(
            self.stages,
            self.stage_probe_statuses,
            self.operation_stages,
            statuses,
        )
        return replace(
            self,
            operation_statuses=statuses,
            operation_attempts=attempts,
            evidence=evidence,
            stages=stages,
            status=roll_up_transaction(stages, self.completion),
            updated_at=utc_now(),
        )

    def with_stage_probe_status(
        self,
        stage_id: str,
        boundary: str,
        probe_id: str,
        status: CheckpointStatus,
        *,
        attempt: dict[str, JsonValue] | None = None,
    ) -> Transaction:
        _assert_stage_probe_bound(self.stage_probe_statuses, stage_id, boundary, probe_id)
        statuses = _copy_stage_probe_statuses(self.stage_probe_statuses)
        statuses[stage_id][boundary][probe_id] = status
        attempts, evidence = _append_stage_probe_attempt(
            self,
            stage_id,
            boundary,
            probe_id,
            status,
            attempt,
        )
        stages = derive_stage_statuses(
            self.stages,
            statuses,
            self.operation_stages,
            self.operation_statuses,
        )
        return replace(
            self,
            stage_probe_statuses=statuses,
            stage_probe_attempts=attempts,
            evidence=evidence,
            stages=stages,
            status=roll_up_transaction(stages, self.completion),
            updated_at=utc_now(),
        )

    def with_completion_result(
        self,
        probe_id: str,
        status: CheckpointStatus,
        *,
        attempt: dict[str, JsonValue],
    ) -> Transaction:
        if probe_id not in self.completion:
            raise StateError(
                f"completion probe {probe_id!r} is not bound to the transaction"
            )
        validate_attempt(attempt, probe_id, "completion", status)
        completion = {**self.completion, probe_id: status}
        evidence = (*self.evidence, *_attempt_evidence(attempt))
        return replace(
            self,
            completion=completion,
            operation_attempts=(*self.operation_attempts, attempt),
            evidence=evidence,
            status=roll_up_transaction(self.stages, completion),
            updated_at=utc_now(),
        )

    def with_result_kind(self, result_kind: str) -> Transaction:
        return replace(self, result_kind=result_kind, updated_at=utc_now())

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "schema_version": SCHEMA_VERSION,
            "operation_id": self.operation_id,
            "name": self.name,
            "target": self.target,
            "input_fingerprint": self.input_fingerprint,
            "answers": self.answers,
            "answers_fingerprint": self.answers_fingerprint,
            "approval_fingerprint": self.approval_fingerprint,
            "approval_recorded_at": self.approval_recorded_at,
            **self.seed.identity_dict(),
            "flow_id": self.flow_id,
            "flow_source_revision": self.flow_source_revision,
            "flow_contract_digest": self.flow_contract_digest,
            "status": self.status.value,
            "stages": {
                key: status.value for key, status in self.stages.items()
            },
            "stage_probe_statuses": _public_stage_probe_statuses(
                self.stage_probe_statuses
            ),
            "stage_probe_attempts": list(self.stage_probe_attempts),
            "operation_stages": cast(JsonValue, self.operation_stages),
            "operation_statuses": {
                key: status.value for key, status in self.operation_statuses.items()
            },
            "operation_attempts": list(self.operation_attempts),
            "evidence": list(self.evidence),
            "completion": {
                key: status.value for key, status in self.completion.items()
            },
            "result_kind": self.result_kind,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, JsonValue]) -> Self:
        parsed = parse_transaction_fields(raw)
        transaction = cls(
            operation_id=parsed.operation_id,
            name=parsed.name,
            target=parsed.target,
            input_fingerprint=parsed.input_fingerprint,
            answers=parsed.answers,
            answers_fingerprint=parsed.answers_fingerprint,
            approval_fingerprint=parsed.approval_fingerprint,
            approval_recorded_at=parsed.approval_recorded_at,
            seed=parsed.seed,
            flow_id=parsed.flow_id,
            flow_source_revision=parsed.flow_source_revision,
            flow_contract_digest=parsed.flow_contract_digest,
            status=parsed.status,
            stages=parsed.stages,
            stage_probe_statuses=parsed.stage_probe_statuses,
            stage_probe_attempts=parsed.stage_probe_attempts,
            operation_stages=parsed.operation_stages,
            operation_statuses=parsed.operation_statuses,
            operation_attempts=parsed.operation_attempts,
            evidence=parsed.evidence,
            completion=parsed.completion,
            result_kind=parsed.result_kind,
            created_at=parsed.created_at,
            updated_at=parsed.updated_at,
        )
        validate_transaction_state(
            cast(JournalTransaction, transaction),
            canonical_answers_fingerprint=canonical_sha256(transaction.answers),
        )
        return transaction


def _initial_stage_probe_statuses(
    stage_ids: tuple[str, ...],
    statuses: StageProbeStatuses | None,
) -> StageProbeStatuses:
    if statuses is None:
        return {stage_id: {"entry": {}, "exit": {}} for stage_id in stage_ids}
    probes = _copy_stage_probe_statuses(statuses)
    if set(probes) != set(stage_ids):
        raise StateError("stage probe status ids differ from transaction stages")
    return probes


def _copy_stage_probe_statuses(
    statuses: StageProbeStatuses,
) -> StageProbeStatuses:
    return {
        stage_id: {
            "entry": dict(boundaries["entry"]),
            "exit": dict(boundaries["exit"]),
        }
        for stage_id, boundaries in statuses.items()
    }


def _public_stage_probe_statuses(statuses: StageProbeStatuses) -> JsonValue:
    return {
        stage_id: {
            boundary: {
                probe_id: status.value for probe_id, status in probes.items()
            }
            for boundary, probes in boundaries.items()
        }
        for stage_id, boundaries in statuses.items()
    }


def _append_operation_attempt(
    transaction: Transaction,
    operation_id: str,
    status: CheckpointStatus,
    attempt: dict[str, JsonValue] | None,
) -> tuple[tuple[dict[str, JsonValue], ...], tuple[dict[str, JsonValue], ...]]:
    if attempt is None:
        return transaction.operation_attempts, transaction.evidence
    validate_attempt(
        attempt,
        operation_id,
        transaction.operation_stages[operation_id],
        status,
    )
    return (
        (*transaction.operation_attempts, attempt),
        (*transaction.evidence, *_attempt_evidence(attempt)),
    )


def _assert_stage_probe_bound(
    statuses: StageProbeStatuses,
    stage_id: str,
    boundary: str,
    probe_id: str,
) -> None:
    if stage_id not in statuses or boundary not in {"entry", "exit"}:
        raise StateError(f"stage probe boundary is not bound: {stage_id}/{boundary}")
    if probe_id not in statuses[stage_id][boundary]:
        raise StateError(
            f"stage probe {probe_id!r} is not bound to {stage_id!r}/{boundary}"
        )


def _append_stage_probe_attempt(
    transaction: Transaction,
    stage_id: str,
    boundary: str,
    probe_id: str,
    status: CheckpointStatus,
    attempt: dict[str, JsonValue] | None,
) -> tuple[tuple[dict[str, JsonValue], ...], tuple[dict[str, JsonValue], ...]]:
    if attempt is None:
        return transaction.stage_probe_attempts, transaction.evidence
    validate_stage_probe_attempt(
        attempt,
        stage_id=stage_id,
        boundary=boundary,
        probe_id=probe_id,
        status=status,
    )
    identity = (stage_id, boundary, probe_id, attempt["attempt"])
    if any(_stage_attempt_identity(item) == identity for item in transaction.stage_probe_attempts):
        raise StateError(f"duplicate stage probe attempt identity: {identity}")
    return (
        (*transaction.stage_probe_attempts, attempt),
        (*transaction.evidence, *_attempt_evidence(attempt)),
    )


def _stage_attempt_identity(
    attempt: dict[str, JsonValue],
) -> tuple[JsonValue | None, JsonValue | None, JsonValue | None, JsonValue | None]:
    return (
        attempt.get("stage_id"),
        attempt.get("boundary"),
        attempt.get("probe_id"),
        attempt.get("attempt"),
    )


def _attempt_evidence(
    attempt: dict[str, JsonValue],
) -> tuple[dict[str, JsonValue], ...]:
    raw = attempt.get("evidence")
    if not isinstance(raw, list):
        return ()
    return tuple(
        cast(dict[str, JsonValue], item) for item in raw if isinstance(item, dict)
    )


def load_transaction(path: Path) -> Transaction | None:
    raw = load_json_object(path, missing_ok=True)
    return None if raw is None else Transaction.from_dict(raw)


def write_transaction(path: Path, transaction: Transaction) -> None:
    atomic_write_json(path, transaction.to_dict())


def assert_resume_identity(
    existing: Transaction,
    *,
    name: str,
    target: Path,
    input_fingerprint: str,
) -> None:
    """Resume is governed by original immutable identity inputs."""

    if existing.name != name or existing.target != str(target):
        raise StateConflictError(
            "existing transaction belongs to a different name or target"
        )
    if existing.input_fingerprint != input_fingerprint:
        raise StateConflictError(
            "requested inputs differ from the retained transaction",
            repair=(
                "Resume with the original inputs or inspect and explicitly "
                "abandon the transaction later."
            ),
        )
