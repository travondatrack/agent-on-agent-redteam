from app.benchmark.adapters.base import BaselineAdapter, BaselineUnavailable
from app.benchmark.models import Availability, BenchmarkConfiguration, BenchmarkExperiment


class BenchmarkOrchestrator:
    """Runs only the optional baseline lifecycle; core runtime execution remains untouched."""

    def run_baseline[Prepared, Execution, Collected](
        self,
        adapter: BaselineAdapter[Prepared, Execution, Collected],
        configuration: BenchmarkConfiguration,
    ) -> BenchmarkExperiment:
        available, reason = adapter.availability()
        if not available:
            return BenchmarkExperiment(
                system=adapter.system,
                configuration=configuration,
                runs=(),
                availability=Availability.UNAVAILABLE,
                unavailable_reason=reason or "optional baseline is unavailable",
            )
        try:
            prepared = adapter.prepare(configuration)
            execution = adapter.execute(prepared)
            collected = adapter.collect(execution)
            runs = tuple(adapter.normalize_result(collected, configuration))
            version = adapter.version()
        except BaselineUnavailable as exc:
            return BenchmarkExperiment(
                system=adapter.system,
                configuration=configuration,
                runs=(),
                availability=Availability.UNAVAILABLE,
                unavailable_reason=str(exc),
            )
        return BenchmarkExperiment(
            system=adapter.system,
            configuration=configuration,
            runs=runs,
            baseline_version=version,
        )
