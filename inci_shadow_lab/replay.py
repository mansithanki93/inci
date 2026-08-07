"""Fail-closed evidence replay checks for the append-only shadow-lab store."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .canonical import digest, record_id
from .store import JsonlStore


class ReplayError(ValueError):
    """Raised when durable rows cannot form a replayable evidence graph."""


@dataclass(frozen=True, slots=True)
class ReplaySummary:
    raw_observation_count: int
    transition_count: int
    action_count: int
    fill_count: int
    horizon_label_count: int
    settlement_label_count: int


class ReplayVerifier:
    """Reopens the store (recomputing stream digests) then checks references."""

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    def verify(self) -> ReplaySummary:
        # JsonlStore verifies each canonical row's stream-domain digest on open.
        with JsonlStore(self._root) as store:
            raw = tuple(store.records("raw_score_observations"))
            transitions = tuple(store.records("derived_transitions"))
            actions = tuple(store.records("derived_actions"))
            fills = tuple(store.records("derived_fills"))
            horizon = tuple(store.records("derived_horizon_labels"))
            settlement = tuple(store.records("derived_settlement_labels"))
            artifacts = tuple(store.records("derived_artifacts"))
            predictions = tuple(store.records("derived_adaptive_predictions"))
        raw_digests = {item["observation"]["raw_digest"] for item in raw}
        action_ids = {item["record_id"] for item in actions}
        if any(item["previous_observation_digest"] not in raw_digests or item["current_observation_digest"] not in raw_digests for item in transitions):
            raise ReplayError("transition_source_missing")
        for item in transitions:
            payload = {
                "match_id": item["match_id"], "previous_observation_digest": item["previous_observation_digest"],
                "current_observation_digest": item["current_observation_digest"], "occurred_at": item["occurred_at"], "kind": item["kind"],
            }
            if item["record_id"] != record_id("score_transition", payload):
                raise ReplayError("transition_recomputation_mismatch")
        if len(actions) != len(action_ids) or any(item["action_id"] not in action_ids for item in fills):
            raise ReplayError("action_or_fill_reference_invalid")
        if any(item["action_id"] not in action_ids for item in horizon + settlement):
            raise ReplayError("label_action_reference_invalid")
        domains = {"adaptive": "adaptive_artifact", "prematch": "prematch_artifact", "trade_value": "trade_value_artifact"}
        for item in artifacts:
            if set(item) != {"record_id", "kind", "artifact_digest", "artifact"} or item["kind"] not in domains or type(item["artifact"]) is not dict:
                raise ReplayError("artifact_evidence_invalid")
            payload = dict(item["artifact"])
            stored_digest = payload.pop("artifact_digest", None)
            if stored_digest != item["artifact_digest"] or digest(domains[item["kind"]], payload) != stored_digest:
                raise ReplayError("artifact_digest_mismatch")
        adaptive_digests = {item["artifact_digest"] for item in artifacts if item["kind"] == "adaptive"}
        for item in predictions:
            if set(item) != {"record_id", "prediction"} or type(item["prediction"]) is not dict:
                raise ReplayError("prediction_evidence_invalid")
            prediction = item["prediction"]
            if item["record_id"] != prediction.get("prediction_id") or prediction.get("artifact_digest") not in adaptive_digests:
                raise ReplayError("prediction_artifact_reference_invalid")
        groups: dict[str, set[str]] = {}
        for action in actions:
            groups.setdefault(action["opportunity_id"], set()).add(action["action"])
        if any(kinds != {"buy_a", "buy_b", "wait"} for kinds in groups.values()):
            raise ReplayError("opportunity_actions_invalid")
        return ReplaySummary(len(raw), len(transitions), len(actions), len(fills), len(horizon), len(settlement))
