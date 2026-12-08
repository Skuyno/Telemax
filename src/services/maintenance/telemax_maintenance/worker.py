"""One-shot detached worker, launched by the CLI rather than the Compose stack."""

import argparse
import sys
from pathlib import Path

from telemax_maintenance.config import Config
from telemax_maintenance.errors import MaintenanceError
from telemax_maintenance.models import Status
from telemax_maintenance.runner import Runner


def main() -> int:
    """Execute an assigned queued operation exactly once."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--operation-id", required=True)
    args = parser.parse_args()
    try:
        operation = Runner(Config.load(args.config)).execute_queued(args.operation_id)
        return 0 if operation.status == Status.SUCCEEDED else 1
    except (MaintenanceError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
