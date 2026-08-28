"""Regression smoke for HTTP JSON bodies exceeding the evidence cap."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import cast
from unittest.mock import patch

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PLUGIN_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from github_midwife_plugin.installation_model_doctor import (  # noqa: E402
    _platform_embedding_dimension,
    embedding_qualification,
)
from github_midwife_plugin.setup_adapter import dispatch_request  # noqa: E402
from github_midwife_plugin.setup_adapter_contract import AdapterRequest, JsonValue  # noqa: E402
from github_midwife_plugin.setup_adapter_runtime import (  # noqa: E402
    _HTTP_JSON_LIMIT,
    SystemRuntime,
    _HttpBody,
    _read_bounded_http_body,
)

_passed = 0
_failed: list[str] = []
_NUMBER = "0.12345678901234567890123456789"
_VECTOR_JSON = ",".join([_NUMBER] * 768)
_RESPONSE = (
    '{"data":[{"embedding":['
    + _VECTOR_JSON
    + ']},{"embedding":['
    + _VECTOR_JSON
    + "]}]}"
).encode("utf-8")


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


class _EmbeddingHandler(BaseHTTPRequestHandler):
    """Serve one deterministic embedding response over a real HTTP boundary."""

    request_payload: object = None

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler protocol
        length = int(self.headers.get("Content-Length", "0"))
        type(self).request_payload = json.loads(self.rfile.read(length))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(_RESPONSE)))
        self.end_headers()
        self.wfile.write(_RESPONSE)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class _LoopbackHTTPServer(HTTPServer):
    """HTTP server that avoids macOS reverse-DNS lookup during fixture bind."""

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        host, port = cast(tuple[str, int], self.server_address)
        self.server_name = host
        self.server_port = port


class _BoundaryHandler(BaseHTTPRequestHandler):
    """Serve byte-exact boundary cases through the real HTTP transport."""

    multibyte_text = "é" * ((_HTTP_JSON_LIMIT // 2) + 1)
    routes = {
        "/declared-oversize": (_HTTP_JSON_LIMIT + 1, b""),
        "/no-length-oversize": (None, b"x" * (_HTTP_JSON_LIMIT + 1)),
        "/multibyte-oversize": (None, multibyte_text.encode("utf-8")),
        "/truncated": (3, b"{}"),
    }
    requested_paths: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler protocol
        declared, body = self.routes[self.path]
        type(self).requested_paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if declared is not None:
            self.send_header("Content-Length", str(declared))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@dataclass(frozen=True, slots=True)
class _TransportObservation:
    content_length: str | None
    body: bytes | None
    error: ValueError | None


def _read_transport_case(base_url: str, path: str, *, limit: int) -> _TransportObservation:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=5) as response:  # noqa: S310
        content_length = response.headers.get("Content-Length")
        try:
            body = _read_bounded_http_body(cast(_HttpBody, response), limit=limit)
        except ValueError as exc:
            return _TransportObservation(content_length, None, exc)
    return _TransportObservation(content_length, body, None)


def _qualification_request(
    base_url: str,
    *,
    expected_dimension: int | None = 768,
) -> AdapterRequest:
    public_inputs: dict[str, JsonValue] = {
        "candidate_id": "fixture-embedding",
        "lm_studio_base_url": base_url,
    }
    if expected_dimension is not None:
        public_inputs["expected_dimension"] = expected_dimension
    return AdapterRequest(
        request_id="00000000-0000-4000-8000-000000000001",
        operation_id="setup.models.qualify_embedding",
        operation_ref="setup::models.qualify_embedding",
        phase="probe",
        probe_purpose="decision_qualification",
        attempt=1,
        name="cap-regression",
        target=Path("/private/tmp/setup-adapter-http-cap-regression"),
        flow_source_revision="0" * 40,
        answers_fingerprint="sha256:" + "0" * 64,
        approval_fingerprint=None,
        dry_run=True,
        timeout_seconds=15,
        public_inputs=public_inputs,
    )


def _cli_probe_request(cli: str) -> AdapterRequest:
    return AdapterRequest(
        request_id="00000000-0000-4000-8000-000000000002",
        operation_id=f"hydration.{cli}.probe_auth",
        operation_ref=f"hydration::{cli}.probe_auth",
        phase="probe",
        probe_purpose="decision_qualification",
        attempt=1,
        name="cap-regression",
        target=Path("/private/tmp/setup-adapter-runtime-regression"),
        flow_source_revision="0" * 40,
        answers_fingerprint="sha256:" + "0" * 64,
        approval_fingerprint=None,
        dry_run=True,
        timeout_seconds=15,
        public_inputs={},
    )


@dataclass(slots=True)
class _StaticEmbeddingRuntime:
    """Return one exact embedding payload without crossing the network."""

    payload: JsonValue
    home: Path = Path("/private/tmp/setup-adapter-dimension-regression")

    def http_json(
        self,
        url: str,
        *,
        timeout_seconds: int,
        payload: dict[str, JsonValue] | None = None,
    ) -> tuple[int, JsonValue]:
        del url, timeout_seconds, payload
        return 200, self.payload

    def run(self, *args: object, **kwargs: object) -> object:
        del args, kwargs
        raise AssertionError("dimension qualification must not invoke a subprocess")

    def atomic_write(self, path: Path, content: str, *, mode: int) -> None:
        del path, content, mode
        raise AssertionError("dimension qualification must not write")


def _embedding_vectors(payload: JsonValue) -> list[object]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    return [item.get("embedding") for item in data if isinstance(item, dict)]


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _finite_vector(value: object) -> bool:
    return isinstance(value, list) and len(value) == 768 and all(_finite_number(item) for item in value)


def _finite_identical_pair(payload: JsonValue) -> bool:
    vectors = _embedding_vectors(payload)
    return len(vectors) == 2 and all(_finite_vector(vector) for vector in vectors) and vectors[0] == vectors[1]


def _exercise_http_json() -> None:
    _check(46_000 <= len(_RESPONSE) <= 50_176, f"fixture is exactly {len(_RESPONSE)} UTF-8 bytes")
    fixture_value: object = json.loads(_RESPONSE)
    fixture_payload = cast(JsonValue, fixture_value)
    _check(
        _finite_identical_pair(fixture_payload),
        "serialized fixture is two finite identical 768-dimensional vectors before client invocation",
    )
    server = _LoopbackHTTPServer(("127.0.0.1", 0), _EmbeddingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = cast(tuple[str, int], server.server_address)
    base_url = f"http://{host}:{port}/v1"
    status: int | None = None
    payload: JsonValue = None
    qualification: JsonValue = None
    error: Exception | None = None
    try:
        status, payload = SystemRuntime().http_json(
            f"{base_url}/embeddings",
            timeout_seconds=5,
            payload={"model": "fixture-embedding", "input": ["qualification", "qualification"]},
        )
        qualification = embedding_qualification(_qualification_request(base_url), SystemRuntime())
    except Exception as exc:  # the regression was a fatal ValueError at this boundary
        error = exc
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    _check(error is None, "large embedding response does not hit evidence cap")
    _check(status == 200, "HTTP status survives large JSON response")
    _check(
        _finite_identical_pair(payload),
        "two finite identical 768-dimensional vectors are parsed",
    )
    _check(
        isinstance(qualification, dict) and qualification.get("checkpoint_status") == "verified",
        "parsed adapter qualification verifies the candidate",
    )
    _check(
        _EmbeddingHandler.request_payload
        == {"model": "fixture-embedding", "input": ["qualification", "qualification"]},
        "qualification POST payload reaches the model endpoint",
    )


def _boundary_controls() -> None:
    limit = _HTTP_JSON_LIMIT
    _BoundaryHandler.requested_paths = []
    server = _LoopbackHTTPServer(("127.0.0.1", 0), _BoundaryHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = cast(tuple[str, int], server.server_address)
    base_url = f"http://{host}:{port}"
    try:
        declared = _read_transport_case(base_url, "/declared-oversize", limit=limit)
        streamed = _read_transport_case(base_url, "/no-length-oversize", limit=limit)
        multibyte = _read_transport_case(base_url, "/multibyte-oversize", limit=limit)
        truncated = _read_transport_case(base_url, "/truncated", limit=limit)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    _check(
        declared.content_length == str(limit + 1)
        and str(declared.error)
        == (
            "HTTP JSON response body is too large: "
            f"observed {limit + 1} bytes from Content-Length; limit is {limit} bytes"
        ),
        f"declared Content-Length {limit + 1} is refused before body buffering at bound {limit}",
    )
    _check(
        streamed.content_length is None
        and str(streamed.error)
        == (
            "HTTP JSON response body is too large: "
            f"observed at least {limit + 1} bytes; limit is {limit} bytes"
        ),
        f"no-length transport is refused by a bounded {limit + 1}-byte read at bound {limit}",
    )
    _check(
        len(_BoundaryHandler.multibyte_text) == (limit // 2) + 1
        and len(_BoundaryHandler.multibyte_text) < limit
        and len(_BoundaryHandler.multibyte_text.encode("utf-8")) == limit + 2
        and multibyte.content_length is None
        and str(multibyte.error)
        == (
            "HTTP JSON response body is too large: "
            f"observed at least {limit + 1} bytes; limit is {limit} bytes"
        ),
        (
            f"{len(_BoundaryHandler.multibyte_text)}-character / "
            f"{len(_BoundaryHandler.multibyte_text.encode('utf-8'))}-byte UTF-8 body "
            f"is refused by its byte count at bound {limit}"
        ),
    )
    _check(
        truncated.content_length == "3"
        and str(truncated.error)
        == "HTTP JSON response body is truncated: observed 2 bytes; Content-Length declares 3 bytes",
        "declared 3-byte transport truncated at 2 reports expected and observed bytes",
    )
    _check(
        _BoundaryHandler.requested_paths == list(_BoundaryHandler.routes),
        "all four named loopback transport routes were exercised in order",
    )


def _dimension_controls() -> None:
    with tempfile.TemporaryDirectory(prefix="setup-adapter-dimension-") as raw_root:
        fixture_root = Path(raw_root)
        bound_target = fixture_root / "bound"
        config = bound_target / "profile/config"
        config.mkdir(parents=True)
        (config / "service_bindings.json").write_text(
            json.dumps({"embedding_service": "openai_embeddings_plugin"}),
            encoding="utf-8",
        )
        unbound_target = fixture_root / "unbound"
        with patch.dict(os.environ, {"ANANTA_EMBEDDING_SERVICE": ""}):
            _check(
                _platform_embedding_dimension(bound_target) == 768,
                "platform expectation resolves from a fixture-owned provider binding",
            )
            _check(
                _platform_embedding_dimension(unbound_target) is None,
                "unavailable bound-provider expectation has no fallback dimension",
            )
    for observed_dimension in (1, 769):
        vector = [0.125] * observed_dimension
        payload: JsonValue = {
            "data": [{"embedding": vector}, {"embedding": vector.copy()}]
        }
        qualification = embedding_qualification(
            _qualification_request("http://fixture.invalid/v1"),
            _StaticEmbeddingRuntime(payload),
        )
        repair = str(qualification.get("repair"))
        _check(
            qualification.get("checkpoint_status") != "verified",
            f"observed {observed_dimension}-dimensional pair is rejected against platform expectation 768",
        )
        _check(
            "expected 768" in repair and f"observed {observed_dimension}" in repair,
            f"dimension-{observed_dimension} refusal names expected 768 and observed {observed_dimension}",
        )

    vector = [0.125] * 768
    unavailable = embedding_qualification(
        _qualification_request(
            "http://fixture.invalid/v1",
            expected_dimension=None,
        ),
        _StaticEmbeddingRuntime(
            {"data": [{"embedding": vector}, {"embedding": vector.copy()}]}
        ),
    )
    unavailable_repair = str(unavailable.get("repair"))
    _check(
        unavailable.get("checkpoint_status") != "verified",
        "qualification fails closed when platform expected dimension is unavailable",
    )
    _check(
        "expected dimension is unavailable" in unavailable_repair
        and "observed 768" in unavailable_repair
        and "get_default_dimensions" in unavailable_repair,
        "unavailable-expectation refusal names expected state, observed 768, and repair source",
    )


def _evidence_output_control() -> None:
    outcome = SystemRuntime().run(
        ("/usr/bin/printf", "%5000s", ""),
        timeout_seconds=5,
    )
    _check(outcome.ok, "command evidence control executes")
    _check(len(outcome.stdout) == 4096, "public command evidence remains capped")


def _missing_executable_control() -> None:
    outcome = SystemRuntime().run(
        ("definitely-not-installed-setup-adapter-command", "--version"),
        timeout_seconds=5,
        extra_env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
    )
    _check(
        outcome.returncode is None
        and not outcome.timed_out
        and outcome.executable_missing
        and outcome.launch_error is not None,
        "missing executable returns a distinct command outcome under an explicit PATH",
    )


def _command_outcome_state_controls() -> None:
    success = SystemRuntime().run(("/usr/bin/true",), timeout_seconds=5)
    failed = SystemRuntime().run(("/usr/bin/false",), timeout_seconds=5)
    timed_out = SystemRuntime().run(("/bin/sleep", "1"), timeout_seconds=0)
    with tempfile.TemporaryDirectory() as directory:
        non_executable = Path(directory) / "non-executable"
        non_executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_executable.chmod(0o600)
        launch_failed = SystemRuntime().run((str(non_executable),), timeout_seconds=5)

    _check(success.ok and not success.executable_missing, "exit 0 remains successful")
    _check(
        success.returncode == 0 and not failed.ok and failed.returncode != 0 and not failed.executable_missing,
        "non-zero exit remains distinct from a missing executable",
    )
    _check(
        timed_out.returncode is None and timed_out.timed_out and not timed_out.executable_missing,
        "timeout remains distinct from a missing executable",
    )
    _check(
        launch_failed.returncode is None
        and not launch_failed.timed_out
        and not launch_failed.executable_missing
        and launch_failed.launch_error is not None,
        "other OS launch errors are not reclassified as missing executables",
    )


def _missing_cli_probe_controls() -> None:
    with patch.dict(os.environ, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, clear=True):
        claude = dispatch_request(_cli_probe_request("claude"), SystemRuntime())
        codex = dispatch_request(_cli_probe_request("codex"), SystemRuntime())
    for cli, response in (("claude", claude), ("codex", codex)):
        _check(
            response.get("checkpoint_status") == "blocked"
            and response.get("error_kind") == f"{cli}_cli_failed"
            and f"Install and authenticate {cli}." == response.get("repair"),
            f"missing {cli} CLI becomes a clean probe-specific blocked result",
        )


def main() -> int:
    _exercise_http_json()
    _boundary_controls()
    _dimension_controls()
    _evidence_output_control()
    _missing_executable_control()
    _command_outcome_state_controls()
    _missing_cli_probe_controls()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
