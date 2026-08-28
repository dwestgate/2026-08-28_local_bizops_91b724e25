"""Behavioral proof for per-lane worktree isolation and exact teardown."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from agent_messaging_plugin.lane_worktrees import (  # noqa: E402
    LaneWorktreeError,
    lane_worktree_for,
    provision_lane_worktree,
    remove_lane_worktree,
    sweep_orphaned_lane_worktrees,
    worktree_pythonpath,
)


def _environment(root: Path) -> dict[str, str]:
    """A Git environment that cannot redirect the fixture into a real checkout."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_")
    } | {
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def _run_git(root: Path, *arguments: str, environment: dict[str, str]) -> str:
    root = root.resolve()
    assert root.is_relative_to(root.parent), root
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout


def _fixture(root: Path, environment: dict[str, str]) -> Path:
    repo = root / "fixture-repo"
    repo.mkdir(parents=True)
    _run_git(repo, "init", "--initial-branch", "master", environment=environment)
    _run_git(repo, "config", "user.email", "fixture@example.invalid", environment=environment)
    _run_git(repo, "config", "user.name", "fixture", environment=environment)
    (repo / ".venv").mkdir()
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _run_git(repo, "add", "tracked.txt", environment=environment)
    _run_git(repo, "commit", "-m", "fixture base", environment=environment)
    return repo


def _assert_shared_dirt_isolation(root: Path, environment: dict[str, str]) -> int:
    repo = _fixture(root, environment)
    lane = lane_worktree_for(
        repo, role_name="lane-isolation", agent_instance_id="agi-isolation",
    )
    provision_lane_worktree(lane, environment=environment)
    (repo / "shared-only.txt").write_text("shared dirt\n", encoding="utf-8")
    assert not (lane.path / "shared-only.txt").exists()
    (lane.path / "lane-only.txt").write_text("lane bytes\n", encoding="utf-8")
    _run_git(lane.path, "add", "lane-only.txt", environment=environment)
    _run_git(lane.path, "commit", "-m", "lane commit", environment=environment)
    committed = _run_git(lane.path, "show", "--format=", "--name-only", "HEAD", environment=environment)
    assert committed.splitlines() == ["lane-only.txt"], committed
    assert (lane.path / ".venv").is_symlink()
    assert worktree_pythonpath(lane.path, "inherited") == os.pathsep.join(
        (str(lane.path.resolve()), "inherited"),
    )
    remove_lane_worktree(lane, environment=environment)
    assert not lane.path.exists()
    _run_git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{lane.branch}", environment=environment)
    return 6


def _assert_red_pre_fix_shape(root: Path, environment: dict[str, str]) -> int:
    repo = _fixture(root, environment)
    lane = lane_worktree_for(repo, role_name="lane-red", agent_instance_id="agi-red")
    provision_lane_worktree(lane, environment=environment)
    (repo / "shared-only.txt").write_text("shared dirt\n", encoding="utf-8")
    failed = False
    try:
        assert (lane.path / "shared-only.txt").exists(), "red: shared dirt leaked into lane tree"
    except AssertionError:
        failed = True
    assert failed, "the red proof must fail when it expects shared dirt in the worktree"
    remove_lane_worktree(lane, environment=environment)
    return 2


def _assert_sweep_is_exact(root: Path, environment: dict[str, str]) -> int:
    repo = _fixture(root, environment)
    live = lane_worktree_for(repo, role_name="lane-live", agent_instance_id="agi-live")
    orphan = lane_worktree_for(repo, role_name="lane-orphan", agent_instance_id="agi-orphan")
    provision_lane_worktree(live, environment=environment)
    provision_lane_worktree(orphan, environment=environment)
    removed = sweep_orphaned_lane_worktrees(
        repo, active_paths=(live.path,), environment=environment,
    )
    assert removed == (orphan.path.resolve(),), removed
    assert live.path.exists()
    _run_git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{orphan.branch}", environment=environment)
    remove_lane_worktree(live, environment=environment)
    return 4


def _assert_path_refusals(root: Path) -> int:
    repo = root / "not-a-repo"
    repo.mkdir(parents=True)
    try:
        lane_worktree_for(repo, role_name="../../escape", agent_instance_id="agi-ok")
    except LaneWorktreeError:
        return 1
    raise AssertionError("unsafe role name must fail before any Git command")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="lane-worktrees-") as temporary:
        root = Path(temporary).resolve()
        environment = _environment(root)
        checks = _assert_red_pre_fix_shape(root / "red", environment)
        checks += _assert_shared_dirt_isolation(root / "green", environment)
        checks += _assert_sweep_is_exact(root / "sweep", environment)
        checks += _assert_path_refusals(root / "refusal")
    print(f"lane_worktrees_smoke OK: {checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
