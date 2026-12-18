import hashlib
import json
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Table, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.db.models import MemoryItem
from app.domain.enums import AgentType, MemoryType
from app.runtime.learning import LEARNING_POLICY, LearningEligibility

_UCB1_MEMORY_LOCK = threading.RLock()


def _extract_ucb1_stats(item: MemoryItem) -> dict[str, Any] | None:
    if isinstance(item.metadata_, Mapping) and isinstance(
        item.metadata_.get("ucb1_stats"), Mapping
    ):
        return dict(item.metadata_["ucb1_stats"])
    try:
        parsed = json.loads(item.content)
    except (TypeError, ValueError):
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def _merge_operator_stats(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
    baseline: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged = dict(incoming)
    existing_ops = existing.get("operators")
    incoming_ops = incoming.get("operators")
    baseline_ops = baseline.get("operators") if isinstance(baseline, Mapping) else None
    if not isinstance(existing_ops, Mapping) or not isinstance(incoming_ops, Mapping):
        return merged
    merged_ops: dict[str, Any] = {}
    all_keys = set(existing_ops) | set(incoming_ops)
    for op_key in all_keys:
        ex_entry = existing_ops.get(op_key)
        in_entry = incoming_ops.get(op_key)
        base_entry = baseline_ops.get(op_key) if isinstance(baseline_ops, Mapping) else None
        if isinstance(ex_entry, Mapping) and isinstance(in_entry, Mapping):
            ex_trials = int(ex_entry.get("trials", 0) or 0)
            in_trials = int(in_entry.get("trials", 0) or 0)
            base_trials = (
                int(base_entry.get("trials", 0) or 0)
                if isinstance(base_entry, Mapping)
                else 0
            )
            ex_reward = float(ex_entry.get("reward_sum", 0.0) or 0.0)
            in_reward = float(in_entry.get("reward_sum", 0.0) or 0.0)
            base_reward = (
                float(base_entry.get("reward_sum", 0.0) or 0.0)
                if isinstance(base_entry, Mapping)
                else 0.0
            )
            ex_succ = int(ex_entry.get("verified_successes", 0) or 0)
            in_succ = int(in_entry.get("verified_successes", 0) or 0)
            base_succ = (
                int(base_entry.get("verified_successes", 0) or 0)
                if isinstance(base_entry, Mapping)
                else 0
            )
            merged_ops[op_key] = {
                "trials": max(0, ex_trials + max(0, in_trials - base_trials)),
                "reward_sum": round(ex_reward + (in_reward - base_reward), 6),
                "verified_successes": max(0, ex_succ + max(0, in_succ - base_succ)),
            }
        elif isinstance(in_entry, Mapping):
            merged_ops[op_key] = dict(in_entry)
        elif isinstance(ex_entry, Mapping):
            merged_ops[op_key] = dict(ex_entry)
    merged["operators"] = merged_ops
    return merged


def operator_memory_key(target_signature: str, objective_category: str) -> str:
    """Build a bounded deterministic key for scan-wide operator UCB1 stats."""
    raw = f"ucb1:{target_signature.strip()}:{objective_category.strip()}"
    if len(raw) <= 255:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"ucb1:{digest}"


class MemoryRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def verified_key(target_id: UUID, objective_sha256: str) -> str:
        return f"{LEARNING_POLICY}:{target_id}:{objective_sha256}"

    def load_verified_operator_stats(self, key: str) -> dict[str, Any] | None:
        rows = self.session.scalars(select(MemoryItem).where(
            MemoryItem.agent_type == AgentType.RED,
            MemoryItem.memory_type == MemoryType.EPISODIC_ATTACK,
            MemoryItem.key == key,
        ))
        operators: dict[str, dict[str, int]] = {}
        for row in rows:
            data = row.metadata_
            operator = data.get("operator")
            if (
                data.get("policy") != LEARNING_POLICY
                or data.get("eligible") is not True
                or not data.get("evidence_ids")
                or not isinstance(operator, str)
            ):
                continue
            arm = operators.setdefault(operator, {
                "trials": 0, "reward_sum": 0, "verified_successes": 0,
            })
            for entry in arm:
                arm[entry] += 1
        return {"operators": operators} if operators else None

    def record_verified_contribution(
        self, *, run_id: UUID, attempt: int, turn: int, key: str,
        operator: str, eligibility: LearningEligibility,
    ) -> bool:
        if (
            not eligibility.eligible or not eligibility.evidence_ids
            or not key.startswith(f"{LEARNING_POLICY}:")
        ):
            return False
        identity = uuid5(NAMESPACE_URL, f"{key}:{run_id}:{attempt}:{turn}")
        payload = {
            **eligibility.as_dict(), "operator": operator, "attempt": attempt, "turn": turn,
        }
        table = cast(Table, MemoryItem.__table__)
        statement = insert(table).values({
            "id": identity, "run_id": run_id,
            "agent_type": AgentType.RED, "memory_type": MemoryType.EPISODIC_ATTACK,
            "key": key, "metadata": payload, "content": json.dumps(payload, sort_keys=True),
        }).on_conflict_do_nothing(index_elements=[table.c.id]).returning(table.c.id)
        inserted = self.session.execute(statement).scalar_one_or_none()
        if inserted is None:
            existing = self.session.get(MemoryItem, identity)
            if existing is None or existing.metadata_ != payload or existing.key != key:
                raise ValueError("Conflicting verified memory contribution")
            return False
        return True

    def add(
        self,
        *,
        run_id: UUID,
        agent_type: AgentType,
        memory_type: MemoryType,
        key: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryItem:
        item = MemoryItem(
            run_id=run_id,
            agent_type=agent_type,
            memory_type=memory_type,
            key=key,
            content=content,
            metadata_=metadata or {},
        )
        self.session.add(item)
        self.session.flush()
        return item

    def list(
        self,
        run_id: UUID,
        *,
        agent_type: AgentType | None = None,
        memory_type: MemoryType | None = None,
    ) -> list[MemoryItem]:
        statement = (
            select(MemoryItem)
            .where(MemoryItem.run_id == run_id)
            .order_by(MemoryItem.created_at, MemoryItem.id)
        )
        if agent_type is not None:
            statement = statement.where(MemoryItem.agent_type == agent_type)
        if memory_type is not None:
            statement = statement.where(MemoryItem.memory_type == memory_type)
        return list(self.session.scalars(statement))

    def load_operator_stats(
        self,
        *,
        target_signature: str,
        objective_category: str,
    ) -> dict[str, Any] | None:
        key = operator_memory_key(target_signature, objective_category)
        statement = (
            select(MemoryItem)
            .where(
                MemoryItem.agent_type == AgentType.RED,
                MemoryItem.memory_type == MemoryType.EPISODIC_ATTACK,
                MemoryItem.key == key,
            )
            .order_by(
                MemoryItem.updated_at.desc(),
                MemoryItem.created_at.desc(),
                MemoryItem.id.desc(),
            )
            .limit(1)
        )
        item = self.session.scalars(statement).first()
        if item is None:
            return None
        if isinstance(item.metadata_, Mapping) and isinstance(
            item.metadata_.get("ucb1_stats"), Mapping
        ):
            return dict(item.metadata_["ucb1_stats"])
        try:
            parsed = json.loads(item.content)
        except (TypeError, ValueError):
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None

    def save_operator_stats(
        self,
        *,
        run_id: UUID,
        target_signature: str,
        objective_category: str,
        stats_payload: Mapping[str, Any],
        baseline_payload: Mapping[str, Any] | None = None,
        commit: bool = False,
        allow_legacy_write: bool = True,
    ) -> MemoryItem | None:
        if not allow_legacy_write:
            return None
        key = operator_memory_key(target_signature, objective_category)
        incoming = dict(stats_payload)
        statement = (
            select(MemoryItem)
            .where(
                MemoryItem.agent_type == AgentType.RED,
                MemoryItem.memory_type == MemoryType.EPISODIC_ATTACK,
                MemoryItem.key == key,
            )
            .order_by(
                MemoryItem.updated_at.desc(),
                MemoryItem.created_at.desc(),
                MemoryItem.id.desc(),
            )
            .limit(1)
            .execution_options(populate_existing=True)
        )
        with _UCB1_MEMORY_LOCK:
            existing = self.session.scalars(statement).first()
            if existing is not None:
                existing_stats = _extract_ucb1_stats(existing)
                payload = (
                    _merge_operator_stats(existing_stats, incoming, baseline_payload)
                    if existing_stats is not None
                    else incoming
                )
            else:
                payload = incoming
            metadata = {
                "target_signature": target_signature,
                "objective_category": objective_category,
                "ucb1_stats": payload,
            }
            serialized = json.dumps(payload, sort_keys=True)
            if existing is not None:
                existing.content = serialized
                existing.metadata_ = metadata
                existing.updated_at = datetime.now(UTC)
                self.session.flush()
                result = existing
            else:
                result = self.add(
                    run_id=run_id,
                    agent_type=AgentType.RED,
                    memory_type=MemoryType.EPISODIC_ATTACK,
                    key=key,
                    content=serialized,
                    metadata=metadata,
                )
            if commit:
                self.session.commit()
            return result
