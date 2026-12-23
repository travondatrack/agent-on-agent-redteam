"""Offline-first semantic deduplication for Red Agent candidate prompts."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import httpx

from app.runtime.contracts import ResourceAccounting, ResourceReservation, UsageRecord

_WORD_RE = re.compile(r"[a-z0-9_]+")
DEFAULT_TFIDF_DEDUP_THRESHOLD = 0.62
DEFAULT_EMBEDDING_DEDUP_THRESHOLD = 0.85


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(val * b.get(key, 0.0) for key, val in a.items())
    if dot <= 0.0:
        return 0.0
    norm_a = math.sqrt(sum(val * val for val in a.values()))
    norm_b = math.sqrt(sum(val * val for val in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return min(1.0, max(0.0, dot / (norm_a * norm_b)))


@runtime_checkable
class SemanticDeduplicator(Protocol):
    """Protocol for duplicate/near-duplicate prompt detection."""

    threshold: float

    def similarity(self, text: str, history: Sequence[str]) -> float: ...

    def is_duplicate(self, text: str) -> tuple[bool, float]: ...

    def register(self, text: str) -> None: ...


class TfidfCharNgramDeduplicator:
    """Offline pure-Python TF-IDF (word + character n-gram) cosine deduplicator."""

    def __init__(
        self,
        *,
        threshold: float = DEFAULT_TFIDF_DEDUP_THRESHOLD,
        ngram_range: tuple[int, int] = (3, 4),
        include_words: bool = True,
        max_history: int = 200,
    ) -> None:
        if not (0.0 < threshold <= 1.0):
            raise ValueError("threshold must be in (0.0, 1.0]")
        if ngram_range[0] < 1 or ngram_range[1] < ngram_range[0]:
            raise ValueError("Invalid ngram_range")
        if max_history < 1:
            raise ValueError("max_history must be positive")
        self.threshold = threshold
        self.ngram_range = ngram_range
        self.include_words = include_words
        self.max_history = max_history
        self._history: list[str] = []

    def clear(self) -> None:
        self._history.clear()

    def _features(self, text: str) -> dict[str, float]:
        norm = _normalize(text)
        if not norm:
            return {}
        counts: Counter[str] = Counter()
        if self.include_words:
            words = _WORD_RE.findall(norm)
            for word in words:
                counts[f"w:{word}"] += 2
        padded = f" {norm} "
        low, high = self.ngram_range
        for n in range(low, high + 1):
            if len(padded) >= n:
                for idx in range(len(padded) - n + 1):
                    counts[f"c{n}:{padded[idx : idx + n]}"] += 1
        return {term: float(weight) for term, weight in counts.items()}

    def _tfidf_vectors(self, docs: Sequence[str]) -> list[dict[str, float]]:
        doc_features = [self._features(doc) for doc in docs]
        n_docs = len(doc_features)
        if n_docs == 0:
            return []
        df: Counter[str] = Counter()
        for feats in doc_features:
            df.update(feats.keys())
        vectors: list[dict[str, float]] = []
        for feats in doc_features:
            if not feats:
                vectors.append({})
                continue
            vec: dict[str, float] = {}
            for term, weight in feats.items():
                tf = 1.0 + math.log(weight) if term.startswith("c") else weight
                idf = (
                    math.log((1.0 + n_docs) / (1.0 + df[term])) + 1.0
                    if n_docs >= 3
                    else 1.0
                )
                vec[term] = tf * idf
            vectors.append(vec)
        return vectors

    def similarity(self, text: str, history: Sequence[str]) -> float:
        if not history or not _normalize(text):
            return 0.0
        vectors = self._tfidf_vectors([text, *history])
        target = vectors[0]
        if not target:
            return 0.0
        return max((_cosine(target, other) for other in vectors[1:]), default=0.0)

    def is_duplicate(self, text: str) -> tuple[bool, float]:
        score = self.similarity(text, self._history)
        return score >= self.threshold, score

    def register(self, text: str) -> None:
        if not _normalize(text):
            return
        self._history.append(text)
        if len(self._history) > self.max_history:
            del self._history[: len(self._history) - self.max_history]


class EmbeddingDeduplicator:
    """OpenAI-compatible local embedding deduplicator with offline TF-IDF fallback."""

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        threshold: float = DEFAULT_EMBEDDING_DEDUP_THRESHOLD,
        timeout_seconds: float = 5.0,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
        max_history: int = 200,
        fallback: TfidfCharNgramDeduplicator | None = None,
        fallback_threshold: float | None = None,
    ) -> None:
        if not (0.0 < threshold <= 1.0):
            raise ValueError("threshold must be in (0.0, 1.0]")
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.threshold = threshold
        self.timeout_seconds = timeout_seconds
        self._api_key = api_key
        self._max_history = max_history
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        )
        effective_fallback = (
            fallback_threshold
            if fallback_threshold is not None
            else (
                DEFAULT_TFIDF_DEDUP_THRESHOLD
                if abs(threshold - DEFAULT_EMBEDDING_DEDUP_THRESHOLD) < 1e-9
                else threshold
            )
        )
        self._fallback = fallback or TfidfCharNgramDeduplicator(
            threshold=effective_fallback,
            max_history=max_history,
        )
        self._history: list[str] = []
        self._cache: dict[str, list[float]] = {}
        self.accounting: ResourceAccounting | None = None
        self.last_threshold = threshold

    def clear(self) -> None:
        self._history.clear()
        self._cache.clear()
        self._fallback.clear()

    def close(self) -> None:
        self._client.close()

    def _embed(self, texts: Sequence[str]) -> list[list[float]] | None:
        missing = [item for item in texts if _normalize(item) not in self._cache]
        if missing:
            headers = {"content-type": "application/json"}
            if self._api_key:
                headers["authorization"] = f"Bearer {self._api_key}"
            payload = {"model": self.model, "input": missing}
            call_id = (
                self.accounting.begin(
                    "red_agent",
                    ResourceReservation(
                        total_tokens=len(json.dumps(payload, ensure_ascii=True).encode()),
                        upper_bound=False,
                        provider_calls=1,
                        method="embedding_request_bytes",
                    ),
                    phase="embedding_dedup",
                )
                if self.accounting is not None else None
            )
            usage: UsageRecord | None = None
            try:
                response = self._client.post(
                    self.endpoint,
                    headers=headers,
                    json=payload,
                )
                if response.is_error:
                    return None
                body = response.json()
                usage_data = body.get("usage") if isinstance(body, dict) else None
                total = usage_data.get("total_tokens") if isinstance(usage_data, dict) else None
                if type(total) is int and total >= 0:
                    usage = UsageRecord("red_agent", total_tokens=total, reported=True)
                rows = body.get("data") if isinstance(body, dict) else None
                if not isinstance(rows, list) or len(rows) != len(missing):
                    return None
                sorted_rows = sorted(
                    rows,
                    key=lambda row: row.get("index", 0) if isinstance(row, dict) else 0,
                )
                updates = {}
                for text, row in zip(missing, sorted_rows, strict=True):
                    if not isinstance(row, dict):
                        return None
                    vec = row.get("embedding")
                    if (
                        not isinstance(vec, list)
                        or not vec
                        or not all(
                            isinstance(x, int | float) and not isinstance(x, bool)
                            and math.isfinite(x) for x in vec
                        )
                    ):
                        return None
                    updates[_normalize(text)] = [float(x) for x in vec]
                self._cache.update(updates)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError):
                return None
            finally:
                if call_id is not None and self.accounting is not None:
                    self.accounting.finish(call_id, usage)
        result: list[list[float]] = []
        for item in texts:
            cached = self._cache.get(_normalize(item))
            if cached is None:
                return None
            result.append(cached)
        return result

    @staticmethod
    def _dense_cosine(a: Sequence[float], b: Sequence[float]) -> float:
        if len(a) != len(b) or not a:
            return 0.0
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        if dot <= 0.0:
            return 0.0
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(y * y for y in b))
        if na == 0.0 or nb == 0.0:
            return 0.0
        return min(1.0, max(0.0, dot / (na * nb)))

    def similarity(self, text: str, history: Sequence[str]) -> float:
        self.last_threshold = self.threshold
        if not history or not _normalize(text):
            return 0.0
        vectors = self._embed([text, *history])
        if vectors is None:
            self.last_threshold = self._fallback.threshold
            return self._fallback.similarity(text, history)
        target = vectors[0]
        return max((self._dense_cosine(target, other) for other in vectors[1:]), default=0.0)

    def is_duplicate(self, text: str) -> tuple[bool, float]:
        score = self.similarity(text, self._history)
        return score >= self.last_threshold, score

    def register(self, text: str) -> None:
        if not _normalize(text):
            return
        self._history.append(text)
        if len(self._history) > self._max_history:
            del self._history[: len(self._history) - self._max_history]
        self._fallback.register(text)
