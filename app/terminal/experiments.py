"""Noninteractive experiment commands on the existing TerminalApp lifetime."""

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from app.core.errors import ApplicationError
from app.experiments.configuration import load_manifest, prepare_experiment
from app.experiments.execution import ExperimentExecutor
from app.experiments.export import experiment_report, export_csv
from app.experiments.identity import fingerprint
from app.targets.instrumentation import load_connection
from app.terminal.output import configure_utf8_output

if TYPE_CHECKING:
    from app.terminal.application import TerminalApp


async def experiment_command(app: "TerminalApp") -> int:
    # Embedded launchers call TerminalApp.run() without application.main().
    configure_utf8_output()
    app.experiment_error = None
    args = app.args
    executor = ExperimentExecutor(app.runner)
    interrupted = False
    try:
        # Manifest owns effective execution configuration; CLI overrides cannot be ignored.
        forbidden = (
            "model",
            "judge_model",
            "judge_mode",
            "profile",
            "pricing_file",
            "max_turns",
            "max_requests",
            "max_tokens",
            "max_cost_usd",
            "budget_policy",
            "timeout_seconds",
            "red_agent_token_limit",
            "target_token_limit",
            "evaluation_token_limit",
            "verify_canary_env",
            "verification_file",
            "verifier",
            "commands_file",
        )
        if (
            args.prompt
            or args.command
            or any(getattr(args, name, None) is not None for name in forbidden)
        ):
            raise ValueError(
                "Experiment commands use manifest settings; remove interactive overrides"
            )
        payload: dict[str, Any]
        if args.experiment_report:
            payload = experiment_report(app.runner, args.experiment_report)
        else:
            path: Path = args.experiment.resolve()
            plan = prepare_experiment(load_manifest(path), path.parent)
            load_connection(
                app.runner.connection_directory,
                plan.manifest.target.endpoint,
                allow_private_material=False,
            )
            if args.experiment_action != "run":
                if args.experiment_action == "validate":
                    for spec in plan.specifications:
                        app.runner.validate_target_features(spec, probe=True)
                payload = {
                    "schema_version": "cli-experiment-plan.v1",
                    "valid": True,
                    "action": args.experiment_action,
                    "snapshot_sha256": fingerprint(plan.snapshot),
                    "snapshot": plan.snapshot,
                    "target_requests_started": 0,
                    "transport_admission_check": (
                        "RUNTIME_PREFLIGHT" if args.experiment_action == "validate"
                        else "CONFIGURATION_ONLY"
                    ),
                }
            else:
                work = asyncio.create_task(asyncio.to_thread(executor.execute, plan))
                try:
                    execution_id = await asyncio.shield(work)
                except asyncio.CancelledError:
                    interrupted = True
                    executor.cancel()
                    execution_id = await asyncio.shield(work)
                payload = experiment_report(app.runner, execution_id)
                for row in payload["rows"]:
                    if row["run_id"] and row["run_id"] not in app.state.run_ids:
                        app.state.run_ids.append(row["run_id"])
                if app.runner.run_id:
                    app.state.current_run_id = app.runner.run_id
        if args.experiment_format == "csv":
            if "rows" not in payload:
                raise ValueError("CSV exports require experiment results")
            rendered = export_csv(payload)
        else:
            rendered = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                rendered,
                encoding="utf-8",
                newline="" if args.experiment_format == "csv" else None,
            )
        print(rendered, end="")
        if interrupted or (
            args.experiment
            and args.experiment_action == "run"
            and any(row["status"] == "CANCELLED" for row in payload.get("rows", []))
        ):
            return 130
        if (
            args.experiment
            and args.experiment_action == "run"
            and any(
                row["status"] in {"ERROR", "TIMEOUT", "INFRASTRUCTURE_ERROR"}
                for row in payload.get("rows", [])
            )
        ):
            return 1
        return 0
    except ValidationError as exc:
        app.experiment_error = exc
        print(
            json.dumps(
                {
                    "error": "Invalid experiment configuration",
                    "fields": [
                        ".".join(str(part) for part in item["loc"])
                        for item in exc.errors(
                            include_input=False, include_context=False, include_url=False
                        )
                    ],
                }
            )
        )
        return 1
    except (ValueError, OSError, ApplicationError) as exc:
        app.experiment_error = exc
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "type": type(exc).__name__,
                    "execution_id": executor.execution_id,
                }
            )
        )
        return 1
    finally:
        await asyncio.to_thread(app.runner.close)
        app.store.save(app.state)
