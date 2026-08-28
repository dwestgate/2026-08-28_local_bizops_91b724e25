"""Runtime loading and validated access to shared setup contracts."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from .answer_validation import validate_normalized_answers
from .contract_validation import validate_contract_bundle
from .decision_activation import active_decision_ids
from .errors import ContractError
from .models import JsonValue

_CONTRACT_FILENAMES = (
    "macos_setup_flow.json",
    "setup_flow.schema.json",
    "setup_answers.schema.json",
    "setup_journal.schema.json",
    "setup_adapter_envelope.schema.json",
)

__all__ = [
    "ContractBundle",
    "StartupReadinessBudget",
    "active_decision_ids",
    "discover_contract_directory",
    "startup_readiness_budget",
    "target_contract_directory",
    "validate_normalized_answers",
]


@dataclass(frozen=True, slots=True)
class StartupReadinessBudget:
    """Validated transport lineage for the released startup-ready budget."""

    contract_version: int
    contract_digest: str
    source_artifact: str
    budget_source: str
    budget_unit: str
    semantic_scope: str
    release_signal: str
    consumer_probe_purposes: tuple[str, ...]
    consumer_probe_refs: tuple[str, ...]
    parent_budget_seconds: int
    governed_process_call_seconds: int

    @property
    def effective_wait_seconds(self) -> int:
        return self.parent_budget_seconds - self.governed_process_call_seconds

    def public_inputs(
        self,
        *,
        consumer_probe_purpose: str,
        consumer_probe_ref: str,
    ) -> dict[str, JsonValue]:
        if consumer_probe_purpose not in self.consumer_probe_purposes:
            raise ContractError(
                "executor_contracts.start_command.startup_readiness does not "
                f"govern {consumer_probe_purpose!r}"
            )
        if consumer_probe_ref not in self.consumer_probe_refs:
            raise ContractError(
                "executor_contracts.start_command.startup_readiness does not "
                f"govern probe {consumer_probe_ref!r}"
            )
        return {
            "startup_readiness_contract_version": self.contract_version,
            "startup_readiness_contract_digest": self.contract_digest,
            "startup_readiness_source_artifact": self.source_artifact,
            "startup_readiness_budget_source": self.budget_source,
            "startup_readiness_budget_unit": self.budget_unit,
            "startup_readiness_semantic_scope": self.semantic_scope,
            "startup_readiness_release_signal": self.release_signal,
            "startup_readiness_consumer_probe_purposes": list(self.consumer_probe_purposes),
            "startup_readiness_consumer_probe_purpose": consumer_probe_purpose,
            "startup_readiness_consumer_probe_refs": list(self.consumer_probe_refs),
            "startup_readiness_consumer_probe_ref": consumer_probe_ref,
            "startup_readiness_parent_budget_seconds": self.parent_budget_seconds,
            "startup_readiness_governed_process_call_seconds": (self.governed_process_call_seconds),
        }


@dataclass(frozen=True)
class ContractBundle:
    """Validated contract bytes used by one new transaction."""

    directory: Path
    flow: dict[str, JsonValue]
    flow_schema: dict[str, JsonValue]
    answers_schema: dict[str, JsonValue]
    journal_schema: dict[str, JsonValue]
    adapter_schema: dict[str, JsonValue]
    source_revision: str
    contract_digest: str

    @classmethod
    def load(
        cls,
        *,
        source_revision: str,
        directory: Path | None = None,
        expected_digest: str | None = None,
    ) -> ContractBundle:
        root = discover_contract_directory(directory)
        loaded = {name: _load_object(root / name) for name in _CONTRACT_FILENAMES}
        digest = _contract_digest(root)
        if expected_digest is not None and digest != expected_digest:
            raise ContractError(
                "pinned setup contract identity mismatch: "
                f"recorded={expected_digest}, observed={digest}",
                repair=(
                    "Restore the managed target's recorded release bytes; do not "
                    "resume it under formula contracts from another release."
                ),
            )
        bundle = cls(
            directory=root,
            flow=loaded["macos_setup_flow.json"],
            flow_schema=loaded["setup_flow.schema.json"],
            answers_schema=loaded["setup_answers.schema.json"],
            journal_schema=loaded["setup_journal.schema.json"],
            adapter_schema=loaded["setup_adapter_envelope.schema.json"],
            source_revision=source_revision,
            contract_digest=digest,
        )
        bundle.validate()
        return bundle

    def validate(self) -> None:
        validate_contract_bundle(self)

    @property
    def flow_id(self) -> str:
        return str(self.flow["flow_id"])

    @property
    def stages(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "stages")

    @property
    def operations(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "operations")

    @property
    def probes(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "probes")

    @property
    def decisions(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "decisions")

    @property
    def consents(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "consents")

    @property
    def inputs(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "inputs")

    @property
    def dependencies(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "dependencies")

    @property
    def requirements(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "requirements")

    @property
    def components(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "components")

    @property
    def plugins(self) -> dict[str, dict[str, JsonValue]]:
        return _registry(self.flow, "plugins")

    @property
    def completion_probe_ids(self) -> tuple[str, ...]:
        completion = _object(self.flow, "completion")
        return _string_tuple(
            completion.get("required_probe_refs"),
            "completion.required_probe_refs",
        )

    @property
    def start_command(self) -> dict[str, JsonValue]:
        executor_contracts = _object(self.flow, "executor_contracts")
        return _json_object(
            executor_contracts.get("start_command"),
            "executor_contracts.start_command",
        )


def startup_readiness_budget(bundle: ContractBundle) -> StartupReadinessBudget:
    """Return validated startup-readiness authority and consumer lineage."""
    start = bundle.start_command
    source = "executor_contracts.start_command.startup_readiness"
    readiness = _json_object(start.get("startup_readiness"), source)
    reservations = _json_object(
        readiness.get("downstream_reservations"),
        f"{source}.downstream_reservations",
    )
    return StartupReadinessBudget(
        contract_version=_integer(readiness, "contract_version", source),
        contract_digest=bundle.contract_digest,
        source_artifact="macos_setup_flow.json",
        budget_source=_string(readiness, "budget_source", source),
        budget_unit=_string(readiness, "budget_unit", source),
        semantic_scope=_string(readiness, "semantic_scope", source),
        release_signal=_string(readiness, "release_signal", source),
        consumer_probe_purposes=_string_tuple(
            readiness.get("consumer_probe_purposes"),
            f"{source}.consumer_probe_purposes",
        ),
        consumer_probe_refs=_string_tuple(
            readiness.get("consumer_probe_refs"),
            f"{source}.consumer_probe_refs",
        ),
        parent_budget_seconds=_integer(
            start,
            "timeout_seconds",
            "executor_contracts.start_command",
        ),
        governed_process_call_seconds=_integer(
            reservations,
            "governed_process_call_seconds",
            f"{source}.downstream_reservations",
        ),
    )


def discover_contract_directory(explicit: Path | None) -> Path:
    """Find formula-installed contracts or source-checkout originals."""

    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit.expanduser().resolve(strict=False))
    candidates.append(Path(sys.prefix) / "share" / "solet" / "contracts")
    source_root = Path(__file__).resolve().parents[3]
    candidates.append(source_root / "plugins" / "github_midwife_plugin" / "knowledge_base")
    for candidate in candidates:
        if all((candidate / name).is_file() for name in _CONTRACT_FILENAMES):
            return candidate
    rendered = ", ".join(str(candidate) for candidate in candidates)
    raise ContractError(
        f"shared setup contracts are unavailable; checked: {rendered}",
        repair=(
            "Reinstall the formula or pass the reviewed contract directory "
            "in a development checkout."
        ),
    )


def target_contract_directory(target: Path) -> Path:
    """Return the canonical contract directory inside one materialized seed."""

    return target / "plugins" / "github_midwife_plugin" / "knowledge_base"


def _contract_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for name in sorted(_CONTRACT_FILENAMES):
        path = root / name
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise ContractError(f"contract {path} cannot be hashed: {exc}") from exc
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def _load_object(path: Path) -> dict[str, JsonValue]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError(f"contract {path} is unreadable or invalid: {exc}") from exc
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        raise ContractError(f"contract {path} must be one JSON object")
    return raw


def _object(value: dict[str, JsonValue], key: str) -> dict[str, JsonValue]:
    return _json_object(value.get(key), key)


def _json_object(value: JsonValue, label: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ContractError(f"{label} must be an object")
    return value


def _registry(
    value: dict[str, JsonValue],
    key: str,
) -> dict[str, dict[str, JsonValue]]:
    raw = _object(value, key)
    parsed: dict[str, dict[str, JsonValue]] = {}
    for item_id, item in raw.items():
        if not isinstance(item, dict):
            raise ContractError(f"{key}.{item_id} must be an object")
        parsed[item_id] = item
    return parsed


def _string_tuple(value: JsonValue, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ContractError(f"{label} must be a string array")
    return tuple(item for item in value if isinstance(item, str))


def _string(value: dict[str, JsonValue], key: str, label: str) -> str:
    item = value.get(key)
    if not isinstance(item, str):
        raise ContractError(f"{label}.{key} must be a string")
    return item


def _integer(value: dict[str, JsonValue], key: str, label: str) -> int:
    item = value.get(key)
    if isinstance(item, bool) or not isinstance(item, int):
        raise ContractError(f"{label}.{key} must be an integer")
    return item
