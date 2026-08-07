"""Fail-closed evidence replay checks for the append-only shadow-lab store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .adaptive import AdaptiveArtifact, AdaptiveSession
from .canonical import digest, record_id, to_primitive
from .contracts import Action, ActionKind, Binding, BookLevel, Fill, FillOutcome, MarketBook, PlayerSide, Score, Terminal, TerminalStatus, Transition, TransitionKind
from .kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
from .labels import HorizonLabeler, SettlementLabeler
from .live_tennis import LiveTennisMatch, LiveTennisScore
from .prematch import PlayerRating, PrematchArtifact, PrematchHyperparameters, TourModel, predict_prematch
from .store import JsonlStore
from .tennis_transition import classify_transition
from .terminal_evidence import derive_terminal_evidence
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
            broker_runs = tuple(store.records("derived_broker_runs"))
            markets = tuple(store.records("raw_kalshi_markets"))
            terminals = tuple(store.records("derived_terminals"))
            intents = tuple(store.records("derived_reconciliation_intents"))
            completions = tuple(store.records("derived_reconciliation_completions"))
            manifests = tuple(store.records("derived_match_manifests"))
            decision_contexts = tuple(store.records("derived_decision_contexts"))
            terminal_sources = tuple(store.records("raw_terminal_evidence"))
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
        self._recompute_opportunities(transitions, actions, fills, books, bindings, configs, broker_runs)
        self._recompute_labels(actions, fills, books, markets, horizon, settlement, terminals, intents, completions, configs)
        self._verify_terminals(terminals, raw, terminal_sources)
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
        self._recompute_prematch(manifests, artifacts, bindings)
        self._recompute_predictions(raw, manifests, artifacts, predictions)
        self._verify_decision_contexts(decision_contexts, transitions, predictions, actions, books, manifests)
        groups: dict[str, set[str]] = {}
        for action in actions:
            groups.setdefault(action["opportunity_id"], set()).add(action["action"])
        if any(kinds != {"buy_a", "buy_b", "wait"} for kinds in groups.values()):
            raise ReplayError("opportunity_actions_invalid")
        return ReplaySummary(len(raw), len(transitions), len(actions), len(fills), len(horizon), len(settlement))

    def _verify_decision_contexts(self, contexts, transitions, predictions, actions, books, manifests) -> None:
        if not actions and not contexts:
            return
        transition_ids = {item["record_id"]: item for item in transitions}
        prediction_ids = {item["record_id"] for item in predictions}
        action_ids = {item["record_id"] for item in actions}
        book_ids = {item["record_id"]: item for item in books}
        expected_pins = manifests[0]["artifact_digests"] if len(manifests) == 1 else None
        seen_actions: set[str] = set()
        for row in contexts:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {"match_id", "transition_id", "prediction_id", "opportunity_id", "decided_at", "decision_book_ids", "artifact_digests", "action_ids"}
            if set(payload) != required or row["record_id"] != record_id("decision_context", payload):
                raise ReplayError("decision_context_invalid")
            transition = transition_ids.get(payload["transition_id"])
            if transition is None or payload["prediction_id"] not in prediction_ids or payload["decided_at"] != transition["occurred_at"] or payload["artifact_digests"] != expected_pins:
                raise ReplayError("decision_context_source_invalid")
            if any(value not in action_ids for value in payload["action_ids"]) or any(value not in book_ids or book_ids[value]["captured_at"] > payload["decided_at"] for value in payload["decision_book_ids"]):
                raise ReplayError("decision_context_causality_invalid")
            seen_actions.update(payload["action_ids"])
        if seen_actions != action_ids:
            raise ReplayError("decision_context_actions_missing")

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
                    artifact_version=value["artifact_version"], training_kind=value["training_kind"], claim_status=value["claim_status"], edge_claim=value["edge_claim"], cutoff=self._timestamp(value["cutoff"]), cutoff_digest=value["cutoff_digest"], id_namespace=value["id_namespace"], schema_columns=tuple(value["schema_columns"]), schema_digest=value["schema_digest"], source_digests=tuple(value["source_digests"]), feature_order=tuple(value["feature_order"]), tour_models=tuple(TourModel(item["tour"], tuple(Decimal(coefficient) for coefficient in item["coefficients"]), Decimal(item["calibration_slope"]), Decimal(item["calibration_intercept"]), item["sample_count"], item["match_count"]) for item in value["tour_models"]), hyperparameters=PrematchHyperparameters(**{key: Decimal(item) if key not in {"recent_window_days", "max_inactivity_days", "logistic_iterations", "calibration_iterations"} else item for key, item in value["hyperparameters"].items()}), ratings=tuple(PlayerRating(item["tour"], item["player_id"], Decimal(item["overall"]), tuple((pair[0], Decimal(pair[1])) for pair in item["surface_ratings"]), None if item["last_match_at"] is None else self._timestamp(item["last_match_at"]), tuple(self._timestamp(item) for item in item["recent_match_times"])) for item in value["ratings"]), supported_tour_surfaces=tuple(tuple(item) for item in value["supported_tour_surfaces"]), sample_count=value["sample_count"], match_count=value["match_count"], artifact_digest=value["artifact_digest"])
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

    def _recompute_predictions(self, raw_rows, manifests, artifact_rows, prediction_rows) -> None:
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
        snapshots_by_match: dict[str, list[LiveTennisScore]] = {}
        for row in raw_rows:
            snapshot = self._snapshot(row)
            snapshots_by_match.setdefault(snapshot.match.match_id, []).append(snapshot)
        expected: dict[str, dict[str, object]] = {}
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
            for previous, current in zip(snapshots, snapshots[1:], strict=False):
                classification = classify_transition(previous, current)
                if classification.actionable:
                    prediction = session.predict(previous, current)
                    primitive = to_primitive(prediction)
                    assert isinstance(primitive, dict)
                    expected[prediction.prediction_id] = {"record_id": prediction.prediction_id, "prediction": primitive}
                else:
                    session.rebase(current)
        actual: dict[str, dict[str, object]] = {}
        for row in prediction_rows:
            if set(row) != {"record_id", "prediction"} or type(row["prediction"]) is not dict or row["record_id"] != row["prediction"].get("prediction_id"):
                raise ReplayError("prediction_evidence_invalid")
            actual[row["record_id"]] = row
        if actual != expected:
            raise ReplayError("prediction_recomputation_mismatch")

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
            required = {"match_id", "transition_id", "book_ids", "action_ids", "fill_ids"}
            if set(payload) != required or row["record_id"] != record_id("paper_broker_run", payload):
                raise ReplayError("broker_run_invalid")
            try:
                transition_row = transitions_by_id[payload["transition_id"]]
                run_books = tuple(books_by_id[value] for value in payload["book_ids"])
                transition = Transition(transition_row["record_id"], transition_row["match_id"], transition_row["previous_observation_digest"], transition_row["current_observation_digest"], self._timestamp(transition_row["occurred_at"]), TransitionKind(transition_row["kind"]))
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("broker_run_input_missing") from error
            if transition.match_id != payload["match_id"] or transition.kind not in {TransitionKind.ADJACENT_A, TransitionKind.ADJACENT_B}:
                raise ReplayError("broker_run_transition_invalid")
            expected = broker.simulate(match_id=transition.match_id, transition_digest=digest("derived_transition", transition), decided_at=transition.occurred_at, binding=binding, requested_quantity=Decimal(config["requested_quantity"]), books=run_books)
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

    def _recompute_labels(self, action_rows, fill_rows, book_rows, market_rows, horizon_rows, settlement_rows, terminal_rows, intents, completions, configs) -> None:
        if not action_rows and not (horizon_rows or settlement_rows or intents or completions):
            return
        if len(configs) != 1:
            raise ReplayError("replay_config_missing")
        try:
            actions = {row["record_id"]: Action(row["record_id"], row["opportunity_id"], ActionKind(row["action"]), self._timestamp(row["decided_at"]), Decimal(row["requested_quantity"])) for row in action_rows}
            fills = {row["record_id"]: Fill(row["record_id"], row["action_id"], row["market_ticker"], row["source_book_id"], row["source_book_raw_digest"], self._timestamp(row["causal_target_at"]), row["simulated_latency_ms"], row["staleness_window_ms"], FillOutcome(row["outcome"]), self._timestamp(row["filled_at"]), Decimal(row["quantity"]), None if row["vwap"] is None else Decimal(row["vwap"]), Decimal(row["fee"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["depth_walk"])) for row in fill_rows}
            books = {row["record_id"]: MarketBook(row["record_id"], row["market_ticker"], self._timestamp(row["captured_at"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["bids"]), tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["asks"]), row["raw_digest"]) for row in book_rows}
            markets = {row["record_id"]: KalshiMarket(row["record_id"], row["market_ticker"], row["event_ticker"], row["lifecycle"], self._timestamp(row["captured_at"]), KalshiSettlement(SettlementState(row["settlement"]["state"]), None if row["settlement"]["yes_payout"] is None else Decimal(row["settlement"]["yes_payout"]), None if row["settlement"]["settled_at"] is None else self._timestamp(row["settlement"]["settled_at"])), row["source_digest"]) for row in market_rows}
            lateness = timedelta(milliseconds=configs[0]["horizon_max_lateness_ms"])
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
        terminal_ids = {row["record_id"] for row in terminal_rows}
        for row in intents:
            payload = {key: value for key, value in row.items() if key != "record_id"}
            required = {"match_id", "kind", "action_ids", "fill_ids", "book_ids", "market_ids", "label_ids", "terminal_id"}
            if set(payload) != required or payload["kind"] not in expected_ids or row["record_id"] != record_id("label_reconciliation_intent", payload):
                raise ReplayError("reconciliation_intent_invalid")
            try:
                action_input = tuple(actions[value] for value in payload["action_ids"])
                fill_input = tuple(fills[value] for value in payload["fill_ids"])
                book_input = tuple(books[value] for value in payload["book_ids"])
                market_input = tuple(markets[value] for value in payload["market_ids"])
            except (KeyError, TypeError) as error:
                raise ReplayError("reconciliation_input_missing") from error
            if payload["terminal_id"] is not None and payload["terminal_id"] not in terminal_ids:
                raise ReplayError("reconciliation_terminal_missing")
            if payload["kind"] == "horizon":
                expected = tuple(to_primitive(item) for item in HorizonLabeler(max_lateness=lateness).label(actions=action_input, fills=fill_input, books=book_input, markets=market_input))
            else:
                expected = tuple(to_primitive(item) for item in SettlementLabeler().reconcile(actions=action_input, fills=fill_input, markets=market_input))
            if tuple(item["record_id"] for item in expected) != tuple(payload["label_ids"]):
                raise ReplayError("reconciliation_label_ids_mismatch")
            for item in expected:
                if actual[payload["kind"]].get(item["record_id"]) != item:
                    raise ReplayError("label_recomputation_mismatch")
            expected_ids[payload["kind"]].update(payload["label_ids"])
        if set(actual["horizon"]) != expected_ids["horizon"] or set(actual["settlement"]) != expected_ids["settlement"]:
            raise ReplayError("unbound_or_missing_labels")

    def _verify_terminals(self, terminals, raw, terminal_sources) -> None:
        latest_by_match: dict[str, datetime] = {}
        for item in raw:
            try:
                match_id = item["observation"]["match_id"]
                received_at = self._timestamp(item["observation"]["received_at"])
            except (KeyError, TypeError) as error:
                raise ReplayError("raw_snapshot_invalid") from error
            if type(match_id) is not str:
                raise ReplayError("raw_snapshot_invalid")
            latest_by_match[match_id] = max(received_at, latest_by_match.get(match_id, received_at))
        derived_by_id: dict[str, dict[str, object]] = {}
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
            if expected_terminal["record_id"] in derived_by_id:
                raise ReplayError("terminal_source_duplicate")
            derived_by_id[expected_terminal["record_id"]] = expected_terminal
        actual_by_id: dict[str, dict[str, object]] = {}
        for row in terminals:
            try:
                terminal = Terminal(row["record_id"], row["match_id"], self._timestamp(row["ended_at"]), TerminalStatus(row["status"]), None if row["result"] is None else PlayerSide(row["result"]))
            except (KeyError, TypeError, ValueError) as error:
                raise ReplayError("terminal_invalid") from error
            if terminal.ended_at < latest_by_match.get(terminal.match_id, terminal.ended_at):
                raise ReplayError("terminal_before_evidence")
            if terminal.record_id in actual_by_id:
                raise ReplayError("terminal_duplicate")
            actual_by_id[terminal.record_id] = row
        if actual_by_id != derived_by_id:
            raise ReplayError("terminal_source_link_mismatch")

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
