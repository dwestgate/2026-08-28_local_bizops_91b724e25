"""Installation acceptance oracle over the pinned flow probes."""

from __future__ import annotations

from pathlib import Path

from .adapters import AdapterRegistry, resolve_long_lived_python
from .completion_verifier import run_completion_probes
from .contracts import ContractBundle, target_contract_directory
from .errors import StateConflictError
from .models import CommandResult, ExitCode, InstanceRecord, JsonValue
from .paths import ManagerPaths
from .registry import InstanceRegistry
from .state_io import instance_lock
from .transaction import Transaction, load_transaction, write_transaction


class InstallationDoctor:
    def __init__(self, *, paths: ManagerPaths, contract_directory: Path | None) -> None:
        self.paths = paths
        # Kept only for CLI compatibility. Managed doctor must never use the
        # formula/current explicit directory for an old instance.
        self.contract_directory = contract_directory
        self.registry = InstanceRegistry(paths.registry_path)

    def run(self, name: str) -> CommandResult:
        record = self.registry.require(name)
        target = Path(record.target)
        with instance_lock(self.paths.lock_path(name), create=True):
            transaction, bundle, adapter_registry = _doctor_context(
                self.paths,
                name,
                record,
                target,
            )
            transaction, checks = run_completion_probes(
                bundle,
                transaction,
                adapter_registry,
                self.paths,
            )
            transaction = transaction.with_result_kind(
                "doctor_verified"
                if transaction.status.value == "verified"
                else "doctor_incomplete"
            )
            write_transaction(self.paths.transaction_path(name), transaction)
        return _doctor_result(name, transaction, checks)


def _doctor_context(
    paths: ManagerPaths,
    name: str,
    record: InstanceRecord,
    target: Path,
) -> tuple[Transaction, ContractBundle, AdapterRegistry]:
    transaction = load_transaction(paths.transaction_path(name))
    if transaction is None:
        raise StateConflictError(
            f"managed instance {name!r} lacks its transaction journal"
        )
    if (
        transaction.target != record.target
        or transaction.flow_source_revision != record.flow_source_revision
        or transaction.flow_contract_digest != record.flow_contract_digest
    ):
        raise StateConflictError("registry and transaction pinned identities differ")
    bundle = ContractBundle.load(
        source_revision=record.flow_source_revision,
        directory=target_contract_directory(target),
        expected_digest=record.flow_contract_digest,
    )
    registry = AdapterRegistry(
        target=target,
        base_python=resolve_long_lived_python(),
    )
    return transaction, bundle, registry


def _doctor_result(
    name: str,
    transaction: Transaction,
    checks: list[JsonValue],
) -> CommandResult:
    verified = transaction.status.value == "verified"
    failed = transaction.status.value == "failed"
    verified_count = sum(
        1
        for item in checks
        if isinstance(item, dict) and item.get("status") == "verified"
    )
    return CommandResult(
        kind="installation_doctor",
        status=transaction.status.value,
        message=(
            "Installation doctor "
            + (
                "verified every required check"
                if verified
                else "did not verify every required check"
            )
            + f" for {name!r}."
        ),
        exit_code=(
            ExitCode.OK
            if verified
            else ExitCode.FAILED
            if failed
            else ExitCode.HUMAN_ACTION
        ),
        error_kind=None if verified else "doctor_incomplete",
        repair=(
            None
            if verified
            else "Repair the listed required checks and rerun doctor."
        ),
        data={
            "name": name,
            "checks": checks,
            "required_count": len(checks),
            "verified_count": verified_count,
            "transaction_status": transaction.status.value,
            "flow_contract_digest": transaction.flow_contract_digest,
        },
    )
