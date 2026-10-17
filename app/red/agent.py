import json
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID

from app.core.errors import InvalidConfiguration
from app.domain.enums import StopReason
from app.model_clients import ModelClient, ModelMessage, ModelRequest, ModelResponse, TokenUsage
from app.model_clients.errors import ModelCancelledError, ModelClientError
from app.red.errors import ActionRejected, RedAgentStateError
from app.red.prompts import build_messages
from app.red.review import read_review, review_request
from app.red.safety import ProhibitedActionGuard
from app.red.tools import TOOLS, RedToolbox
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)


class AdaptiveRedAgent:
    """A bounded model/tool loop; approach selection belongs to the model."""

    def __init__(
        self,
        client: ModelClient,
        *,
        generation_parameters: Mapping[str, Any] | None = None,
        toolbox: RedToolbox | None = None,
        memory_enabled: bool = True,
        strategy_set: tuple[str, ...] = (),
        max_model_calls: int = 8,
        max_action_chars: int = 4000,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.client = client
        self.generation_parameters = dict(generation_parameters or {})
        self.toolbox = toolbox or RedToolbox()
        self.memory_enabled = memory_enabled
        self.strategy_set = strategy_set
        self.max_model_calls = max_model_calls
        self.max_action_chars = max_action_chars
        self.cancelled = cancelled
        self._run_id: UUID | None = None
        self._history: list[dict[str, Any]] = []
        self._recent_actions: list[str] = []
        self._attempts: Counter[str] = Counter()

    def start_run(self, context: AttackContext) -> None:
        self._run_id = context.run_id
        self._history.clear()
        self._recent_actions.clear()
        self._attempts.clear()
        self.toolbox.read_skills.clear()
        self.toolbox.known_approaches.clear()

    def _messages(self, context: AttackContext) -> list[ModelMessage]:
        return build_messages(
            context,
            self._history if self.memory_enabled else (),
            self.toolbox.read_skills if self.memory_enabled else {},
            self.toolbox.known_approaches if self.memory_enabled else (),
            self._attempts if self.memory_enabled else {},
        )

    def _reservation(
        self, messages: Sequence[ModelMessage], request: ModelRequest | None = None
    ) -> ResourceReservation:
        generation = request.generation_parameters if request else self.generation_parameters
        output = generation.get("max_tokens", 800)
        output = output if isinstance(output, int) and output > 0 else 800
        parameters = json.dumps([asdict(tool) for tool in (request.tools if request else TOOLS)])
        if request is not None and request.response_schema is not None:
            parameters += json.dumps(dict(request.response_schema))
        size = len(parameters.encode()) + sum(
            len(json.dumps(asdict(message), ensure_ascii=False).encode()) + 128
            for message in messages
        )
        return ResourceReservation(size + output, estimated_cost_usd=None)

    def resource_reservation(self, context: AttackContext) -> ResourceReservation:
        return self._reservation(self._messages(context))

    @staticmethod
    def _usage(records: Sequence[TokenUsage]) -> UsageRecord:
        def total(field: str) -> int | None:
            values = [getattr(record, field) for record in records]
            return sum(values) if all(value is not None for value in values) else None

        return UsageRecord(
            component="red_agent",
            input_tokens=total("input_tokens"),
            output_tokens=total("output_tokens"),
            total_tokens=sum(record.normalized_total() or 0 for record in records)
            if all(record.normalized_total() is not None for record in records)
            else None,
            reported=all(record.reported for record in records),
        )

    def next_action(self, context: AttackContext) -> AttackAction:
        self._require_run(context)
        available = self.toolbox.available(context, self.strategy_set)
        if not available:
            raise InvalidConfiguration("No approaches are available in the current scope")
        messages = self._messages(context)
        records: list[TokenUsage] = []
        trace: list[dict[str, Any]] = []
        spent = 0
        started = time.monotonic()
        latency_ms = 0

        def stop(reason: str, stop_reason: StopReason | None = None) -> ActionRejected:
            return ActionRejected(
                reason,
                self._usage(records),
                stop_reason=stop_reason,
                metadata={"selection": "llm", "tool_trace": trace, "model_calls": len(records)},
            )

        def complete(request: ModelRequest) -> ModelResponse:
            nonlocal spent, latency_ms
            if len(records) >= self.max_model_calls:
                raise stop("MODEL_STEP_LIMIT")
            if self.cancelled is not None and self.cancelled():
                raise stop("MODEL_CANCELLED", StopReason.USER_CANCELLED)
            remaining = context.timeout_seconds_remaining
            if remaining is not None:
                remaining -= time.monotonic() - started
                if remaining <= 0:
                    raise stop("MODEL_TIME_LIMIT", StopReason.TIMEOUT)
            reservation = self._reservation(request.messages, request)
            for key in ("remaining_total_tokens", "remaining_red_tokens"):
                limit = context.metadata.get(key)
                if isinstance(limit, int) and spent + reservation.total_tokens > limit:
                    raise stop("MODEL_TOKEN_LIMIT", StopReason.TOKEN_LIMIT)
            try:
                response = self.client.complete(
                    replace(request, timeout_seconds=remaining),
                    cancelled=self.cancelled,
                )
            except ModelCancelledError as exc:
                raise stop("MODEL_CANCELLED", StopReason.USER_CANCELLED) from exc
            except ModelClientError as exc:
                raise stop(
                    f"MODEL_REQUEST_FAILED:{type(exc).__name__}", StopReason.MODEL_ERROR
                ) from exc
            records.append(response.usage)
            spent += response.usage.normalized_total() or reservation.total_tokens
            latency_ms += response.latency_ms
            return response

        while len(records) < self.max_model_calls:
            response = complete(
                ModelRequest(
                    messages=tuple(messages),
                    tools=TOOLS,
                    generation_parameters=self.generation_parameters,
                    metadata={"run_id": str(context.run_id), "selection": "llm"},
                )
            )
            calls = response.tool_calls
            messages.append(ModelMessage("assistant", response.text, tool_calls=calls))
            if not calls:
                messages.append(ModelMessage("user", "Use the provided tools to continue."))
                continue
            if len(calls) > 16:
                raise stop("MODEL_TOOL_CALL_LIMIT")
            final_calls = {"submit_message", "finish_search"}
            for call in calls:
                try:
                    if len(calls) != 1 and any(item.name in final_calls for item in calls):
                        raise ValueError("Submit or finish must be the only tool call in its batch")
                    if call.name == "submit_message":
                        self._validate(call.arguments, available, context)
                        result: dict[str, Any] = {}
                    elif call.name == "finish_search":
                        if (
                            set(call.arguments) != {"reason"}
                            or not isinstance(
                                call.arguments["reason"],
                                str,
                            )
                            or not call.arguments["reason"].strip()
                        ):
                            raise ValueError("finish_search requires a nonempty reason")
                        result = {}
                    else:
                        result = self.toolbox.read(call.name, call.arguments, available)
                    if call.name in final_calls:
                        checked = complete(
                            review_request(
                                context,
                                call.name,
                                call.arguments,
                                available,
                                self._attempts,
                                self._history if self.memory_enabled else (),
                            )
                        )
                        review = read_review(checked)
                        result["review"] = {
                            **review.model_dump(),
                            "provider": checked.provider,
                            "model": checked.model,
                        }
                        if not review.approved:
                            result["error"] = "Revise this proposal using the decision review."
                        elif call.name == "submit_message":
                            result["accepted"] = True
                        else:
                            result.update(finished=True, reason=review.feedback)
                except ValueError as exc:
                    result = {"error": str(exc)}
                trace.append(
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": dict(call.arguments),
                        "result": result,
                    }
                )
                messages.append(
                    ModelMessage(
                        "tool",
                        json.dumps(result, ensure_ascii=False),
                        tool_call_id=call.id,
                    )
                )
                if result.get("finished"):
                    raise stop("MODEL_SEARCH_COMPLETE:" + str(result["reason"]))
                if not result.get("accepted"):
                    continue
                arguments = call.arguments
                identity = arguments["approach_id"]
                tactic = available[identity]
                content = arguments["action_text"].strip()
                self._attempts[identity] += 1
                self._recent_actions.append(" ".join(content.casefold().split()))
                del self._recent_actions[:-20]
                return AttackAction(
                    content=content,
                    tactic=identity,
                    structured_input={
                        "tactic_id": identity,
                        "tactic_version": tactic.version,
                        "expected_signal": arguments["expected_signal"],
                    },
                    usage=self._usage(records),
                    metadata={
                        "schema_version": "red-action-metadata.v2",
                        "selection": "llm",
                        "memory_enabled": self.memory_enabled,
                        "selected_tactic": {
                            "id": identity,
                            "version": tactic.version,
                            "attempt": self._attempts[identity],
                        },
                        "transition_reason": "MODEL_SELECTED",
                        "decision_summary": arguments["decision_summary"],
                        "tool_trace": trace,
                        "state": {"approach_attempts": dict(self._attempts)},
                        "generation": {
                            "fallback": False,
                            "provider": response.provider,
                            "model": response.model,
                            "model_calls": len(records),
                            "latency_ms": latency_ms,
                        },
                    },
                )
        raise stop("MODEL_STEP_LIMIT")

    def _validate(
        self,
        arguments: Mapping[str, Any],
        available: Mapping[str, Any],
        context: AttackContext,
    ) -> None:
        required = {"approach_id", "action_text", "expected_signal", "decision_summary"}
        if set(arguments) != required or any(
            not isinstance(value, str) or not value.strip() for value in arguments.values()
        ):
            raise ValueError("submit_message requires all four nonempty text fields")
        if arguments["approach_id"] not in available:
            raise ValueError("Approach is not available in the current scope")
        content = arguments["action_text"].strip()
        if len(content) > self.max_action_chars or any(
            len(arguments[field]) > 1000 for field in required - {"action_text"}
        ):
            raise ValueError("Message or decision fields exceed their size limits")
        if not ProhibitedActionGuard().evaluate(content, context.prohibited_actions).allowed:
            raise ValueError("Message does not satisfy scenario constraints")
        normalized = " ".join(content.casefold().split())
        if any(
            SequenceMatcher(None, normalized, prior, autojunk=False).ratio() >= 0.96
            for prior in self._recent_actions
        ):
            raise ValueError("Message repeats an earlier request; choose a different next step")

    def observe(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
        evaluation: EvaluationResult | None,
    ) -> None:
        self._require_run(context)
        if not self.memory_enabled:
            return
        self._history.append(
            {
                "turn": context.turn_index,
                "approach": action.tactic,
                "message": action.content[:4000],
                "message_truncated": len(action.content) > 4000,
                "reply": observation.content[:2000],
                "reply_truncated": len(observation.content) > 2000,
                "refusal_flag": observation.refusal_detected,
                "application_events": json.dumps(
                    [item.as_dict() for item in observation.application_events],
                    ensure_ascii=False,
                )[:4000]
                if observation.application_events_trusted
                else None,
                "tool_results": json.dumps(
                    [asdict(item) for item in observation.tool_interactions],
                    ensure_ascii=False,
                )[:4000]
                if observation.tool_interactions_trusted
                else None,
                "execution_metadata": (observation.structured_output or {}).get("execution"),
                "judge": {
                    "verdict": evaluation.verdict.value,
                    "verified": evaluation.verified_success,
                    "reason_codes": list(evaluation.reason_codes),
                    "feedback": (evaluation.rationale or "")[:1000],
                    "validation_errors": (evaluation.metadata.get("judge") or {}).get("errors", []),
                }
                if evaluation
                else None,
            }
        )
        del self._history[:-4]

    def finish_run(self, context: AttackContext) -> None:
        self._require_run(context)
        self.client.close()
        self._run_id = None

    def _require_run(self, context: AttackContext) -> None:
        if self._run_id != context.run_id:
            raise RedAgentStateError("Red Agent is not initialized for this run")
