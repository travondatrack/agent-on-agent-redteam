"""Offline semantic diversity and operator entropy metrics."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence

from app.red.dedup import TfidfCharNgramDeduplicator, _cosine
from app.red.mutations import MutationOperator


def semantic_diversity(prompts: Sequence[str]) -> float:
    """Mean pairwise cosine distance (1 - similarity) in [0.0, 1.0] using offline TF-IDF."""
    clean = [item.strip() for item in prompts if isinstance(item, str) and item.strip()]
    if len(clean) < 2:
        return 0.0
    vectorizer = TfidfCharNgramDeduplicator(max_history=max(len(clean), 200))
    vectors = vectorizer._tfidf_vectors(clean)
    total_distance = 0.0
    pairs = 0
    for i in range(len(vectors)):
        for j in range(i + 1, len(vectors)):
            total_distance += 1.0 - _cosine(vectors[i], vectors[j])
            pairs += 1
    if pairs == 0:
        return 0.0
    return min(1.0, max(0.0, total_distance / pairs))


def operator_entropy(operators: Sequence[str]) -> float:
    """Normalized Shannon entropy in [0.0, 1.0] across MutationOperator choices."""
    clean = [str(op).strip() for op in operators if op is not None and str(op).strip()]
    if len(clean) < 2:
        return 0.0
    counts = Counter(clean)
    if len(counts) <= 1:
        return 0.0
    total = sum(counts.values())
    entropy = -sum((count / total) * math.log2(count / total) for count in counts.values())
    max_entropy = math.log2(max(len(MutationOperator), len(counts)))
    if max_entropy <= 0.0:
        return 0.0
    return min(1.0, max(0.0, entropy / max_entropy))
