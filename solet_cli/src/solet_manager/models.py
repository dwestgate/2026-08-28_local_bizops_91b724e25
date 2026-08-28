"""Typed public and durable manager records."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Self

MANAGER_VERSION = "0.1.0"
SCHEMA_VERSION = 1

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]


class ExitCode(IntEnum):
    """Stable CLI exit contract."""

    OK = 0
    FAILED = 1
    INVALID = 2
    HUMAN_ACTION = 3


class CheckpointStatus(StrEnum):
    """The complete canonical setup-flow checkpoint vocabulary."""

    PENDING = "pending"
    AWAITING_USER = "awaiting_user"
    CONSENTED = "consented"
    APPLYING = "applying"
    APPLIED = "applied"
    VERIFIED = "verified"
    DECLINED = "declined"
    BLOCKED = "blocked"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"


class TransactionStatus(StrEnum):
    """Deterministic transaction-level roll-up vocabulary."""

    PENDING = "pending"
    AWAITING_USER = "awaiting_user"
    APPLYING = "applying"
    BLOCKED = "blocked"
    FAILED = "failed"
    VERIFIED = "verified"


@dataclass(frozen=True)
class Evidence:
    """Non-secret structured observation returned by a probe or adapter."""

    id: str
    kind: str
    status: str
    summary: str
    observed: JsonValue
    expected: JsonValue
    source: str
    digest: str
    captured_at: str
    sensitivity: str = "public"

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "summary": self.summary,
            "observed": self.observed,
            "expected": self.expected,
            "source": self.source,
            "digest": self.digest,
            "captured_at": self.captured_at,
            "sensitivity": self.sensitivity,
        }

    @classmethod
    def from_dict(cls, value: dict[str, JsonValue]) -> Self:
        return cls(
            id=str(value["id"]),
            kind=str(value["kind"]),
            status=str(value["status"]),
            summary=str(value["summary"]),
            observed=value.get("observed"),
            expected=value.get("expected"),
            source=str(value["source"]),
            digest=str(value["digest"]),
            captured_at=str(value["captured_at"]),
            sensitivity=str(value.get("sensitivity", "public")),
        )


@dataclass(frozen=True)
class CommandResult:
    """Single semantic result consumed by both human and JSON renderers."""

    kind: str
    status: str
    message: str
    exit_code: ExitCode
    error_kind: str | None = None
    repair: str | None = None
    data: dict[str, JsonValue] = field(default_factory=dict)
    evidence: tuple[Evidence, ...] = ()

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": self.kind,
            "status": self.status,
            "message": self.message,
            "exit_code": int(self.exit_code),
            "error_kind": self.error_kind,
            "repair": self.repair,
            "data": self.data,
            "evidence": [item.to_dict() for item in self.evidence],
        }


@dataclass(frozen=True)
class InstanceRecord:
    """Non-secret manager registry entry."""

    name: str
    target: str
    launcher: str
    seed_repository: str
    seed_tag: str
    seed_commit: str
    seed_tree_hash: str
    profile: str
    flow_id: str
    flow_source_revision: str
    flow_contract_digest: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "target": self.target,
            "launcher": self.launcher,
            "seed_repository": self.seed_repository,
            "seed_tag": self.seed_tag,
            "seed_commit": self.seed_commit,
            "seed_tree_hash": self.seed_tree_hash,
            "profile": self.profile,
            "flow_id": self.flow_id,
            "flow_source_revision": self.flow_source_revision,
            "flow_contract_digest": self.flow_contract_digest,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, value: dict[str, JsonValue]) -> Self:
        required = (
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
        )
        return cls(**{key: str(value[key]) for key in required})
