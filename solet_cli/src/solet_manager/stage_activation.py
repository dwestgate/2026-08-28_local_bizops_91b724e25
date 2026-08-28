"""Declared stage-boundary activation and executable-frontier derivation."""

from __future__ import annotations

from typing import cast

from .condition_evaluator import condition_is_inactive
from .contracts import ContractBundle
from .errors import ContractError, StateError
from .models import CheckpointStatus, JsonValue
from .transaction import StageProbeStatuses, Transaction


def initial_stage_probe_statuses(
    bundle: ContractBundle,
    answers: dict[str, JsonValue],
) -> StageProbeStatuses:
    """Build stable declared-key boundary maps with activation in values."""

    decisions = _answer_decisions(answers)
    return {
        stage_id: _initial_stage_boundaries(bundle, stage, decisions)
        for stage_id, stage in bundle.stages.items()
    }


def _initial_stage_boundaries(
    bundle: ContractBundle,
    stage: dict[str, JsonValue],
    decisions: dict[str, JsonValue],
) -> dict[str, dict[str, CheckpointStatus]]:
    stage_inactive = condition_is_inactive(stage.get("required_when"), decisions)
    return {
        "entry": _initial_boundary_statuses(
            bundle,
            stage,
            "entry_probe_refs",
            decisions,
            stage_inactive,
        ),
        "exit": _initial_boundary_statuses(
            bundle,
            stage,
            "exit_probe_refs",
            decisions,
            stage_inactive,
        ),
    }


def _initial_boundary_statuses(
    bundle: ContractBundle,
    stage: dict[str, JsonValue],
    field_name: str,
    decisions: dict[str, JsonValue],
    stage_inactive: bool,
) -> dict[str, CheckpointStatus]:
    statuses: dict[str, CheckpointStatus] = {}
    for probe_id in _string_tuple(stage.get(field_name), allow_missing=True):
        probe_inactive = condition_is_inactive(
            bundle.probes[probe_id].get("required_when"), decisions
        )
        statuses[probe_id] = (
            CheckpointStatus.NOT_APPLICABLE
            if stage_inactive or probe_inactive
            else CheckpointStatus.PENDING
        )
    return statuses


def reconcile_stage_probe_activation(
    bundle: ContractBundle,
    transaction: Transaction,
    answers: dict[str, JsonValue],
) -> Transaction:
    """Recompute activation without rewriting verified history."""

    expected = initial_stage_probe_statuses(bundle, answers)
    validate_stage_probe_keys(bundle, transaction.stage_probe_statuses)
    updated = transaction
    for stage_id, boundaries in expected.items():
        for boundary, probes in boundaries.items():
            for probe_id, expected_initial in probes.items():
                updated = _reconcile_probe_activation(
                    updated,
                    stage_id,
                    boundary,
                    probe_id,
                    expected_initial,
                )
    return updated


def _reconcile_probe_activation(
    transaction: Transaction,
    stage_id: str,
    boundary: str,
    probe_id: str,
    expected: CheckpointStatus,
) -> Transaction:
    current = transaction.stage_probe_statuses[stage_id][boundary][probe_id]
    current_active = current is not CheckpointStatus.NOT_APPLICABLE
    expected_active = expected is not CheckpointStatus.NOT_APPLICABLE
    if current_active == expected_active:
        return transaction
    if transaction.stages[stage_id] is CheckpointStatus.VERIFIED:
        raise StateError(
            "decision drift changes the active boundary set of already-verified "
            f"stage {stage_id!r} at {boundary}/{probe_id}"
        )
    status = (
        CheckpointStatus.PENDING
        if expected_active
        else CheckpointStatus.NOT_APPLICABLE
    )
    return transaction.with_stage_probe_status(
        stage_id,
        boundary,
        probe_id,
        status,
    )


def validate_stage_probe_keys(
    bundle: ContractBundle,
    statuses: StageProbeStatuses,
) -> None:
    expected_stages = set(bundle.stages)
    if set(statuses) != expected_stages:
        raise StateError(
            "stage probe map stage ids differ from the pinned flow: "
            f"{sorted(set(statuses) ^ expected_stages)}"
        )
    for stage_id, stage in bundle.stages.items():
        _validate_stage_boundary_keys(stage_id, stage, statuses[stage_id])


def _validate_stage_boundary_keys(
    stage_id: str,
    stage: dict[str, JsonValue],
    boundaries: dict[str, dict[str, CheckpointStatus]],
) -> None:
    if set(boundaries) != {"entry", "exit"}:
        raise StateError(
            f"stage {stage_id!r} probe map must have exact entry/exit keys"
        )
    for boundary, field_name in (
        ("entry", "entry_probe_refs"),
        ("exit", "exit_probe_refs"),
    ):
        expected = set(_string_tuple(stage.get(field_name), allow_missing=True))
        observed = set(boundaries[boundary])
        if observed != expected:
            raise StateError(
                f"stage {stage_id!r} {boundary} probe keys differ from flow: "
                f"{sorted(observed ^ expected)}"
            )


def validate_stage_probe_state(
    bundle: ContractBundle,
    transaction: Transaction,
    answers: dict[str, JsonValue],
) -> None:
    validate_stage_probe_keys(bundle, transaction.stage_probe_statuses)
    expected = initial_stage_probe_statuses(bundle, answers)
    for stage_id, boundaries in transaction.stage_probe_statuses.items():
        for boundary, probes in boundaries.items():
            for probe_id, status in probes.items():
                expected_inactive = (
                    expected[stage_id][boundary][probe_id]
                    is CheckpointStatus.NOT_APPLICABLE
                )
                if expected_inactive != (
                    status is CheckpointStatus.NOT_APPLICABLE
                ):
                    raise StateError(
                        "stage probe activation/status mismatch: "
                        f"{stage_id}/{boundary}/{probe_id}"
                    )


def current_frontier_stage_ids(
    bundle: ContractBundle,
    transaction: Transaction,
    answers: dict[str, JsonValue],
) -> tuple[str, ...]:
    decisions = _answer_decisions(answers)
    ordered = sorted(bundle.stages.items(), key=lambda item: _sequence(item[1]))
    return tuple(
        stage_id
        for stage_id, stage in ordered
        if _is_frontier_stage(stage_id, stage, transaction, decisions)
    )


def _is_frontier_stage(
    stage_id: str,
    stage: dict[str, JsonValue],
    transaction: Transaction,
    decisions: dict[str, JsonValue],
) -> bool:
    status = transaction.stages[stage_id]
    if status in {CheckpointStatus.VERIFIED, CheckpointStatus.NOT_APPLICABLE}:
        return False
    if condition_is_inactive(stage.get("required_when"), decisions):
        return False
    dependencies = _string_tuple(
        stage.get("depends_on_stage_refs"), allow_missing=True
    )
    return all(
        transaction.stages[item] is CheckpointStatus.VERIFIED
        for item in dependencies
    )


def _answer_decisions(answers: dict[str, JsonValue]) -> dict[str, JsonValue]:
    decisions = answers.get("decisions")
    if not isinstance(decisions, dict):
        raise ContractError("normalized decisions are not an object")
    return cast(dict[str, JsonValue], decisions)


def _string_tuple(value: JsonValue, *, allow_missing: bool) -> tuple[str, ...]:
    if value is None and allow_missing:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ContractError("expected a string reference array")
    return tuple(item for item in value if isinstance(item, str))


def _sequence(stage: dict[str, JsonValue]) -> int:
    value = stage.get("sequence")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError("setup stage sequence must be an integer")
    return value
