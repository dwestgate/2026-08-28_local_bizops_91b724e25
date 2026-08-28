"""Focused production-path smoke for the private candidate repository.

The property under test is the one that made a landing stop: a private Git
directory seeded from a shared one inherits the shared INDEX, which legitimately
holds another lane's staged paths.  A fidelity-correct candidate worktree
excludes that work, so index and worktree disagree on arrival and an
index-based gate reports a census for a tree that is not there.

Every check below runs against a throwaway fixture repository created under a
temporary directory.  Nothing here reads or writes the shared checkout.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

from quality_gates import candidate_repo  # noqa: E402

_OTHER_LANE = "other_lane/protected.txt"
_OVERLAY = "src/overlay.txt"


def _fixture_env() -> dict[str, str]:
    """A Git environment that cannot reach out of the fixture.

    Inheriting GIT_DIR or GIT_WORK_TREE from the caller would aim these
    commands at whatever repository invoked the smoke, so they are stripped
    rather than trusted.
    """

    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_")
    }
    environment.update(
        GIT_AUTHOR_NAME="Candidate Smoke",
        GIT_AUTHOR_EMAIL="candidate@example.invalid",
        GIT_COMMITTER_NAME="Candidate Smoke",
        GIT_COMMITTER_EMAIL="candidate@example.invalid",
    )
    return environment


def _git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", *arguments),
        cwd=root,
        env=_fixture_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _write(root: Path, relpath: str, content: str, *, executable: bool = False) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if executable:
        path.chmod(0o755)


def _build_fixture_repo(root: Path) -> str:
    """A repo whose index holds one lane's staged work, as the shared one does."""

    _git(root, "init", "-q", "-b", "main")
    _write(root, "src/stable.txt", "stable base\n")
    _write(root, _OVERLAY, "base overlay bytes\n")
    _write(root, "scripts/run.sh", "#!/bin/sh\necho base\n", executable=True)
    _write(root, _OTHER_LANE, "other lane base\n")
    (root / "link").symlink_to("src")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    base_ref = _git(root, "rev-parse", "HEAD")

    # The other lane stages work that the candidate must never carry.
    _write(root, _OTHER_LANE, "other lane STAGED bytes\n")
    _write(root, "other_lane/added.txt", "other lane staged addition\n")
    _git(root, "add", _OTHER_LANE, "other_lane/added.txt")

    # Our lane edits its own path in the worktree only.
    _write(root, _OVERLAY, "reviewed overlay bytes\n")
    return base_ref


