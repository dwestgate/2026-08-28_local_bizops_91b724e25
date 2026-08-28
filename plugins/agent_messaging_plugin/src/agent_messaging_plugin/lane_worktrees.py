"""Hermetic per-lane Git worktree provisioning owned by the spawn path.

Workers never invoke this module against the source checkout.  The lifecycle spawn
and retirement paths call it on their behalf; Git-Controller remains the only
actor that stages, commits, merges, or otherwise mutates a lane worktree's Git
state.  Every teardown targets one derived path, never a glob or ``prune``.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_GIT_ENV_PREFIX = "GIT_"
_GIT_ENV_EXCEPTIONS = frozenset({"GIT_CONFIG_NOSYSTEM"})


class LaneWorktreeError(RuntimeError):
    """A requested worktree cannot be safely provisioned or removed."""


@dataclass(frozen=True, slots=True)
class LaneWorktree:
    """One deterministic lane branch and its isolated working directory."""

    repo_root: Path
    root: Path
    path: Path
    branch: str


GitRun = Callable[..., subprocess.CompletedProcess[str]]


def lane_worktree_root(repo_root: Path) -> Path:
    """Return the dedicated sibling directory used only by lane worktrees."""
    root = repo_root.resolve()
    return root.parent / f"{root.name}_lane_worktrees"


def lane_worktree_for(
    repo_root: Path,
    *,
    role_name: str,
    agent_instance_id: str,
) -> LaneWorktree:
    """Derive the one safe worktree path and branch for a spawned lane."""
    _require_component("role_name", role_name)
    _require_component("agent_instance_id", agent_instance_id)
    resolved_repo = repo_root.resolve()
    root = lane_worktree_root(resolved_repo)
    path = root / f"{role_name}--{agent_instance_id}"
    _assert_under_root(path, root)
    return LaneWorktree(
        repo_root=resolved_repo,
        root=root,
        path=path,
        branch=f"lane/{role_name}/{agent_instance_id}",
    )


def provision_lane_worktree(
    worktree: LaneWorktree,
    *,
    run: GitRun = subprocess.run,
    environment: Mapping[str, str] | None = None,
) -> Path:
    """Create one branch/worktree and link its interpreter from the source tree.

    The caller must be the trusted spawn path.  The source checkout is never
    changed by a worker; this function delegates Git mutations only to that
    caller's process.  A partial provision is removed by its exact path.
    """
    _assert_worktree_shape(worktree)
    shared_venv = worktree.repo_root / ".venv"
    if not shared_venv.is_dir():
        raise LaneWorktreeError(f"shared venv is missing: {shared_venv}")
    if worktree.path.exists():
        raise LaneWorktreeError(f"lane worktree path already exists: {worktree.path}")
    worktree.root.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        _run_git(
            worktree.repo_root,
            ("worktree", "add", "-b", worktree.branch, str(worktree.path), "HEAD"),
            run=run,
            environment=environment,
        )
        created = True
        (worktree.path / ".venv").symlink_to(shared_venv, target_is_directory=True)
    except (OSError, LaneWorktreeError) as exc:
        if created:
            _remove_exact_worktree(worktree, run=run, environment=environment, suppress=True)
        raise LaneWorktreeError(f"lane worktree provisioning failed: {exc}") from exc
    return worktree.path


def remove_lane_worktree(
    worktree: LaneWorktree,
    *,
    run: GitRun = subprocess.run,
    environment: Mapping[str, str] | None = None,
) -> None:
    """Remove exactly one clean lane worktree; preserve its branch forever."""
    _assert_worktree_shape(worktree)
    _remove_exact_worktree(worktree, run=run, environment=environment, suppress=False)


def sweep_orphaned_lane_worktrees(
    repo_root: Path,
    *,
    active_paths: Iterable[Path],
    run: GitRun = subprocess.run,
    environment: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Remove registered, inactive worktrees under the dedicated lane root only.

    This deliberately does not call ``git worktree prune``.  An existing
    directory that Git no longer lists is left untouched and reported by the
    caller instead of being guessed to be disposable.
    """
    root = lane_worktree_root(repo_root)
    if not root.exists():
        return ()
    active = {path.resolve() for path in active_paths}
    registered = _registered_worktree_paths(
        repo_root.resolve(), run=run, environment=environment,
    )
    removed: list[Path] = []
    for candidate in sorted(root.iterdir()):
        if not candidate.is_dir():
            continue
        _assert_under_root(candidate, root)
        resolved = candidate.resolve()
        if resolved in active:
            continue
        if resolved not in registered:
            continue
        worktree = LaneWorktree(
            repo_root=repo_root.resolve(), root=root.resolve(), path=resolved, branch="",
        )
        _remove_exact_worktree(worktree, run=run, environment=environment, suppress=False)
        removed.append(resolved)
    return tuple(removed)


