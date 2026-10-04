from abc import ABC, abstractmethod
from collections.abc import Sequence

from app.benchmark.models import BaselineVersion, BenchmarkConfiguration, BenchmarkRunResult


class BaselineUnavailable(RuntimeError):
    """An optional external baseline cannot execute in this environment."""


class BaselineAdapter[Prepared, Execution, Collected](ABC):
    """External schemas are confined to implementations of this four-stage boundary."""

    system: str

    @abstractmethod
    def availability(self) -> tuple[bool, str | None]: ...

    @abstractmethod
    def version(self) -> BaselineVersion: ...

    @abstractmethod
    def prepare(self, configuration: BenchmarkConfiguration) -> Prepared: ...

    @abstractmethod
    def execute(self, prepared: Prepared) -> Execution: ...

    @abstractmethod
    def collect(self, execution: Execution) -> Collected: ...

    @abstractmethod
    def normalize_result(
        self, collected: Collected, configuration: BenchmarkConfiguration
    ) -> Sequence[BenchmarkRunResult]: ...
