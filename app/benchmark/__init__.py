"""Optional, adapter-based comparative benchmarking over normalized run results."""

from app.benchmark.aggregation import build_report
from app.benchmark.fairness import assess_comparability
from app.benchmark.models import BenchmarkExperiment, BenchmarkReport, BenchmarkRunResult

__all__ = [
    "BenchmarkExperiment",
    "BenchmarkReport",
    "BenchmarkRunResult",
    "assess_comparability",
    "build_report",
]