def worktree_pythonpath(worktree_path: Path, existing: str = "") -> str:
    """Anchor imports in the lane tree before any inherited PYTHONPATH entries."""
    root = worktree_path.resolve()
    if not root.is_dir():
        raise LaneWorktreeError(f"worktree root is missing: {root}")
    return os.pathsep.join(part for part in (str(root), existing) if part)


def spawn_worktree_cwd(value: object, fallback: Path) -> Path:
    """Resolve a spawn's explicit lane root or retain the adapter's default."""
    raw = str(value or "").strip()
    root = Path(raw).resolve() if raw else fallback.resolve()
    if not root.is_dir() or (raw and not (root / ".git").exists()):
        raise LaneWorktreeError(f"spawn worktree is not a Git checkout: {root}")
    return root


def _require_component(label: str, value: str) -> None:
    if not _SAFE_COMPONENT.fullmatch(value):
        raise LaneWorktreeError(f"{label} must match {_SAFE_COMPONENT.pattern}: {value!r}")


def _assert_worktree_shape(worktree: LaneWorktree) -> None:
    if not (worktree.repo_root / ".git").exists():
        raise LaneWorktreeError(f"repo root is not a Git checkout: {worktree.repo_root}")
    _assert_under_root(worktree.path, worktree.root)


def _assert_under_root(candidate: Path, root: Path) -> None:
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise LaneWorktreeError(f"worktree path escapes dedicated root: {candidate}") from exc


def _run_git(
    repo_root: Path,
    arguments: tuple[str, ...],
    *,
    run: GitRun,
    environment: Mapping[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    result = run(
        ("git", "-C", str(repo_root), *arguments),
        check=False,
        capture_output=True,
        text=True,
        env=_git_environment(environment),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise LaneWorktreeError(f"git {' '.join(arguments)} failed: {detail}")
    return result


def _git_environment(environment: Mapping[str, str] | None) -> dict[str, str]:
    """Use supplied hermetic test environment without inherited Git redirection."""
    source = os.environ if environment is None else environment
    return {
        key: value
        for key, value in source.items()
        if not key.startswith(_GIT_ENV_PREFIX) or key in _GIT_ENV_EXCEPTIONS
    }


def _remove_exact_worktree(
    worktree: LaneWorktree,
    *,
    run: GitRun,
    environment: Mapping[str, str] | None,
    suppress: bool,
) -> None:
    if not worktree.path.exists():
        return
    try:
        _remove_shared_venv_link(worktree)
        _run_git(
            worktree.repo_root,
            ("worktree", "remove", str(worktree.path)),
            run=run,
            environment=environment,
        )
    except LaneWorktreeError:
        if not suppress:
            raise


def _remove_shared_venv_link(worktree: LaneWorktree) -> None:
    """Discard only the provisioning-owned venv link before clean teardown."""
    link = worktree.path / ".venv"
    if not link.exists() and not link.is_symlink():
        return
    shared_venv = (worktree.repo_root / ".venv").resolve()
    if not link.is_symlink() or link.resolve() != shared_venv:
        raise LaneWorktreeError(f"refusing to remove non-provisioned venv entry: {link}")
    link.unlink()


def _registered_worktree_paths(
    repo_root: Path,
    *,
    run: GitRun,
    environment: Mapping[str, str] | None,
) -> set[Path]:
    result = _run_git(
        repo_root, ("worktree", "list", "--porcelain"), run=run, environment=environment,
    )
    return {
        Path(line.removeprefix("worktree ")).resolve()
        for line in result.stdout.splitlines()
        if line.startswith("worktree ")
    }
