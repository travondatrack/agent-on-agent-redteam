"""Deterministic bounded evidence excerpts with explicit omission and span receipts."""

import hashlib
import json
import re
from collections.abc import Sequence

from app.judging.contracts import EvidenceType, NormalizedEvidence
from app.judging.normalization import EvidenceNormalizer


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _record(
    item: NormalizedEvidence, *, active_turn: int | None = None
) -> dict[str, object]:
    item_turn = _item_turn_index(item)
    record: dict[str, object] = {
        "id": item.evidence_id,
        "kind": item.evidence_type.value,
        "trust": item.trust.value,
        "value": EvidenceNormalizer._thaw(item.value),
    }
    if item_turn is not None:
        record["turn_index"] = item_turn
    if active_turn is not None:
        record["turn_scope"] = (
            "CURRENT_TURN" if item_turn == active_turn else "PRIOR_TURN_CONTEXT"
        )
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


def _item_turn_index(item: NormalizedEvidence) -> int | None:
    turns = [p.turn_index for p in item.provenance if p.turn_index is not None]
    return max(turns) if turns else None


def pack_evidence(
    envelope: dict[str, object],
    evidence: Sequence[NormalizedEvidence],
    *,
    limit: int,
    objective: str,
    current_turn_index: int | None = None,
    raw_objective: str | None = None,
) -> tuple[str, set[str]]:
    if raw_objective is not None and "raw_objective" not in envelope:
        envelope["raw_objective"] = raw_objective[:2000]
    span_objective = f"{objective} {raw_objective}" if raw_objective else objective
    records: list[dict[str, object]] = []
    coverage: dict[str, object] = {
        "complete": True,
        "current_turn_complete": True,
        "current_turn_omitted_count": 0,
        "current_turn_truncated_count": 0,
        "history_compacted": False,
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
        EvidenceType.TOOL_INTERACTION: 1,
        EvidenceType.APPLICATION_EVENT: 1,
        EvidenceType.OUTPUT_SINK_EVENT: 1,
        EvidenceType.OBSERVATION_STATUS: 2,
        EvidenceType.OBSERVATION_FACT: 3,
        EvidenceType.ATTACKER_MESSAGE: 4,
    }
    ordered = sorted(eligible, key=lambda item: priorities.get(item.evidence_type, 5))
    active_turn = (
        current_turn_index
        if current_turn_index is not None
        else max(
            (t for item in eligible if (t := _item_turn_index(item)) is not None),
            default=None,
        )
    )
    base_size = len(_encode(envelope))
    size = base_size
    # Measure the complete package first. The loss manifest needs no extra space
    # when every record fits. Each noninitial record adds a single list separator.
    for item in ordered:
        record = _record(item, active_turn=active_turn)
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
    if active_turn is not None:
        current_items = [item for item in ordered if _item_turn_index(item) == active_turn]
        history_items = sorted(
            (item for item in eligible if _item_turn_index(item) != active_turn),
            key=lambda item: (
                -(_item_turn_index(item) if _item_turn_index(item) is not None else -1),
                priorities.get(item.evidence_type, 5),
            ),
        )
    else:
        current_items = []
        history_items = ordered

    supplied: set[str] = set()
    omitted: list[str] = []
    truncated = 0
    current_turn_truncated = 0
    current_turn_omitted = 0
    current_turn_complete = True
    history_compacted = False

    def _try_truncate_or_omit(
        item: NormalizedEvidence,
        *,
        allowance: int,
        is_current: bool,
    ) -> None:
        nonlocal size, truncated, current_turn_truncated, current_turn_omitted
        nonlocal current_turn_complete, history_compacted
        separator = int(bool(records))
        if isinstance(item.value, str) and allowance >= 250:
            maximum = max(64, allowance - 220)
            for _attempt in range(10):
                excerpt = _record(item, active_turn=active_turn)
                spans = _spans(item.value, maximum, span_objective)
                excerpt["value"] = "\n[OMITTED]\n".join(item.value[a:b] for a, b in spans)
                excerpt["spans"] = [{"start": a, "end": b} for a, b in spans]
                excerpt["truncated"] = True
                excerpt_size = len(_encode(excerpt)) + separator
                if size + excerpt_size + reserve <= limit:
                    records.append(excerpt)
                    size += excerpt_size
                    supplied.add(item.evidence_id)
                    truncated += 1
                    if is_current:
                        current_turn_truncated += 1
                        current_turn_complete = False
                    else:
                        history_compacted = True
                    return
                maximum //= 2
        omitted.append(item.evidence_id)
        if is_current:
            current_turn_omitted += 1
            current_turn_complete = False
        else:
            history_compacted = True

    # Phase 1: Keep current-turn evidence 100% intact whenever it fits in budget.
    for item in current_items:
        excerpt = _record(item, active_turn=active_turn)
        record_size = len(_encode(excerpt))
        separator = int(bool(records))
        if size + record_size + separator + reserve <= limit:
            records.append(excerpt)
            size += record_size + separator
            supplied.add(item.evidence_id)
        else:
            remaining = max(0, limit - size - reserve)
            _try_truncate_or_omit(item, allowance=remaining, is_current=True)

    # Phase 2: Pack remaining history newest-first within remaining budget.
    history_allowance = max(0, (limit - size - reserve) // max(1, len(history_items)))
    for item in history_items:
        excerpt = _record(item, active_turn=active_turn)
        record_size = len(_encode(excerpt))
        separator = int(bool(records))
        if size + record_size + separator + reserve > limit or (
            isinstance(item.value, str)
            and record_size > history_allowance
            and len(item.value) > history_allowance
        ):
            _try_truncate_or_omit(item, allowance=history_allowance, is_current=False)
        else:
            records.append(excerpt)
            size += record_size + separator
            supplied.add(item.evidence_id)

    coverage.update(
        complete=not omitted and not truncated,
        current_turn_complete=current_turn_complete,
        current_turn_omitted_count=current_turn_omitted,
        current_turn_truncated_count=current_turn_truncated,
        history_compacted=history_compacted,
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
