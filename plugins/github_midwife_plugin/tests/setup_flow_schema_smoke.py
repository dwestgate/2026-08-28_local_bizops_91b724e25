"""Validate the decision-oriented setup-flow contract and macOS reference.

This smoke is intentionally more than a JSON parse check.  It proves that the
reference flow validates against the shipped Draft-07 schema, all typed
cross-references resolve, secret inputs cannot carry defaults, dynamic model
selection stays explicit, plugin authentication modes retain the reviewed
shape, and health alone cannot be reported as setup completion.

Run directly::

    .venv/bin/python3 plugins/github_midwife_plugin/tests/setup_flow_schema_smoke.py
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator

_KB_ROOT = Path(__file__).resolve().parents[1] / "knowledge_base"
_SCHEMA_PATH = _KB_ROOT / "setup_flow.schema.json"
_FLOW_PATH = _KB_ROOT / "macos_setup_flow.json"

_SINGULAR_REF_REGISTRIES = {
    "component_ref": "components",
    "dependency_ref": "dependencies",
    "plugin_ref": "plugins",
    "input_ref": "inputs",
    "repository_ref_input": "inputs",
    "journal_location_ref": "inputs",
    "auth_flow_ref": "auth_flows",
    "consent_ref": "consents",
    "permission_ref": "permissions",
    "decision_ref": "decisions",
    "alternatives_decision_ref": "decisions",
    "resolution_stage_ref": "stages",
    "discovery_probe_ref": "probes",
    "validation_probe_ref": "probes",
    "grant_operation_ref": "operations",
    "rollback_operation_ref": "operations",
    "reminder_operation_ref": "operations",
    "remediation_operation_ref": "operations",
}
_PLURAL_REF_REGISTRIES = {
    "component_refs": "components",
    "dependency_refs": "dependencies",
    "plugin_refs": "plugins",
    "input_refs": "inputs",
    "secret_input_refs": "inputs",
    "public_input_refs": "inputs",
    "auth_flow_refs": "auth_flows",
    "consent_refs": "consents",
    "permission_refs": "permissions",
    "decision_refs": "decisions",
    "followup_decision_refs": "decisions",
    "operation_refs": "operations",
    "install_operation_refs": "operations",
    "configure_operation_refs": "operations",
    "setup_operation_refs": "operations",
    "start_operation_refs": "operations",
    "remediation_operation_refs": "operations",
    "probe_refs": "probes",
    "entry_probe_refs": "probes",
    "exit_probe_refs": "probes",
    "verification_probe_refs": "probes",
    "precondition_probe_refs": "probes",
    "postcondition_probe_refs": "probes",
    "qualification_probe_refs": "probes",
    "required_probe_refs": "probes",
    "stage_refs": "stages",
    "depends_on_stage_refs": "stages",
}

_CHECKS_RUN: list[str] = []


class SmokeFailureError(AssertionError):
    """Raised on the first failed setup-contract check."""


def _check(label: str, condition: bool, detail: str) -> None:
    _CHECKS_RUN.append(label)
    if not condition:
        raise SmokeFailureError(f"{label}: {detail}")


def _load_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SmokeFailureError(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise SmokeFailureError(f"{path.name} did not parse to an object")
    return raw


def _walk(value: object, path: tuple[str | int, ...] = ()) -> Iterator[tuple[tuple[str | int, ...], object]]:
    yield path, value
    if isinstance(value, Mapping):
        for key, child in value.items():
            yield from _walk(child, (*path, str(key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, (*path, index))


def _format_path(path: tuple[str | int, ...]) -> str:
    return "/".join(str(part) for part in path)


def _check_schema_validation(schema: dict[str, Any], flow: dict[str, Any]) -> Draft7Validator:
    Draft7Validator.check_schema(schema)
    validator = Draft7Validator(schema)
    errors = sorted(validator.iter_errors(flow), key=lambda error: list(error.absolute_path))
    rendered = [f"{_format_path(tuple(error.absolute_path))}: {error.message}" for error in errors]
    _check("macOS reference validates against Draft-07 schema", not errors, "; ".join(rendered[:10]))
    return validator


def _iter_refs(flow: dict[str, Any]) -> Iterator[tuple[str, str, str]]:
    """Yield ``(registry, reference, path)`` for every typed cross-reference.

    The leaf ``operation_ref`` inside an operation and ``probe_ref`` inside a
    probe are trusted resolver keys, not registry references.  Every other
    typed reference is checked against its registry here.
    """

    for path, value in _walk(flow):
        if not path or not isinstance(path[-1], str):
            continue
        key = path[-1]
        parent_registry = path[0] if path else ""
        if key == "operation_ref" and parent_registry == "operations":
            continue
        if key == "probe_ref" and parent_registry == "probes":
            continue
        yield from _refs_for_value(key, value, path)


def _refs_for_value(
    key: str,
    value: object,
    path: tuple[str | int, ...],
) -> Iterator[tuple[str, str, str]]:
    singular_registry = _SINGULAR_REF_REGISTRIES.get(key)
    if singular_registry is not None and isinstance(value, str):
        yield singular_registry, value, _format_path(path)
        return
    plural_registry = _PLURAL_REF_REGISTRIES.get(key)
    if plural_registry is None or not isinstance(value, list):
        return
    for index, reference in enumerate(value):
        if isinstance(reference, str):
            yield plural_registry, reference, f"{_format_path(path)}/{index}"


def _check_cross_references(flow: dict[str, Any]) -> None:
    missing: list[str] = []
    checked = 0
    for registry_name, reference, path in _iter_refs(flow):
        checked += 1
        registry = flow.get(registry_name)
        if not isinstance(registry, dict) or reference not in registry:
            missing.append(f"{path} -> {registry_name}/{reference}")
    _check(
        "all typed setup-flow references resolve",
        not missing,
        f"{len(missing)} missing of {checked}: {missing[:20]}",
    )

    wizard_missing: list[str] = []
    for page in flow["wizard"]["pages"]:
        for item in page["item_refs"]:
            if item["kind"] == "summary":
                continue
            registry_name = {
                "decision": "decisions",
                "input": "inputs",
                "consent": "consents",
                "permission": "permissions",
                "plugin": "plugins",
            }[item["kind"]]
            if item["ref"] not in flow[registry_name]:
                wizard_missing.append(f"{page['id']}:{item['kind']}:{item['ref']}")
    _check("all wizard item references resolve", not wizard_missing, str(wizard_missing))


def _check_decision_options(flow: dict[str, Any]) -> None:
    for decision_id, decision in flow["decisions"].items():
        source = decision["option_source"]
        static_options = source.get("options", {})
        for recommended in decision.get("recommended_option_refs", []):
            _check(
                f"decision recommendation resolves [{decision_id}/{recommended}]",
                recommended in static_options,
                f"available options: {sorted(static_options)}",
            )

    embedding_source = flow["decisions"]["embedding_model"]["option_source"]
    inference_source = flow["decisions"]["inference_model"]["option_source"]
    _check(
        "embedding model is dynamically discovered",
        embedding_source["mode"] == "discovered",
        str(embedding_source),
    )
    _check(
        "inference model is dynamically discovered",
        inference_source["mode"] == "discovered",
        str(inference_source),
    )
    _check(
        "embedding candidates require qualification",
        "embedding_model_qualification" in embedding_source["candidate_contract"]["qualification_probe_refs"],
        str(embedding_source["candidate_contract"]),
    )
    _check(
        "inference candidates require structured-action qualification",
        "structured_action_qualification" in inference_source["candidate_contract"]["qualification_probe_refs"],
        str(inference_source["candidate_contract"]),
    )

    embedding_options = flow["decisions"]["embeddings_implementation"]["option_source"]["options"]
    lm_plugins = set(embedding_options["lm_studio"]["activates"]["plugin_refs"])
    alternative_plugins = set(embedding_options["ollama_plugin"]["activates"]["plugin_refs"])
    _check(
        "implementation alternatives may activate different plugins",
        lm_plugins.isdisjoint(alternative_plugins),
        f"LM Studio={lm_plugins}, alternative={alternative_plugins}",
    )


def _check_secret_contract(validator: Draft7Validator, flow: dict[str, Any]) -> None:
    secret_inputs = {input_id: value for input_id, value in flow["inputs"].items() if value["sensitive"] is True}
    _check("reference flow contains secret inputs", bool(secret_inputs), "none found")
    for input_id, secret in secret_inputs.items():
        handling = secret["secret_handling"]
        _check(f"secret has no default [{input_id}]", "default" not in secret, str(secret))
        _check(
            f"secret remains agent-blind [{input_id}]",
            handling["agent_visibility"] == "blind",
            str(handling),
        )
        _check(
            f"secret stays out of logs and journal [{input_id}]",
            {"no_logs", "no_journal"} <= set(handling["protections"]),
            str(handling["protections"]),
        )

    invalid = copy.deepcopy(flow)
    invalid["inputs"]["jira_api_token"]["default"] = "must-never-be-schema-valid"
    errors = list(validator.iter_errors(invalid))
    _check(
        "schema rejects a literal default on a secret input",
        bool(errors),
        "invalid secret-bearing contract unexpectedly validated",
    )


def _check_lifecycle_contract(validator: Draft7Validator, flow: dict[str, Any]) -> None:
    start = flow["executor_contracts"]["start_command"]
    readiness = start["startup_readiness"]
    _check(
        "start declares canonical identity postconditions",
        start["operation_ref"] == "lifecycle::start" and start["postcondition_probe_refs"] == ["router_ready", "peer_identity_valid"],
        str(start),
    )
    _check(
        "start readiness authority covers exact target-local health",
        readiness
        == {
            "contract_version": 1,
            "budget_source": "executor_contracts.start_command.timeout_seconds",
            "budget_unit": "seconds",
            "semantic_scope": (
                "target_start_through_target_cli_health_status_healthy"
            ),
            "release_signal": "target_cli_health_top_level_status_healthy",
            "consumer_probe_purposes": ["stage_exit", "completion"],
            "consumer_probe_refs": ["embedding_request_succeeds"],
            "downstream_reservations": {
                "governed_process_call_seconds": 5
            },
        },
        str(readiness),
    )
    unknown = copy.deepcopy(flow)
    unknown["executor_contracts"]["start_command"]["command"] = "launchctl kickstart"
    _check(
        "lifecycle start declaration is closed",
        bool(list(validator.iter_errors(unknown))),
        "unknown start command unexpectedly validated",
    )
    missing_postcondition = copy.deepcopy(flow)
    missing_postcondition["executor_contracts"]["start_command"]["postcondition_probe_refs"] = []
    _check(
        "lifecycle start requires postconditions",
        bool(list(validator.iter_errors(missing_postcondition))),
        "start without identity postconditions unexpectedly validated",
    )
    missing_readiness = copy.deepcopy(flow)
    del missing_readiness["executor_contracts"]["start_command"]["startup_readiness"]
    _check(
        "lifecycle start requires readiness authority",
        bool(list(validator.iter_errors(missing_readiness))),
        "start without readiness authority unexpectedly validated",
    )
    ambiguous_unit = copy.deepcopy(flow)
    ambiguous_unit["executor_contracts"]["start_command"]["startup_readiness"][
        "budget_unit"
    ] = "milliseconds"
    _check(
        "readiness budget unit is unambiguous",
        bool(list(validator.iter_errors(ambiguous_unit))),
        "ambiguous readiness unit unexpectedly validated",
    )
    negative_reserve = copy.deepcopy(flow)
    negative_reserve["executor_contracts"]["start_command"]["startup_readiness"][
        "downstream_reservations"
    ]["governed_process_call_seconds"] = -1
    _check(
        "readiness downstream reservation is positive",
        bool(list(validator.iter_errors(negative_reserve))),
        "negative readiness reservation unexpectedly validated",
    )


def _check_auth_inventory(flow: dict[str, Any]) -> None:
    expected_modes = {
        "google_workspace_oauth": "oauth_browser",
        "jira_api_token": "api_token",
        "marketo_client_credentials": "oauth_client_credentials",
        "salesforce_cli_login": "cli_session",
        "schwab_oauth": "oauth_browser",
        "snowflake_rsa": "rsa_key_pair",
        "zuora_client_credentials": "oauth_client_credentials",
        "external_postgres_credentials": "database_credentials",
    }
    actual = {auth_id: flow["auth_flows"][auth_id]["mode"] for auth_id in expected_modes}
    _check("reviewed connector auth modes are pinned", actual == expected_modes, str(actual))

    jira = flow["plugins"]["jira_plugin"]
    snowflake = flow["plugins"]["snowflake_plugin"]
    _check(
        "Jira destructive capability is explicit",
        jira["access_posture"]["destructive_actions"] is True and "jira_destructive_access_consent" in jira["consent_refs"],
        str(jira["access_posture"]),
    )
    _check(
        "Snowflake role is the declared RBAC boundary",
        "role" in snowflake["access_posture"]["rbac_boundary"].lower(),
        snowflake["access_posture"]["rbac_boundary"],
    )
    external_postgres = flow["plugins"]["external_postgres_plugin"]
    _check(
        "external PostgreSQL supports zero or more on-demand connections",
        external_postgres["cardinality"] == "zero_or_more" and external_postgres["configuration_timing"] == "on_demand",
        str(external_postgres),
    )


def _check_execution_safety(flow: dict[str, Any]) -> None:
    for operation_id, operation in flow["operations"].items():
        _check(
            f"operation uses a trusted resolver key [{operation_id}]",
            "::" in operation["operation_ref"] and "\n" not in operation["operation_ref"],
            operation["operation_ref"],
        )
        if operation["risk"] in {"high", "destructive"}:
            _check(
                f"high-risk operation requires confirmation [{operation_id}]",
                operation["requires_confirmation"] is True,
                str(operation),
            )
    raw_command_fields = [_format_path(path) for path, _ in _walk(flow) if path and path[-1] in {"command", "shell"}]
    _check(
        "flow contains no arbitrary command or shell fields",
        not raw_command_fields,
        str(raw_command_fields),
    )
    _check(
        "user remains the sole authorization actor",
        flow["policies"]["authorization_actor"] == "user" and flow["policies"]["model_role"]["may_authorize"] is False,
        str(flow["policies"]),
    )
    _check(
        "local coding-agent history is preserved",
        flow["policies"]["history_policy"]["local_session_artifacts"] == "preserve",
        str(flow["policies"]["history_policy"]),
    )
    _check(
        "setup completion cannot be health-only",
        flow["completion"]["allow_health_only"] is False,
        str(flow["completion"]),
    )
    _check(
        "resume begins at the first unverified checkpoint",
        flow["state_policy"]["resume_mode"] == "from_first_unverified_checkpoint",
        str(flow["state_policy"]),
    )


def _check_stage_frontier_contract(flow: dict[str, Any]) -> None:
    resolution_stages = {
        decision_id: definition["resolution_stage_ref"]
        for decision_id, definition in flow["decisions"].items()
    }
    _check(
        "model choices resolve only at models",
        resolution_stages["embedding_model"] == "models"
        and resolution_stages["inference_model"] == "models",
        str(resolution_stages),
    )
    _check(
        "non-model choices resolve at decision review",
        all(
            stage_id == "decision_review"
            for decision_id, stage_id in resolution_stages.items()
            if decision_id not in {"embedding_model", "inference_model"}
        ),
        str(resolution_stages),
    )
    _check(
        "pre-venv checkout and manager decision runners are pinned",
        flow["probes"]["git_checkout_valid"]["runner"] == "bootstrap"
        and flow["probes"]["decisions_resolved"]["runner"] == "manager",
        str(
            {
                "git_checkout_valid": flow["probes"]["git_checkout_valid"],
                "decisions_resolved": flow["probes"]["decisions_resolved"],
            }
        ),
    )
    _check(
        "decision checkpoint is reused at the exact stage boundaries",
        flow["stages"]["decision_review"]["exit_probe_refs"]
        == ["decisions_resolved"]
        and flow["stages"]["models"]["entry_probe_refs"]
        == ["decisions_resolved"],
        str(
            {
                "decision_review": flow["stages"]["decision_review"],
                "models": flow["stages"]["models"],
            }
        ),
    )
    _check(
        "raw model qualification stays at hydration frontier",
        flow["probes"]["structured_action_qualification"]["runner"]
        == "hydration"
        and flow["probes"]["representative_inference_probe"]["runner"]
        == "hydration",
        "model qualification probes must not require platform readiness",
    )
    _check(
        "configured embedding request uses the bound service interface",
        flow["probes"]["embedding_request_succeeds"]["probe_ref"]
        == "service_interface::embedding_service.get_embedding_dimension",
        str(flow["probes"]["embedding_request_succeeds"]),
    )


def main() -> int:
    try:
        schema = _load_json(_SCHEMA_PATH)
        flow = _load_json(_FLOW_PATH)
        validator = _check_schema_validation(schema, flow)
        _check_cross_references(flow)
        _check_decision_options(flow)
        _check_secret_contract(validator, flow)
        _check_lifecycle_contract(validator, flow)
        _check_auth_inventory(flow)
        _check_execution_safety(flow)
        _check_stage_frontier_contract(flow)
    except SmokeFailureError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        print(f"  ({len(_CHECKS_RUN)} checks attempted before failure)", file=sys.stderr)
        return 1

    print(f"setup_flow_schema_smoke OK: {len(_CHECKS_RUN)} checks passed ({len(flow['decisions'])} decisions, {len(flow['plugins'])} plugins, {len(flow['auth_flows'])} auth flows, {len(flow['probes'])} probes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
