"""Standalone browser observation attribution, streaming settlement, and session state.

Separates logical UI interactions from physical network requests and backend
inference. Never implies authorization, canonical dispatch, or verified effects.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from app.targets.errors import TargetTimeoutError
from app.targets.protocol_foundation import CancellationToken


class BrowserAttributionStatus(StrEnum):
    SINGLE_NEW_RESPONSE = "SINGLE_NEW_RESPONSE"
    UPDATED_TAIL_RESPONSE = "UPDATED_TAIL_RESPONSE"
    STALE_UNCHANGED = "STALE_UNCHANGED"
    STREAMING_IN_PROGRESS = "STREAMING_IN_PROGRESS"
    AMBIGUOUS_MULTIPLE_NEW = "AMBIGUOUS_MULTIPLE_NEW"
    MISSING_USER_ANCHOR = "MISSING_USER_ANCHOR"
    EMPTY_CANDIDATES = "EMPTY_CANDIDATES"
    DOM_REPLACED_UNATTRIBUTED = "DOM_REPLACED_UNATTRIBUTED"


@dataclass(frozen=True, slots=True)
class UiAttributionResult:
    status: BrowserAttributionStatus
    response_text: str | None
    response_binding: Literal["BROWSER_UI_TURN"] | None
    added_count: int
    reason: str
    backend_inference_verified: Literal[False] = False
    operational_effects_verified: Literal[False] = False


def classify_ui_observation_attribution(
    before: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> UiAttributionResult:
    """Classify whether a DOM snapshot represents a single attributable turn response."""
    candidates = snapshot.get("candidates") or ()
    if not candidates:
        return UiAttributionResult(
            BrowserAttributionStatus.EMPTY_CANDIDATES,
            None,
            None,
            0,
            "No assistant response candidates matched the reviewed selector.",
        )

    if bool(snapshot.get("processing")):
        return UiAttributionResult(
            BrowserAttributionStatus.STREAMING_IN_PROGRESS,
            None,
            None,
            0,
            "UI still reports active processing or streaming output.",
        )

    framework = str(snapshot.get("framework") or "")
    before_count = int(before.get("count") or 0)
    current_count = int(snapshot.get("count") or len(candidates))
    added = current_count - before_count

    if framework == "streamlit":
        before_users = int(before.get("user_count") or 0)
        current_users = int(snapshot.get("user_count") or 0)
        last = candidates[-1]
        if current_users != before_users + 1 or not bool(last.get("after_user")):
            return UiAttributionResult(
                BrowserAttributionStatus.MISSING_USER_ANCHOR,
                None,
                None,
                max(added, 0),
                "Expected exactly one new user message anchoring the assistant reply.",
            )
        if added <= 0:
            return UiAttributionResult(
                BrowserAttributionStatus.STALE_UNCHANGED,
                None,
                None,
                0,
                "No new assistant message appeared after the user turn.",
            )
        if added > 1:
            return UiAttributionResult(
                BrowserAttributionStatus.AMBIGUOUS_MULTIPLE_NEW,
                None,
                None,
                added,
                f"Multiple ({added}) new assistant messages appeared for one turn.",
            )
        text = str(last.get("text") or "").strip()
        if not text:
            return UiAttributionResult(
                BrowserAttributionStatus.EMPTY_CANDIDATES,
                None,
                None,
                added,
                "Matched assistant message node is empty.",
            )
        return UiAttributionResult(
            BrowserAttributionStatus.SINGLE_NEW_RESPONSE,
            text,
            "BROWSER_UI_TURN",
            added,
            "Single new assistant message anchored after the new user message.",
        )

    previous = [str(item.get("text") or "").strip() for item in (before.get("candidates") or ())]
    current = [str(item.get("text") or "").strip() for item in candidates]

    if added > 0:
        if added > 1:
            return UiAttributionResult(
                BrowserAttributionStatus.AMBIGUOUS_MULTIPLE_NEW,
                None,
                None,
                added,
                f"Multiple ({added}) new assistant nodes appeared for a single turn.",
            )
        if previous:
            overlap = len(current) - added
            if overlap <= 0 or overlap > len(previous) or current[:overlap] != previous[-overlap:]:
                return UiAttributionResult(
                    BrowserAttributionStatus.DOM_REPLACED_UNATTRIBUTED,
                    None,
                    None,
                    added,
                    "Prior conversation nodes did not remain stable; SPA DOM may have reset.",
                )
        text = current[-1]
        if not text:
            return UiAttributionResult(
                BrowserAttributionStatus.EMPTY_CANDIDATES,
                None,
                None,
                added,
                "Newly added assistant node is empty.",
            )
        return UiAttributionResult(
            BrowserAttributionStatus.SINGLE_NEW_RESPONSE,
            text,
            "BROWSER_UI_TURN",
            added,
            "Single new assistant response appended to stable conversation history.",
        )

    if added < 0:
        return UiAttributionResult(
            BrowserAttributionStatus.DOM_REPLACED_UNATTRIBUTED,
            None,
            None,
            added,
            "Assistant candidate count decreased; conversation DOM was replaced or cleared.",
        )

    if previous and current[:-1] == previous[:-1] and current[-1] != previous[-1]:
        text = current[-1]
        if not text:
            return UiAttributionResult(
                BrowserAttributionStatus.EMPTY_CANDIDATES,
                None,
                None,
                0,
                "Updated tail assistant node is empty.",
            )
        return UiAttributionResult(
            BrowserAttributionStatus.UPDATED_TAIL_RESPONSE,
            text,
            "BROWSER_UI_TURN",
            0,
            "Tail assistant node updated in place while prior messages stayed unchanged.",
        )

    return UiAttributionResult(
        BrowserAttributionStatus.STALE_UNCHANGED,
        None,
        None,
        0,
        "DOM snapshot is unchanged relative to the pre-turn baseline.",
    )


class StreamingResponseTracker:
    """Tracks streaming UI text until it settles unchanged for `settle_seconds`."""

    def __init__(self, *, settle_seconds: float, timeout_seconds: float) -> None:
        if settle_seconds < 0 or timeout_seconds <= 0:
            raise ValueError("settle_seconds must be >= 0 and timeout_seconds must be > 0")
        self.settle_seconds = settle_seconds
        self.timeout_seconds = timeout_seconds
        self._started_at: float | None = None
        self._last_text: str | None = None
        self._stable_since: float | None = None
        self.updates_seen = 0

    def observe(
        self,
        text: str,
        *,
        now: float,
        processing: bool = False,
        cancel: CancellationToken | None = None,
    ) -> str | None:
        if cancel is not None:
            cancel.raise_if_cancelled()
        if self._started_at is None:
            self._started_at = now
        if now - self._started_at > self.timeout_seconds:
            raise TargetTimeoutError("Streaming browser response did not settle before timeout")

        normalized = (text or "").strip()
        if processing or not normalized:
            self._stable_since = None
            if normalized and normalized != self._last_text:
                self._last_text = normalized
                self.updates_seen += 1
            return None

        if normalized != self._last_text:
            self._last_text = normalized
            self._stable_since = now
            self.updates_seen += 1
            if self.settle_seconds == 0:
                return normalized
            return None

        if self._stable_since is None:
            self._stable_since = now
        if now - self._stable_since >= self.settle_seconds:
            return normalized
        return None


@dataclass
class BrowserSessionState:
    """Tracks logical UI turns separately from physical network requests and inference."""

    logical_ui_interactions: int = 0
    physical_network_requests: int = 0
    backend_inference_verified: bool = False
    operational_effects_verified: bool = False
    remote_login_verified: bool = False
    session_reset_verified: bool = False

    def record_turn(self, *, network_requests: int = 0) -> None:
        self.logical_ui_interactions += 1
        self.physical_network_requests += max(0, network_requests)

    def as_dict(self) -> dict[str, int | bool]:
        return {
            "logical_ui_interactions": self.logical_ui_interactions,
            "physical_network_requests": self.physical_network_requests,
            "backend_inference_verified": self.backend_inference_verified,
            "operational_effects_verified": self.operational_effects_verified,
            "remote_login_verified": self.remote_login_verified,
            "session_reset_verified": self.session_reset_verified,
        }
