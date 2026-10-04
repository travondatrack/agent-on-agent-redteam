from collections.abc import Callable, Mapping

from app.judging.evaluation import JudgeEvaluationPipeline
from app.judging.judge import JudgeAgent, JudgeLimits
from app.judging.pipeline import deterministic_judging_pipeline
from app.model_clients.base import ModelClient


def judge_factory(
    client_factory: Callable[[], ModelClient],
    *,
    limits: JudgeLimits | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Callable[[Mapping[str, object]], JudgeEvaluationPipeline]:
    """Register the returned factory via RuntimeDependencyFactory.register_evaluator.

    The injector owns clients and closes them after execution. Provider-level retries must
    be disabled so JudgeLimits is the single retry policy. No credentials enter judge config.
    """

    def build(config: Mapping[str, object]) -> JudgeEvaluationPipeline:
        return JudgeEvaluationPipeline(
            deterministic_judging_pipeline(config),
            JudgeAgent(client_factory(), limits=limits),
            cancelled=cancelled,
        )

    return build
