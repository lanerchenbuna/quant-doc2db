"""Evaluation metrics engine implementing North Star VAF/$ and BS024 recall denominators."""

from quant_doc2db.evaluation.benchmark import (
    render_benchmark_markdown,
    run_three_arm_benchmark,
)
from quant_doc2db.evaluation.metrics import (
    EvaluationInput,
    EvaluationReport,
    RepairComparisonInput,
    RepairComparisonReport,
    compare_repair_net_gain,
    compute_evaluation_metrics,
)

__all__ = [
    "EvaluationInput",
    "EvaluationReport",
    "RepairComparisonInput",
    "RepairComparisonReport",
    "compare_repair_net_gain",
    "compute_evaluation_metrics",
    "render_benchmark_markdown",
    "run_three_arm_benchmark",
]
