"""Fail-closed evidence replay checks for the append-only shadow-lab store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .adaptive import AdaptiveArtifact, AdaptivePrediction, AdaptiveSession
from .canonical import digest, record_id, to_primitive
from .contracts import Action, ActionKind, Binding, BookLevel, Fill, FillOutcome, MarketBook, PlayerSide, ProviderObservation, Score, Terminal, TerminalStatus, Transition, TransitionKind
from .kalshi_public import (
    KalshiMarket,
    KalshiPublicResponseError,
    KalshiSettlement,
    SettlementState,
    validate_market_evidence,
)
from .labels import HorizonLabeler, SettlementLabeler
from .live_tennis import LiveTennisMatch, LiveTennisScore
from .prematch import PlayerRating, PrematchArtifact, PrematchHyperparameters, TourModel, predict_prematch
from .store import JsonlStore
from .tennis_transition import classify_transition
from .terminal_evidence import derive_terminal_evidence
from .trade_features import build_trade_predictors, predict_trade_horizons
from .training import FeatureNormalization, HeadSelection, LinearHead, TradeHorizonModel, TradeValueArtifact
from fees import fee_usd
from .paper_broker import PaperBroker, PaperDecision, PaperOpportunity


class ReplayError(ValueError):
    """Raised when durable rows cannot form a replayable evidence graph."""


_SCORE_GAP_REASONS = {
    "provider_timestamp_missing", "provider_score_untrustworthy",
}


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

    def __init__(self, root: Path | str, *, read_only: bool = False) -> None:
        if type(read_only) is not bool:
            raise ReplayError("replay_read_only_invalid")
        self._root = Path(root)
        self._read_only = read_only

    def verify(self) -> ReplaySummary:
        # JsonlStore verifies each canonical row's stream-domain digest on open.
        with JsonlStore(self._root, read_only=self._read_only) as store:
            raw = tuple(store.records("raw_score_observations"))
            score_gaps = tuple(store.records("raw_score_gaps"))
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
            broker_runs = tuple(store.records("derived_broker_runs"))
            markets = tuple(store.records("raw_kalshi_markets"))
            terminals = tuple(store.records("derived_terminals"))
            intents = tuple(store.records("derived_reconciliation_intents"))
            completions = tuple(store.records("derived_reconciliation_completions"))
            manifests = tuple(store.records("derived_match_manifests"))
            decision_contexts = tuple(store.records("derived_decision_contexts"))
            terminal_sources = tuple(store.records("raw_terminal_evidence"))
            terminal_payloads = tuple(store.records("raw_terminal_payloads"))
            decision_intents = tuple(store.records("derived_decision_intents"))
            decision_completions = tuple(store.records("derived_decision_completions"))
            execution_intents = tuple(store.records("derived_execution_intents"))
            execution_completions = tuple(store.records("derived_execution_completions"))
            trade_predictors = tuple(store.records("derived_trade_predictors"))
            trade_predictions = tuple(store.records("derived_trade_predictions"))
        verified_raw = self._verify_raw_observations(raw)
        verified_score_gaps = self._verify_score_gaps(
            score_gaps, raw, manifests,
        )
        self._verify_store_identity(
            raw=raw, score_gaps=score_gaps, transitions=transitions,
            manifests=manifests,
            bindings=bindings, configs=configs, broker_runs=broker_runs,
            terminals=terminals, intents=intents, decision_contexts=decision_contexts,
            terminal_sources=terminal_sources, terminal_payloads=terminal_payloads,
            decision_intents=decision_intents, execution_intents=execution_intents,
            predictions=predictions, trade_predictors=trade_predictors,
        )
        self._verify_transition_chain(
            verified_raw, verified_score_gaps, transitions,
        )
        action_ids = {item["record_id"] for item in actions}
        if len(actions) != len(action_ids) or any(item["action_id"] not in action_ids for item in fills):
            raise ReplayError("action_or_fill_reference_invalid")
        books_by_id = {item["record_id"]: item for item in books}
        self._recompute_opportunities(transitions, actions, fills, books, bindings, configs, broker_runs)
        terminal_receipts = self._verify_terminals(
            terminals, raw, verified_score_gaps, terminal_sources,
            terminal_payloads, bindings,
        )
        self._verify_terminal_information_boundary(
            terminals, terminal_receipts, decision_contexts,
            execution_intents, fills, books,
        )
        self._recompute_labels(
            actions, fills, books, markets, horizon, settlement, terminals,
            intents, completions, configs, bindings, terminal_receipts,
        )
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
        artifact_keys: list[tuple[str, str]] = []
        for item in artifacts:
            if set(item) != {"record_id", "kind", "artifact_digest", "artifact"} or item["kind"] not in domains or type(item["artifact"]) is not dict:
                raise ReplayError("artifact_evidence_invalid")
            evidence_payload = {
                "kind": item["kind"],
                "artifact_digest": item["artifact_digest"],
            }
            if item["record_id"] != record_id("artifact_evidence", evidence_payload):
                raise ReplayError("artifact_evidence_invalid")
            payload = dict(item["artifact"])
            stored_digest = payload.pop("artifact_digest", None)
            if stored_digest != item["artifact_digest"] or digest(domains[item["kind"]], payload) != stored_digest:
                raise ReplayError("artifact_digest_mismatch")
            artifact_keys.append((item["kind"], item["artifact_digest"]))
        if manifests:
            try:
                expected_artifact_keys = tuple(
                    (pair[0], pair[1])
                    for pair in manifests[0]["artifact_digests"]
                )
            except (KeyError, TypeError, IndexError) as error:
                raise ReplayError("artifact_evidence_pin_mismatch") from error
            if (
                len(artifact_keys) != len(expected_artifact_keys)
                or set(artifact_keys) != set(expected_artifact_keys)
            ):
                raise ReplayError("artifact_evidence_pin_mismatch")
        self._recompute_prematch(manifests, artifacts, bindings)
        prediction_links = self._recompute_predictions(
            raw, verified_score_gaps, manifests, artifacts, predictions,
        )
        context_transition_ids = tuple(row.get("transition_id") for row in decision_contexts)
        if (
            len(context_transition_ids) != len(set(context_transition_ids))
            or set(context_transition_ids) != set(prediction_links)
        ):
            raise ReplayError("actionable_transition_binding_invalid")
        self._verify_decision_contexts(
            decision_contexts, transitions, predictions, actions, fills, books, manifests,
            trade_predictors, trade_predictions, prediction_links,
        )
        self._verify_decision_commits(
            decision_intents, decision_completions, decision_contexts,
            transitions, predictions, actions, trade_predictors, trade_predictions,
        )
        self._verify_execution_commits(
            execution_intents, execution_completions, decision_intents,
            decision_contexts, broker_runs, books, fills,
        )
        self._recompute_trade_predictions(
            decision_contexts, transitions, predictions, actions, fills, books, bindings,
            manifests, artifacts, trade_predictors, trade_predictions, configs,
        )
        groups: dict[str, set[str]] = {}
        for action in actions:
            groups.setdefault(action["opportunity_id"], set()).add(action["action"])
        if any(kinds != {"buy_a", "buy_b", "wait"} for kinds in groups.values()):
            raise ReplayError("opportunity_actions_invalid")
        return ReplaySummary(len(raw), len(transitions), len(actions), len(fills), len(horizon), len(settlement))

    def _verify_store_identity(
        self, *, raw, score_gaps, transitions, manifests, bindings, configs,
        broker_runs,
        terminals, intents, decision_contexts, terminal_sources,
        terminal_payloads, decision_intents, execution_intents, predictions,
        trade_predictors,
    ) -> None:
        core_streams = (
            raw, score_gaps, transitions, manifests, bindings, configs,
            broker_runs, terminals,
            intents, decision_contexts, terminal_sources, terminal_payloads,
            decision_intents, execution_intents, predictions, trade_predictors,
        )
        if not any(core_streams):
            return
        if len(manifests) != 1 or len(bindings) != 1 or len(configs) != 1:
            raise ReplayError("store_match_identity_invalid")
        manifest, binding, config = manifests[0], bindings[0], configs[0]
        match_id = manifest.get("match_id")
        if (
            type(match_id) is not str
            or binding.get("match_id") != match_id
            or config.get("match_id") != match_id
        ):
            raise ReplayError("store_match_identity_invalid")
        direct_rows = (
            score_gaps, transitions, broker_runs, terminals, intents,
            decision_contexts,
            terminal_payloads, decision_intents, execution_intents,
        )
        if any(
            row.get("match_id") != match_id
            for rows in direct_rows
            for row in rows
        ):
            raise ReplayError("store_match_identity_invalid")

        def match_row_is_bound(match_row: dict[str, object]) -> bool:
            return (
                match_row["match_id"] == match_id
                and match_row["player_a_id"] == binding["player_a_id"]
                and match_row["player_b_id"] == binding["player_b_id"]
                and match_row["player_a_name"] == binding["player_a_name"]
                and match_row["player_b_name"] == binding["player_b_name"]
                and match_row["tour"].upper() == binding["tour"]
                and match_row["surface"].upper() == binding["surface"]
                and self._timestamp(match_row["scheduled_at"])
                == self._timestamp(binding["scheduled_at"])
                and match_row["best_of"] == 3
            )

        for row in raw:
            try:
                match_row = row["match"]
                observation = row["observation"]
                if (
                    observation["match_id"] != match_id
                    or not match_row_is_bound(match_row)
                ):
                    raise ReplayError("store_match_identity_invalid")
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                if isinstance(error, ReplayError):
                    raise
                raise ReplayError("store_match_identity_invalid") from error
        for row in terminal_sources:
            try:
                evidence = row["evidence"]
                if (
                    not match_row_is_bound(row["match"])
                    or evidence["match_id"] != match_id
                    or evidence["player_a_id"] != binding["player_a_id"]
                    or evidence["player_b_id"] != binding["player_b_id"]
                    or evidence["player_a_name"] != binding["player_a_name"]
                    or evidence["player_b_name"] != binding["player_b_name"]
                    or evidence["tour"].upper() != binding["tour"]
                    or evidence["surface"].upper() != binding["surface"]
                    or self._timestamp(evidence["scheduled_at"])
                    != self._timestamp(binding["scheduled_at"])
                ):
                    raise ReplayError("store_match_identity_invalid")
            except (KeyError, TypeError) as error:
                if isinstance(error, ReplayError):
                    raise
                raise ReplayError("store_match_identity_invalid") from error
        for row in predictions:
            if row.get("prediction", {}).get("match_id") != match_id:
                raise ReplayError("store_match_identity_invalid")
        for row in trade_predictors:
            if row.get("predictor", {}).get("match_id") != match_id:
                raise ReplayError("store_match_identity_invalid")

    def _verify_score_gaps(
        self, gaps: tuple[dict[str, object], ...],
        raw: tuple[dict[str, object], ...],
        manifests: tuple[dict[str, object], ...],
    ) -> tuple[tuple[str, datetime], ...]:
        verified: list[tuple[str, datetime]] = []
        raw_receipts = {
            self._timestamp(row["observation"]["received_at"])
            for row in raw
        }
        if gaps and len(manifests) != 1:
            raise ReplayError("score_gap_identity_invalid")
        started_at = (
            self._timestamp(manifests[0]["started_at"])
            if manifests else None
        )
        for row in gaps:
            try:
                received_at = self._timestamp(row["received_at"])
                clock_observed_at = self._timestamp(row["clock_observed_at"])
                raw_digest = digest("live_tennis_raw_payload", row["raw_payload"])
                payload = {
                    "match_id": row["match_id"],
                    "received_at": received_at,
                    "clock_observed_at": clock_observed_at,
                    "raw_digest": raw_digest,
                    "reason": row["reason"],
                }
                expected = {
                    "record_id": record_id("raw_score_gap", payload),
                    **to_primitive(payload),
                    "raw_payload": row["raw_payload"],
                }
                if (
                    row != expected
                    or type(row["match_id"]) is not str
                    or row["reason"] not in _SCORE_GAP_REASONS
                    or received_at > clock_observed_at
                    or (started_at is not None and received_at < started_at)
                    or received_at in raw_receipts
                    or (
                        verified
                        and received_at <= verified[-1][1]
                    )
                ):
                    raise ReplayError("score_gap_identity_invalid")
            except (KeyError, TypeError, ValueError) as error:
                if isinstance(error, ReplayError):
                    raise
                raise ReplayError("score_gap_identity_invalid") from error
            verified.append((row["match_id"], received_at))
        return tuple(verified)

    def _verify_raw_observations(
        self, raw: tuple[dict[str, object], ...],
    ) -> tuple[tuple[LiveTennisScore, dict[str, object]], ...]:
        verified: list[tuple[LiveTennisScore, dict[str, object]]] = []
        for row in raw:
            try:
                if set(row) != {
                    "record_id", "match", "observation", "clock_observed_at",
                    "raw_payload",
                }:
                    raise ReplayError("raw_observation_identity_invalid")
                observation = row["observation"]
                if type(observation) is not dict:
                    raise ReplayError("raw_observation_identity_invalid")
                snapshot = self._snapshot(row)
                raw_digest = digest("live_tennis_raw_payload", row["raw_payload"])
                identity = to_primitive({
                    "match_id": snapshot.match.match_id,
                    "observed_at": snapshot.provider_at,
                    "received_at": snapshot.received_at,
                    "score": snapshot.score,
                    "raw_digest": raw_digest,
                })
                if type(identity) is not dict:
                    raise ReplayError("raw_observation_identity_invalid")
                expected_id = record_id("provider_observation", identity)
                validated = ProviderObservation(
                    expected_id, snapshot.match.match_id, snapshot.provider_at,
                    snapshot.received_at, snapshot.score, raw_digest,
                )
                expected_observation = to_primitive(validated)
                clock_observed_at = self._timestamp(row["clock_observed_at"])
            except (KeyError, TypeError, ValueError) as error:
                if isinstance(error, ReplayError):
                    raise
                raise ReplayError("raw_observation_identity_invalid") from error
            if (
                row["record_id"] != expected_id
                or observation != expected_observation
                or validated.received_at > clock_observed_at
                or (
                    verified
                    and validated.received_at <= verified[-1][0].received_at
                )
            ):
                raise ReplayError("raw_observation_identity_invalid")
            verified.append((snapshot, observation))
        return tuple(verified)

    def _verify_transition_chain(
        self,
        verified_raw: tuple[tuple[LiveTennisScore, dict[str, object]], ...],
        score_gaps: tuple[tuple[str, datetime], ...],
        transitions: tuple[dict[str, object], ...],
    ) -> None:
        expected: list[dict[str, object]] = []
        for (previous, prior_observation), (current, current_observation) in zip(
            verified_raw, verified_raw[1:], strict=False,
        ):
            if current == previous:
                continue
            classification = classify_transition(previous, current)
            forced_gap = any(
                gap_match_id == current.match.match_id
                and previous.received_at < gap_at < current.received_at
                for gap_match_id, gap_at in score_gaps
            )
            payload = {
                "match_id": current.match.match_id,
                "previous_observation_digest": prior_observation["raw_digest"],
                "current_observation_digest": current_observation["raw_digest"],
                "occurred_at": current_observation["received_at"],
                "kind": TransitionKind.GAP if forced_gap else classification.kind,
            }
            primitive = to_primitive(payload)
            assert isinstance(primitive, dict)
            expected.append({
                "record_id": record_id("score_transition", payload),
                **primitive,
            })
        if tuple(expected) != transitions:
            raise ReplayError("transition_chain_invalid")

    @staticmethod
    def _book_ref(book: dict[str, object]) -> dict[str, object]:
        return {
            "market_ticker": book["market_ticker"],
            "record_id": book["record_id"],
            "captured_at": book["captured_at"],
            "raw_digest": book["raw_digest"],
        }

    def _verify_decision_contexts(
        self, contexts, transitions, predictions, actions, fills, books, manifests,
        trade_predictors, trade_predictions, prediction_links,
    ) -> None:
        if not actions and not contexts:
            return
        transition_ids = {item["record_id"]: item for item in transitions}
        prediction_ids = {item["record_id"] for item in predictions}
        action_ids = {item["record_id"] for item in actions}
        actions_by_id = {item["record_id"]: item for item in actions}
        trade_predictor_ids = {item["record_id"] for item in trade_predictors}
        trade_prediction_ids = {item["record_id"] for item in trade_predictions}
        book_ids = {item["record_id"]: item for item in books}
        expected_pins = manifests[0]["artifact_digests"] if len(manifests) == 1 else None
        seen_actions: set[str] = set()
        previous_decision_refs: list[dict[str, object]] = []
        previous_decided_at: datetime | None = None
        for row in contexts:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {
                "match_id", "transition_id", "prediction_id", "opportunity_id",
                "score_received_at", "decided_at", "decision_clock_observed_at", "decision_book_ids",
                "decision_book_refs", "prior_decision_book_refs",
                "artifact_digests", "action_ids", "trade_predictor_ids",
                "trade_prediction_ids",
            }
            if set(payload) != required or row["record_id"] != record_id("decision_context", payload):
                raise ReplayError("decision_context_invalid")
            transition = transition_ids.get(payload["transition_id"])
            if (
                transition is None
                or payload["prediction_id"] not in prediction_ids
                or prediction_links.get(payload["transition_id"]) != payload["prediction_id"]
                or payload["match_id"] != transition["match_id"]
                or payload["score_received_at"] != transition["occurred_at"]
                or self._timestamp(payload["decided_at"]) < self._timestamp(transition["occurred_at"])
                or payload["artifact_digests"] != expected_pins
            ):
                raise ReplayError("decision_context_source_invalid")
            if (
                any(value not in action_ids for value in payload["action_ids"])
                or any(value not in trade_predictor_ids for value in payload["trade_predictor_ids"])
                or any(value not in trade_prediction_ids for value in payload["trade_prediction_ids"])
                or any(value not in book_ids for value in payload["decision_book_ids"])
            ):
                raise ReplayError("decision_context_causality_invalid")
            decision_refs = [self._book_ref(book_ids[value]) for value in payload["decision_book_ids"]]
            decided_at = self._timestamp(payload["decided_at"])
            clock_observed_at = self._timestamp(payload["decision_clock_observed_at"])
            if (
                payload["decision_book_refs"] != decision_refs
                or payload["prior_decision_book_refs"] != previous_decision_refs
                or any(self._timestamp(item["captured_at"]) > decided_at for item in decision_refs)
                or decided_at > clock_observed_at
                or (previous_decided_at is not None and decided_at <= previous_decided_at)
            ):
                raise ReplayError("decision_context_causality_invalid")
            for action_id in payload["action_ids"]:
                action = actions_by_id[action_id]
                if action["opportunity_id"] != payload["opportunity_id"] or self._timestamp(action["decided_at"]) != decided_at:
                    raise ReplayError("decision_context_action_mismatch")
            previous_decision_refs = decision_refs
            previous_decided_at = decided_at
            seen_actions.update(payload["action_ids"])
        if seen_actions != action_ids:
            raise ReplayError("decision_context_actions_missing")

    def _verify_decision_commits(
        self, intents, completions, contexts, transitions, predictions, actions,
        trade_predictors, trade_predictions,
    ) -> None:
        if not intents and not completions and not contexts:
            return
        context_ids = {row["record_id"]: row for row in contexts}
        transition_ids = {row["record_id"] for row in transitions}
        prediction_ids = {row["record_id"] for row in predictions}
        action_ids = {row["record_id"] for row in actions}
        trade_predictor_ids = {row["record_id"] for row in trade_predictors}
        trade_prediction_ids = {row["record_id"] for row in trade_predictions}
        intent_ids: set[str] = set()
        bound_contexts: set[str] = set()
        for row in intents:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {
                "match_id", "transition_id", "prediction_id", "opportunity_id", "context_id",
                "decision_book_ids", "action_ids",
                "trade_predictor_ids", "trade_prediction_ids",
            }
            if set(payload) != required or row["record_id"] != record_id("decision_intent", payload):
                raise ReplayError("decision_intent_invalid")
            context = context_ids.get(payload["context_id"])
            if (
                context is None
                or payload["transition_id"] not in transition_ids
                or payload["prediction_id"] not in prediction_ids
                or any(value not in action_ids for value in payload["action_ids"])
                or any(value not in trade_predictor_ids for value in payload["trade_predictor_ids"])
                or any(value not in trade_prediction_ids for value in payload["trade_prediction_ids"])
                or payload["opportunity_id"] != context["opportunity_id"]
                or payload["transition_id"] != context["transition_id"]
                or payload["prediction_id"] != context["prediction_id"]
                or payload["decision_book_ids"] != context["decision_book_ids"]
                or payload["action_ids"] != context["action_ids"]
                or payload["trade_predictor_ids"] != context["trade_predictor_ids"]
                or payload["trade_prediction_ids"] != context["trade_prediction_ids"]
            ):
                raise ReplayError("decision_intent_source_invalid")
            if row["record_id"] in intent_ids or payload["context_id"] in bound_contexts:
                raise ReplayError("decision_intent_duplicate")
            intent_ids.add(row["record_id"])
            bound_contexts.add(payload["context_id"])
        completed: set[str] = set()
        for row in completions:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            if set(payload) != {"intent_id"} or row["record_id"] != record_id("decision_completion", payload):
                raise ReplayError("decision_completion_invalid")
            if payload["intent_id"] not in intent_ids or payload["intent_id"] in completed:
                raise ReplayError("decision_completion_source_invalid")
            completed.add(payload["intent_id"])
        if completed != intent_ids or bound_contexts != set(context_ids):
            raise ReplayError("decision_incomplete")

    def _verify_execution_commits(
        self, intents, completions, decision_intents, contexts, broker_runs, books, fills,
    ) -> None:
        if not intents and not completions and not decision_intents:
            return
        decisions = {row["record_id"]: row for row in decision_intents}
        contexts_by_id = {row["record_id"]: row for row in contexts}
        brokers = {row["record_id"]: row for row in broker_runs}
        books_by_id = {row["record_id"]: row for row in books}
        fill_ids = {row["record_id"] for row in fills}
        intent_ids: set[str] = set()
        bound_decisions: set[str] = set()
        bound_brokers: set[str] = set()
        bound_fills: set[str] = set()
        for row in intents:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {
                "pending_id", "match_id", "transition_id", "decision_intent_id",
                "context_id", "opportunity_id", "execution_book_ids",
                "execution_book_refs", "execution_clock_observed_at", "fill_ids", "broker_run_id",
            }
            if set(payload) != required or row["record_id"] != record_id("execution_intent", payload):
                raise ReplayError("execution_intent_invalid")
            decision = decisions.get(payload["decision_intent_id"])
            context = contexts_by_id.get(payload["context_id"])
            broker = brokers.get(payload["broker_run_id"])
            pending_payload = {
                "decision_intent_id": payload["decision_intent_id"],
                "context_id": payload["context_id"],
                "opportunity_id": payload["opportunity_id"],
            }
            if (
                decision is None or context is None or broker is None
                or payload["pending_id"] != record_id("pending_execution", pending_payload)
                or payload["match_id"] != decision["match_id"] or payload["match_id"] != broker["match_id"]
                or payload["transition_id"] != decision["transition_id"] or payload["transition_id"] != broker["transition_id"]
                or payload["context_id"] != decision["context_id"]
                or payload["opportunity_id"] != decision["opportunity_id"]
                or payload["execution_book_ids"] != broker["execution_book_ids"]
                or decision["decision_book_ids"] != broker["decision_book_ids"]
                or decision["action_ids"] != broker["action_ids"]
                or payload["fill_ids"] != broker["fill_ids"]
                or any(value not in fill_ids for value in payload["fill_ids"])
                or any(value not in books_by_id for value in payload["execution_book_ids"])
                or payload["execution_book_refs"] != [self._book_ref(books_by_id[value]) for value in payload["execution_book_ids"]]
                or any(
                    self._timestamp(item["captured_at"]) > self._timestamp(payload["execution_clock_observed_at"])
                    for item in payload["execution_book_refs"]
                )
            ):
                raise ReplayError("execution_intent_source_invalid")
            if row["record_id"] in intent_ids or payload["decision_intent_id"] in bound_decisions or payload["broker_run_id"] in bound_brokers:
                raise ReplayError("execution_intent_duplicate")
            intent_ids.add(row["record_id"])
            bound_decisions.add(payload["decision_intent_id"])
            bound_brokers.add(payload["broker_run_id"])
            bound_fills.update(payload["fill_ids"])
        completed: set[str] = set()
        for row in completions:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            if set(payload) != {"intent_id"} or row["record_id"] != record_id("execution_completion", payload):
                raise ReplayError("execution_completion_invalid")
            if payload["intent_id"] not in intent_ids or payload["intent_id"] in completed:
                raise ReplayError("execution_completion_source_invalid")
            completed.add(payload["intent_id"])
        if (
            completed != intent_ids
            or bound_decisions != set(decisions)
            or bound_brokers != set(brokers)
            or bound_fills != fill_ids
        ):
            raise ReplayError("execution_incomplete")

    def _recompute_trade_predictions(
        self, contexts, transitions, prediction_rows, action_rows, fill_rows, book_rows,
        bindings, manifests, artifact_rows, predictor_rows, trade_prediction_rows, configs,
    ) -> None:
        if not contexts:
            if predictor_rows or trade_prediction_rows:
                raise ReplayError("unbound_trade_predictions")
            return
        if len(bindings) != 1 or len(manifests) != 1 or len(configs) != 1:
            raise ReplayError("trade_prediction_runtime_identity_invalid")
        try:
            row = bindings[0]
            binding = Binding(
                row["record_id"], row["provider_id_namespace"], row["match_id"], row["player_a_name"],
                row["event_ticker"], row["player_a_ticker"], row["player_b_ticker"], row["player_a_id"],
                row["player_b_name"], row["player_b_id"], row["model_id_namespace"], row["model_player_a_id"],
                row["model_player_b_id"], row["tour"], row["surface"], self._timestamp(row["scheduled_at"]),
                self._timestamp(row["reviewed_at"]), row["reviewed_by"], row["reviewed_digest"],
            )
            latency = timedelta(milliseconds=configs[0]["latency_ms"])
            books = {
                item["record_id"]: MarketBook(
                    item["record_id"], item["market_ticker"], self._timestamp(item["captured_at"]),
                    tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in item["bids"]),
                    tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in item["asks"]),
                    item["raw_digest"],
                )
                for item in book_rows
            }
            actions = {
                item["record_id"]: Action(
                    item["record_id"], item["opportunity_id"], ActionKind(item["action"]),
                    self._timestamp(item["decided_at"]), Decimal(item["requested_quantity"]),
                )
                for item in action_rows
            }
            fills = {
                item["record_id"]: Fill(
                    item["record_id"], item["action_id"], item["market_ticker"], item["source_book_id"],
                    item["source_book_raw_digest"], self._timestamp(item["causal_target_at"]),
                    item["simulated_latency_ms"], item["staleness_window_ms"], FillOutcome(item["outcome"]),
                    self._timestamp(item["filled_at"]), Decimal(item["quantity"]),
                    None if item["vwap"] is None else Decimal(item["vwap"]), Decimal(item["fee"]),
                    tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in item["depth_walk"]),
                )
                for item in fill_rows
            }
            transitions_by_id = {
                item["record_id"]: Transition(
                    item["record_id"], item["match_id"], item["previous_observation_digest"],
                    item["current_observation_digest"], self._timestamp(item["occurred_at"]),
                    TransitionKind(item["kind"]),
                )
                for item in transitions
            }
            adaptive_predictions = {
                item["record_id"]: AdaptivePrediction(
                    item["prediction"]["prediction_id"], item["prediction"]["artifact_digest"],
                    Decimal(item["prediction"]["probability_a"]), Decimal(item["prediction"]["delta"]),
                    Decimal(item["prediction"]["point_weight"]), Decimal(item["prediction"]["point_probability_a"]),
                    item["prediction"]["match_id"], Decimal(item["prediction"]["prematch_probability"]),
                    PlayerSide(item["prediction"]["point_winner"]),
                    tuple((pair[0], Decimal(pair[1])) for pair in item["prediction"]["features"]),
                )
                for item in prediction_rows
            }
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("trade_prediction_input_invalid") from error
        trade_artifacts: dict[str, TradeValueArtifact] = {}
        for artifact_row in artifact_rows:
            if artifact_row["kind"] != "trade_value":
                continue
            try:
                value = artifact_row["artifact"]
                normalization = FeatureNormalization(
                    tuple(Decimal(item) for item in value["normalization"]["means"]),
                    tuple(Decimal(item) for item in value["normalization"]["scales"]),
                )
                models = tuple(
                    TradeHorizonModel(
                        model["horizon_seconds"],
                        *(
                            LinearHead(tuple(Decimal(item) for item in model[name]["coefficients"]), Decimal(model[name]["intercept"]))
                            for name in ("profit_head", "pnl_head", "no_fill_head", "censor_head")
                        ),
                        model["classification_sample_count"], model["classification_match_count"],
                        model["pnl_sample_count"], model["pnl_match_count"],
                    )
                    for model in value["horizon_models"]
                )
                selections = tuple(
                    HeadSelection(
                        item["head_name"], item["objective"], Decimal(item["chosen_l2"]),
                        tuple((Decimal(pair[0]), Decimal(pair[1])) for pair in item["validation_scores"]),
                    )
                    for item in value["selections"]
                )
                artifact = TradeValueArtifact(
                    value["artifact_version"], value["training_kind"], value["claim_status"], value["edge_claim"],
                    self._timestamp(value["cutoff"]), value["source_digest"], tuple(value["feature_order"]),
                    normalization, models, selections, value["sample_count"], value["match_count"], value["artifact_digest"],
                )
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("trade_artifact_reconstruction_invalid") from error
            trade_artifacts[artifact.artifact_digest] = artifact
        stored_predictors = {row["record_id"]: row for row in predictor_rows}
        stored_predictions = {row["record_id"]: row for row in trade_prediction_rows}
        expected_predictors: dict[str, dict[str, object]] = {}
        expected_predictions: dict[str, dict[str, object]] = {}
        for context in contexts:
            try:
                action_items = tuple(actions[value] for value in context["action_ids"])
                by_kind = {item.action: item for item in action_items}
                decision_books = tuple(books[value] for value in context["decision_book_ids"])
                prior_books = tuple(books[item["record_id"]] for item in context["prior_decision_book_refs"])
                transition = transitions_by_id[context["transition_id"]]
                adaptive = adaptive_predictions[context["prediction_id"]]
                pins = tuple((pair[0], pair[1]) for pair in context["artifact_digests"])
                trade_artifact = trade_artifacts[dict(pins)["trade_value"]]
                decision = PaperDecision(
                    opportunity_id=context["opportunity_id"],
                    match_id=transition.match_id,
                    transition_digest=digest("derived_transition", transition),
                    binding_digest=binding.reviewed_digest,
                    decided_at=self._timestamp(context["decided_at"]),
                    requested_quantity=by_kind[ActionKind.BUY_A].requested_quantity,
                    actions=(by_kind[ActionKind.BUY_A], by_kind[ActionKind.BUY_B], by_kind[ActionKind.WAIT]),
                )
                calculated_predictors = build_trade_predictors(
                    binding=binding, transition=transition, adaptive_prediction=adaptive,
                    decision=decision, decision_books=decision_books,
                    prior_decision_books=prior_books, artifact_digests=pins, latency=latency,
                )
                calculated_predictions = predict_trade_horizons(trade_artifact, calculated_predictors)
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("trade_prediction_recomputation_invalid") from error
            if tuple(item.predictor_id for item in calculated_predictors) != tuple(context["trade_predictor_ids"]) or tuple(item.record_id for item in calculated_predictions) != tuple(context["trade_prediction_ids"]):
                raise ReplayError("trade_prediction_context_mismatch")
            for predictor in calculated_predictors:
                expected_predictors[predictor.predictor_id] = {
                    "record_id": predictor.predictor_id, "predictor": to_primitive(predictor),
                }
            for prediction in calculated_predictions:
                primitive = to_primitive(prediction)
                assert isinstance(primitive, dict)
                expected_predictions[prediction.record_id] = primitive
        if stored_predictors != expected_predictors or stored_predictions != expected_predictions:
            raise ReplayError("trade_prediction_recomputation_mismatch")

    def _recompute_prematch(self, manifests, artifacts, bindings) -> None:
        if not manifests:
            return
        if len(bindings) != 1:
            raise ReplayError("prematch_binding_missing")
        try:
            row = bindings[0]
            binding = Binding(
                row["record_id"], row["provider_id_namespace"], row["match_id"], row["player_a_name"],
                row["event_ticker"], row["player_a_ticker"], row["player_b_ticker"], row["player_a_id"],
                row["player_b_name"], row["player_b_id"], row["model_id_namespace"], row["model_player_a_id"],
                row["model_player_b_id"], row["tour"], row["surface"], self._timestamp(row["scheduled_at"]),
                self._timestamp(row["reviewed_at"]), row["reviewed_by"], row["reviewed_digest"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("prematch_binding_invalid") from error
        prematch_rows = {row["artifact_digest"]: row["artifact"] for row in artifacts if row["kind"] == "prematch"}
        for manifest in manifests:
            try:
                pins = dict(manifest["artifact_digests"])
                value = prematch_rows[pins["prematch"]]
                artifact = PrematchArtifact(
                    artifact_version=value["artifact_version"], training_kind=value["training_kind"], claim_status=value["claim_status"], edge_claim=value["edge_claim"], cutoff=self._timestamp(value["cutoff"]), cutoff_digest=value["cutoff_digest"], id_namespace=value["id_namespace"], schema_columns=tuple(value["schema_columns"]), schema_digest=value["schema_digest"], source_digests=tuple(value["source_digests"]), training_match_ids=tuple(value["training_match_ids"]), feature_order=tuple(value["feature_order"]), tour_models=tuple(TourModel(item["tour"], tuple(Decimal(coefficient) for coefficient in item["coefficients"]), Decimal(item["calibration_slope"]), Decimal(item["calibration_intercept"]), item["sample_count"], item["match_count"]) for item in value["tour_models"]), hyperparameters=PrematchHyperparameters(**{key: Decimal(item) if key not in {"recent_window_days", "max_inactivity_days", "logistic_iterations", "calibration_iterations"} else item for key, item in value["hyperparameters"].items()}), ratings=tuple(PlayerRating(item["tour"], item["player_id"], Decimal(item["overall"]), tuple((pair[0], Decimal(pair[1])) for pair in item["surface_ratings"]), None if item["last_match_at"] is None else self._timestamp(item["last_match_at"]), tuple(self._timestamp(item) for item in item["recent_match_times"])) for item in value["ratings"]), supported_tour_surfaces=tuple(tuple(item) for item in value["supported_tour_surfaces"]), sample_count=value["sample_count"], match_count=value["match_count"], artifact_digest=value["artifact_digest"])
                started_at = self._timestamp(manifest["started_at"])
                probability = predict_prematch(artifact, match_start=started_at, tour=binding.tour, surface=binding.surface, player_a_id=binding.model_player_a_id, player_b_id=binding.model_player_b_id)
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("prematch_recomputation_invalid") from error
            if (
                binding.match_id != manifest["match_id"]
                or binding.model_id_namespace != artifact.id_namespace
                or binding.scheduled_at != started_at
                or binding.tour not in {"ATP", "WTA"}
                or binding.surface not in {"HARD", "CLAY", "GRASS"}
                or Decimal(manifest["prematch_probability"]) != probability
            ):
                raise ReplayError("prematch_recomputation_mismatch")

    def _recompute_predictions(
        self, raw_rows, score_gaps, manifests, artifact_rows, prediction_rows,
    ) -> dict[str, str]:
        artifact_by_digest: dict[str, AdaptiveArtifact] = {}
        for row in artifact_rows:
            if row["kind"] != "adaptive":
                continue
            value = row["artifact"]
            try:
                artifact = AdaptiveArtifact(
                    artifact_version=value["artifact_version"], training_kind=value["training_kind"], claim_status=value["claim_status"],
                    edge_claim=value["edge_claim"], cutoff=self._timestamp(value["cutoff"]), source_digests=tuple(value["source_digests"]),
                    feature_order=tuple(value["feature_order"]), coefficients=tuple(Decimal(item) for item in value["coefficients"]),
                    point_coefficients=tuple(Decimal(item) for item in value["point_coefficients"]), artifact_digest=value["artifact_digest"],
                )
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("adaptive_artifact_reconstruction_invalid") from error
            artifact_by_digest[artifact.artifact_digest] = artifact
        snapshots_by_match: dict[str, list[tuple[LiveTennisScore, dict[str, object]]]] = {}
        for row in raw_rows:
            snapshot = self._snapshot(row)
            snapshots_by_match.setdefault(snapshot.match.match_id, []).append((snapshot, row["observation"]))
        expected: dict[str, dict[str, object]] = {}
        prediction_by_transition: dict[str, str] = {}
        seen_matches: set[str] = set()
        for manifest in manifests:
            try:
                match_id = manifest["match_id"]
                pins = dict(manifest["artifact_digests"])
                artifact = artifact_by_digest[pins["adaptive"]]
                prematch = Decimal(manifest["prematch_probability"])
                snapshots = snapshots_by_match.get(match_id, ())
                started_at = self._timestamp(manifest["started_at"])
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("prediction_manifest_invalid") from error
            if type(match_id) is not str or match_id in seen_matches:
                raise ReplayError("prediction_manifest_invalid")
            seen_matches.add(match_id)
            if not snapshots:
                continue
            session = AdaptiveSession(artifact, prematch_probability=prematch, started_at=started_at)
            for (previous, prior_observation), (current, current_observation) in zip(snapshots, snapshots[1:], strict=False):
                classification = classify_transition(previous, current)
                forced_gap = any(
                    gap_match_id == match_id
                    and previous.received_at < gap_at < current.received_at
                    for gap_match_id, gap_at in score_gaps
                )
                if classification.actionable and not forced_gap:
                    prediction = session.predict(previous, current)
                    primitive = to_primitive(prediction)
                    assert isinstance(primitive, dict)
                    expected[prediction.prediction_id] = {"record_id": prediction.prediction_id, "prediction": primitive}
                    transition_payload = {
                        "match_id": match_id,
                        "previous_observation_digest": prior_observation["raw_digest"],
                        "current_observation_digest": current_observation["raw_digest"],
                        "occurred_at": current_observation["received_at"],
                        "kind": classification.kind,
                    }
                    prediction_by_transition[record_id("score_transition", transition_payload)] = prediction.prediction_id
                else:
                    session.rebase(current)
        actual: dict[str, dict[str, object]] = {}
        for row in prediction_rows:
            if set(row) != {"record_id", "prediction"} or type(row["prediction"]) is not dict or row["record_id"] != row["prediction"].get("prediction_id"):
                raise ReplayError("prediction_evidence_invalid")
            actual[row["record_id"]] = row
        if actual != expected:
            raise ReplayError("prediction_recomputation_mismatch")
        return prediction_by_transition

    def _recompute_opportunities(self, transitions, actions, fills, books, bindings, configs, broker_runs) -> None:
        if not actions and not broker_runs:
            return
        if len(bindings) != 1 or len(configs) != 1:
            raise ReplayError("replay_binding_or_config_missing")
        binding_row, config = bindings[0], configs[0]
        try:
            binding = Binding(
                binding_row["record_id"], binding_row["provider_id_namespace"], binding_row["match_id"],
                binding_row["player_a_name"], binding_row["event_ticker"], binding_row["player_a_ticker"],
                binding_row["player_b_ticker"], binding_row["player_a_id"], binding_row["player_b_name"],
                binding_row["player_b_id"], binding_row["model_id_namespace"], binding_row["model_player_a_id"],
                binding_row["model_player_b_id"], binding_row["tour"], binding_row["surface"],
                self._timestamp(binding_row["scheduled_at"]), self._timestamp(binding_row["reviewed_at"]),
                binding_row["reviewed_by"], binding_row["reviewed_digest"],
            )
            captured = tuple(
                MarketBook(row["record_id"], row["market_ticker"], self._timestamp(row["captured_at"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["bids"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["asks"]), row["raw_digest"])
                for row in books
            )
            broker = PaperBroker(latency=timedelta(milliseconds=config["latency_ms"]), max_staleness=timedelta(milliseconds=config["max_staleness_ms"]), depth_cap=None if config["depth_cap"] is None else Decimal(config["depth_cap"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("replay_config_invalid") from error
        stored_actions = {item["record_id"]: item for item in actions}
        stored_fills = {item["record_id"]: item for item in fills}
        transitions_by_id = {item["record_id"]: item for item in transitions}
        books_by_id = {book.record_id: book for book in captured}
        expected_action_ids: set[str] = set()
        expected_fill_ids: set[str] = set()
        for row in broker_runs:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {
                "match_id", "transition_id", "decided_at", "decision_book_ids",
                "execution_book_ids", "action_ids", "fill_ids",
            }
            if set(payload) != required or row["record_id"] != record_id("paper_broker_run", payload):
                raise ReplayError("broker_run_invalid")
            try:
                transition_row = transitions_by_id[payload["transition_id"]]
                decision_books = tuple(books_by_id[value] for value in payload["decision_book_ids"])
                execution_books = tuple(books_by_id[value] for value in payload["execution_book_ids"])
                transition = Transition(transition_row["record_id"], transition_row["match_id"], transition_row["previous_observation_digest"], transition_row["current_observation_digest"], self._timestamp(transition_row["occurred_at"]), TransitionKind(transition_row["kind"]))
                decided_at = self._timestamp(payload["decided_at"])
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("broker_run_input_missing") from error
            if transition.match_id != payload["match_id"] or transition.kind not in {TransitionKind.ADJACENT_A, TransitionKind.ADJACENT_B}:
                raise ReplayError("broker_run_transition_invalid")
            tickers = {binding.player_a_ticker, binding.player_b_ticker}
            skew = timedelta(milliseconds=config.get("book_cohort_max_skew_ms", 5_000))
            if (
                len(decision_books) != 2 or len(execution_books) != 2
                or {book.market_ticker for book in decision_books} != tickers
                or {book.market_ticker for book in execution_books} != tickers
                or any(book.captured_at < transition.occurred_at for book in decision_books)
                or decided_at != max(book.captured_at for book in decision_books)
                or max(book.captured_at for book in decision_books) - min(book.captured_at for book in decision_books) > skew
                or any(book.captured_at < decided_at + broker._latency for book in execution_books)
                or max(book.captured_at for book in execution_books) - min(book.captured_at for book in execution_books) > skew
            ):
                raise ReplayError("broker_run_cohort_invalid")
            expected = broker.simulate(match_id=transition.match_id, transition_digest=digest("derived_transition", transition), decided_at=decided_at, binding=binding, requested_quantity=Decimal(config["requested_quantity"]), books=execution_books)
            if tuple(item.record_id for item in expected.actions) != tuple(payload["action_ids"]) or tuple(item.record_id for item in expected.fills) != tuple(payload["fill_ids"]):
                raise ReplayError("broker_run_outputs_mismatch")
            for action in expected.actions:
                if to_primitive(action) != stored_actions.get(action.record_id):
                    raise ReplayError("action_recomputation_mismatch")
            for fill in expected.fills:
                if to_primitive(fill) != stored_fills.get(fill.record_id):
                    raise ReplayError("fill_recomputation_mismatch")
            expected_action_ids.update(payload["action_ids"])
            expected_fill_ids.update(payload["fill_ids"])
        if set(stored_actions) != expected_action_ids or set(stored_fills) != expected_fill_ids:
            raise ReplayError("unbound_broker_outputs")

    def _recompute_labels(
        self, action_rows, fill_rows, book_rows, market_rows, horizon_rows,
        settlement_rows, terminal_rows, intents, completions, configs, bindings,
        terminal_receipts,
    ) -> None:
        try:
            actions = {row["record_id"]: Action(row["record_id"], row["opportunity_id"], ActionKind(row["action"]), self._timestamp(row["decided_at"]), Decimal(row["requested_quantity"])) for row in action_rows}
            fills = {row["record_id"]: Fill(row["record_id"], row["action_id"], row["market_ticker"], row["source_book_id"], row["source_book_raw_digest"], self._timestamp(row["causal_target_at"]), row["simulated_latency_ms"], row["staleness_window_ms"], FillOutcome(row["outcome"]), self._timestamp(row["filled_at"]), Decimal(row["quantity"]), None if row["vwap"] is None else Decimal(row["vwap"]), Decimal(row["fee"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["depth_walk"])) for row in fill_rows}
            books = {row["record_id"]: MarketBook(row["record_id"], row["market_ticker"], self._timestamp(row["captured_at"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["bids"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["asks"]), row["raw_digest"]) for row in book_rows}
            markets = {
                row["record_id"]: self._market(row) for row in market_rows
            }
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("replay_label_input_invalid") from error
        if not action_rows and not (
            fill_rows or horizon_rows or settlement_rows or intents or completions
        ):
            return
        if len(configs) != 1 or len(bindings) != 1:
            raise ReplayError("replay_config_missing")
        try:
            lateness = timedelta(
                milliseconds=configs[0]["horizon_max_lateness_ms"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("replay_label_input_invalid") from error
        completed: set[str] = set()
        for row in completions:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            if set(payload) != {"intent_id"} or row["record_id"] != record_id("label_reconciliation_completion", payload):
                raise ReplayError("reconciliation_completion_invalid")
            completed.add(row["intent_id"])
        intent_ids = {row.get("record_id") for row in intents}
        if completed - intent_ids:
            raise ReplayError("reconciliation_completion_source_missing")
        if intent_ids - completed:
            raise ReplayError("reconciliation_incomplete")
        actual = {"horizon": {row["record_id"]: row for row in horizon_rows}, "settlement": {row["record_id"]: row for row in settlement_rows}}
        expected_ids = {"horizon": set(), "settlement": set()}
        finalized_horizons: dict[tuple[str, int], str] = {}
        terminals: dict[str, Terminal] = {}
        try:
            for row in terminal_rows:
                terminal = Terminal(
                    row["record_id"], row["match_id"],
                    self._timestamp(row["ended_at"]), TerminalStatus(row["status"]),
                    None if row["result"] is None else PlayerSide(row["result"]),
                )
                terminals[terminal.record_id] = terminal
        except (KeyError, TypeError, ValueError) as error:
            raise ReplayError("settlement_terminal_evidence_invalid") from error
        binding = bindings[0]
        settlement_intents = 0
        settled_action_ids: set[str] = set()
        for row in intents:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {"match_id", "kind", "action_ids", "fill_ids", "book_ids", "market_ids", "label_ids", "terminal_id", "as_of", "clock_observed_at"}
            if set(payload) != required or payload["kind"] not in expected_ids or row["record_id"] != record_id("label_reconciliation_intent", payload):
                raise ReplayError("reconciliation_intent_invalid")
            if self._timestamp(payload["as_of"]) > self._timestamp(payload["clock_observed_at"]):
                raise ReplayError("reconciliation_as_of_after_clock")
            try:
                action_input = tuple(actions[value] for value in payload["action_ids"])
                fill_input = tuple(fills[value] for value in payload["fill_ids"])
                book_input = tuple(books[value] for value in payload["book_ids"])
                market_input = tuple(markets[value] for value in payload["market_ids"])
            except (KeyError, TypeError) as error:
                raise ReplayError("reconciliation_input_missing") from error
            if payload["kind"] == "horizon":
                included_action_ids = set(payload["action_ids"])
                included_opportunities = {
                    action.opportunity_id for action in action_input
                }
                expected_action_ids = {
                    action.record_id
                    for action in actions.values()
                    if action.opportunity_id in included_opportunities
                }
                expected_fill_ids = {
                    fill.record_id
                    for fill in fills.values()
                    if fill.action_id in expected_action_ids
                }
                if (
                    payload["terminal_id"] is not None
                    or not included_action_ids
                    or len(payload["action_ids"]) != len(included_action_ids)
                    or included_action_ids != expected_action_ids
                    or len(payload["fill_ids"]) != len(set(payload["fill_ids"]))
                    or set(payload["fill_ids"]) != expected_fill_ids
                    or len(payload["label_ids"]) != len(set(payload["label_ids"]))
                ):
                    raise ReplayError("horizon_action_coverage_invalid")
                if any(book.captured_at > self._timestamp(payload["as_of"]) for book in book_input) or any(
                    market.captured_at > self._timestamp(payload["as_of"])
                    for market in market_input
                ):
                    raise ReplayError("horizon_evidence_after_as_of")
                generated = tuple(to_primitive(item) for item in HorizonLabeler(max_lateness=lateness).label(
                    actions=action_input, fills=fill_input, books=book_input,
                    as_of=self._timestamp(payload["as_of"]), markets=market_input,
                ))
                expected_items: list[dict[str, object]] = []
                for item in generated:
                    key = (item["action_id"], item["horizon_seconds"])
                    prior_id = finalized_horizons.get(key)
                    if prior_id is not None:
                        if prior_id != item["record_id"]:
                            raise ReplayError("horizon_label_finalization_conflict")
                        continue
                    finalized_horizons[key] = item["record_id"]
                    expected_items.append(item)
                expected = tuple(expected_items)
            else:
                settlement_intents += 1
                terminal = terminals.get(payload["terminal_id"])
                if (
                    terminal is None
                    or terminal.match_id != payload["match_id"]
                    or terminal.match_id != binding.get("match_id")
                    or set(payload["action_ids"]) != set(actions)
                    or len(payload["action_ids"]) != len(set(payload["action_ids"]))
                    or set(payload["fill_ids"]) != set(fills)
                    or len(payload["fill_ids"]) != len(set(payload["fill_ids"]))
                    or payload["book_ids"]
                    or settled_action_ids.intersection(payload["action_ids"])
                    or self._timestamp(payload["as_of"])
                    < terminal_receipts.get(terminal.record_id, datetime.max.replace(tzinfo=terminal.ended_at.tzinfo))
                    or any(
                        market.captured_at > self._timestamp(payload["as_of"])
                        for market in market_input
                    )
                    or not self._settlement_pair_is_authoritative_replay(
                        market_input, binding, terminal,
                    )
                ):
                    raise ReplayError("settlement_terminal_evidence_invalid")
                settled_action_ids.update(payload["action_ids"])
                expected = () if not action_input else tuple(
                    to_primitive(item)
                    for item in SettlementLabeler().reconcile(
                        actions=action_input, fills=fill_input, markets=market_input,
                    )
                )
            if tuple(item["record_id"] for item in expected) != tuple(payload["label_ids"]):
                raise ReplayError("reconciliation_label_ids_mismatch")
            for item in expected:
                if actual[payload["kind"]].get(item["record_id"]) != item:
                    raise ReplayError("label_recomputation_mismatch")
            expected_ids[payload["kind"]].update(payload["label_ids"])
        if set(actual["horizon"]) != expected_ids["horizon"] or set(actual["settlement"]) != expected_ids["settlement"]:
            raise ReplayError("unbound_or_missing_labels")
        if settlement_intents > 1 or (settlement_intents and not terminal_rows):
            raise ReplayError("settlement_terminal_evidence_invalid")

    @staticmethod
    def _settlement_pair_is_authoritative_replay(
        markets: tuple[KalshiMarket, ...],
        binding: dict[str, object],
        terminal: Terminal,
    ) -> bool:
        if len(markets) != 2:
            return False
        by_ticker = {market.market_ticker: market for market in markets}
        expected_tickers = {
            binding.get("player_a_ticker"), binding.get("player_b_ticker"),
        }
        if len(by_ticker) != 2 or set(by_ticker) != expected_tickers:
            return False
        first = by_ticker[binding["player_a_ticker"]]
        second = by_ticker[binding["player_b_ticker"]]
        if (
            first.event_ticker != binding.get("event_ticker")
            or second.event_ticker != binding.get("event_ticker")
        ):
            return False
        if first.lifecycle != "finalized" or second.lifecycle != "finalized":
            return False
        for market in (first, second):
            settled_at = market.settlement.settled_at
            if (
                settled_at is None
                or settled_at < terminal.ended_at
                or settled_at > market.captured_at
            ):
                return False
        if (
            first.settlement.state is SettlementState.VOID
            and second.settlement.state is SettlementState.VOID
        ):
            return (
                first.settlement.yes_payout is None
                and second.settlement.yes_payout is None
            )
        if terminal.status is not TerminalStatus.COMPLETED or terminal.result is None:
            return False
        if (
            first.settlement.state is not SettlementState.FINALIZED
            or second.settlement.state is not SettlementState.FINALIZED
        ):
            return False
        expected_a = Decimal("1") if terminal.result is PlayerSide.A else Decimal("0")
        return (
            first.settlement.yes_payout == expected_a
            and second.settlement.yes_payout == Decimal("1") - expected_a
        )

    def _verify_terminals(
        self, terminals, raw, score_gaps, terminal_sources, terminal_payloads,
        bindings,
    ) -> dict[str, datetime]:
        latest_provider_by_match: dict[str, datetime] = {}
        latest_received_by_match: dict[str, datetime] = {}
        for item in raw:
            try:
                match_id = item["observation"]["match_id"]
                provider_at = self._timestamp(item["observation"]["observed_at"])
                received_at = self._timestamp(item["observation"]["received_at"])
            except (KeyError, TypeError) as error:
                raise ReplayError("raw_snapshot_invalid") from error
            if type(match_id) is not str:
                raise ReplayError("raw_snapshot_invalid")
            latest_provider_by_match[match_id] = max(
                provider_at, latest_provider_by_match.get(match_id, provider_at),
            )
            latest_received_by_match[match_id] = max(
                received_at, latest_received_by_match.get(match_id, received_at),
            )
        for match_id, received_at in score_gaps:
            latest_received_by_match[match_id] = max(
                received_at, latest_received_by_match.get(match_id, received_at),
            )
        payload_keys: set[tuple[str, datetime, str]] = set()
        for source in terminal_payloads:
            try:
                payload = {
                    "match_id": source["match_id"],
                    "received_at": self._timestamp(source["received_at"]),
                    "clock_observed_at": self._timestamp(source["clock_observed_at"]),
                    "raw_digest": source["raw_digest"],
                }
                expected = {
                    "record_id": record_id("raw_terminal_payload", payload),
                    **to_primitive(payload),
                    "raw_payload": source["raw_payload"],
                }
                calculated_digest = digest("live_tennis_raw_payload", source["raw_payload"])
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("raw_terminal_payload_invalid") from error
            if (
                source != expected
                or source["raw_digest"] != calculated_digest
                or self._timestamp(source["received_at"])
                > self._timestamp(source["clock_observed_at"])
            ):
                raise ReplayError("raw_terminal_payload_invalid")
            key = (source["match_id"], self._timestamp(source["received_at"]), source["raw_digest"])
            if key in payload_keys:
                raise ReplayError("raw_terminal_payload_duplicate")
            payload_keys.add(key)
        derived_by_id: dict[str, dict[str, object]] = {}
        received_by_id: dict[str, datetime] = {}
        derived_matches: set[str] = set()
        for source in terminal_sources:
            try:
                match_row = source["match"]
                evidence_row = source["evidence"]
                match = LiveTennisMatch(
                    match_row["match_id"], match_row["tour"], match_row["player_a_id"], match_row["player_a_name"],
                    match_row["player_b_id"], match_row["player_b_name"], match_row["best_of"], match_row["status"],
                    match_row["surface"], self._timestamp(match_row["scheduled_at"]),
                )
                derivation = derive_terminal_evidence(
                    match, source["raw_payload"], received_at=self._timestamp(evidence_row["received_at"]),
                )
                expected_source = to_primitive({
                    "record_id": derivation.evidence.record_id,
                    "match": match,
                    "evidence": derivation.evidence,
                    "raw_payload": source["raw_payload"],
                })
                expected_terminal = to_primitive(derivation.terminal)
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("terminal_source_invalid") from error
            if source != expected_source or not isinstance(expected_terminal, dict):
                raise ReplayError("terminal_source_recomputation_mismatch")
            if self._timestamp(evidence_row["received_at"]) < latest_received_by_match.get(
                evidence_row["match_id"], self._timestamp(evidence_row["received_at"]),
            ):
                raise ReplayError("terminal_before_evidence")
            source_key = (
                evidence_row["match_id"], self._timestamp(evidence_row["received_at"]),
                evidence_row["raw_payload_digest"],
            )
            if source_key not in payload_keys:
                raise ReplayError("terminal_raw_payload_missing")
            if (
                expected_terminal["record_id"] in derived_by_id
                or evidence_row["match_id"] in derived_matches
            ):
                raise ReplayError("terminal_source_duplicate")
            derived_by_id[expected_terminal["record_id"]] = expected_terminal
            received_by_id[expected_terminal["record_id"]] = self._timestamp(
                evidence_row["received_at"],
            )
            derived_matches.add(evidence_row["match_id"])
        actual_by_id: dict[str, dict[str, object]] = {}
        actual_matches: set[str] = set()
        for row in terminals:
            try:
                terminal = Terminal(row["record_id"], row["match_id"], self._timestamp(row["ended_at"]), TerminalStatus(row["status"]), None if row["result"] is None else PlayerSide(row["result"]))
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("terminal_invalid") from error
            if terminal.ended_at < latest_provider_by_match.get(
                terminal.match_id, terminal.ended_at,
            ):
                raise ReplayError("terminal_before_evidence")
            if terminal.record_id in actual_by_id or terminal.match_id in actual_matches:
                raise ReplayError("terminal_duplicate")
            actual_by_id[terminal.record_id] = row
            actual_matches.add(terminal.match_id)
        if actual_by_id != derived_by_id:
            raise ReplayError("terminal_source_link_mismatch")
        if len(bindings) == 1:
            try:
                binding = bindings[0]
                bound_match = LiveTennisMatch(
                    binding["match_id"], binding["tour"].lower(),
                    binding["player_a_id"], binding["player_a_name"],
                    binding["player_b_id"], binding["player_b_name"], 3,
                    "completed", binding["surface"].lower(),
                    self._timestamp(binding["scheduled_at"]),
                )
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                raise ReplayError("terminal_binding_invalid") from error
            for payload_row in terminal_payloads:
                key = (
                    payload_row["match_id"],
                    self._timestamp(payload_row["received_at"]),
                    payload_row["raw_digest"],
                )
                if key in payload_keys and any(
                    key == (
                        row["evidence"]["match_id"],
                        self._timestamp(row["evidence"]["received_at"]),
                        row["evidence"]["raw_payload_digest"],
                    )
                    for row in terminal_sources
                ):
                    continue
                try:
                    derive_terminal_evidence(
                        bound_match, payload_row["raw_payload"],
                        received_at=self._timestamp(payload_row["received_at"]),
                    )
                except ValueError:
                    continue
                raise ReplayError("terminal_reconciliation_incomplete")
        return received_by_id

    def _verify_terminal_information_boundary(
        self, terminals, terminal_receipts, contexts, execution_intents, fills,
        books,
    ) -> None:
        if not terminals:
            return
        try:
            receipts_by_match = {
                row["match_id"]: terminal_receipts[row["record_id"]]
                for row in terminals
            }
            action_matches: dict[str, str] = {}
            books_by_id = {
                row["record_id"]: self._timestamp(row["captured_at"])
                for row in books
            }
            for context in contexts:
                receipt = receipts_by_match[context["match_id"]]
                if self._timestamp(context["decided_at"]) >= receipt:
                    raise ReplayError("terminal_before_trade_evidence")
                for action_id in context["action_ids"]:
                    action_matches[action_id] = context["match_id"]
            for fill in fills:
                match_id = action_matches.get(fill["action_id"])
                if (
                    match_id is not None
                    and (
                        self._timestamp(fill["filled_at"])
                        > receipts_by_match[match_id]
                        or (
                            fill.get("source_book_id") is not None
                            and books_by_id[fill["source_book_id"]]
                            > receipts_by_match[match_id]
                        )
                    )
                ):
                    raise ReplayError("terminal_before_trade_evidence")
        except (KeyError, TypeError, ValueError) as error:
            if isinstance(error, ReplayError):
                raise
            raise ReplayError("terminal_before_trade_evidence") from error

    @staticmethod
    def _snapshot(row: dict[str, object]) -> LiveTennisScore:
        try:
            match_row = row["match"]  # type: ignore[index]
            observation = row["observation"]  # type: ignore[index]
            assert isinstance(match_row, dict) and isinstance(observation, dict)
            match = LiveTennisMatch(
                match_row["match_id"], match_row["tour"], match_row["player_a_id"], match_row["player_a_name"],
                match_row["player_b_id"], match_row["player_b_name"], match_row["best_of"], match_row["status"], match_row["surface"], ReplayVerifier._timestamp(match_row["scheduled_at"]),
            )
            score_row = observation["score"]
            assert isinstance(score_row, dict)
            score = Score(score_row["sets_a"], score_row["sets_b"], score_row["games_a"], score_row["games_b"], score_row["points_a"], score_row["points_b"], PlayerSide(score_row["server"]))
            return LiveTennisScore(match, score, ReplayVerifier._timestamp(observation["observed_at"]), ReplayVerifier._timestamp(observation["received_at"]))
        except (AssertionError, KeyError, TypeError, ValueError) as error:
            raise ReplayError("raw_snapshot_invalid") from error

    @staticmethod
    def _market(row: object) -> KalshiMarket:
        if type(row) is not dict or set(row) != {
            "record_id", "market_ticker", "event_ticker", "lifecycle",
            "captured_at", "settlement", "source_digest",
        }:
            raise ReplayError("replay_label_input_invalid")
        settlement = row.get("settlement")
        if type(settlement) is not dict or set(settlement) != {
            "state", "yes_payout", "settled_at",
        }:
            raise ReplayError("replay_label_input_invalid")
        payout = settlement.get("yes_payout")
        settled_at = settlement.get("settled_at")
        if payout is not None and type(payout) is not str:
            raise ReplayError("replay_label_input_invalid")
        if settled_at is not None and type(settled_at) is not str:
            raise ReplayError("replay_label_input_invalid")
        try:
            market = KalshiMarket(
                row["record_id"], row["market_ticker"], row["event_ticker"],
                row["lifecycle"], ReplayVerifier._timestamp(row["captured_at"]),
                KalshiSettlement(
                    SettlementState(settlement["state"]),
                    None if payout is None else Decimal(payout),
                    None if settled_at is None else ReplayVerifier._timestamp(settled_at),
                ),
                row["source_digest"],
            )
            validate_market_evidence(market)
        except (KeyError, TypeError, ValueError, KalshiPublicResponseError) as error:
            raise ReplayError("replay_label_input_invalid") from error
        return market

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
