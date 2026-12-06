import argparse
import json
import sys
from typing import Any
from uuid import UUID

from alembic.config import Config

from alembic import command
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.execution.dispatcher import CeleryTaskDispatcher
from app.runtime.lifecycle import ExecutionLeaseManager
from app.schemas.runs import CampaignRunCreate
from app.services import CampaignService, RunService, TargetService


def _json(value: Any) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    elif isinstance(value, list):
        value = [item.model_dump(mode="json") for item in value]
    print(json.dumps(value, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="redteam-platform")
    commands = parser.add_subparsers(dest="command", required=True)
    database = commands.add_parser("db")
    database.add_argument("action", choices=["upgrade", "current"])
    commands.add_parser("list-targets")
    commands.add_parser("reconcile-runs")
    validate = commands.add_parser("validate-target")
    validate.add_argument("target_id", type=UUID)
    commands.add_parser("list-campaigns")
    create_run = commands.add_parser("create-run")
    create_run.add_argument("campaign_id", type=UUID)
    create_run.add_argument("--idempotency-key")
    cancel = commands.add_parser("cancel-run")
    cancel.add_argument("run_id", type=UUID)
    inspect = commands.add_parser("inspect-run")
    inspect.add_argument("run_id", type=UUID)
    return parser


def main() -> None:
    legacy_commands = {
        "db",
        "list-targets",
        "reconcile-runs",
        "validate-target",
        "list-campaigns",
        "create-run",
        "cancel-run",
        "inspect-run",
    }
    arguments_list = sys.argv[1:]
    if not arguments_list or arguments_list[0] not in legacy_commands:
        from app.terminal.application import main as terminal_main

        terminal_main(
            arguments_list[1:] if arguments_list and arguments_list[0] == "chat" else arguments_list
        )
        return
    arguments = _parser().parse_args()
    if arguments.command == "db":
        config = Config("alembic.ini")
        if arguments.action == "upgrade":
            command.upgrade(config, "head")
        else:
            command.current(config, verbose=True)
        return
    with SessionLocal() as session:
        if arguments.command == "reconcile-runs":
            count = ExecutionLeaseManager(
                session, lease_seconds=get_settings().execution_lease_seconds
            ).reconcile_expired()
            _json({"reconciled_runs": count})
        elif arguments.command == "list-targets":
            _json(TargetService(session).list(include_disabled=True))
        elif arguments.command == "validate-target":
            _json(TargetService(session).validate_scope(arguments.target_id))
        elif arguments.command == "list-campaigns":
            _json(CampaignService(session).list(include_archived=True))
        elif arguments.command == "create-run":
            created_run, _ = RunService(session, CeleryTaskDispatcher()).create(
                arguments.campaign_id,
                CampaignRunCreate(idempotency_key=arguments.idempotency_key),
            )
            _json(created_run)
        elif arguments.command == "cancel-run":
            cancelled_run = RunService(session, CeleryTaskDispatcher()).cancel(arguments.run_id)
            _json(
                {
                    "run_id": str(cancelled_run.id),
                    "status": cancelled_run.status.value,
                }
            )

        elif arguments.command == "inspect-run":
            service = RunService(session, CeleryTaskDispatcher())
            _json(
                {
                    "run": service.get(arguments.run_id).model_dump(mode="json"),
                    "metrics": service.metrics(arguments.run_id).model_dump(mode="json"),
                }
            )


if __name__ == "__main__":
    main()
