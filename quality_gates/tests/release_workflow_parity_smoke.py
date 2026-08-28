"""Prove the release workflow invokes the canonical staging script.

This smoke is deliberately private to the development checkout.  The public
payload's staging smoke exercises ``stage_release.py`` directly because the
payload correctly excludes this checkout's CI workflow.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

_REPOSITORY = Path(__file__).resolve().parents[2]
_SCRIPT = _REPOSITORY / "solet_cli" / "homebrew" / "scripts" / "stage_release.py"
_WORKFLOW = _REPOSITORY / ".github" / "workflows" / "release-payload-stage.yml"
_RELEASE_TAG = "release-2026-08-23"
_MANAGER_REPOSITORY = "https://github.com/solet-public/homebrew-tap.git"
_MANAGER_RELEASE_TAG = "manager-v0.1.0-r0"
_MANAGER_SOURCE_REPOSITORY = "https://github.com/solet-public/solet.git"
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
            "GIT_AUTHOR_NAME": "release-workflow-parity-smoke",
            "GIT_AUTHOR_EMAIL": "release-workflow-parity-smoke@example.invalid",
            "GIT_COMMITTER_NAME": "release-workflow-parity-smoke",
            "GIT_COMMITTER_EMAIL": "release-workflow-parity-smoke@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    )


def _build_seed_fixture(root: Path) -> Path:
    checkout = root / "seed-checkout"
    checkout.mkdir()
    for name in ("LICENSE", "NOTICE"):
        (checkout / name).write_bytes((_REPOSITORY / name).read_bytes())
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


def _workflow_stage_argv(checkout: Path, output_root: Path) -> list[str]:
    """Materialize the real workflow staging command for the local fixture."""
    lines = _WORKFLOW.read_text(encoding="utf-8").splitlines()
    step_index = _required_line_index(
        lines,
        "- name: Stage the release payload",
        start=0,
        label="workflow has the release-payload staging step",
    )
    run_index = _required_line_index(
        lines,
        "run: |",
        start=step_index + 1,
        label="workflow staging step has a shell run block",
    )
    command_lines = _indented_block(lines, run_index)
    _check(bool(command_lines), "workflow staging run block is non-empty")
    command = "\n".join(command_lines).replace("\\\n", " ")
    argv = shlex.split(command)
    expected_prefix = ["python3", "solet_cli/homebrew/scripts/stage_release.py"]
    _check(argv[:2] == expected_prefix, "workflow invokes the canonical staging script")
    if argv[:2] != expected_prefix:
        raise AssertionError(f"unexpected workflow staging command: {argv}")
    substitutions = {
        ".": str(checkout),
        "seed-checkout": str(checkout),
        "${{ inputs.release_tag }}": _RELEASE_TAG,
        "${{ inputs.manager_repository }}": _MANAGER_REPOSITORY,
        "${{ inputs.manager_release_tag }}": _MANAGER_RELEASE_TAG,
        "${{ inputs.manager_source_repository }}": _MANAGER_SOURCE_REPOSITORY,
        "${{ inputs.formula_revision }}": "0",
        "$RUNNER_TEMP/staged-release": str(output_root),
    }
    return [
        sys.executable,
        str(_SCRIPT),
        *(substitutions.get(value, value) for value in argv[2:]),
    ]


def _required_line_index(
    lines: list[str], expected: str, *, start: int, label: str
) -> int:
    index = next(
        (position for position in range(start, len(lines)) if lines[position].strip() == expected),
        None,
    )
    _check(index is not None, label)
    if index is None:
        raise AssertionError(label)
    return index


def _indented_block(lines: list[str], header_index: int) -> list[str]:
    header_indent = len(lines[header_index]) - len(lines[header_index].lstrip())
    block: list[str] = []
    for line in lines[header_index + 1 :]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= header_indent:
            break
        block.append(line.strip())
    return block


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        checkout = _build_seed_fixture(root)
        output_root = root / "staged-release"
        result = subprocess.run(
            _workflow_stage_argv(checkout, output_root),
            check=False,
            capture_output=True,
            text=True,
        )
        _check(result.returncode == 0, f"workflow staging command failed: {result.stderr}")
        _check(
            (output_root / "release_metadata.json").is_file(),
            "workflow staging command writes release metadata",
        )
    print(f"release_workflow_parity_smoke: {_checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
