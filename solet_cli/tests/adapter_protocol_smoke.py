"""Behavioral smoke for adapter success, redaction, malformed output, exit, and timeout."""

from __future__ import annotations

import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from solet_manager.adapters import (  # noqa: E402
    AdapterRegistry,
    OperationRequest,
    OperationResult,
    invoke_adapter,
)
from solet_manager.create import _normalize_apply_result  # noqa: E402
from solet_manager.errors import AdapterProtocolError  # noqa: E402
from solet_manager.models import CheckpointStatus  # noqa: E402

_CHECKS = 0
_SCRIPT = r"""
import json
import sys
import time

request = json.loads(sys.stdin.read())
mode = request["public_inputs"].get("mode")
if mode == "exit":
    raise SystemExit(7)
if mode == "timeout":
    time.sleep(2)
if mode == "malformed":
    print("{}")
    raise SystemExit(0)
request_id = "wrong" if mode == "wrong_id" else request["request_id"]
stdout = "password=hunter2" if mode == "secret" else "ok"
if mode == "non_string_stream":
    stdout = 42
action_id = "Invalid ID" if mode == "invalid_action_id" else "postgres.start_service"
planned_actions = [] if request["phase"] == "apply" or request["probe_purpose"] in {"post_apply", "completion", "decision_discovery", "decision_qualification", "stage_entry", "stage_exit"} else [{
    "id": action_id,
    "title": "Start PostgreSQL service",
    "mutation_kind": "service_start",
    "target": request["public_inputs"].get("fixture_path", "homebrew:postgresql"),
    "requires_confirmation": True,
    "condition_or_evidence_ref": "postgres_service_not_running",
}]
evidence = []
discovered_candidates = []
if request["probe_purpose"] == "decision_discovery":
    discovered_candidates = [
        {
            "decision_id": request["public_inputs"]["decision_id"],
            "value": "alternate",
            "label": "Alternate",
            "recommendation_rank": 0 if mode == "duplicate_candidate_rank" else 1,
            "metadata": {"provider": "fixture"},
        },
        {
            "decision_id": request["public_inputs"]["decision_id"],
            "value": "recommended",
            "label": "Recommended",
            "recommendation_rank": "zero" if mode == "bad_candidate_rank" else 0,
            "metadata": {"provider": "fixture"},
        },
    ]
if mode in {"unknown_evidence", "secret_evidence"}:
    evidence = [{
        "id": "probe.result",
        "kind": "probe",
        "status": "observed",
        "summary": "token=forbidden" if mode == "secret_evidence" else "public",
        "observed": True,
        "expected": True,
        "source": "fixture",
        "digest": "none",
        "captured_at": "2026-08-21T03:30:00Z",
        "sensitivity": "public",
    }]
    if mode == "unknown_evidence":
        evidence[0]["unknown"] = True
if mode == "home_paths":
    evidence = [{
        "id": "probe.target_path",
        "kind": "path",
        "status": "observed",
        "summary": "Target-local launcher path is public transaction evidence",
        "observed": request["public_inputs"]["fixture_path"],
        "expected": request["public_inputs"]["fixture_path"],
        "source": request["public_inputs"]["fixture_path"],
        "digest": "none",
        "captured_at": "2026-08-21T03:30:00Z",
        "sensitivity": "public",
    }]
checkpoint_status = "applied" if request["phase"] == "apply" and mode != "apply_verified" else "verified"
print(json.dumps({
    "protocol_version": 1,
    "kind": "operation_result",
    "request_id": request_id,
    "operation_id": request["operation_id"],
    "phase": request["phase"],
    "probe_purpose": request["probe_purpose"],
    "checkpoint_status": checkpoint_status,
    "error_kind": None,
    "retry_safe": True,
    "exit_code": 0,
    "timed_out": False,
    "duration_ms": 1,
    "stdout": stdout,
    "stderr": "",
    "planned_actions": planned_actions,
    "discovered_candidates": discovered_candidates,
    "evidence": evidence,
    "repair": "password=forbidden" if mode == "secret_repair" else None,
}))
"""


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


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        target = Path(raw)
        (target / "bootstrap.py").write_text(_SCRIPT, encoding="utf-8")
        registry = AdapterRegistry(target=target, base_python=Path(sys.executable))
        base = OperationRequest(
            request_id="8f2f3ed3-03fc-4f58-915e-eb400a172a67",
            operation_id="fixture",
            operation_ref="setup::fixture",
            phase="probe",
            probe_purpose="preview",
            attempt=1,
            name="bizops",
            target=str(target),
            flow_id="macos.repository_setup",
            flow_source_revision="a" * 40,
            answers_fingerprint="sha256:" + "1" * 64,
            approval_fingerprint=None,
            dry_run=True,
            timeout_seconds=5,
            public_inputs={"mode": "valid"},
        )
        valid = invoke_adapter(registry, runner="bootstrap", request=base)
        _check(valid.checkpoint_status is CheckpointStatus.VERIFIED, "valid adapter verified")
        _check(valid.stdout == "ok", "valid adapter stdout")
        _check(valid.probe_purpose == "preview", "probe purpose echoed")
        _check(valid.planned_actions[0].id == "postgres.start_service", "planned action parsed")
        stage_request = replace(
            base,
            operation_id="homebrew_available",
            operation_ref="setup::homebrew.available",
            probe_purpose="stage_entry",
        )
        stage_raw = {
            **valid.to_dict(),
            "request_id": stage_request.request_id,
            "operation_id": stage_request.operation_id,
            "probe_purpose": "stage_entry",
            "planned_actions": [],
            "discovered_candidates": [],
        }
        stage_result = OperationResult.from_dict(stage_raw, stage_request)
        _check(
            stage_result.checkpoint_status is CheckpointStatus.VERIFIED,
            "empty stage-boundary result passes runtime validation",
        )
        _raises(
            AdapterProtocolError,
            lambda: OperationResult.from_dict(
                {**stage_raw, "planned_actions": [valid.planned_actions[0].to_dict()]},
                stage_request,
            ),
            "stage-boundary planned actions fail runtime validation",
        )
        candidate = {
            "decision_id": "embedding_model",
            "value": "fixture",
            "label": "Fixture",
            "recommendation_rank": 0,
            "metadata": {"provider": "fixture"},
        }
        _raises(
            AdapterProtocolError,
            lambda: OperationResult.from_dict(
                {**stage_raw, "discovered_candidates": [candidate]},
                stage_request,
            ),
            "stage-boundary candidates fail runtime validation",
        )
        home_path = str(Path.home() / "Solets" / "bizops" / "client" / "bin" / "bizops")
        home_paths = invoke_adapter(
            registry,
            runner="bootstrap",
            request=replace(
                base,
                public_inputs={"mode": "home_paths", "fixture_path": home_path},
            ),
        )
        _check(
            home_paths.planned_actions[0].target == home_path and home_paths.evidence[0]["observed"] == home_path,
            "approved target-local home paths remain available to adapters and evidence",
        )
        apply_request = replace(
            base,
            phase="apply",
            probe_purpose=None,
            approval_fingerprint="sha256:" + "2" * 64,
            dry_run=False,
        )
        applied = invoke_adapter(registry, runner="bootstrap", request=apply_request)
        _check(
            applied.checkpoint_status is CheckpointStatus.APPLIED,
            "apply reports applied without owning verification",
        )
        apply_exit = _normalize_apply_result(
            invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(apply_request, public_inputs={"mode": "exit"}),
            )
        )
        apply_timeout = _normalize_apply_result(
            invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(
                    apply_request,
                    timeout_seconds=1,
                    public_inputs={"mode": "timeout"},
                ),
            )
        )
        apply_missing = _normalize_apply_result(
            invoke_adapter(registry, runner="unknown", request=apply_request)
        )
        _check(
            apply_exit.error_kind == "adapter_exit_error"
            and apply_timeout.error_kind == "adapter_timeout"
            and apply_missing.error_kind == "adapter_missing",
            "apply transport exit, timeout, and missing errors remain stable",
        )
        _raises(
            AdapterProtocolError,
            lambda: invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(apply_request, public_inputs={"mode": "apply_verified"}),
            ),
            "apply result claiming verified is refused",
        )
        secret = invoke_adapter(
            registry,
            runner="bootstrap",
            request=replace(base, public_inputs={"mode": "secret"}),
        )
        _check("hunter2" not in secret.stdout and "[REDACTED]" in secret.stdout, "output redacted")
        _raises(
            AdapterProtocolError,
            lambda: invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(base, public_inputs={"mode": "malformed"}),
            ),
            "malformed result refused",
        )
        _raises(
            AdapterProtocolError,
            lambda: invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(base, public_inputs={"mode": "wrong_id"}),
            ),
            "echo mismatch refused",
        )
        exited = invoke_adapter(
            registry,
            runner="bootstrap",
            request=replace(base, public_inputs={"mode": "exit"}),
        )
        _check(
            exited.error_kind == "adapter_exit_error" and exited.exit_code == 7,
            "exit failure stable",
        )
        timed_out = invoke_adapter(
            registry,
            runner="bootstrap",
            request=replace(base, timeout_seconds=1, public_inputs={"mode": "timeout"}),
        )
        _check(timed_out.timed_out and timed_out.error_kind == "adapter_timeout", "timeout stable")
        missing = invoke_adapter(registry, runner="unknown", request=base)
        _check(missing.checkpoint_status is CheckpointStatus.BLOCKED, "unknown runner blocked")
        discovery = invoke_adapter(
            registry,
            runner="bootstrap",
            request=replace(
                base,
                operation_id="decision.embedding_model.discover",
                probe_purpose="decision_discovery",
                public_inputs={"mode": "valid", "decision_id": "embedding_model"},
            ),
        )
        _check(
            [candidate.value for candidate in discovery.discovered_candidates] == ["recommended", "alternate"],
            "candidates canonicalize recommended rank first",
        )
        _raises(
            AdapterProtocolError,
            lambda: invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(
                    base,
                    operation_id="decision.embedding_model.discover",
                    probe_purpose="decision_discovery",
                    public_inputs={
                        "mode": "bad_candidate_rank",
                        "decision_id": "embedding_model",
                    },
                ),
            ),
            "invalid candidate recommendation rank refused",
        )
        _raises(
            AdapterProtocolError,
            lambda: invoke_adapter(
                registry,
                runner="bootstrap",
                request=replace(
                    base,
                    operation_id="decision.embedding_model.discover",
                    probe_purpose="decision_discovery",
                    public_inputs={
                        "mode": "duplicate_candidate_rank",
                        "decision_id": "embedding_model",
                    },
                ),
            ),
            "duplicate candidate recommendation ranks refused",
        )
        for mode, label in (
            ("invalid_action_id", "invalid planned-action id refused"),
            ("unknown_evidence", "unknown evidence field refused"),
            ("secret_evidence", "secret evidence refused"),
            ("non_string_stream", "non-string stream refused"),
            ("secret_repair", "secret repair refused"),
        ):
            _raises(
                AdapterProtocolError,
                lambda mode=mode: invoke_adapter(
                    registry,
                    runner="bootstrap",
                    request=replace(base, public_inputs={"mode": mode}),
                ),
                label,
            )

    print(f"adapter_protocol_smoke OK: {_CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
