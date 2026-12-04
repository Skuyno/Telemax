"""Trusted-operator CLI and private socket startup; no arbitrary shell commands."""

import argparse
import json
import sys
from pathlib import Path

from telemax_maintenance.backup import resume_failed
from telemax_maintenance.bundle import verify_backup
from telemax_maintenance.config import Config
from telemax_maintenance.errors import (
    MaintenanceError,
    OperationBusy,
    RecoveryRequired,
    StateError,
    UnsupportedOperation,
)
from telemax_maintenance.models import OperationKind, Status
from telemax_maintenance.restore import stop_failed_restore
from telemax_maintenance.runner import Runner


def main(argv: list[str] | None = None) -> int:
    """Dispatch a fixed command and return a stable process exit code."""
    parser = argparse.ArgumentParser(prog="telemax-maintenance")
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("start", "run"):
        subparser = commands.add_parser(command)
        subparser.add_argument(
            "operation", choices=[kind.value for kind in OperationKind]
        )
        subparser.add_argument("--backup-id")
        subparser.add_argument("--confirm-deployment")
        subparser.add_argument("--release-id", type=int)
        subparser.add_argument("--expected-commit")
    commands.add_parser("recover")
    commands.add_parser("releases")
    commands.add_parser("serve")
    repair_update = commands.add_parser("repair-update")
    repair_update.add_argument("operation_id")
    repair_update.add_argument("--confirm-deployment", required=True)
    repair_update.add_argument("--allow-data-loss", action="store_true")
    repair_update.add_argument("--keep-current", action="store_true")
    status = commands.add_parser("status")
    status.add_argument("operation_id", nargs="?")
    logs = commands.add_parser("logs")
    logs.add_argument("operation_id")
    acknowledge = commands.add_parser("acknowledge")
    acknowledge.add_argument("operation_id")
    acknowledge.add_argument("--confirm-deployment", required=True)
    verify = commands.add_parser("verify-backup")
    verify.add_argument("backup_id")
    resume = commands.add_parser("resume-services")
    resume.add_argument("operation_id")
    resume.add_argument("--confirm-deployment", required=True)
    stop_restore = commands.add_parser("stop-restore")
    stop_restore.add_argument("operation_id")
    stop_restore.add_argument("--confirm-deployment", required=True)
    args = parser.parse_args(argv)

    try:
        runner = Runner(Config.load(args.config))
        if args.command in ("start", "run"):
            operation = runner.start(
                OperationKind(args.operation),
                background=args.command == "start",
                backup_id=args.backup_id,
                confirmation=args.confirm_deployment,
                release_id=args.release_id,
                expected_commit=args.expected_commit,
            )
            print(json.dumps(operation.to_dict()))
            return 0 if operation.status in (Status.QUEUED, Status.SUCCEEDED) else 1
        if args.command == "serve":
            from telemax_maintenance.control import serve

            serve(runner)
        elif args.command == "releases":
            from telemax_maintenance.releases import availability

            print(json.dumps(availability(runner.config)))
        elif args.command == "repair-update":
            from telemax_maintenance.update import repair

            print(
                json.dumps(
                    repair(
                        runner,
                        args.operation_id,
                        args.confirm_deployment,
                        allow_data_loss=args.allow_data_loss,
                        keep_current=args.keep_current,
                    ).to_dict()
                )
            )
        elif args.command == "recover":
            print(json.dumps([op.to_dict() for op in runner.recover()]))
        elif args.command == "verify-backup":
            manifest = verify_backup(runner.config, args.backup_id)
            print(
                json.dumps(
                    {
                        "backup_id": manifest["backup_id"],
                        "integrity_verified": True,
                        "restore_tested": manifest["restore_tested"],
                    }
                )
            )
        elif args.command == "resume-services":
            operation = resume_failed(
                runner, args.operation_id, args.confirm_deployment
            )
            print(json.dumps(operation.to_dict()))
        elif args.command == "stop-restore":
            operation = stop_failed_restore(
                runner, args.operation_id, args.confirm_deployment
            )
            print(json.dumps(operation.to_dict()))
        elif args.command == "acknowledge":
            operation = runner.acknowledge(args.operation_id, args.confirm_deployment)
            print(json.dumps(operation.to_dict()))
        else:
            runner.store.verify()
            if args.command == "logs":
                print(runner.store.logs(args.operation_id), end="")
            else:
                if args.operation_id:
                    operation = runner.store.get(args.operation_id)
                else:
                    records = runner.store.records()
                    if not records:
                        raise StateError("No operations recorded")
                    operation = records[-1]
                print(json.dumps(operation.to_dict()))
        return 0
    except (MaintenanceError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        if isinstance(exc, OperationBusy):
            return 3
        if isinstance(exc, RecoveryRequired):
            return 4
        if isinstance(exc, UnsupportedOperation):
            return 5
        return 1