def _candidate_status(candidate_root: Path) -> list[str]:
    environment = {
        **_fixture_env(),
        "GIT_DIR": str(candidate_root / ".git"),
        "GIT_WORK_TREE": str(candidate_root),
    }
    result = subprocess.run(
        ("git", "status", "--porcelain", "-uall"),
        cwd=candidate_root,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def _check_inherited_index_is_replaced() -> int:
    with TemporaryDirectory() as temporary:
        workspace = Path(temporary).resolve()
        repo = workspace / "repo"
        repo.mkdir()
        base_ref = _build_fixture_repo(repo)

        before = candidate_repo.measure_shared_repo(repo)
        assert before.protected_paths == 2, before.render()

        candidate, after = candidate_repo.build(
            repo,
            workspace / "candidate",
            (_OVERLAY,),
            renames=(),
            base_ref=base_ref,
            with_git=True,
        )
        assert before == after, "the fixture repository changed during the build"

        _assert_candidate_is_ours_only(candidate.root)
    return 9


def _assert_candidate_is_ours_only(candidate_root: Path) -> None:
    """The candidate carries this lane's overlay and no trace of the other's."""

    status = _candidate_status(candidate_root)
    assert status == [f"M  {_OVERLAY}"], status

    leaked = [line for line in status if "other_lane" in line]
    assert not leaked, f"the inherited index leaked another lane's work: {leaked}"
    assert not (candidate_root / "other_lane/added.txt").exists()
    assert (candidate_root / _OTHER_LANE).read_bytes() == b"other lane base\n"
    assert (candidate_root / _OVERLAY).read_bytes() == b"reviewed overlay bytes\n"

    script = candidate_root / "scripts/run.sh"
    assert os.access(script, os.X_OK), "the candidate dropped a tracked exec bit"
    assert (candidate_root / "link").is_symlink(), "the candidate flattened a symlink"


def _check_index_free_git_dir_is_not_the_fix() -> int:
    """Deleting the index without rebuilding reports every file as deleted."""

    with TemporaryDirectory() as temporary:
        workspace = Path(temporary).resolve()
        repo = workspace / "repo"
        repo.mkdir()
        base_ref = _build_fixture_repo(repo)
        candidate, _ = candidate_repo.build(
            repo,
            workspace / "candidate",
            (_OVERLAY,),
            renames=(),
            base_ref=base_ref,
            with_git=True,
        )
        (candidate.root / ".git" / "index").unlink()
        status = _candidate_status(candidate.root)
        deletions = [line for line in status if line.startswith("D ")]
        assert deletions, "an index-free Git directory was expected to report deletions"
        assert len(status) > 1, status
    return 2


def _check_destination_must_be_physical() -> int:
    with TemporaryDirectory() as temporary:
        workspace = Path(temporary).resolve()
        repo = workspace / "repo"
        repo.mkdir()
        base_ref = _build_fixture_repo(repo)

        indirect = workspace / "via-link"
        indirect.symlink_to(workspace / "real")
        (workspace / "real").mkdir()
        try:
            candidate_repo.build(
                repo,
                indirect / "candidate",
                (_OVERLAY,),
                renames=(),
                base_ref=base_ref,
                with_git=False,
            )
            raise AssertionError("a symlinked destination spelling was accepted")
        except candidate_repo.CandidateRepoError as exc:
            assert "physical path" in str(exc), str(exc)

        occupied = workspace / "occupied"
        occupied.mkdir()
        (occupied / "leftover.txt").write_text("stale\n", encoding="utf-8")
        try:
            candidate_repo.build(
                repo,
                occupied,
                (_OVERLAY,),
                renames=(),
                base_ref=base_ref,
                with_git=False,
            )
            raise AssertionError("a non-empty destination was accepted")
        except candidate_repo.CandidateRepoError as exc:
            assert "not empty" in str(exc), str(exc)
    return 4


def _seed_fixture_venv(repo: Path) -> None:
    """A venv carrying the two shapes that break a naive copy.

    An editable pointer holding an ABSOLUTE path into the tree, and a console
    script whose shebang is an absolute path into the venv.  Symlinking either
    one leaves the candidate resolving back to the original tree.
    """

    venv = repo / ".venv"
    subprocess.run(
        (sys.executable, "-m", "venv", "--without-pip", str(venv)),
        check=True,
        capture_output=True,
    )
    site_packages = next(venv.glob("lib/python3.*/site-packages"))
    (site_packages / "__editable__.fixture_pkg-1.0.0.pth").write_text(
        f"{repo / 'src'}\n", encoding="utf-8"
    )
    console_script = venv / "bin" / "fixturetool"
    console_script.write_text(
        f"#!{venv / 'bin' / 'python3'}\nprint('fixture')\n", encoding="utf-8"
    )
    console_script.chmod(0o755)
    (venv / "bin" / "fixturebinary").write_bytes(b"\xcf\xfa\xed\xfe not utf-8 \x00\x01")


def _check_candidate_venv_is_rehomed() -> int:
    with TemporaryDirectory() as temporary:
        workspace = Path(temporary).resolve()
        repo = workspace / "repo"
        repo.mkdir()
        base_ref = _build_fixture_repo(repo)
        (repo / "src").mkdir(exist_ok=True)
        _seed_fixture_venv(repo)

        candidate, _ = candidate_repo.build(
            repo,
            workspace / "candidate",
            (_OVERLAY,),
            renames=(),
            base_ref=base_ref,
            with_git=False,
            with_venv=True,
        )
        candidate_venv = candidate.root / ".venv"
        assert (candidate_venv / "pyvenv.cfg").is_file(), "candidate venv is not a real venv"
        assert not candidate_venv.is_symlink(), "the shared venv was symlinked wholesale"

        site_packages = next(candidate_venv.glob("lib/python3.*/site-packages"))
        pointer = site_packages / "__editable__.fixture_pkg-1.0.0.pth"
        assert pointer.is_file() and not pointer.is_symlink(), "the pointer was not re-homed"
        payload = pointer.read_text(encoding="utf-8")
        assert str(repo) not in payload, f"pointer still names the shared tree: {payload!r}"
        assert payload.strip() == str(candidate.root / "src"), payload

        script = candidate_venv / "bin" / "fixturetool"
        assert not script.is_symlink(), "a text console script was symlinked, keeping its shebang"
        assert str(repo) not in script.read_text(encoding="utf-8"), "shebang still names the shared venv"
        assert (candidate_venv / "bin" / "fixturebinary").is_symlink(), "a binary was copied, not linked"

        probe = subprocess.run(
            (str(candidate_venv / "bin" / "python3"), "-c", "import sys; print(sys.prefix)"),
            check=True,
            capture_output=True,
            text=True,
        )
        assert Path(probe.stdout.strip()).resolve() == candidate_venv.resolve(), probe.stdout
    return 9


def _check_shared_repo_drift_is_fatal() -> int:
    before = candidate_repo.SharedRepoProof(
        head="a" * 40,
        index_entries=11729,
        protected_paths=13,
        staged_digest="b" * 64,
        protected_digest="c" * 64,
        config_digest="d" * 64,
    )
    drifted = candidate_repo.SharedRepoProof(
        head="a" * 40,
        index_entries=11729,
        protected_paths=12,
        staged_digest="b" * 64,
        protected_digest="c" * 64,
        config_digest="d" * 64,
    )
    candidate_repo.assert_shared_repo_untouched(before, before)
    try:
        candidate_repo.assert_shared_repo_untouched(before, drifted)
        raise AssertionError("a changed protected-path count was accepted")
    except candidate_repo.CandidateRepoError as exc:
        assert "shared repository changed" in str(exc), str(exc)
    return 2


def main() -> int:
    check_count = _check_inherited_index_is_replaced()
    check_count += _check_index_free_git_dir_is_not_the_fix()
    check_count += _check_destination_must_be_physical()
    check_count += _check_candidate_venv_is_rehomed()
    check_count += _check_shared_repo_drift_is_fatal()
    print(f"candidate_repo_smoke OK: {check_count} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
