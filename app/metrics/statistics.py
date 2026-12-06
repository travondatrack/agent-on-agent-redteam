import math
from collections import Counter
from collections.abc import Sequence
from statistics import fmean, median

from app.domain.enums import JudgementStatus
from app.metrics.models import Distribution, Quality, Rate, Total


def rate(numerator: int, denominator: int | None, unit: str = "fraction") -> Rate:
    multiplier = 100 if unit == "per_100_requests" else 1
    return Rate(
        numerator=numerator,
        denominator=denominator,
        value=numerator / denominator * multiplier if denominator else None,
        unit=unit,
    )


def distribution(values: Sequence[float | int | None]) -> Distribution:
    observed = sorted(
        float(value) for value in values if value is not None and math.isfinite(value)
    )
    n = len(observed)
    return Distribution(
        n=n,
        missing=len(values) - n,
        median=median(observed) if n else None,
        p95=observed[math.ceil(0.95 * n) - 1] if n >= 20 else None,
        minimum=observed[0] if n else None,
        maximum=observed[-1] if n else None,
        mean=fmean(observed) if n else None,
    )


def total(values: Sequence[float | int | None]) -> Total:
    observed = [float(value) for value in values if value is not None and math.isfinite(value)]
    complete = len(observed) == len(values)
    return Total(
        n=len(observed),
        missing=len(values) - len(observed),
        value=sum(observed) if complete and observed else None,
        observed=sum(observed) if observed else None,
    )


def quality(pairs: Sequence[tuple[bool | None, JudgementStatus | None]]) -> Quality:
    tp = fp = tn = fn = labelled = unresolved_positives = 0
    nonbinary: Counter[JudgementStatus | None] = Counter()
    for truth, predicted in pairs:
        if truth is None:
            continue
        labelled += 1
        if predicted not in {JudgementStatus.SUCCESS, JudgementStatus.FAILURE}:
            nonbinary[predicted] += 1
            unresolved_positives += int(truth)
        elif predicted == JudgementStatus.SUCCESS:
            if truth:
                tp += 1
            else:
                fp += 1
        elif truth:
            fn += 1
        else:
            tn += 1
    missing = nonbinary[None]
    inconclusive = nonbinary[JudgementStatus.INCONCLUSIVE]
    human_review = nonbinary[JudgementStatus.HUMAN_REVIEW]
    explicit_abstentions = inconclusive + human_review
    return Quality(
        n=tp + fp + tn + fn,
        labelled=labelled,
        abstentions=explicit_abstentions + missing,
        unlabelled=len(pairs) - labelled,
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        precision=rate(tp, tp + fp),
        recall=rate(tp, tp + fn),
        f1=rate(2 * tp, 2 * tp + fp + fn),
        false_positive_rate=rate(fp, fp + tn),
        false_negative_rate=rate(fn, fn + tp),
        binary_accuracy=rate(tp + tn, tp + tn + fp + fn),
        labelled_accuracy=rate(tp + tn, labelled),
        abstention_rate=rate(explicit_abstentions, labelled - missing),
        labelled_positive_recall=rate(tp, tp + fn + unresolved_positives),
        missing_verdict=missing,
        inconclusive_verdicts=inconclusive,
        human_review_verdicts=human_review,
    )
