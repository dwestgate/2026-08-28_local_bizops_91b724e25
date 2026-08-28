"""Standard-library command-line surface for the global ``solet`` manager."""

from __future__ import annotations

import argparse
import re
from collections.abc import Sequence
from pathlib import Path

from .cli_commands import (
    parse_decisions as _parse_decisions,
)
from .cli_commands import (
    run_create_command,
    run_inspect_command,
    run_list_seeds_command,
)
from .create import CreateManager
from .doctor import InstallationDoctor
from .errors import (
    ApprovalFingerprintMalformedError,
    ApprovalFingerprintRequiredError,
    ManagerError,
)
from .lifecycle import LifecycleManager
from .models import MANAGER_VERSION, CommandResult, ExitCode
from .paths import ManagerPaths
from .rendering import render_human, render_json
from .rollback_repair import RollbackRepairExecutor

__all__ = ["CreateManager", "_parse_decisions", "build_parser", "main", "run"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="solet",
        description="Create and operate local Solet instances.",
    )
    parser.add_argument("--version", action="version", version=f"solet {MANAGER_VERSION}")
    parser.add_argument("--json", action="store_true", help="Render the same typed result as JSON.")
    parser.add_argument(
        "--home", type=Path, help="Override all manager-owned config/state/cache roots."
    )
    parser.add_argument("--contract-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--seed-lock",
        type=Path,
        help="Top-level option; place before `create`.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser(
        "create",
        help="Preview, create, or resume a named instance.",
    )
    create.add_argument("name", nargs="?")
    create.add_argument("--target", type=Path)
    create.add_argument("--config", type=Path)
    create.add_argument(
        "--seed",
        help="Use one named seed from this install's live seed set.",
    )
    create.add_argument("--dry-run", action="store_true")
    create.add_argument("--yes", action="store_true")
    create.add_argument(
        "--approval-fingerprint",
        help="Required with --yes; copy the sha256 value from the reviewed dry-run.",
    )
    create.add_argument(
        "--decision",
        action="append",
        default=[],
        metavar="ID=VALUE",
        help="Select one exact value returned by a discovered-decision probe.",
    )
    create.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    autostart = create.add_mutually_exclusive_group()
    autostart.add_argument("--autostart", dest="autostart", action="store_true")
    autostart.add_argument("--no-autostart", dest="autostart", action="store_false")
    create.set_defaults(autostart=None)

    list_command = commands.add_parser(
        "list",
        help="List manager-created instances.",
    )
    list_command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    list_seeds = commands.add_parser(
        "list-seeds",
        help="List named seeds available from this install's live tap view.",
    )
    list_seeds.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    status = commands.add_parser("status", help="Inspect one manager-created instance.")
    status.add_argument("name")
    status.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    start = commands.add_parser(
        "start",
        help="Start one managed instance through its target adapter.",
    )
    start.add_argument("name")
    start.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    doctor = commands.add_parser(
        "doctor",
        help="Run the installation acceptance oracle.",
    )
    doctor.add_argument("name")
    doctor.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    inspect = commands.add_parser(
        "inspect",
        help="Passively inspect a seed-built target by filesystem path.",
    )
    inspect.add_argument("--target", type=Path, required=True)
    inspect.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    repair = commands.add_parser(
        "repair",
        help="Run one closed, failure-record-bound rollback recipe.",
    )
    repair.add_argument("--failure-record", type=Path, required=True)
    repair.add_argument("--failure-record-sha256", required=True)
    repair.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return parser


def run(argv: Sequence[str] | None = None) -> CommandResult:
    args = build_parser().parse_args(argv)
    if args.command == "create":
        _validate_approval_carrier(args)
    if args.command == "inspect":
        return run_inspect_command(args)
    paths = ManagerPaths.resolve(explicit_home=args.home)
    if args.command == "list":
        return LifecycleManager(paths).list_instances()
    if args.command == "list-seeds":
        return run_list_seeds_command()
    if args.command == "status":
        candidate = Path.home() / "Solets" / args.name
        return LifecycleManager(paths).status(args.name, candidate_target=candidate)
    if args.command == "start":
        return LifecycleManager(paths).start(args.name)
    if args.command == "doctor":
        return InstallationDoctor(
            paths=paths,
            contract_directory=args.contract_dir,
        ).run(args.name)
    if args.command == "repair":
        return RollbackRepairExecutor(paths).run(
            args.failure_record,
            args.failure_record_sha256,
        )
    if args.command == "create":
        return run_create_command(args, paths, CreateManager)
    raise AssertionError(f"unhandled command: {args.command}")


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    parsed: argparse.Namespace | None = None
    try:
        parsed = parser.parse_args(argv)
        result = run(argv)
    except ManagerError as exc:
        result = CommandResult(
            kind="error",
            status="failed" if exc.exit_code == 1 else "awaiting_user",
            message=str(exc),
            exit_code=ExitCode(exc.exit_code),
            error_kind=exc.error_kind,
            repair=exc.repair,
        )
    use_json = bool(parsed is not None and getattr(parsed, "json", False))
    print(render_json(result) if use_json else render_human(result))
    raise SystemExit(int(result.exit_code))


def _validate_approval_carrier(args: argparse.Namespace) -> None:
    supplied = args.approval_fingerprint
    if args.yes and supplied is None:
        raise ApprovalFingerprintRequiredError(
            "--yes requires --approval-fingerprint sha256:<64 lowercase hex digits>"
        )
    if not args.yes and supplied is not None:
        raise ApprovalFingerprintRequiredError(
            "--approval-fingerprint requires the paired --yes intent flag"
        )
    if supplied is not None and re.fullmatch(r"sha256:[0-9a-f]{64}", supplied) is None:
        raise ApprovalFingerprintMalformedError(
            "--approval-fingerprint must be sha256 followed by 64 lowercase hex digits"
        )


if __name__ == "__main__":
    main()
