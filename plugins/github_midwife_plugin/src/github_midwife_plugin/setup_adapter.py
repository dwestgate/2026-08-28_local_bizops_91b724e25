"""Closed target-local adapter for the executable macOS setup flow."""

from __future__ import annotations

import json
import sys
from typing import TextIO

from .installation_doctor import READINESS_PUBLIC_INPUT_KEYS, probe_handlers
from .setup_adapter_contract import (
    AdapterInputError,
    AdapterRequest,
    JsonObject,
    result,
)
from .setup_adapter_runtime import Runtime, SystemRuntime
from .setup_operations import operation_handlers

_IDENTITY_INPUT_REFS = {
    "genesis::solet.run",
    "hydration::claude.install_plugin",
    "hydration::codex.install_plugin",
}
_ALLOWED_PUBLIC_INPUTS: dict[str, frozenset[str]] = {
    "service_interface::embedding_service.get_embedding_dimension": (
        READINESS_PUBLIC_INPUT_KEYS
    ),
    "genesis::solet.run": frozenset(
        {"solet_name", "clone_directory", "setup_profile"}
    ),
    "hydration::claude.install_plugin": frozenset({"solet_name", "clone_directory"}),
    "hydration::codex.install_plugin": frozenset({"solet_name", "clone_directory"}),
    "setup::models.configure_lm_studio_embeddings": frozenset(
        {"lm_studio_base_url", "model"}
    ),
    "setup::models.configure_lm_studio_inference": frozenset(
        {"lm_studio_base_url", "model"}
    ),
    "setup::models.discover_lm_studio": frozenset(
        {"decision_id", "lm_studio_base_url"}
    ),
    "setup::models.discover_ollama": frozenset({"decision_id"}),
    "setup::models.discover_embeddings": frozenset({"decision_id"}),
    "setup::models.discover_inference": frozenset({"decision_id"}),
    "setup::models.qualify_embedding": frozenset(
        {"decision_id", "candidate_id", "expected_dimension"}
    ),
    "setup::models.qualify_structured_actions": frozenset(
        {"decision_id", "candidate_id"}
    ),
    "setup::models.qualify_representative_inference": frozenset(
        {"decision_id", "candidate_id"}
    ),
    "plugin::g_suite_plugin.configure": frozenset({"google_oauth_client_id"}),
    "plugin::marketo_plugin.configure": frozenset({"marketo_client_id"}),
    "plugin::salesforce_plugin.configure": frozenset(
        {"salesforce_alias", "salesforce_instance_url"}
    ),
    "plugin::schwab_market_data_plugin.configure": frozenset(
        {"schwab_client_id", "schwab_callback_url"}
    ),
    "plugin::snowflake_plugin.configure": frozenset(
        {"snowflake_account", "snowflake_user", "snowflake_role"}
    ),
    "plugin::zuora_plugin.configure": frozenset({"zuora_base_url", "zuora_client_id"}),
    "plugin::external_postgres_plugin.configure_connection": frozenset(
        {"external_postgres_name", "external_postgres_host", "external_postgres_user"}
    ),
}


def dispatch_request(request: AdapterRequest, runtime: Runtime) -> JsonObject:
    """Dispatch one validated request through the closed reviewed registries."""

    input_error = _validate_operation_inputs(request)
    if input_error is not None:
        return input_error
    operation = operation_handlers().get(request.operation_ref)
    handler = operation
    if request.phase == "probe":
        handler = operation or probe_handlers().get(request.operation_ref)
    if handler is not None:
        try:
            return handler(request, runtime)
        except (OSError, RuntimeError, TypeError, ValueError):
            return result(
                request,
                status="failed",
                error_kind="adapter_exit_error",
                retry_safe=False,
                exit_code=None,
                repair="The reviewed adapter handler failed before producing a result.",
            )
    return result(
        request,
        status="blocked",
        error_kind="adapter_missing",
        retry_safe=False,
        exit_code=None,
        repair="Add a reviewed handler for the exact flow-declared callable reference.",
    )


def _validate_operation_inputs(request: AdapterRequest) -> JsonObject | None:
    allowed = _ALLOWED_PUBLIC_INPUTS.get(request.operation_ref, frozenset())
    if set(request.public_inputs) - allowed:
        return _protocol_failure(request)
    if request.operation_ref not in _IDENTITY_INPUT_REFS:
        return None
    expected: JsonObject = {
        "solet_name": request.name,
        "clone_directory": str(request.target),
    }
    if request.operation_ref == "genesis::solet.run":
        expected["setup_profile"] = request.public_inputs.get("setup_profile")
        if not isinstance(expected["setup_profile"], str) or not expected["setup_profile"]:
            return _protocol_failure(request)
    if request.public_inputs != expected:
        return _protocol_failure(request)
    return None


def _protocol_failure(request: AdapterRequest) -> JsonObject:
    return result(
        request,
        status="blocked",
        error_kind="adapter_protocol_error",
        retry_safe=False,
        exit_code=None,
        repair="Use only the exact flow-declared public inputs for this callable.",
    )


def run_once(
    input_stream: TextIO,
    output_stream: TextIO,
    error_stream: TextIO,
    *,
    runtime: Runtime | None = None,
) -> int:
    """Read exactly one request and emit exactly one closed result."""

    raw_text = input_stream.read()
    try:
        request = AdapterRequest.from_json(raw_text)
    except AdapterInputError:
        error_stream.write("setup adapter rejected malformed input\n")
        return 2
    response = dispatch_request(
        request,
        SystemRuntime() if runtime is None else runtime,
    )
    output_stream.write(json.dumps(response, sort_keys=True, separators=(",", ":")))
    output_stream.write("\n")
    return 0


def main() -> int:
    """Run the target-local one-request adapter protocol."""

    return run_once(sys.stdin, sys.stdout, sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["dispatch_request", "main", "run_once"]
