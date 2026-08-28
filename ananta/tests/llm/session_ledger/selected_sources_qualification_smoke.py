#!/usr/bin/env python3
"""Hermetic contract smoke for selected-session-source qualification."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO / "ananta/src"))
sys.path.insert(0, str(_REPO / "solet_cli/src"))

from ananta.services.session_ledger_service.selected_sources import (  # noqa: E402
    SelectedSourceRecord,
    load_selected_source_record,
    qualify_selected_sources,
)
from solet_manager.contracts import ContractBundle, target_contract_directory  # noqa: E402
from solet_manager.paths import ManagerPaths  # noqa: E402
from solet_manager.release_lock import SeedLock  # noqa: E402
from solet_manager.transaction import Transaction, canonical_sha256, write_transaction  # noqa: E402


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _record(*, target: Path) -> SelectedSourceRecord:
    answers = {
        "decisions": {"session_sources": ["codex_local"]},
        "consents": {
            "codex_session_ingestion_consent": True,
            "claude_session_ingestion_consent": False,
        },
    }
    return SelectedSourceRecord(
        record_source="manager_transaction",
        target=str(target),
        name="newborn",
        answers=answers,
        answers_fingerprint=canonical_sha256(answers),
    )


def test_selected_and_declined_sources_are_separate() -> None:
    with tempfile.TemporaryDirectory(prefix="selected-sources-") as temporary:
        target = Path(temporary).resolve()
        answers = {
        "decisions": {"session_sources": ["codex_local"]},
            "consents": {
                "codex_session_ingestion_consent": True,
                "claude_session_ingestion_consent": False,
            },
        }
        fingerprint = canonical_sha256(answers)
        outcome = qualify_selected_sources(
            target=target,
            name="newborn",
            requested_answers_fingerprint=fingerprint,
            record=_record(target=target),
            registered_source_kinds={"codex_local"},
            backfill_counts={"codex_local": 3, "claude_code_local": 0},
            retrieval_by_kind={"codex_local": True, "claude_code_local": False},
        )
    _check(outcome["target_identity_matched"] is True, "target identity matches")
    _check(outcome["answers_fingerprint_matched"] is True, "fingerprint matches")
    _check(outcome["record_source"] == "manager_transaction", "honest provenance")
    rows = outcome["sources"]
    _check(
        rows == [
            {
                "source": "codex_local",
                "selected": True,
                "consented": True,
                "registered": True,
                "backfill_count": 3,
                "retrieval_ok": True,
            },
            {
                "source": "claude_local",
                "selected": False,
                "consented": False,
                "registered": False,
                "backfill_count": 0,
                "retrieval_ok": False,
            },
        ],
        f"unexpected source qualification rows: {rows!r}",
    )


def test_fingerprint_mismatch_withholds_selection_claims() -> None:
    with tempfile.TemporaryDirectory(prefix="selected-sources-") as temporary:
        target = Path(temporary).resolve()
        outcome = qualify_selected_sources(
            target=target,
            name="newborn",
            requested_answers_fingerprint="sha256:" + "0" * 64,
            record=_record(target=target),
            registered_source_kinds={"codex_local"},
            backfill_counts={"codex_local": 3},
            retrieval_by_kind={"codex_local": True},
        )
    _check(outcome["answers_fingerprint_matched"] is False, "mismatch is visible")
    _check(outcome["qualification_reason"] == "answers_fingerprint_mismatch", "typed mismatch")
    _check(outcome["sources"] == [], "untrusted answers produce no selection claims")


def test_manager_transaction_loader_is_schema_validated() -> None:
    with tempfile.TemporaryDirectory(prefix="selected-sources-") as temporary:
        root = Path(temporary).resolve()
        target = root / "target"
        contracts = target_contract_directory(target)
        shutil.copytree(_REPO / "plugins/github_midwife_plugin/knowledge_base", contracts)
        bundle = ContractBundle.load(source_revision="a" * 40, directory=contracts)
        answers = {
            "schema_version": 1,
            "flow_id": "macos.repository_setup",
            "flow_source_revision": "a" * 40,
            "name": "newborn",
            "target": str(target),
            "public_inputs": {},
            "decisions": {
                "setup_profile": "macos-bizops",
                "session_sources": ["codex_local"],
            },
            "consents": {
                "codex_session_ingestion_consent": True,
                "claude_session_ingestion_consent": False,
            },
            "resolution_evidence": [],
        }
        transaction = Transaction.create(
            name="newborn",
            target=target,
            input_fingerprint="sha256:" + "2" * 64,
            answers=answers,
            seed=SeedLock(
                "https://example.invalid/seed.git",
                "release-fixture",
                "a" * 40,
                "b" * 40,
                "c" * 64,
                "fixture",
            ),
            flow_id=bundle.flow_id,
            flow_source_revision=bundle.source_revision,
            flow_contract_digest=bundle.contract_digest,
            stage_ids=tuple(bundle.stages),
            completion_probe_ids=bundle.completion_probe_ids,
        )
        prior_home = os.environ.get("SOLET_HOME")
        os.environ["SOLET_HOME"] = str(root / "manager")
        try:
            write_transaction(ManagerPaths.resolve().transaction_path("newborn"), transaction)
            loaded = load_selected_source_record(target=target, name="newborn")
        finally:
            if prior_home is None:
                del os.environ["SOLET_HOME"]
            else:
                os.environ["SOLET_HOME"] = prior_home
    _check(loaded.record_source == "manager_transaction", "manager record provenance")
    _check(loaded.answers_fingerprint == canonical_sha256(answers), "loader preserves fingerprint")


def main() -> int:
    test_selected_and_declined_sources_are_separate()
    test_fingerprint_mismatch_withholds_selection_claims()
    test_manager_transaction_loader_is_schema_validated()
    print("selected_sources_qualification_smoke: 13 checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
