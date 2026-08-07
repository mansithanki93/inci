"""Fail-closed evidence replay checks for the append-only shadow-lab store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .canonical import digest, record_id, to_primitive
from .contracts import Binding, BookLevel, MarketBook, PlayerSide, Score, Transition, TransitionKind
from .live_tennis import LiveTennisMatch, LiveTennisScore
from .store import JsonlStore
from .tennis_transition import classify_transition
from fees import fee_usd
from .paper_broker import PaperBroker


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
            books = tuple(store.records("raw_market_books"))
            bindings = tuple(store.records("derived_bindings"))
            configs = tuple(store.records("derived_runtime_configs"))
        raw_digests = {item["observation"]["raw_digest"] for item in raw}
        snapshots = {item["observation"]["raw_digest"]: self._snapshot(item) for item in raw}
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
            classification = classify_transition(snapshots[item["previous_observation_digest"]], snapshots[item["current_observation_digest"]])
            if classification.kind.value != item["kind"]:
                raise ReplayError("transition_classification_mismatch")
        if len(actions) != len(action_ids) or any(item["action_id"] not in action_ids for item in fills):
            raise ReplayError("action_or_fill_reference_invalid")
        books_by_id = {item["record_id"]: item for item in books}
        self._recompute_opportunities(transitions, actions, fills, books, bindings, configs)
        seen_fill_actions: set[str] = set()
        for item in fills:
            if item["action_id"] in seen_fill_actions:
                raise ReplayError("fill_duplicate_action")
            seen_fill_actions.add(item["action_id"])
            payload = {key: value for key, value in item.items() if key != "record_id"}
            if item["record_id"] != record_id("paper_fill", payload):
                raise ReplayError("fill_id_mismatch")
            quantity = Decimal(item["quantity"])
            if quantity == 0:
                if item["fee"] != "0" or item["vwap"] is not None:
                    raise ReplayError("fill_economics_invalid")
                continue
            if item["source_book_id"] not in books_by_id:
                raise ReplayError("fill_source_missing")
            book = books_by_id[item["source_book_id"]]
            if book["raw_digest"] != item["source_book_raw_digest"] or book["market_ticker"] != item["market_ticker"] or book["captured_at"] != item["filled_at"]:
                raise ReplayError("fill_source_mismatch")
            vwap = Decimal(item["vwap"])
            if Decimal(item["fee"]) != fee_usd(vwap * Decimal("100"), quantity, side="BUY"):
                raise ReplayError("fill_fee_mismatch")
            walk = item["depth_walk"]
            if type(walk) is not list or not walk or sum((Decimal(level["quantity"]) for level in walk), Decimal("0")) != quantity:
                raise ReplayError("fill_depth_walk_invalid")
            available = {level["price"]: Decimal(level["quantity"]) for level in book["asks"]}
            if any(level["price"] not in available or Decimal(level["quantity"]) > available[level["price"]] for level in walk):
                raise ReplayError("fill_depth_not_captured")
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

    def _recompute_opportunities(self, transitions, actions, fills, books, bindings, configs) -> None:
        if not actions:
            return
        if len(bindings) != 1 or len(configs) != 1:
            raise ReplayError("replay_binding_or_config_missing")
        binding_row, config = bindings[0], configs[0]
        try:
            binding = Binding(binding_row["record_id"], binding_row["match_id"], binding_row["event_ticker"], binding_row["player_a_ticker"], binding_row["player_b_ticker"], binding_row["player_a_id"], binding_row["player_b_id"], binding_row["reviewed_digest"])
            captured = tuple(
                MarketBook(row["record_id"], row["market_ticker"], self._timestamp(row["captured_at"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["bids"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["asks"]), row["raw_digest"])
                for row in books
            )
            broker = PaperBroker(latency=timedelta(milliseconds=config["latency_ms"]), max_staleness=timedelta(milliseconds=config["max_staleness_ms"]), depth_cap=None if config["depth_cap"] is None else Decimal(config["depth_cap"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("replay_config_invalid") from error
        stored_actions = {item["record_id"]: item for item in actions}
        stored_fills = {item["action_id"]: item for item in fills}
        for item in transitions:
            if item["kind"] not in {TransitionKind.ADJACENT_A.value, TransitionKind.ADJACENT_B.value}:
                continue
            transition = Transition(item["record_id"], item["match_id"], item["previous_observation_digest"], item["current_observation_digest"], self._timestamp(item["occurred_at"]), TransitionKind(item["kind"]))
            expected = broker.simulate(match_id=transition.match_id, transition_digest=digest("derived_transition", transition), decided_at=transition.occurred_at, binding=binding, requested_quantity=Decimal(config["requested_quantity"]), books=captured)
            for action in expected.actions:
                if to_primitive(action) != stored_actions.get(action.record_id):
                    raise ReplayError("action_recomputation_mismatch")
            for fill in expected.fills:
                if to_primitive(fill) != stored_fills.get(fill.action_id):
                    raise ReplayError("fill_recomputation_mismatch")

    @staticmethod
    def _snapshot(row: dict[str, object]) -> LiveTennisScore:
        try:
            match_row = row["match"]  # type: ignore[index]
            observation = row["observation"]  # type: ignore[index]
            assert isinstance(match_row, dict) and isinstance(observation, dict)
            match = LiveTennisMatch(
                match_row["match_id"], match_row["tour"], match_row["player_a_id"], match_row["player_a_name"],
                match_row["player_b_id"], match_row["player_b_name"], match_row["best_of"], match_row["status"],
            )
            score_row = observation["score"]
            assert isinstance(score_row, dict)
            score = Score(score_row["sets_a"], score_row["sets_b"], score_row["games_a"], score_row["games_b"], score_row["points_a"], score_row["points_b"], PlayerSide(score_row["server"]))
            return LiveTennisScore(match, score, ReplayVerifier._timestamp(observation["observed_at"]), ReplayVerifier._timestamp(observation["received_at"]))
        except (AssertionError, KeyError, TypeError, ValueError) as error:
            raise ReplayError("raw_snapshot_invalid") from error

    @staticmethod
    def _timestamp(value: object) -> datetime:
        if type(value) is not str:
            raise ReplayError("raw_timestamp_invalid")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise ReplayError("raw_timestamp_invalid") from error
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ReplayError("raw_timestamp_invalid")
        return parsed
