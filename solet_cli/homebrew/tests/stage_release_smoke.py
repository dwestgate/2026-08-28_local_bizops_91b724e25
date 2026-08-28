"""Focused no-network smoke for the release-payload staging script.

Builds a throwaway local git fixture standing in for a checked-out seed
release, runs ``stage_release.py`` against it twice, and checks: the payload
archive excludes the rendered lock file, the checksum in the metadata
matches the archive's real bytes, the render step's own invariants still
hold, and staging the same commit twice is byte-for-byte reproducible. No
network access, no GitHub, no git mutation of the real checkout.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "stage_release.py"
_CANONICAL_SEED_REPOSITORY = "https://github.com/solet-public/macos-bizops.git"
_CANONICAL_SEED_PROFILE = "macos-bizops"
_RELEASE_TAG = "release-2026-08-23"
_MANAGER_REPOSITORY = "https://github.com/solet-public/homebrew-tap.git"
_MANAGER_RELEASE_TAG = "manager-v0.1.0-r0"
_MANAGER_SOURCE_REPOSITORY = "https://github.com/solet-public/solet.git"
_OTHER_SEED_REPOSITORY = "https://github.com/solet-public/macos-samantha.git"
_OTHER_SEED_PROFILE = "macos-samantha"
_FIXTURE_LICENSE = b"fixture Apache-2.0 license\n"
_FIXTURE_NOTICE = b"fixture notice\n"
_checks = 0


def _check(condition: object, label: str) -> None:
    global _checks
    _checks += 1
    if not condition:
        raise AssertionError(label)


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "stage-release-smoke",
            "GIT_AUTHOR_EMAIL": "stage-release-smoke@example.invalid",
            "GIT_COMMITTER_NAME": "stage-release-smoke",
            "GIT_COMMITTER_EMAIL": "stage-release-smoke@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    )


def _build_seed_fixture(root: Path) -> Path:
    """A minimal committed tree carrying only what stage_release.py needs."""
    checkout = root / "seed-checkout"
    checkout.mkdir()
    (checkout / "LICENSE").write_bytes(_FIXTURE_LICENSE)
    (checkout / "NOTICE").write_bytes(_FIXTURE_NOTICE)
    (checkout / "solet_cli" / "homebrew").mkdir(parents=True)
    (checkout / "solet_cli" / "pyproject.toml").write_text(
        '[project]\nname = "solet-cli"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (checkout / "solet_cli" / "src.marker").write_text("manager source\n", encoding="utf-8")
    (checkout / "solet_cli" / "homebrew" / "seed.lock.json.template").write_text(
        "{}\n", encoding="utf-8"
    )
    contracts = checkout / "plugins" / "github_midwife_plugin" / "knowledge_base"
    contracts.mkdir(parents=True)
    for name in (
        "macos_setup_flow.json",
        "setup_flow.schema.json",
        "setup_answers.schema.json",
        "setup_journal.schema.json",
        "setup_adapter_envelope.schema.json",
    ):
        (contracts / name).write_text("{}\n", encoding="utf-8")

    _run_git(checkout, "init", "-q")
    _run_git(checkout, "add", "-A")
    _run_git(checkout, "commit", "-q", "-m", "seed fixture")
    _run_git(checkout, "tag", _RELEASE_TAG)
    return checkout


def _stage(checkout: Path, output_root: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--seed-checkout",
            str(checkout),
            "--release-tag",
            _RELEASE_TAG,
            "--seed-repository",
            _CANONICAL_SEED_REPOSITORY,
            "--seed-profile",
            _CANONICAL_SEED_PROFILE,
            "--manager-repository",
            _MANAGER_REPOSITORY,
            "--manager-release-tag",
            _MANAGER_RELEASE_TAG,
            "--manager-checkout",
            str(checkout),
            "--manager-source-repository",
            _MANAGER_SOURCE_REPOSITORY,
            "--formula-revision",
            "0",
            "--output-root",
            str(output_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    _check(result.returncode == 0, f"stage_release.py failed: {result.stderr}")


def _stage_lock_only(checkout: Path, output_root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--seed-checkout",
            str(checkout),
            "--release-tag",
            _RELEASE_TAG,
            "--seed-repository",
            _OTHER_SEED_REPOSITORY,
            "--seed-profile",
            _OTHER_SEED_PROFILE,
            "--lock-only",
            "--output-root",
            str(output_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def _payload_archive_path(output_root: Path) -> Path:
    payload_dir = output_root / "payload"
    archives = sorted(payload_dir.glob("solet-*.tar.gz"))
    _check(len(archives) == 1, f"exactly one payload archive staged, found {archives}")
    return archives[0]


def _check_metadata(
    metadata: dict[str, object],
    expected_commit: str,
    expected_tree: str,
    expected_manager_commit: str,
    expected_manager_tree: str,
) -> None:
    _check(metadata["seed_repository"] == _CANONICAL_SEED_REPOSITORY, "canonical repository")
    _check(metadata["seed_release_tag"] == _RELEASE_TAG, "tag carried through")
    _check(metadata["seed_commit"] == expected_commit, "commit resolved from the tag")
    _check(metadata["seed_tree_hash"] == expected_tree, "tree hash resolved from the commit")
    _check(
        metadata["manager_source_repository"] == _MANAGER_SOURCE_REPOSITORY,
        "manager source repository is carried through",
    )
    _check(
        metadata["manager_source_commit"] == expected_manager_commit,
        "manager source commit resolved from the manager checkout",
    )
    _check(
        metadata["manager_source_tree_hash"] == expected_manager_tree,
        "manager source tree hash resolved from the manager checkout",
    )
    _check(
        metadata["manager_url"]
        == "https://github.com/solet-public/homebrew-tap/releases/download/"
        f"{_MANAGER_RELEASE_TAG}/solet-0.1.0.tar.gz",
        "manager_url carries the independent public manager repository and tag",
    )


def _check_archive(archive_path: Path, metadata: dict[str, object]) -> str:
    real_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    _check(
        metadata["release_archive_sha256"] == real_sha256,
        "declared checksum matches the payload archive's real bytes",
    )
    with tarfile.open(archive_path, mode="r:gz") as archive:
        names = set(archive.getnames())
        license_member = archive.extractfile("LICENSE") if "LICENSE" in names else None
        notice_member = archive.extractfile("NOTICE") if "NOTICE" in names else None
        distributed_license = license_member.read() if license_member is not None else None
        distributed_notice = notice_member.read() if notice_member is not None else None
    _check(
        "solet_cli/src.marker" in names
        and "plugins/github_midwife_plugin/knowledge_base/macos_setup_flow.json" in names,
        "payload carries the manager source and the setup contracts",
    )
    _check(
        "solet_cli/homebrew/seed.lock.json" not in names,
        "payload excludes the rendered lock — it ships in the tap, not the download, "
        "or the checksum would describe an archive that contains its own checksum",
    )
    _check(
        distributed_license is not None
        and distributed_license == _FIXTURE_LICENSE,
        "payload carries the fixture LICENSE byte-for-byte",
    )
    _check(
        distributed_notice is not None
        and distributed_notice == _FIXTURE_NOTICE,
        "payload carries the fixture NOTICE byte-for-byte",
    )
    return real_sha256


def _check_rendered_outputs(output_root: Path, real_sha256: str) -> None:
    formula = (output_root / "Formula" / "solet.rb").read_text(encoding="utf-8")
    lock = json.loads(
        (output_root / "solet_cli" / "homebrew" / "seed.lock.json").read_text(
            encoding="utf-8"
        )
    )
    _check(str(real_sha256) in formula, "rendered formula carries the real checksum")
    _check(lock["archive_sha256"] == real_sha256, "rendered lock carries the real checksum")
    _check(
        "Pathname(__dir__)" in formula
        and "buildpath" not in formula.split("seed.lock")[0][-80:],
        "formula installs the lock from the tap directory, not the downloaded payload",
    )


def _check_lock_only(
    checkout: Path,
    output_root: Path,
    expected_commit: str,
    expected_tree: str,
) -> None:
    result = _stage_lock_only(checkout, output_root)
    _check(result.returncode == 0, f"stage_release.py --lock-only failed: {result.stderr}")
    _check(not (output_root / "payload").exists(), "--lock-only builds no payload archive")
    _check(not (output_root / "Formula").exists(), "--lock-only renders no Formula")
    lock = json.loads((output_root / "seed.lock.json").read_text(encoding="utf-8"))
    _check(
        lock["repository"] == _OTHER_SEED_REPOSITORY
        and lock["profile"] == _OTHER_SEED_PROFILE
        and lock["release_tag"] == _RELEASE_TAG,
        "--lock-only lock carries the given (repository, profile, tag), "
        "not the canonical seed's",
    )
    _check(
        lock["commit"] == expected_commit and lock["tree_hash"] == expected_tree,
        "--lock-only resolves commit/tree_hash from real git, same core as the full path",
    )
    _check(
        "archive_sha256" not in lock,
        "--lock-only omits archive_sha256 entirely — absence, not a placeholder value",
    )


def _check_refused_invocation(checkout: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--seed-checkout",
            str(checkout),
            "--release-tag",
            _RELEASE_TAG,
            "--seed-repository",
            _CANONICAL_SEED_REPOSITORY,
            "--seed-profile",
            _CANONICAL_SEED_PROFILE,
            "--manager-repository",
            _MANAGER_REPOSITORY,
            "--manager-release-tag",
            _MANAGER_RELEASE_TAG,
            "--manager-checkout",
            str(checkout),
            "--manager-source-repository",
            _MANAGER_SOURCE_REPOSITORY,
            "--output-root",
            str(checkout / "refused-output"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    _check(
        result.returncode != 0
        and "--output-root must be outside every source tree" in result.stderr,
        f"stage_release.py refuses an output root inside its source tree: {result.stderr}",
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        checkout = _build_seed_fixture(root)
        expected_commit = _run_git(checkout, "rev-parse", "HEAD").stdout.strip()
        expected_tree = _run_git(checkout, "rev-parse", "HEAD^{tree}").stdout.strip()
        expected_manager_commit = expected_commit
        expected_manager_tree = expected_tree

        output_a = root / "stage-a"
        _stage(checkout, output_a)

        metadata = json.loads((output_a / "release_metadata.json").read_text(encoding="utf-8"))
        _check_metadata(
            metadata,
            expected_commit,
            expected_tree,
            expected_manager_commit,
            expected_manager_tree,
        )
        archive_path = _payload_archive_path(output_a)
        real_sha256 = _check_archive(archive_path, metadata)
        _check_rendered_outputs(output_a, real_sha256)

        output_b = root / "stage-b"
        _stage(checkout, output_b)
        archive_path_b = _payload_archive_path(output_b)
        _check(
            archive_path.read_bytes() == archive_path_b.read_bytes(),
            "staging the same commit twice is byte-for-byte reproducible",
        )

        _check_lock_only(checkout, root / "stage-lock-only", expected_commit, expected_tree)
        _check_refused_invocation(checkout)

    print(f"stage_release_smoke: {_checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
