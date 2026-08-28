"""Scenario groups for discovered decisions, resumable create, doctor, and start."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import cast
from unittest.mock import patch

import solet_manager.lifecycle as lifecycle_module
from discovered_decision_barrier_scenarios import run_barrier_scenario
from discovered_decision_projection_scenarios import (
    MODEL_OPERATION_INPUTS as _MODEL_OPERATION_INPUTS,
)
from discovered_decision_projection_scenarios import (
    MODEL_SELECTIONS as _MODEL_SELECTIONS,
)
from discovered_decision_projection_scenarios import (
    run_projection_scenarios,
)
from discovered_decision_support import (
    _CONTRACTS,
    FakeAdapter,
    VerifiedContext,
    _advance_to_model_review,
    _apply_current_frontier,
    _check,
    _consents_are_rendered,
    _crash_resume_is_safe,
    _decision_probe_attempts,
    _doctor_status_cause_is_precise,
    _entry_failure_is_safe,
    _exit_resume_is_safe,
    _find_request,
    _finish_from_model_review,
    _frontier_chain_is_precise,
    _initial_stages_verified,
    _model_decisions_are_visible,
    _no_future_decision_requests,
    _persisted_consents_are_true,
    _prepare,
    _purity_stop_is_clean,
    _raises,
    _set_invoke_adapter,
    _set_plan_builder,
    _set_write_transaction,
    _stage_progress_is_typed,
    _stage_request_is_valid,
    _start_request_is_bound,
    _state_changing_read_only_plan,
    _status_rendering_matches,
    create_execution_module,
    decision_discovery_module,
    operation_executor_module,
    preview_engine_module,
)
from solet_manager.config import CreateConfig
from solet_manager.contracts import target_contract_directory
from solet_manager.create import CreateManager
from solet_manager.decision_prompt import prompt_discovered_decisions
from solet_manager.doctor import InstallationDoctor
from solet_manager.errors import ContractError, ProbeDriftError, StateError
from solet_manager.lifecycle import LifecycleManager
from solet_manager.models import CheckpointStatus, CommandResult
from solet_manager.paths import ManagerPaths
from solet_manager.transaction import (
    Transaction,
    canonical_sha256,
    load_transaction,
    write_transaction,
)


def _rendered_model_operation_inputs(value: object) -> dict[str, object]:
    if not isinstance(value, list):
        return {}
    return {
        str(item["operation_id"]): item.get("public_inputs")
        for item in value
        if isinstance(item, dict)
        and item.get("operation_id") in _MODEL_OPERATION_INPUTS
    }


def _recorded_model_request_inputs(
    fake: FakeAdapter,
    *,
    phase: str,
    purpose: str | None,
) -> dict[str, object]:
    return {
        request.operation_id: request.public_inputs
        for request in fake.requests
        if request.operation_id in _MODEL_OPERATION_INPUTS
        and request.phase == phase
        and request.probe_purpose == purpose
    }


def _has_no_model_operation_requests(fake: FakeAdapter) -> bool:
    return not any(
        request.operation_id in _MODEL_OPERATION_INPUTS
        for request in fake.requests
    )


def _assert_pre_model_projection(
    initial: CommandResult,
    fake: FakeAdapter,
) -> None:
    data = initial.data
    answers = cast(dict[str, object], data["normalized_answers"])
    public_inputs = cast(dict[str, object], answers["public_inputs"])
    _check(
        "lm_studio_base_url" not in public_inputs
        and not set(_rendered_model_operation_inputs(data["operations"]))
        and _has_no_model_operation_requests(fake),
        "pre-model frontier projects no model input and invokes no model operation",
    )


def _assert_reviewed_model_projection(
    reviewed: CommandResult,
    fake: FakeAdapter,
) -> None:
    data = reviewed.data
    _check(
        _rendered_model_operation_inputs(data["operations"])
        == _MODEL_OPERATION_INPUTS,
        "planned model operations carry exact operation-local public inputs",
    )
    _check(
        _recorded_model_request_inputs(fake, phase="probe", purpose="preview")
        == _MODEL_OPERATION_INPUTS,
        "real model preview requests carry exact operation-local public inputs",
    )
    answers = cast(dict[str, object], data["normalized_answers"])
    fingerprint = canonical_sha256(answers)  # type: ignore[arg-type]
    _check(
        all(
            request.answers_fingerprint == fingerprint
            for request in fake.requests
            if request.operation_id in _MODEL_OPERATION_INPUTS
            and request.probe_purpose == "preview"
        ),
        "real model preview request fingerprint binds projected normalized answers",
    )


def _assert_applied_model_projection(fake: FakeAdapter) -> None:
    _check(
        _recorded_model_request_inputs(fake, phase="probe", purpose="pre_apply")
        == _MODEL_OPERATION_INPUTS,
        "real model pre-apply requests preserve exact operation-local public inputs",
    )
    _check(
        _recorded_model_request_inputs(fake, phase="apply", purpose=None)
        == _MODEL_OPERATION_INPUTS,
        "real model apply requests preserve exact operation-local public inputs",
    )


def _assert_embedding_qualification_dimensions(fake: FakeAdapter) -> None:
    inputs = [
        request.public_inputs
        for request in fake.requests
        if request.probe_purpose == "decision_qualification"
        and request.public_inputs.get("decision_id") == "embedding_model"
    ]
    _check(
        {item.get("expected_dimension") for item in inputs} == {768, 1024},
        "embedding qualification receives each candidate's platform expected dimension",
    )


def _static_current_frontier_barrier_scenario(root: Path) -> None:
    paths, config, manager, transaction = _prepare(root, name="staticbarrier")
    fake = FakeAdapter()
    _set_invoke_adapter(fake)
    lifecycle_module.invoke_adapter = fake
    answers = dict(transaction.answers)
    decisions = dict(cast(dict[str, object], answers["decisions"]))
    decisions.pop("inference_implementation", None)
    answers["decisions"] = decisions
    write_transaction(
        paths.transaction_path(config.name),
        transaction.with_answers(answers),  # type: ignore[arg-type]
    )
    missing_static_config = CreateConfig(
        name=config.name,
        target=config.target,
        autostart=config.autostart,
        decisions={},
        decision_sources={},
    )
    preview = manager.preview(missing_static_config)
    create = manager.create(
        missing_static_config,
        approved_fingerprint="irrelevant",
    )
    prompt_ids = {
        str(item["id"])
        for item in cast(list[dict[str, object]], preview.data["decision_prompts"])
    }
    _check(
        preview.status == "awaiting_user"
        and preview.error_kind == "decisions_required"
        and "inference_implementation"
        in cast(list[str], preview.data["unresolved_decisions"])
        and "inference_implementation" in prompt_ids
        and create.status == "awaiting_user"
        and create.error_kind == "decisions_required"
        and not any(request.phase == "apply" for request in fake.requests),
        "missing current static decision is refused before persistent effect",
    )


def _verified_scenario(
    root: Path,
    original_plan_builder: object,
) -> VerifiedContext:
    paths, config, manager, _transaction = _prepare(root, name="bizops")
    fake = FakeAdapter()
    _set_invoke_adapter(fake)
    lifecycle_module.invoke_adapter = fake
    selections = dict(_MODEL_SELECTIONS)

    fresh = manager.preview(config)
    fresh_unresolved = set(cast(list[str], fresh.data["unresolved_decisions"]))
    fresh_model_prompts = {
        str(item["id"])
        for item in cast(list[dict[str, object]], fresh.data["decision_prompts"])
        if item.get("id") in {"embedding_model", "inference_model"}
    }
    _check(
        fresh.status == "preview_ready"
        and fresh.data["frontier"] == ["system_dependencies"]
        and not fresh_unresolved.intersection({"embedding_model", "inference_model"})
        and not fresh_model_prompts
        and not any(
            request.public_inputs.get("decision_id")
            in {"embedding_model", "inference_model"}
            for request in fake.requests
        ),
        "fresh pre-model preview is actionable without model discovery or blocking",
    )
    fake.requests.clear()
    initial = manager.preview(config, decision_selections=selections)
    _check(initial.status == "preview_ready", "first executable frontier is preview-ready")
    _check(
        initial.data["frontier"] == ["system_dependencies"],
        "future model decisions do not block the dependency frontier",
    )
    _check(
        _initial_stages_verified(initial),
        "pure carrier-resolved read-only stages auto-advance before mutation review",
    )
    _check(
        not {
            request.probe_purpose
            for request in fake.requests
            if request.public_inputs.get("decision_id") in {
                "embedding_model",
                "inference_model",
            }
        },
        "future model discovery is deferred before the first mutation frontier",
    )
    _assert_pre_model_projection(initial, fake)
    _purity_scenario(root, original_plan_builder, selections)

    _set_invoke_adapter(fake)
    checkout_boundary = _find_request(
        fake,
        operation_id="git_checkout_valid",
        purpose="stage_exit",
    )
    _check(
        _stage_request_is_valid(checkout_boundary),
        "stage probe transport uses probe id, callable ref, and UUID request id",
    )
    fake.requests.clear()
    dependencies_result = manager.create(
        config,
        approved_fingerprint=str(initial.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    _check(
        dependencies_result.error_kind == "next_stage_preview_required",
        "dependency mutation requires a fresh preview for genesis",
    )
    fake.requests.clear()
    replayed = manager.create(
        config,
        approved_fingerprint=str(initial.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    _check(
        replayed.error_kind == "probe_drift"
        and not any(request.phase == "apply" for request in fake.requests),
        "preceding-frontier approval replay stops before mutation",
    )
    _genesis, genesis_result = _apply_current_frontier(
        manager,
        config,
        decision_selections=selections,
    )
    _check(
        genesis_result.error_kind == "next_stage_preview_required",
        "genesis mutation requires a fresh preview for models",
    )

    fake.requests.clear()
    awaiting_models = manager.preview(config)
    model_prompt_ids = {
        str(item["id"])
        for item in cast(list[dict[str, object]], awaiting_models.data["decision_prompts"])
    }
    named_required = set(cast(list[str], awaiting_models.data["unresolved_decisions"]))
    _check(
        awaiting_models.status == "awaiting_user"
        and awaiting_models.error_kind == "decisions_required"
        and model_prompt_ids == {"embedding_model", "inference_model"}
        and named_required.issubset(model_prompt_ids),
        "models-stage decision-required result names a prompt for every required decision",
    )
    with patch("builtins.input", side_effect=["1", "1"]):
        interactive_selections = prompt_discovered_decisions(
            awaiting_models,
            dict(config.decisions),
        )
    interactive = manager.preview(
        config,
        decision_selections=interactive_selections,
        decision_source="interactive",
    )
    interactive_answers = cast(dict[str, object], interactive.data["normalized_answers"])
    interactive_decisions = cast(dict[str, object], interactive_answers["decisions"])
    _check(
        interactive.status == "preview_ready"
        and interactive_decisions.get("embedding_model")
        == "embedding_model.recommended"
        and interactive_decisions.get("inference_model")
        == "inference_model.recommended",
        "models-stage prompts produce recorded interactive model selections",
    )
    fake.requests.clear()
    reviewed = manager.preview(config, decision_selections=selections)
    _check(
        reviewed.status == "preview_ready"
        and reviewed.data["frontier"] == ["models"],
        "qualified exact choices reach the model preview",
    )
    _check(bool(reviewed.data["planned_actions"]), "host planned actions rendered")
    _check(
        _model_decisions_are_visible(reviewed),
        "current and prior active decisions are visible without inactive followups",
    )
    _check(
        _consents_are_rendered(reviewed),
        "exact consent terms and mutations rendered",
    )
    _assert_embedding_qualification_dimensions(fake)
    _assert_reviewed_model_projection(reviewed, fake)

    fake.label_suffix = "v2"
    label_changed = manager.preview(config, decision_selections=selections)
    _check(
        label_changed.data["approval_fingerprint"]
        != reviewed.data["approval_fingerprint"],
        "candidate label participates in fingerprint",
    )
    fake.label_suffix = "v1"
    fake.metadata_revision = "m2"
    metadata_changed = manager.preview(config, decision_selections=selections)
    _check(
        metadata_changed.data["approval_fingerprint"]
        != reviewed.data["approval_fingerprint"],
        "candidate metadata participates in fingerprint",
    )
    fake.metadata_revision = "m1"

    fake.requests.clear()
    model_result = manager.create(
        config,
        approved_fingerprint=str(reviewed.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    _check(
        model_result.error_kind == "next_stage_preview_required",
        "model mutation requires a new coding-agent preview",
    )
    _assert_applied_model_projection(fake)
    coding_preview, create_result = _apply_current_frontier(manager, config)
    _check(
        coding_preview.data["frontier"] == ["coding_agents"]
        and create_result.status == "verified",
        "coding-agent approval and safe read-only frontiers reach verified",
    )
    loaded_value = load_transaction(paths.transaction_path(config.name))
    _check(
        loaded_value is not None and bool(loaded_value.operation_attempts),
        "operation attempts persisted",
    )
    loaded = cast(Transaction, loaded_value)
    _check(
        _persisted_consents_are_true(loaded),
        "approved prospective consent booleans persisted",
    )
    decisions = cast(dict[str, object], loaded.answers["decisions"])
    _check(
        decisions["embedding_model"] == selections["embedding_model"],
        "qualified discovered selection persisted",
    )
    _check(
        _decision_probe_attempts(loaded)
        == {("decision_review", "exit"): 1, ("models", "entry"): 1},
        "reused manager probe attempt numbering starts at one per full tuple",
    )
    verified_status = LifecycleManager(paths).status(config.name)
    instance = cast(dict[str, object], verified_status.data["instance"])
    _check(
        instance["name"] == config.name,
        "verified checkpoint registers managed instance",
    )
    _check(
        _stage_progress_is_typed(verified_status),
        "status exposes stage entry, operation, and exit state",
    )
    _check(
        _status_rendering_matches(verified_status),
        "human and JSON status share the same typed stage progress",
    )
    doctor = InstallationDoctor(
        paths=paths,
        contract_directory=_CONTRACTS,
    ).run(config.name)
    _check(doctor.status == "verified", "doctor updates the pinned verified transaction")
    return VerifiedContext(paths, config, manager, fake, selections, loaded)


def _purity_scenario(
    root: Path,
    original_plan_builder: object,
    selections: dict[str, str],
) -> None:
    paths, config, manager, _transaction = _prepare(root, name="purity")
    fake = FakeAdapter()
    _set_invoke_adapter(fake)
    preview = manager.preview(config, decision_selections=selections)
    path = paths.transaction_path("purity")
    before = path.read_bytes()
    _set_plan_builder(partial(_state_changing_read_only_plan, original_plan_builder))
    fake.requests.clear()
    _raises(
        ProbeDriftError,
        lambda: manager.create(
            config,
            approved_fingerprint=str(preview.data["approval_fingerprint"]),
            decision_selections=selections,
        ),
        "durable read-only auto-advance refuses answer-state changes",
    )
    _set_plan_builder(original_plan_builder)
    _check(
        _purity_stop_is_clean(before, path, fake),
        "durable purity stop persists no answer and crosses no mutation",
    )


def _lifecycle_and_contract_scenario(context: VerifiedContext) -> None:
    paths = context.paths
    config = context.config
    manager = context.manager
    fake = context.fake
    selections = context.selections
    loaded = context.transaction

    fake.requests.clear()
    started = LifecycleManager(paths).start(config.name)
    _check(started.status == "verified", "start verifies every declared postcondition")
    _check(
        sum(request.phase == "apply" for request in fake.requests) == 1,
        "start applies the declared lifecycle operation exactly once",
    )
    start_apply = _find_request(fake, phase="apply")
    _check(
        _start_request_is_bound(start_apply, loaded),
        "start carries the transaction-recorded approval and declared timeout",
    )

    fake.failed_post_probe = "router_ready"
    fake.requests.clear()
    wrong_router = LifecycleManager(paths).start(config.name)
    _check(
        wrong_router.status != "verified"
        and wrong_router.error_kind == "router_ready_invalid"
        and sum(request.phase == "apply" for request in fake.requests) == 1,
        "applied start with the wrong router never verifies",
    )
    fake.failed_post_probe = "peer_identity_valid"
    fake.requests.clear()
    wrong_identity = LifecycleManager(paths).start(config.name)
    _check(
        wrong_identity.status != "verified"
        and wrong_identity.error_kind == "peer_identity_valid_invalid",
        "wrong peer identity never verifies lifecycle start",
    )
    fake.failed_post_probe = None

    fake.incomplete_completion = True
    post_doctor = InstallationDoctor(
        paths=paths,
        contract_directory=_CONTRACTS,
    ).run(config.name)
    status_after_doctor = LifecycleManager(paths).status(config.name)
    _check(
        _doctor_status_cause_is_precise(post_doctor, status_after_doctor),
        "status follows the doctor-updated transaction instead of target presence",
    )
    fake.incomplete_completion = False

    flow_path = target_contract_directory(config.target) / "macos_setup_flow.json"
    flow = json.loads(flow_path.read_text(encoding="utf-8"))
    flow["title"] = "N plus one changed flow"
    flow_path.write_text(json.dumps(flow, indent=2), encoding="utf-8")
    _raises(
        ContractError,
        lambda: manager.preview(config, decision_selections=selections),
        "N-to-N+1 resume refuses changed target flow bytes",
    )
    _raises(
        ContractError,
        lambda: InstallationDoctor(
            paths=paths,
            contract_directory=_CONTRACTS,
        ).run(config.name),
        "doctor refuses changed target flow bytes",
    )
    _raises(
        ContractError,
        lambda: LifecycleManager(paths).start(config.name),
        "lifecycle start refuses N-to-N+1 changed target flow bytes",
    )


def _decision_failure_scenarios(
    root: Path,
    selections: dict[str, str],
) -> None:
    _paths, config, manager, _transaction = _prepare(root, name="emptycase")
    _set_invoke_adapter(FakeAdapter(empty_decision="embedding_model"))
    _dependencies, _genesis, empty = _advance_to_model_review(
        manager,
        config,
        decision_selections=selections,
    )
    _check(
        empty.data["frontier"] == ["models"]
        and "candidate_set_empty" in str(empty.data["decision_errors"])
        and empty.repair
        == (
            "The selected model service responded successfully but exposes no "
            "models. Load an appropriate embedding or inference model, then "
            "rerun preview."
        ),
        "verified empty candidates block at models with a loaded-model repair",
    )

    _set_invoke_adapter(FakeAdapter())
    _paths, config, manager, _transaction = _prepare(root, name="ambiguouscase")
    _dependencies, _genesis, ambiguous = _advance_to_model_review(
        manager,
        config,
        decision_selections={
            "embedding_model": "not-returned",
            "inference_model": "inference_model.recommended",
        },
    )
    _check(
        "decision_selection_ambiguous" in str(ambiguous.data["decision_errors"]),
        "unknown or ambiguous selection blocks",
    )

    _set_invoke_adapter(FakeAdapter(fail_qualification="embedding_model"))
    _paths, config, manager, _transaction = _prepare(root, name="qualificationcase")
    _dependencies, _genesis, failed = _advance_to_model_review(
        manager,
        config,
        decision_selections=selections,
    )
    _check(
        "decision_qualification_failed" in str(failed.data["decision_errors"]),
        "failed qualification blocks",
    )
    _assert_zero_candidate_qualification_refusal(failed)

    paths, config, manager, _transaction = _prepare(root, name="healthonly")
    _set_invoke_adapter(FakeAdapter(incomplete_completion=True))
    _advance_to_model_review(manager, config, decision_selections=selections)
    _models, _coding_agents, result = _finish_from_model_review(
        manager,
        config,
        selections,
    )
    _check(result.status != "verified", "health-only subset cannot verify transaction")
    _check(
        LifecycleManager(paths).list_instances().data["instances"] == [],
        "incomplete manager-created target remains absent from the registry",
    )


def _assert_zero_candidate_qualification_refusal(failed: CommandResult) -> None:
    qualification_errors = [
        item
        for item in cast(list[object], failed.data["decision_errors"])
        if isinstance(item, dict)
        and item.get("id") == "embedding_model"
        and item.get("error_kind") == "decision_qualification_failed"
    ]
    qualification_error = qualification_errors[0] if qualification_errors else {}
    message_matches = failed.message == (
        "Required decision 'embedding_model' expected at least one permitted "
        "candidate after qualification; found zero. No decision value can be "
        "supplied until at least one candidate passes every required "
        "qualification probe."
    )
    repair_matches = failed.repair == (
        "No repair is available by adding a decision value: zero candidates "
        "passed qualification. Correct the failures listed in "
        "data.decision_errors so every required qualification probe returns "
        "verified for at least one candidate, then rerun preview."
    )
    _check(
        all(
            (
                message_matches,
                repair_matches,
                _qualification_failure_summary_matches(qualification_error),
                _candidate_failure_causes_match(qualification_error),
            )
        ),
        "zero-permitted-candidate refusal explains what failed without inventing "
        f"a decision value; actual={json.dumps(failed.to_dict(), sort_keys=True)}",
    )


def _qualification_failure_summary_matches(error: dict[str, object]) -> bool:
    return error.get("expected") == {
        "minimum_qualified_candidates": 1,
        "required_probe_status": "verified",
    } and error.get("found") == {
        "discovered_candidates": 2,
        "qualified_candidates": 0,
    }


def _candidate_failure_causes_match(error: dict[str, object]) -> bool:
    failures = cast(list[object], error.get("qualification_failures", []))
    expected = [
        {
            "probe_id": "embedding_model_qualification",
            "checkpoint_status": "blocked",
            "error_kind": "qualification_failed",
        }
    ]
    return len(failures) == 2 and all(
        isinstance(item, dict) and item.get("failed_probes") == expected
        for item in failures
    )


def _stage_boundary_scenarios(root: Path) -> None:
    selections = dict(_MODEL_SELECTIONS)
    _paths, config, manager, _transaction = _prepare(root, name="entryfailure")
    entry_adapter = FakeAdapter(failed_stage_probe_once="homebrew_available")
    _set_invoke_adapter(entry_adapter)
    entry_failure = manager.preview(config)
    _check(
        _entry_failure_is_safe(entry_failure, entry_adapter),
        "failed stage entry invokes zero operations",
    )

    _paths, config, manager, _transaction = _prepare(root, name="exitresume")
    exit_adapter = FakeAdapter(failed_stage_probe_once="postgres_ready")
    _set_invoke_adapter(exit_adapter)
    exit_preview = manager.preview(config, decision_selections=selections)
    exit_failed = manager.create(
        config,
        approved_fingerprint=str(exit_preview.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    _check(
        exit_failed.error_kind == "postgres_ready_blocked",
        "failed stage exit stops after current operations",
    )
    exit_resumed = manager.create(
        config,
        approved_fingerprint=str(exit_preview.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    _check(
        _exit_resume_is_safe(exit_resumed, exit_adapter),
        "failed exit-probe resume retries the exit with zero duplicate apply",
    )

    _paths, config, manager, _transaction = _prepare(root, name="frontierchain")
    chain_adapter = FakeAdapter()
    _set_invoke_adapter(chain_adapter)
    first = manager.preview(config, decision_selections=selections)
    first_count = sum(
        request.probe_purpose == "preview" for request in chain_adapter.requests
    )
    manager.create(
        config,
        approved_fingerprint=str(first.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    chain_adapter.requests.clear()
    second = manager.preview(config, decision_selections=selections)
    second_count = sum(
        request.probe_purpose == "preview" for request in chain_adapter.requests
    )
    manager.create(
        config,
        approved_fingerprint=str(second.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    chain_adapter.requests.clear()
    third = manager.preview(config, decision_selections=selections)
    discovery_count = sum(
        request.probe_purpose == "decision_discovery"
        for request in chain_adapter.requests
    )
    _check(
        _frontier_chain_is_precise(
            first,
            first_count,
            second,
            second_count,
            third,
            discovery_count,
        ),
        "A-to-B-to-C operation call counts stay frontier-local while decisions close early",
    )


def _corrupt_state_scenario(root: Path) -> None:
    paths, config, manager, transaction = _prepare(root, name="corruptanswers")
    decisions = cast(dict[str, object], transaction.answers["decisions"])
    corrupt_answers = {
        **transaction.answers,
        "decisions": {**decisions, "undeclared_decision": "invalid"},
    }
    write_transaction(
        paths.transaction_path(config.name),
        transaction.with_answers(corrupt_answers),  # type: ignore[arg-type]
    )
    try:
        manager.preview(config)
    except StateError as exc:
        _check(
            exc.error_kind == "corrupt_state"
            and "recorded normalized answers" in str(exc),
            "corrupt recorded answers fail as corrupt_state before reconstruction",
        )
    else:
        _check(False, "corrupt recorded answers must fail closed")


def _applied_crash_scenario(
    root: Path,
    original_write: Callable[[Path, Transaction], None],
) -> None:
    _paths, config, manager, _transaction = _prepare(root, name="applycrash")
    fake = FakeAdapter()
    _set_invoke_adapter(fake)
    selections = dict(_MODEL_SELECTIONS)
    preview = manager.preview(config, decision_selections=selections)
    state: dict[str, str | bool | None] = {
        "raised": False,
        "operation_id": None,
    }

    def crash_after_applied_write(path: Path, pending: Transaction) -> None:
        original_write(path, pending)
        if state["raised"] is True:
            return
        applied_ids = [
            operation_id
            for operation_id, status in pending.operation_statuses.items()
            if status is CheckpointStatus.APPLIED
        ]
        if applied_ids:
            state["raised"] = True
            state["operation_id"] = applied_ids[0]
            raise RuntimeError("fixture crash after durable applied checkpoint")

    _set_write_transaction(crash_after_applied_write)
    _raises(
        RuntimeError,
        lambda: manager.create(
            config,
            approved_fingerprint=str(preview.data["approval_fingerprint"]),
            decision_selections=selections,
        ),
        "fixture crashes after applied is durably journaled",
    )
    _set_write_transaction(original_write)
    operation_id = str(state["operation_id"])
    resumed = manager.create(
        config,
        approved_fingerprint=str(preview.data["approval_fingerprint"]),
        decision_selections=selections,
    )
    _check(
        _crash_resume_is_safe(resumed, fake, operation_id),
        "applied crash resumes through post-probe with zero duplicate apply",
    )


def _materialize_fixture(
    _seed: object,
    destination: Path,
    *,
    cache_dir: Path,
) -> Path:
    del cache_dir
    destination.mkdir(parents=True)
    shutil.copytree(_CONTRACTS, target_contract_directory(destination))
    return destination


def _future_model_carrier_scenario(root: Path) -> None:
    paths = ManagerPaths.resolve(explicit_home=root / "manager-early-model", home=root)
    target = root / "Solets" / "early-model"
    selected_model = "embedding_model.recommended"
    config = CreateConfig(
        name="early-model",
        target=target.resolve(),
        autostart=True,
        decisions={
            "inference_implementation": "lm_studio",
            "embedding_model": selected_model,
            "inference_model": "inference_model.recommended",
        },
        decision_sources={
            "inference_implementation": "config",
            "embedding_model": "config",
            "inference_model": "config",
        },
    )
    seed_lock = root / "early-model.seed.lock.json"
    seed_lock.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repository": "https://github.com/solet-public/macos-bizops.git",
                "release_tag": "release-2026-08-20",
                "commit": "a" * 40,
                "tree_hash": "b" * 40,
                "archive_sha256": "c" * 64,
                "profile": "macos-bizops",
            }
        ),
        encoding="utf-8",
    )
    create_execution_module.materialize_locked_seed = _materialize_fixture
    fake = FakeAdapter()
    _set_invoke_adapter(fake)
    manager = CreateManager(
        paths=paths,
        contract_directory=_CONTRACTS,
        seed_lock_path=seed_lock,
    )

    acquisition = manager.preview(config)
    deferred_config = CreateConfig(
        name=config.name,
        target=config.target,
        autostart=config.autostart,
        decisions={"inference_implementation": "lm_studio"},
        decision_sources={"inference_implementation": "config"},
    )
    deferred_acquisition = manager.preview(deferred_config)
    _check(
        config.decisions.get("embedding_model") == selected_model,
        "public config retains the future model choice until its declared stage",
    )
    _check(
        {"embedding_model", "inference_model"}.issubset(
            set(cast(list[str], acquisition.data["deferred_setup_decisions"]))
        )
        and acquisition.data["approval_fingerprint"]
        == deferred_acquisition.data["approval_fingerprint"],
        "future config selections are deferred from pre-model approval",
    )
    manager.create(
        config,
        approved_fingerprint=str(acquisition.data["approval_fingerprint"]),
    )
    dependency_preview = manager.preview(config)
    dependency_answers = cast(
        dict[str, object], dependency_preview.data["normalized_answers"]
    )
    dependency_decisions = cast(dict[str, object], dependency_answers["decisions"])
    _check(
        dependency_preview.data["frontier"] == ["system_dependencies"]
        and "embedding_model" not in dependency_decisions
        and "inference_model" not in dependency_decisions
        and _no_future_decision_requests(fake),
        "dependency preview defers future config selections without discovery",
    )
    manager.create(
        config,
        approved_fingerprint=str(dependency_preview.data["approval_fingerprint"]),
    )
    genesis_preview, genesis_result = _apply_current_frontier(manager, config)
    _check(
        genesis_preview.data["frontier"] == ["genesis"]
        and genesis_result.error_kind == "next_stage_preview_required",
        "ordinary manager resume reaches the model frontier",
    )
    persisted_value = load_transaction(paths.transaction_path(config.name))
    _check(persisted_value is not None, "future-carrier transaction is persisted")
    persisted = cast(Transaction, persisted_value)
    persisted_decisions = cast(dict[str, object], persisted.answers["decisions"])
    _check(
        "embedding_model" not in persisted_decisions
        and "inference_model" not in persisted_decisions
        and _no_future_decision_requests(fake),
        "pre-model journal defers supplied model selections without discovery",
    )

    fake.requests.clear()
    model_preview = manager.preview(config)
    model_answers = cast(dict[str, object], model_preview.data["normalized_answers"])
    model_decisions = cast(dict[str, object], model_answers["decisions"])
    model_requests = [
        request
        for request in fake.requests
        if request.public_inputs.get("decision_id") == "embedding_model"
    ]
    _check(
        model_preview.data["frontier"] == ["models"]
        and model_decisions.get("embedding_model") == selected_model
        and model_decisions.get("inference_model") == "inference_model.recommended"
        and not {
            str(item["id"])
            for item in cast(list[dict[str, object]], model_preview.data["decision_prompts"])
            if item.get("id") in {"embedding_model", "inference_model"}
        }
        and {
            request.probe_purpose for request in model_requests
        }
        == {"decision_discovery", "decision_qualification"},
        "deferred config model selections apply and qualify at models without prompting",
    )


def _materialization_scenario(
    root: Path,
    selections: dict[str, str],
) -> None:
    paths = ManagerPaths.resolve(explicit_home=root / "manager-staged", home=root)
    target = root / "Solets" / "staged"
    config = CreateConfig(
        name="staged",
        target=target.resolve(),
        autostart=True,
        decisions={"inference_implementation": "lm_studio"},
        decision_sources={"inference_implementation": "config"},
    )
    seed_lock = root / "staged.seed.lock.json"
    seed_lock.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repository": "https://github.com/solet-public/macos-bizops.git",
                "release_tag": "release-2026-08-20",
                "commit": "a" * 40,
                "tree_hash": "b" * 40,
                "archive_sha256": "c" * 64,
                "profile": "macos-bizops",
            }
        ),
        encoding="utf-8",
    )

    create_execution_module.materialize_locked_seed = _materialize_fixture
    _set_invoke_adapter(FakeAdapter())
    manager = CreateManager(
        paths=paths,
        contract_directory=_CONTRACTS,
        seed_lock_path=seed_lock,
    )
    acquisition = manager.preview(config)
    materialized = manager.create(
        config,
        approved_fingerprint=str(acquisition.data["approval_fingerprint"]),
    )
    _dependencies, _genesis, discovered = _advance_to_model_review(
        manager,
        config,
        decision_selections=selections,
    )
    selected_preview = manager.preview(config, decision_selections=selections)
    _models, _coding_agents, result = _finish_from_model_review(
        manager,
        config,
        selections,
    )
    _check(
        materialized.error_kind == "probe_drift"
        and discovered.status == "preview_ready"
        and selected_preview.status == "preview_ready"
        and result.status == "verified",
        "materialize then pre-activate, requalify, and finish with bound answers",
    )


def run_scenarios() -> None:
    original = decision_discovery_module.invoke_adapter
    original_plan_builder = preview_engine_module.build_setup_plan
    original_lifecycle = lifecycle_module.invoke_adapter
    original_materialize = create_execution_module.materialize_locked_seed
    original_write = operation_executor_module.write_transaction
    try:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            run_barrier_scenario(root)
            _static_current_frontier_barrier_scenario(root)
            context = _verified_scenario(root, original_plan_builder)
            _lifecycle_and_contract_scenario(context)
            _decision_failure_scenarios(root, context.selections)
            _stage_boundary_scenarios(root)
            _corrupt_state_scenario(root)
            _applied_crash_scenario(root, original_write)
            _future_model_carrier_scenario(root)
            run_projection_scenarios(root)
            _materialization_scenario(root, context.selections)
    finally:
        _set_invoke_adapter(original)
        _set_plan_builder(original_plan_builder)
        create_execution_module.materialize_locked_seed = original_materialize
        _set_write_transaction(original_write)
        lifecycle_module.invoke_adapter = original_lifecycle
