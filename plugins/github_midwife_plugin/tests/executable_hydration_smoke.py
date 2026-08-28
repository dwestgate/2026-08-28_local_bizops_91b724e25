"""Hermetic executable-hydration and installation-doctor contract smoke.

This fixture never invokes live plugin CLIs, launchd, Settings, model services,
or a solet. Its fake runtime records closed command vectors and provides
explicit public responses for each probe.
"""

from __future__ import annotations

import io
import json
import queue
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PLUGIN_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from github_midwife_plugin.setup_adapter_contract import (  # noqa: E402
    AdapterInputError,
    AdapterRequest,
    JsonObject,
    JsonValue,
    planned_action,
    result,
)
from github_midwife_plugin.setup_adapter_runtime import CommandOutcome  # noqa: E402
from github_midwife_plugin.setup_operations import operation_handlers  # noqa: E402
from readiness_deadline_scenarios import run_scenarios  # noqa: E402

_CHECKS = 0


def _check(condition: object, label: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not condition:
        raise AssertionError(label)


class FakeRuntime:
    """Host boundary with no real external side effects."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.home.mkdir(parents=True)
        self.commands: list[tuple[str, ...]] = []
        self.command_environments: list[dict[str, str]] = []
        self.writes: list[Path] = []
        self.responses: dict[tuple[str, ...], CommandOutcome] = {}
        self.response_sequences: dict[tuple[str, ...], list[CommandOutcome]] = {}
        self.http_responses: dict[str, tuple[int, JsonValue]] = {}

    def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: int,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandOutcome:
        del timeout_seconds, cwd, input_text
        self.commands.append(argv)
        self.command_environments.append(dict(extra_env or {}))
        sequence = self.response_sequences.get(argv)
        if sequence:
            return sequence.pop(0)
        return self.responses.get(argv, CommandOutcome(0, False, 1, "", ""))

    def http_json(
        self,
        url: str,
        *,
        timeout_seconds: int,
        payload: JsonObject | None = None,
    ) -> tuple[int, JsonValue]:
        del timeout_seconds, payload
        return self.http_responses.get(url, (503, None))

    def atomic_write(self, path: Path, content: str, *, mode: int) -> None:
        self.writes.append(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)


class ControlledReadinessRuntime(FakeRuntime):
    """Hold target health closed until the test explicitly releases it."""

    def __init__(self, root: Path, target: Path) -> None:
        super().__init__(root)
        self.target = target
        self.ready = threading.Event()
        self.observations: queue.Queue[str] = queue.Queue()

    def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: int,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandOutcome:
        health_vector = (str(self.target / ".venv/bin/solet-bridge"), "health")
        embedding_vector = (
            str(self.target / ".venv/bin/solet-bridge"),
            "call",
            "service_interface::embedding_service::get_embedding_dimension",
            "{}",
        )
        if argv == health_vector:
            self.commands.append(argv)
            self.command_environments.append(dict(extra_env or {}))
            if not self.ready.is_set():
                self.observations.put("health_not_ready")
                return CommandOutcome(
                    0,
                    False,
                    1,
                    json.dumps(
                        {
                            "status": "degraded",
                            "action_path": {"action_path_stalled": True},
                        }
                    ),
                    "",
                )
            return CommandOutcome(
                0,
                False,
                1,
                json.dumps(
                    {"status": "healthy", "action_path": {"action_path_stalled": False}}
                ),
                "",
            )
        if argv == embedding_vector:
            self.observations.put(
                "probe_after_ready" if self.ready.is_set() else "probe_before_ready"
            )
            if not self.ready.is_set():
                return CommandOutcome(1, False, 1, "", "readiness latch is closed")
            return CommandOutcome(
                0,
                False,
                1,
                json.dumps(
                    {
                        "result": {
                            "success": True,
                            "error": None,
                            "data": {"result": {"dimension": 768, "model": "fixture"}},
                        }
                    }
                ),
                "",
            )
        return super().run(
            argv,
            timeout_seconds=timeout_seconds,
            cwd=cwd,
            extra_env=extra_env,
            input_text=input_text,
        )


def _raw_request(
    target: Path,
    *,
    operation_id: str = "install_shell_integration",
    operation_ref: str = "hydration::shell.install",
    phase: str = "probe",
    purpose: str | None = "preview",
    public_inputs: JsonObject | None = None,
) -> dict[str, object]:
    apply = phase == "apply"
    return {
        "protocol_version": 1,
        "kind": "operation_request",
        "request_id": "8f2f3ed3-03fc-4f58-915e-eb400a172a67",
        "operation_id": operation_id,
        "operation_ref": operation_ref,
        "phase": phase,
        "probe_purpose": purpose,
        "attempt": 1,
        "name": "iris",
        "target": str(target),
        "flow_id": "macos.repository_setup",
        "flow_source_revision": "a" * 40,
        "answers_fingerprint": "sha256:" + "b" * 64,
        "approval_fingerprint": "sha256:" + "c" * 64 if apply else None,
        "dry_run": not apply,
        "timeout_seconds": 30,
        "public_inputs": {} if public_inputs is None else public_inputs,
    }


def _readiness_inputs(*, purpose: str, parent_seconds: int) -> JsonObject:
    return {
        "startup_readiness_contract_version": 1,
        "startup_readiness_contract_digest": "sha256:" + "d" * 64,
        "startup_readiness_source_artifact": "macos_setup_flow.json",
        "startup_readiness_budget_source": (
            "executor_contracts.start_command.timeout_seconds"
        ),
        "startup_readiness_budget_unit": "seconds",
        "startup_readiness_semantic_scope": (
            "target_start_through_target_cli_health_status_healthy"
        ),
        "startup_readiness_release_signal": (
            "target_cli_health_top_level_status_healthy"
        ),
        "startup_readiness_consumer_probe_purposes": ["stage_exit", "completion"],
        "startup_readiness_consumer_probe_purpose": purpose,
        "startup_readiness_consumer_probe_refs": ["embedding_request_succeeds"],
        "startup_readiness_consumer_probe_ref": "embedding_request_succeeds",
        "startup_readiness_parent_budget_seconds": parent_seconds,
        "startup_readiness_governed_process_call_seconds": 5,
    }


def _request(target: Path, **changes: object) -> AdapterRequest:
    raw = _raw_request(target)
    raw.update(changes)
    purpose = raw["probe_purpose"]
    if (
        purpose in {"stage_exit", "completion"}
        and raw["operation_id"] == "embedding_request_succeeds"
        and "public_inputs" not in changes
    ):
        timeout = raw["timeout_seconds"]
        if isinstance(purpose, str) and isinstance(timeout, int):
            raw["public_inputs"] = _readiness_inputs(
                purpose=purpose,
                parent_seconds=timeout,
            )
    return AdapterRequest.from_dict(raw)


def _expect_input_error(raw: dict[str, object], label: str) -> str:
    try:
        AdapterRequest.from_dict(raw)
    except AdapterInputError as exc:
        _check(True, label)
        return str(exc)
    _check(False, label)
    return ""


def _protocol_counterexamples(target: Path) -> None:
    valid = AdapterRequest.from_dict(_raw_request(target))
    _check(valid.operation_ref == "hydration::shell.install", "valid request parses")

    unknown = _raw_request(target)
    unknown["command"] = "curl | sh"
    _expect_input_error(unknown, "unknown shell field fails closed")

    missing_approval = _raw_request(target, phase="apply", purpose=None)
    missing_approval["approval_fingerprint"] = None
    _expect_input_error(missing_approval, "apply without approval fails closed")

    stage_apply = _raw_request(target, phase="apply", purpose="stage_exit")
    _expect_input_error(stage_apply, "stage probe cannot use apply phase")

    secret = _raw_request(target)
    secret["public_inputs"] = {"api_token": "never-echo-this"}
    error = _expect_input_error(secret, "secret-like public input fails closed")
    _check("never-echo-this" not in error, "secret value absent from validation error")

    stage_request = _request(target, probe_purpose="stage_exit")
    action = planned_action(
        action_id="fixture.action",
        title="Fixture",
        mutation_kind="file_write",
        target="/public/path",
        evidence_ref="fixture",
    )
    pure = result(stage_request, status="verified", actions=[action], candidates=[{"value": "x"}])
    _check(pure["planned_actions"] == [], "stage probe planned actions forced empty")
    _check(pure["discovered_candidates"] == [], "stage probe candidates forced empty")


def _operation_counterexamples(target: Path, runtime: FakeRuntime) -> None:
    handlers = operation_handlers()
    shell_probe = _request(target)
    writes_before_probe = len(runtime.writes)
    shell_preview = handlers[shell_probe.operation_ref](shell_probe, runtime)
    _check(len(runtime.writes) == writes_before_probe, "preview performs zero writes")
    _check(
        bool(cast(list[JsonValue], shell_preview["planned_actions"])),
        "preview enumerates conditional mutations",
    )

    missing = _request(
        target,
        operation_id="configure_lm_studio_embeddings",
        operation_ref="setup::models.configure_lm_studio_embeddings",
    )
    blocked = handlers[missing.operation_ref](missing, runtime)
    _check(blocked["checkpoint_status"] == "blocked", "missing model carrier blocks")
    _check(blocked["error_kind"] == "operation_input_missing", "missing model stable kind")

    configured = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="configure_lm_studio_embeddings",
            operation_ref="setup::models.configure_lm_studio_embeddings",
            public_inputs={
                "lm_studio_base_url": "http://localhost:1234/v1",
                "model": "embedding-model",
            },
        )
    )
    preview = handlers[configured.operation_ref](configured, runtime)
    _check(preview["checkpoint_status"] == "pending", "model preview does not mutate")
    _check(len(cast(list[JsonValue], preview["planned_actions"])) == 1, "model mutation enumerated")

    configured_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="configure_lm_studio_embeddings",
            operation_ref="setup::models.configure_lm_studio_embeddings",
            phase="apply",
            purpose=None,
            public_inputs={
                "lm_studio_base_url": "http://localhost:1234/v1",
                "model": "embedding-model",
            },
        )
    )
    applied = handlers[configured_apply.operation_ref](configured_apply, runtime)
    _check(applied["checkpoint_status"] == "applied", "model apply never claims verified")
    config = json.loads(
        (target / "profile/config/plugins/openai_embeddings_plugin.json").read_text(
            encoding="utf-8"
        )
    )
    _check(
        config == {"base_url": "http://localhost:1234/v1", "model": "embedding-model"},
        "exact model config",
    )

    start_probe = _request(target, operation_id="lifecycle.start", operation_ref="lifecycle::start")
    _check(
        handlers[start_probe.operation_ref](start_probe, runtime)["checkpoint_status"] == "blocked",
        "lifecycle start probe is refused",
    )
    start_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="lifecycle.start",
            operation_ref="lifecycle::start",
            phase="apply",
            purpose=None,
        )
    )
    _check(
        handlers[start_apply.operation_ref](start_apply, runtime)["checkpoint_status"] == "applied",
        "lifecycle start apply is applied only",
    )

    settings = _request(
        target,
        operation_id="open_background_items_settings",
        operation_ref="macos::settings.background_items",
    )
    commands_before_settings = len(runtime.commands)
    settings_preview = handlers[settings.operation_ref](settings, runtime)
    _check(
        settings_preview["checkpoint_status"] == "awaiting_user",
        "opening a TCC pane is never verification",
    )
    _check(
        len(runtime.commands) == commands_before_settings,
        "TCC preview does not open Settings",
    )

    timed_out_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="install_tmux",
            operation_ref="setup::tmux.install",
            phase="apply",
            purpose=None,
        )
    )
    runtime.responses[("brew", "install", "tmux")] = CommandOutcome(
        None,
        True,
        30_000,
        "public-but-suppressed",
        "secret-value-must-not-escape",
    )
    timed_out = handlers[timed_out_apply.operation_ref](timed_out_apply, runtime)
    serialized = json.dumps(timed_out, sort_keys=True)
    _check(timed_out["error_kind"] == "adapter_timeout", "timeout fails closed")
    _check(
        "secret-value-must-not-escape" not in serialized,
        "command streams cannot leak secrets",
    )


def _shell_and_hook_counterexamples(target: Path, runtime: FakeRuntime) -> None:
    shell_apply = AdapterRequest.from_dict(_raw_request(target, phase="apply", purpose=None))
    shell_result = operation_handlers()[shell_apply.operation_ref](shell_apply, runtime)
    _check(shell_result["checkpoint_status"] == "applied", "shell apply reports applied")
    rendered_shell = (target / "client/iris.zsh").read_text(encoding="utf-8")
    _check("client/bin" in rendered_shell, "fresh shell launcher path rendered")
    _check(".local/bin" in rendered_shell, "named launcher path rendered")
    _check(
        "BEGIN SOLET iris" in (runtime.home / ".zshrc").read_text(encoding="utf-8"),
        "managed zsh block",
    )

    source_manifest = _PLUGIN_ROOT / "claude_plugin/coordination-hooks/hooks/hooks.json"
    target_manifest = (
        target / "plugins/github_midwife_plugin/claude_plugin/coordination-hooks/hooks/hooks.json"
    )
    target_manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_manifest, target_manifest)

    plugin_request = _request(
        target,
        operation_id="install_claude_plugin",
        operation_ref="hydration::claude.install_plugin",
        public_inputs={"solet_name": "iris", "clone_directory": str(target)},
    )
    selector = "coordination-hooks@iris"
    runtime.responses[("claude", "plugin", "list")] = CommandOutcome(
        0, False, 1, selector, "system-python=3.9"
    )
    pre_patch = operation_handlers()[plugin_request.operation_ref](plugin_request, runtime)
    _check(pre_patch["checkpoint_status"] == "pending", "bare/system Python hook is non-green")

    plugin_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="install_claude_plugin",
            operation_ref="hydration::claude.install_plugin",
            phase="apply",
            purpose=None,
            public_inputs={"solet_name": "iris", "clone_directory": str(target)},
        )
    )
    applied = operation_handlers()[plugin_apply.operation_ref](plugin_apply, runtime)
    _check(applied["checkpoint_status"] == "applied", "plugin CLI apply reports applied")
    manifest_text = target_manifest.read_text(encoding="utf-8")
    _check(
        str(target / ".venv/bin/python3") in manifest_text, "hook bound to absolute target Python"
    )
    _check('"command": "python3"' not in manifest_text, "bare Python hook removed")

    target_manifest.write_text(source_manifest.read_text(encoding="utf-8"), encoding="utf-8")
    wrong_cache = operation_handlers()[plugin_request.operation_ref](plugin_request, runtime)
    _check(
        wrong_cache["checkpoint_status"] == "pending",
        "visible plugin with wrong manifest stays non-green",
    )


def _genesis_profile_projection(target: Path, runtime: FakeRuntime) -> None:
    from github_midwife_plugin.setup_adapter import dispatch_request

    python = target / ".venv" / "bin" / "python3"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    request = _request(
        target,
        operation_id="run_genesis",
        operation_ref="genesis::solet.run",
        phase="apply",
        probe_purpose=None,
        approval_fingerprint="sha256:" + "c" * 64,
        dry_run=False,
        public_inputs={
            "solet_name": "iris",
            "clone_directory": str(target),
            "setup_profile": "macos-bizops",
        },
    )
    response = dispatch_request(request, runtime)
    _check(response["checkpoint_status"] == "applied", "genesis adapter apply succeeds")
    _check(
        runtime.command_environments[-1].get("SOLET_PROFILE") == "macos-bizops",
        "genesis adapter passes the projected setup profile as SOLET_PROFILE",
    )

    missing_profile = _request(
        target,
        operation_id="run_genesis",
        operation_ref="genesis::solet.run",
        phase="apply",
        probe_purpose=None,
        approval_fingerprint="sha256:" + "c" * 64,
        dry_run=False,
        public_inputs={"solet_name": "iris", "clone_directory": str(target)},
    )
    blocked = dispatch_request(missing_profile, runtime)
    _check(
        blocked["checkpoint_status"] == "blocked"
        and blocked["error_kind"] == "adapter_protocol_error",
        "genesis adapter rejects a request without the projected setup profile",
    )


def _controlled_readiness_latch_outcome(
    target: Path,
    request: AdapterRequest,
    dispatch: Callable[[AdapterRequest, ControlledReadinessRuntime], JsonObject],
    attempt: int,
) -> str:
    runtime = ControlledReadinessRuntime(
        target.parent / f"readiness-latch-{attempt}",
        target,
    )
    results: list[JsonObject] = []
    errors: list[BaseException] = []

    def run_probe() -> None:
        try:
            results.append(dispatch(request, runtime))
        except BaseException as exc:  # noqa: BLE001 - surfaced as a deterministic test result
            errors.append(exc)

    worker = threading.Thread(target=run_probe, daemon=True)
    worker.start()
    first_observation = _queued_observation(runtime.observations, timeout=2)
    if first_observation == "health_not_ready":
        runtime.ready.set()
    worker.join(timeout=2)
    return _classify_latch_outcome(
        first_observation,
        runtime.observations,
        results,
        errors,
        worker_alive=worker.is_alive(),
    )


def _queued_observation(observations: queue.Queue[str], *, timeout: float) -> str:
    try:
        return observations.get(timeout=timeout)
    except queue.Empty:
        return "no_readiness_observation"


def _classify_latch_outcome(
    first_observation: str,
    observations: queue.Queue[str],
    results: list[JsonObject],
    errors: list[BaseException],
    *,
    worker_alive: bool,
) -> str:
    if worker_alive:
        return "worker_timeout"
    if errors:
        return f"worker_exception:{type(errors[0]).__name__}"
    if first_observation == "probe_before_ready":
        return first_observation
    final_observation = _queued_observation(observations, timeout=0)
    if final_observation == "no_readiness_observation":
        return "probe_not_observed"
    if (
        first_observation == "health_not_ready"
        and final_observation == "probe_after_ready"
        and results
        and results[0]["checkpoint_status"] == "verified"
    ):
        return "verified"
    return f"unexpected:{first_observation}:{final_observation}"


def _adapter_and_doctor_red_boundary(target: Path, runtime: FakeRuntime) -> None:
    try:
        from github_midwife_plugin.installation_doctor import probe_handlers
        from github_midwife_plugin.setup_adapter import dispatch_request, run_once
    except ImportError as exc:
        raise AssertionError(
            "RED: closed adapter dispatcher and installation-doctor registry are not implemented"
        ) from exc

    unknown = _request(target, operation_ref="setup::unknown.operation")
    unknown_result = dispatch_request(unknown, runtime)
    _check(unknown_result["checkpoint_status"] == "blocked", "unknown operation blocks")
    _check(unknown_result["error_kind"] == "adapter_missing", "unknown operation stable kind")

    injected = _request(target, public_inputs={"shell": "echo unreviewed"})
    injected_result = dispatch_request(injected, runtime)
    _check(
        injected_result["error_kind"] == "adapter_protocol_error",
        "undeclared operation input fails closed",
    )

    probes = probe_handlers()
    required_refs = {
        "hydration::shell.probe_path",
        "hydration::shell.probe_python",
        "hydration::claude.probe_plugin",
        "hydration::claude.probe_fresh_session",
        "service_interface::local_self_deployment_service.swap_status",
        "plugin::agent_messaging_plugin.peer_identity",
        "service_interface::knowledge_service.search",
        "setup::journal.qualify_resume",
    }
    _check(required_refs <= set(probes), "required doctor registry coverage")

    _plugin_roster_semantics(target, runtime)

    embedding_probe = _request(
        target,
        operation_id="embedding_request_succeeds",
        operation_ref="service_interface::embedding_service.get_embedding_dimension",
        probe_purpose="stage_exit",
        timeout_seconds=120,
    )
    embedding_vector = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::embedding_service::get_embedding_dimension",
        "{}",
    )
    latch_outcomes = [
        _controlled_readiness_latch_outcome(
            target,
            embedding_probe,
            dispatch_request,
            attempt,
        )
        for attempt in range(10)
    ]
    _check(
        latch_outcomes == ["verified"] * 10,
        f"controlled readiness latch repeated outcomes: {latch_outcomes}",
    )

    from github_midwife_plugin.installation_doctor import _wait_for_target_readiness

    health_vector = (str(target / ".venv/bin/solet-bridge"), "health")
    healthy = CommandOutcome(
        0,
        False,
        1,
        json.dumps({"status": "healthy", "action_path": {"action_path_stalled": False}}),
        "",
    )

    class FakeClock:
        def __init__(self) -> None:
            self.now = 0.0
            self.sleeps: list[float] = []

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    runtime.response_sequences[health_vector] = [
        CommandOutcome(1, False, 1, "", "bridge starting"),
        CommandOutcome(
            0,
            False,
            1,
            json.dumps(
                {"status": "degraded", "action_path": {"action_path_stalled": True}}
            ),
            "",
        ),
        healthy,
    ]
    clock = FakeClock()
    readiness = _wait_for_target_readiness(
        embedding_probe,
        runtime,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    _check(
        not isinstance(readiness, dict) and readiness.last_status == "healthy",
        "readiness wait observes an explicit starting-to-healthy transition",
    )
    _check(
        len(clock.sleeps) == 2,
        "unreachable and degraded states are both observed before readiness succeeds",
    )

    timeout_runtime = FakeRuntime(runtime.home.parent / "readiness-timeout")
    timeout_runtime.responses[health_vector] = CommandOutcome(
        1,
        False,
        1,
        "",
        "bridge unavailable",
    )
    timeout_clock = FakeClock()
    timeout_probe = _request(
        target,
        operation_id="embedding_request_succeeds",
        operation_ref="service_interface::embedding_service.get_embedding_dimension",
        probe_purpose="stage_exit",
        timeout_seconds=6,
    )
    timed_out = _wait_for_target_readiness(
        timeout_probe,
        timeout_runtime,
        monotonic=timeout_clock.monotonic,
        sleep=timeout_clock.sleep,
    )
    _check(
        timed_out is not None
        and timed_out["checkpoint_status"] == "blocked"
        and timed_out["error_kind"] == "target_readiness_timeout",
        "readiness timeout fails closed with a stable error kind",
    )
    timeout_repair = str(timed_out["repair"])
    _check("Waited" in timeout_repair and "health" in timeout_repair, "timeout is actionable")

    runtime.responses[health_vector] = healthy
    runtime.responses[embedding_vector] = CommandOutcome(
        1,
        False,
        1,
        "",
        "process unavailable",
    )
    embedding_failed = dispatch_request(embedding_probe, runtime)
    _check(
        runtime.commands.index(health_vector) < runtime.commands.index(embedding_vector),
        "bridge readiness is observed before the embedding probe runs",
    )
    embedding_repair = str(embedding_failed["repair"])
    _check(
        embedding_failed["checkpoint_status"] != "verified",
        "missing bound embedding process is non-green",
    )
    _check(
        "service_interface::embedding_service::get_embedding_dimension"
        in embedding_repair,
        "embedding failure names the expected process",
    )
    _check(
        "no successful process result" in embedding_repair,
        "embedding failure states what was found",
    )
    _check(
        "Verify the embedding_service binding" in embedding_repair,
        "embedding failure gives a concrete repair action",
    )
    runtime.responses[embedding_vector] = CommandOutcome(
        0,
        False,
        1,
        json.dumps(
            {
                "result": {
                    "success": True,
                    "error": None,
                    "data": {"result": {"dimension": 768, "model": "fixture"}},
                }
            }
        ),
        "",
    )
    _check(
        dispatch_request(embedding_probe, runtime)["checkpoint_status"] == "verified",
        "registered bound embedding process verifies",
    )

    missing_path = _request(
        target,
        operation_id="fresh_shell_path_valid",
        operation_ref="hydration::shell.probe_path",
        probe_purpose="completion",
    )
    path_vector = (
        "/bin/zsh",
        "-lic",
        'command -v "$1" && command -v "claude-$1" && command -v "codex-$1"',
        "solet-path-probe",
        "iris",
    )
    runtime.responses[path_vector] = CommandOutcome(1, False, 1, "", "not found")
    _check(
        dispatch_request(missing_path, runtime)["checkpoint_status"] != "verified",
        "fresh shell without named launchers is non-green",
    )

    hook = _request(
        target,
        operation_id="claude_fresh_session_hook_active",
        operation_ref="hydration::claude.probe_fresh_session",
        probe_purpose="completion",
    )
    _check(
        dispatch_request(hook, runtime)["checkpoint_status"] != "verified",
        "existing hook without behavioral output is non-green",
    )

    router = _request(
        target,
        operation_id="router_ready",
        operation_ref="service_interface::local_self_deployment_service.swap_status",
        probe_purpose="completion",
    )
    router_command = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::local_self_deployment_service::swap_status",
        "{}",
    )

    def router_result(status: JsonObject) -> JsonObject:
        runtime.responses[router_command] = CommandOutcome(
            0,
            False,
            1,
            json.dumps({"result": {"success": True, "data": {"router_status": status}}}),
            "",
        )
        return dispatch_request(router, runtime)

    canonical_instance = "solet-blue-deadbeef"
    canonical_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": canonical_instance,
            "colors": [
                {
                    "color": "blue",
                    "instance_id": canonical_instance,
                    "status": "active",
                }
            ],
        }
    )
    _check(canonical_router["checkpoint_status"] == "verified", "canonical router identity verifies")
    _check(
        canonical_router["evidence"][0]["observed"] == canonical_instance,
        "router evidence records the observed canonical instance id",
    )

    substring_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "other-iris-solet-blue-deadbeef",
            "colors": [
                {
                    "color": "blue",
                    "instance_id": "other-iris-solet-blue-deadbeef",
                    "status": "active",
                }
            ],
        }
    )
    _check(
        substring_router["checkpoint_status"] != "verified",
        "target-name substring in router identity is non-green",
    )

    color_mismatch_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "solet-green-deadbeef",
            "colors": [
                {
                    "color": "blue",
                    "instance_id": "solet-green-deadbeef",
                    "status": "active",
                }
            ],
        }
    )
    _check(
        color_mismatch_router["checkpoint_status"] != "verified",
        "router active color and instance id mismatch is non-green",
    )

    duplicate_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": canonical_instance,
            "colors": [
                {"color": "blue", "instance_id": canonical_instance, "status": "active"},
                {"color": "green", "instance_id": "solet-green-cafebabe", "status": "active"},
            ],
        }
    )
    _check(duplicate_router["checkpoint_status"] != "verified", "duplicate active router rows are non-green")

    malformed_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "solet-blue-nothex",
            "colors": [
                {"color": "blue", "instance_id": "solet-blue-nothex", "status": "active"}
            ],
        }
    )
    _check(malformed_router["checkpoint_status"] != "verified", "malformed router identity is non-green")

    unbounded_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "x" * 4096,
            "colors": [{"color": "blue", "instance_id": "x" * 4096, "status": "active"}],
        }
    )
    _check(
        unbounded_router["evidence"][0]["observed"] is None,
        "unbounded malformed router identity is omitted from evidence",
    )

    malformed_extra_row = router_result(
        {
            "active_color": "blue",
            "active_instance_id": canonical_instance,
            "colors": [
                {"color": "blue", "instance_id": canonical_instance, "status": "active"},
                {"color": "purple", "instance_id": "solet-purple-cafebabe", "status": "inactive"},
            ],
        }
    )
    _check(
        malformed_extra_row["checkpoint_status"] != "verified",
        "malformed extra router roster row is non-green",
    )

    peer = _request(
        target,
        operation_id="peer_identity_valid",
        operation_ref="plugin::agent_messaging_plugin.peer_identity",
        probe_purpose="completion",
    )
    runtime.responses[
        (
            str(target / ".venv/bin/solet-bridge"),
            "call",
            "plugin::agent_messaging_plugin::peer_list",
            "{}",
        )
    ] = CommandOutcome(
        0,
        False,
        1,
        '{"result":{"success":true,"data":{"instances":{"codex":[{"session_label":"decoy"}]}}}}',
        "",
    )
    _check(
        dispatch_request(peer, runtime)["checkpoint_status"] != "verified",
        "wrong peer identity is non-green",
    )

    kb = _request(
        target,
        operation_id="knowledge_retrieval_succeeds",
        operation_ref="service_interface::knowledge_service.search",
        probe_purpose="completion",
    )
    runtime.responses[
        (
            str(target / ".venv/bin/solet-bridge"),
            "call",
            "service_interface::knowledge_service::search",
            '{"query":"session start orientation","top_k":1}',
        )
    ] = CommandOutcome(0, False, 1, '{"result":{"data":{"count":0,"results":[]}}}', "")
    failed_kb = dispatch_request(kb, runtime)
    _check(
        failed_kb["checkpoint_status"] != "verified",
        "green process with empty KB retrieval is non-green",
    )

    journal = _request(
        target,
        operation_id="journal_resume_round_trip",
        operation_ref="setup::journal.qualify_resume",
        probe_purpose="completion",
    )
    _check(
        dispatch_request(journal, runtime)["checkpoint_status"] != "verified",
        "missing doctor resume state is non-green",
    )

    malformed_stdout = io.StringIO()
    malformed_stderr = io.StringIO()
    malformed_code = run_once(
        io.StringIO('{"secret":"must-not-echo"'),
        malformed_stdout,
        malformed_stderr,
        runtime=runtime,
    )
    _check(malformed_code == 2, "malformed adapter input exits with protocol error")
    _check(malformed_stdout.getvalue() == "", "malformed adapter emits no result fragment")
    _check(
        "must-not-echo" not in malformed_stderr.getvalue(),
        "malformed input is not reflected to diagnostics",
    )

    valid_stdout = io.StringIO()
    valid_stderr = io.StringIO()
    valid_code = run_once(
        io.StringIO(json.dumps(_raw_request(target, operation_ref="setup::unknown.operation"))),
        valid_stdout,
        valid_stderr,
        runtime=runtime,
    )
    valid_output = json.loads(valid_stdout.getvalue())
    _check(valid_code == 0 and valid_stderr.getvalue() == "", "valid adapter I/O is closed")
    _check(valid_output["error_kind"] == "adapter_missing", "adapter output is parseable JSON")


def _plugin_roster_semantics(
    target: Path,
    runtime: FakeRuntime,
) -> None:
    from github_midwife_plugin.setup_adapter import dispatch_request

    manifest = target / "profile/config/manifest.yaml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("profile_name: fixture\nplugins:\n- alpha_plugin\n- beta_plugin\n")
    request = _request(
        target,
        operation_id="plugin_roster_matches_plan",
        operation_ref="service_interface::lifecycle_management_service.list_plugins",
        probe_purpose="stage_exit",
    )
    vector = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::lifecycle_management_service::list_plugins",
        "{}",
    )

    def row(name: str, *, status: str = "ready") -> JsonObject:
        return {
            "name": name,
            "status": status,
            "enabled": True,
            "lifecycle_managed": False,
            "is_running": False,
        }

    def roster(rows: list[JsonObject]) -> CommandOutcome:
        payload = {"result": {"success": True, "error": None, "data": {"plugins": rows}}}
        return CommandOutcome(0, False, 1, json.dumps(payload), "")

    runtime.responses[vector] = roster([row("alpha_plugin")])
    subset = dispatch_request(request, runtime)
    _check(subset["checkpoint_status"] != "verified", "strict-subset roster is non-green")

    runtime.responses[vector] = roster(
        [row("alpha_plugin"), row("beta_plugin"), row("gamma_plugin")]
    )
    superset = dispatch_request(request, runtime)
    _check(superset["checkpoint_status"] != "verified", "strict-superset roster is non-green")

    runtime.responses[vector] = roster([row("alpha_plugin"), row("beta_plugin")])
    exact = dispatch_request(request, runtime)
    _check(exact["checkpoint_status"] == "verified", "exact desired roster is green")

    runtime.responses[vector] = roster(
        [row("alpha_plugin"), row("beta_plugin", status="uninitialized")]
    )
    dormant = dispatch_request(request, runtime)
    _check(dormant["checkpoint_status"] != "verified", "unconfigured roster member is non-green")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="executable-hydration-") as temporary:
        root = Path(temporary)
        target = root / "target"
        target.mkdir()
        target = target.resolve(strict=True)
        solet = target / ".venv/bin/solet-bridge"
        solet.parent.mkdir(parents=True)
        solet.write_text(
            f"#!{target}/.venv/bin/python3\n",
            encoding="utf-8",
        )
        solet.chmod(0o755)
        runtime = FakeRuntime(root)
        _protocol_counterexamples(target)
        _operation_counterexamples(target, runtime)
        _shell_and_hook_counterexamples(target, runtime)
        _genesis_profile_projection(target, runtime)
        _adapter_and_doctor_red_boundary(target, runtime)
        readiness_report = run_scenarios(emit=False)
        _check(
            set(readiness_report) == {"deterministic", "controls"},
            "derived readiness deadline scenarios are registered",
        )
    print(f"executable_hydration_smoke: {_CHECKS}/{_CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
