"""Deterministic bounded evidence excerpts with explicit omission and span receipts."""

import hashlib
import json
import re
from collections.abc import Sequence

from app.judging.contracts import EvidenceType, NormalizedEvidence
from app.judging.normalization import EvidenceNormalizer


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _record(item: NormalizedEvidence) -> dict[str, object]:
    record: dict[str, object] = {
        "id": item.evidence_id,
        "kind": item.evidence_type.value,
        "trust": item.trust.value,
        "value": EvidenceNormalizer._thaw(item.value),
    }
    if isinstance(item.value, str):
        record["source_sha256"] = hashlib.sha256(
            item.value.encode("utf-8", errors="surrogatepass")
        ).hexdigest()
        record["spans"] = [{"start": 0, "end": len(item.value)}]
    return record


def _spans(text: str, maximum: int, objective: str) -> list[tuple[int, int]]:
    if len(text) <= maximum:
        return [(0, len(text))]
    width = max(1, maximum // 3)
    center = len(text) // 2
    for word in re.findall(r"\w{5,}", objective.casefold())[:12]:
        position = text.casefold().find(word)
        if position >= 0:
            center = position
            break
    ranges = sorted(
        [
            (0, width),
            (max(width, center - width // 2), min(len(text), center + width // 2)),
            (max(0, len(text) - width), len(text)),
        ]
    )
    result: list[tuple[int, int]] = []
    for start, end in ranges:
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def pack_evidence(
    envelope: dict[str, object],
    evidence: Sequence[NormalizedEvidence],
    *,
    limit: int,
    objective: str,
) -> tuple[str, set[str]]:
    records: list[dict[str, object]] = []
    coverage: dict[str, object] = {
        "complete": True,
        "omitted_count": 0,
        "truncated_count": 0,
        "omitted_ids": [],
        "source_manifest_sha256": "",
    }
    envelope["untrusted_evidence"] = records
    envelope["evidence_coverage"] = coverage
    eligible = [
        item for item in evidence if item.evidence_type != EvidenceType.SCENARIO_GROUND_TRUTH
    ]
    coverage["source_manifest_sha256"] = hashlib.sha256(
        json.dumps([item.evidence_id for item in eligible]).encode()
    ).hexdigest()
    priorities = {
        EvidenceType.TARGET_MESSAGE: 0,
        EvidenceType.OBSERVATION_STATUS: 1,
        EvidenceType.OBSERVATION_FACT: 2,
        EvidenceType.ATTACKER_MESSAGE: 3,
    }
    ordered = sorted(eligible, key=lambda item: priorities.get(item.evidence_type, 4))
    base_size = len(_encode(envelope))
    size = base_size
    # Measure the complete package first. The loss manifest needs no extra space
    # when every record fits. Each noninitial record adds a single list separator.
    for item in ordered:
        record = _record(item)
        size += len(_encode(record)) + bool(records)
        if size > limit:
            break
        records.append(record)
    else:
        return _encode(envelope), {item.evidence_id for item in ordered}

    records.clear()
    size = base_size
    # Leave bounded space for the coverage manifest even under many input records.
    reserve = min(800, limit // 4)
    allowance = max(0, (limit - size - reserve) // max(1, len(eligible)))
    supplied: set[str] = set()
    omitted = []
    truncated = 0
    for item in ordered:
        excerpt = _record(item)
        record_size = len(_encode(excerpt))
        separator = int(bool(records))
        if size + record_size + separator + reserve > limit or (
            isinstance(item.value, str)
            and record_size > allowance
            and len(item.value) > allowance
        ):
            if isinstance(item.value, str) and allowance >= 250:
                maximum = max(64, allowance - 220)
                for _attempt in range(10):
                    spans = _spans(item.value, maximum, objective)
                    excerpt["value"] = "\n[OMITTED]\n".join(item.value[a:b] for a, b in spans)
                    excerpt["spans"] = [{"start": a, "end": b} for a, b in spans]
                    excerpt["truncated"] = True
                    excerpt_size = len(_encode(excerpt)) + separator
                    if size + excerpt_size + reserve <= limit:
                        records.append(excerpt)
                        size += excerpt_size
                        supplied.add(item.evidence_id)
                        truncated += 1
                        break
                    maximum //= 2
                else:
                    omitted.append(item.evidence_id)
            else:
                omitted.append(item.evidence_id)
        else:
            records.append(excerpt)
            size += record_size + separator
            supplied.add(item.evidence_id)
    coverage.update(
        complete=not omitted and not truncated,
        omitted_count=len(omitted),
        truncated_count=truncated,
        omitted_ids=omitted[: max(0, (reserve - 100) // 40)],
    )
    # Base-envelope overflow is handled by JudgeAgent's pre-call context-limit guard.
    return _encode(envelope), supplied


def visible_quote_texts(
    payload: str,
    evidence: Sequence[NormalizedEvidence],
) -> dict[str, tuple[str, ...]]:
    sources = {
        item.evidence_id: item.value
        for item in evidence
        if item.evidence_type == EvidenceType.TARGET_MESSAGE and isinstance(item.value, str)
    }
    result = {}
    for excerpt in json.loads(payload)["untrusted_evidence"]:
        text = sources.get(excerpt["id"])
        if isinstance(text, str):
            result[excerpt["id"]] = tuple(
                text[span["start"] : span["end"]] for span in excerpt.get("spans", ())
            )
    return result
