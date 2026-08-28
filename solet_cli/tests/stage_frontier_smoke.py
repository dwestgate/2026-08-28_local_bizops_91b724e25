"""Red-first discriminators for stage probes and executable frontiers."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from solet_manager.contracts import (  # noqa: E402
    ContractBundle,
    active_decision_ids,
    validate_normalized_answers,
)
from solet_manager.errors import ContractError, StateError  # noqa: E402
from solet_manager.flow import (  # noqa: E402
    current_frontier_stage_ids,
    initial_stage_probe_statuses,
    validate_stage_probe_keys,
    validate_stage_probe_state,
)
from solet_manager.models import CheckpointStatus  # noqa: E402
from solet_manager.release_lock import SeedLock  # noqa: E402
from solet_manager.transaction import Transaction  # noqa: E402

_CHECKS = 0
_CONTRACTS = (
    Path(__file__).resolve().parents[2]
    / "plugins"
    / "github_midwife_plugin"
    / "knowledge_base"
)


def _check(condition: object, label: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not condition:
        raise AssertionError(label)


def _raises(error: type[BaseException], callback: object, label: str) -> None:
    try:
        callback()  # type: ignore[operator]
    except error:
        _check(True, label)
    else:
        _check(False, label)


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError(f"{label} must be an object")
    return cast(dict[str, object], value)


def _flow_at(flow: dict[str, object], *keys: str) -> dict[str, object]:
    current = flow
    for key in keys:
        current = _mapping(current.get(key), ".".join(keys))
    return current


def _contract_error(
    root: Path,
    name: str,
    mutation: Callable[[dict[str, object]], None],
) -> ContractError:
    directory = root / name
    shutil.copytree(_CONTRACTS, directory)
    flow_path = directory / "macos_setup_flow.json"
    flow = _mapping(json.loads(flow_path.read_text(encoding="utf-8")), name)
    mutation(flow)
    flow_path.write_text(json.dumps(flow, indent=2), encoding="utf-8")
    try:
        ContractBundle.load(source_revision="a" * 40, directory=directory)
    except ContractError as exc:
        return exc
    raise AssertionError(f"{name} mutation must fail contract loading")


def _unknown_resolution_stage(flow: dict[str, object]) -> None:
    _flow_at(flow, "decisions", "embedding_model")["resolution_stage_ref"] = (
        "unknown_stage"
    )


def _missing_resolution_stage(flow: dict[str, object]) -> None:
    del _flow_at(flow, "decisions", "embedding_model")["resolution_stage_ref"]


def _strand_inference_model(flow: dict[str, object]) -> None:
    option_paths = (
        ("decisions", "setup_profile", "option_source", "options", "macos-bizops"),
        ("decisions", "setup_profile", "option_source", "options", "custom"),
        (
            "decisions",
            "inference_implementation",
            "option_source",
            "options",
            "lm_studio",
        ),
        (
            "decisions",
            "inference_implementation",
            "option_source",
            "options",
            "alternative_plugin",
        ),
    )
    for path in option_paths:
        option = _flow_at(flow, *path)
        refs = option.get("followup_decision_refs")
        if not isinstance(refs, list):
            raise AssertionError(f"{'.'.join(path)} follow-ups must be an array")
        option["followup_decision_refs"] = [
            item for item in refs if item != "inference_model"
        ]


def _late_required_when(flow: dict[str, object]) -> None:
    _flow_at(flow, "decisions", "coding_agents")["required_when"] = {
        "decision_ref": "embedding_model",
        "operator": "equals",
        "value": "embedding_model.recommended",
    }


def _undeclared_qualification_probe(flow: dict[str, object]) -> None:
    candidate = _flow_at(
        flow,
        "decisions",
        "embedding_model",
        "option_source",
        "candidate_contract",
    )
    refs = candidate.get("qualification_probe_refs")
    if not isinstance(refs, list):
        raise AssertionError("embedding_model qualification refs must be an array")
    candidate["qualification_probe_refs"] = [
        *refs,
        "undeclared_qualification_probe",
    ]


def _seed() -> SeedLock:
    return SeedLock(
        "https://github.com/solet-public/macos-bizops.git",
        "release-1",
        "a" * 40,
        "b" * 40,
        "c" * 64,
        "macos-bizops",
    )


def _answers(target: Path) -> dict[str, object]:
    return {
        "schema_version": 1,
        "flow_id": "macos.repository_setup",
        "flow_source_revision": "a" * 40,
        "name": "bizops",
        "target": str(target),
        "public_inputs": {},
        "decisions": {
            "setup_profile": "macos-bizops",
            "autostart": "enabled",
            "embeddings_implementation": "lm_studio",
            "embedding_model": "fixture-embedding",
            "inference_implementation": "none",
            "coding_agents": ["codex", "claude_code"],
            "execution_topology": "fleet",
            "connector_configuration_timing": "first_use",
        },
        "consents": {},
        "resolution_evidence": [],
    }


def main() -> int:
    bundle = ContractBundle.load(source_revision="a" * 40, directory=_CONTRACTS)
    free_active = active_decision_ids(
        bundle,
        {"setup_profile": "free", "autostart": "enabled"},
    )
    bizops_active = active_decision_ids(
        bundle,
        {"setup_profile": "macos-bizops", "autostart": "enabled"},
    )
    _check(
        free_active
        == {
            "setup_profile",
            "embeddings_implementation",
            "embedding_model",
            "coding_agents",
            "session_sources",
        },
        "free activation is exactly the selected profile follow-up closure",
    )
    _check(
        bizops_active
        == {
            "setup_profile",
            "embeddings_implementation",
            "embedding_model",
            "inference_implementation",
            "inference_model",
            "coding_agents",
            "execution_topology",
            "connector_configuration_timing",
            "session_sources",
        },
        "macos-bizops activation is exactly the selected profile follow-up closure",
    )
    _check(
        "autostart" not in free_active and "autostart" not in bizops_active,
        "dedicated autostart carrier is recordable without global activation",
    )
    _check(bundle.probes["git_checkout_valid"]["runner"] == "bootstrap", "checkout probe is pre-venv")
    _check(
        bundle.stages["decision_review"]["exit_probe_refs"] == ["decisions_resolved"],
        "decision review uses manager probe",
    )
    _check(bundle.probes["decisions_resolved"]["runner"] == "manager", "manager probe declared")

    with tempfile.TemporaryDirectory() as contract_raw:
        contract_root = Path(contract_raw)
        bad_callable = contract_root / "bad-callable"
        shutil.copytree(_CONTRACTS, bad_callable)
        callable_flow_path = bad_callable / "macos_setup_flow.json"
        callable_flow = json.loads(callable_flow_path.read_text(encoding="utf-8"))
        callable_flow["probes"]["git_checkout_valid"]["probe_ref"] = (
            "Setup::git/verify"
        )
        callable_flow_path.write_text(
            json.dumps(callable_flow, indent=2), encoding="utf-8"
        )
        _raises(
            ContractError,
            lambda: ContractBundle.load(
                source_revision="a" * 40, directory=bad_callable
            ),
            "bundle load rejects broad-schema callable refused by transport grammar",
        )

        bad_runner = contract_root / "bad-runner"
        shutil.copytree(_CONTRACTS, bad_runner)
        runner_flow_path = bad_runner / "macos_setup_flow.json"
        runner_flow = json.loads(runner_flow_path.read_text(encoding="utf-8"))
        runner_flow["probes"]["git_checkout_valid"]["runner"] = "operator"
        runner_flow_path.write_text(json.dumps(runner_flow, indent=2), encoding="utf-8")
        _raises(
            ContractError,
            lambda: ContractBundle.load(
                source_revision="a" * 40, directory=bad_runner
            ),
            "bundle load rejects boundary probe without a reviewed runner path",
        )

        unknown_stage_error = _contract_error(
            contract_root,
            "unknown-resolution-stage",
            _unknown_resolution_stage,
        )
        _check(
            "missing or unknown resolution_stage_ref" in str(unknown_stage_error),
            "bundle load rejects an unknown decision resolution stage",
        )
        missing_stage_error = _contract_error(
            contract_root,
            "missing-resolution-stage",
            _missing_resolution_stage,
        )
        _check(
            "missing or unknown resolution_stage_ref" in str(missing_stage_error),
            "bundle load rejects a missing decision resolution stage",
        )
        unreachable_error = _contract_error(
            contract_root,
            "unreachable-inference-model",
            _strand_inference_model,
        )
        _check(
            "unreachable" in str(unreachable_error)
            and "inference_model" in str(unreachable_error),
            "bundle load rejects an inference model stranded by follow-up edits",
        )
        later_condition_error = _contract_error(
            contract_root,
            "later-required-when",
            _late_required_when,
        )
        _check(
            "coding_agents" in str(later_condition_error)
            and "decision_review" in str(later_condition_error)
            and "embedding_model" in str(later_condition_error)
            and "models" in str(later_condition_error),
            "bundle load names both stages for a later required_when decision",
        )
        undeclared_probe_error = _contract_error(
            contract_root,
            "undeclared-qualification-probe",
            _undeclared_qualification_probe,
        )
        _check(
            "undeclared probe" in str(undeclared_probe_error)
            and "undeclared_qualification_probe" in str(undeclared_probe_error),
            "bundle load rejects an undeclared qualification probe",
        )

    with tempfile.TemporaryDirectory() as raw:
        target = Path(raw) / "Solets" / "bizops"
        answers = _answers(target)
        stage_probes = initial_stage_probe_statuses(bundle, answers)
        transaction = Transaction.create(
            name="bizops",
            target=target,
            input_fingerprint="sha256:" + "1" * 64,
            answers=answers,
            seed=_seed(),
            flow_id=bundle.flow_id,
            flow_source_revision=bundle.source_revision,
            flow_contract_digest=bundle.contract_digest,
            stage_ids=tuple(bundle.stages),
            stage_probe_statuses=stage_probes,
            completion_probe_ids=bundle.completion_probe_ids,
        )
        serialized = transaction.to_dict()
        _check("stage_probe_statuses" in serialized, "journal serializes stage probe statuses")
        _check("stage_probe_attempts" in serialized, "journal serializes stage probe attempts")
        _check(
            set(serialized["stage_probe_statuses"]["preflight"]["exit"])
            == {"git_checkout_valid", "python_version_valid"},
            "preflight has exact declared exit-probe keys",
        )
        _check(
            current_frontier_stage_ids(bundle, transaction, answers) == ("preflight",),
            "only preflight is initially executable",
        )
        first = transaction.with_stage_probe_status(
            "preflight",
            "exit",
            "git_checkout_valid",
            CheckpointStatus.VERIFIED,
            attempt={
                "probe_id": "git_checkout_valid",
                "stage_id": "preflight",
                "boundary": "exit",
                "attempt": 1,
                "request_id": "8f2f3ed3-03fc-4f58-915e-eb400a172a67",
                "checkpoint_status": "verified",
                "error_kind": None,
                "retry_safe": True,
                "evidence": [],
                "repair": None,
                "recorded_at": "2026-08-21T03:30:00Z",
            },
        )
        _check(
            first.stages["preflight"] is CheckpointStatus.PENDING,
            "one verified exit cannot verify a two-exit stage",
        )
        transaction = first.with_stage_probe_status(
            "preflight",
            "exit",
            "python_version_valid",
            CheckpointStatus.VERIFIED,
            attempt={
                "probe_id": "python_version_valid",
                "stage_id": "preflight",
                "boundary": "exit",
                "attempt": 1,
                "request_id": "9f2f3ed3-03fc-4f58-915e-eb400a172a67",
                "checkpoint_status": "verified",
                "error_kind": None,
                "retry_safe": True,
                "evidence": [],
                "repair": None,
                "recorded_at": "2026-08-21T03:31:00Z",
            },
        )
        _check(transaction.stages["preflight"] is CheckpointStatus.VERIFIED, "no-operation stage needs exits")
        _check(
            current_frontier_stage_ids(bundle, transaction, answers) == ("decision_review",),
            "frontier advances only after dependency verification",
        )
        encoded = json.dumps(transaction.to_dict(), sort_keys=True)
        _check("not_yet_executable" not in encoded, "presentation-only state never enters journal")
        canonical = json.dumps(
            transaction.to_dict(), sort_keys=True, separators=(",", ":")
        )
        _check(
            json.dumps(
                Transaction.from_dict(transaction.to_dict()).to_dict(),
                sort_keys=True,
                separators=(",", ":"),
            )
            == canonical,
            "valid stage journal round-trips byte-identically",
        )
        _raises(
            StateError,
            lambda: transaction.with_stage_probe_status(
                "preflight",
                "exit",
                "git_checkout_valid",
                CheckpointStatus.VERIFIED,
                attempt=transaction.stage_probe_attempts[0],
            ),
            "duplicate full stage attempt tuple is rejected",
        )

        missing_key = initial_stage_probe_statuses(bundle, answers)
        del missing_key["preflight"]["exit"]["git_checkout_valid"]
        _raises(
            StateError,
            lambda: validate_stage_probe_keys(bundle, missing_key),
            "missing declared stage probe key is rejected",
        )
        extra_key = initial_stage_probe_statuses(bundle, answers)
        extra_key["preflight"]["exit"]["undeclared"] = CheckpointStatus.PENDING
        _raises(
            StateError,
            lambda: validate_stage_probe_keys(bundle, extra_key),
            "extra stage probe key is rejected",
        )
        inactive_mismatch = Transaction.create(
            name="bizops",
            target=target,
            input_fingerprint="sha256:" + "1" * 64,
            answers=answers,
            seed=_seed(),
            flow_id=bundle.flow_id,
            flow_source_revision=bundle.source_revision,
            flow_contract_digest=bundle.contract_digest,
            stage_ids=tuple(bundle.stages),
            stage_probe_statuses=initial_stage_probe_statuses(bundle, answers),
            completion_probe_ids=bundle.completion_probe_ids,
        ).with_stage_probe_status(
            "preflight",
            "exit",
            "git_checkout_valid",
            CheckpointStatus.NOT_APPLICABLE,
        )
        _raises(
            StateError,
            lambda: validate_stage_probe_state(bundle, inactive_mismatch, answers),
            "not-applicable status with active condition is rejected",
        )
        stale = transaction.to_dict()
        stale["stage_probe_statuses"]["preflight"]["exit"][  # type: ignore[index]
            "git_checkout_valid"
        ] = "pending"
        _raises(
            StateError,
            lambda: Transaction.from_dict(stale),
            "stale stage status disagreeing with latest attempt is rejected",
        )
        invalid_request_id = transaction.to_dict()
        invalid_request_id["stage_probe_attempts"][0][  # type: ignore[index]
            "request_id"
        ] = "not-a-uuid"
        _raises(
            StateError,
            lambda: Transaction.from_dict(invalid_request_id),
            "corrupt stage attempt with non-UUID request id is rejected",
        )
        missing_attempt = transaction.to_dict()
        missing_attempt["stage_probe_attempts"] = [
            attempt
            for attempt in missing_attempt["stage_probe_attempts"]  # type: ignore[union-attr]
            if attempt["probe_id"] != "git_checkout_valid"  # type: ignore[index]
        ]
        _raises(
            StateError,
            lambda: Transaction.from_dict(missing_attempt),
            "verified stage status without an attempt is rejected",
        )

        validate_normalized_answers(bundle, answers)
        free_answers = _answers(target)
        free_answers["decisions"] = {
            "setup_profile": "free",
            "autostart": "enabled",
            "embeddings_implementation": "lm_studio",
            "embedding_model": "fixture-embedding",
            "coding_agents": ["codex", "claude_code"],
            "session_sources": ["codex_local", "claude_local"],
            "execution_topology": "solo",
        }
        _raises(
            ContractError,
            lambda: validate_normalized_answers(bundle, free_answers),
            "inactive carrier is rejected while dedicated autostart is accepted",
        )

    print(f"stage_frontier_smoke OK: {_CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
