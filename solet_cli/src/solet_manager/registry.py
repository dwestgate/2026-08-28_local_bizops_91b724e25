"""Manager-created instance registry and unmanaged-instance discovery."""

from __future__ import annotations

from pathlib import Path

from .errors import InstanceUnmanagedError, StateConflictError, StateError
from .models import SCHEMA_VERSION, InstanceRecord, JsonValue
from .state_io import atomic_write_json, load_json_object

_REGISTRY_KEYS = frozenset({"schema_version", "instances"})
_INSTANCE_KEYS = frozenset(
    {
        "name",
        "target",
        "launcher",
        "seed_repository",
        "seed_tag",
        "seed_commit",
        "seed_tree_hash",
        "profile",
        "flow_id",
        "flow_source_revision",
        "flow_contract_digest",
        "created_at",
        "updated_at",
    }
)
_FORMULA_PATH_MARKERS = ("/Cellar/solet/", "/homebrew/Cellar/solet/")


class InstanceRegistry:
    """Closed registry persisted as one atomic private JSON object."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def list(self) -> tuple[InstanceRecord, ...]:
        return tuple(sorted(self._read().values(), key=lambda item: item.name))

    def get(self, name: str) -> InstanceRecord | None:
        return self._read().get(name)

    def require(self, name: str, *, candidate_target: Path | None = None) -> InstanceRecord:
        record = self.get(name)
        if record is not None:
            return record
        if candidate_target is not None and candidate_target.exists():
            raise InstanceUnmanagedError(
                f"{candidate_target} exists but {name!r} is not manager-created",
                repair="A future 'solet adopt' command will support reviewed adoption; do not edit the registry by hand.",
            )
        raise StateConflictError(f"managed instance {name!r} does not exist")

    def add(self, record: InstanceRecord) -> None:
        _reject_formula_paths(record)
        records = self._read()
        existing = records.get(record.name)
        if existing is not None and existing != record:
            raise StateConflictError(f"registry already contains a different record for {record.name!r}")
        if existing == record:
            return
        records[record.name] = record
        self._write(records)

    def _read(self) -> dict[str, InstanceRecord]:
        raw = load_json_object(self.path, missing_ok=True)
        if raw is None:
            return {}
        if frozenset(raw) != _REGISTRY_KEYS or raw.get("schema_version") != SCHEMA_VERSION:
            raise StateError(f"registry at {self.path} does not match the closed v1 schema")
        values = raw.get("instances")
        if not isinstance(values, dict):
            raise StateError(f"registry instances must be an object at {self.path}")
        parsed: dict[str, InstanceRecord] = {}
        for name, value in values.items():
            if not isinstance(value, dict):
                raise StateError(f"registry entry {name!r} is invalid")
            if frozenset(value) != _INSTANCE_KEYS:
                raise StateError(f"registry entry {name!r} does not match the closed v1 schema")
            try:
                record = InstanceRecord.from_dict(value)
            except (KeyError, TypeError, ValueError) as exc:
                raise StateError(f"registry entry {name!r} is incomplete: {exc}") from exc
            if record.name != name:
                raise StateError(f"registry key/name mismatch for {name!r}")
            _reject_formula_paths(record)
            parsed[name] = record
        return parsed

    def _write(self, records: dict[str, InstanceRecord]) -> None:
        payload: dict[str, JsonValue] = {
            "schema_version": SCHEMA_VERSION,
            "instances": {name: record.to_dict() for name, record in sorted(records.items())},
        }
        atomic_write_json(self.path, payload)


def _reject_formula_paths(record: InstanceRecord) -> None:
    for field_name, value in (("target", record.target), ("launcher", record.launcher)):
        if any(marker in value for marker in _FORMULA_PATH_MARKERS):
            raise StateError(f"registry {field_name} may not persist a formula-keg path: {value}")
