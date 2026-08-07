"""Injected, paper-only orchestration over durable shadow-lab evidence."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from .adaptive import AdaptiveArtifact, AdaptiveSession
from .canonical import digest, record_id, to_primitive
from .contracts import Action, ActionKind, Binding, BookLevel, Fill, FillOutcome, MatchManifest, PlayerSide, ProviderObservation, Score, Terminal, Transition, TransitionKind
from .kalshi_public import KalshiMarket
from .labels import HorizonLabeler, SettlementLabeler
from .live_tennis import LiveTennisMatch, LiveTennisScore
from .paper_broker import PaperBroker, PaperOpportunity
from .prematch import PrematchArtifact, _artifact_payload, predict_prematch
from .store import JsonlStore
from .tennis_transition import classify_transition
from .terminal_evidence import derive_terminal_evidence
from .training import TradeValueArtifact


POLL_INTERVAL_SECONDS = 30
_UTC = timezone.utc


class RuntimeError(ValueError):
    """Raised when orchestration cannot preserve paper-evidence invariants."""


def _now() -> datetime:
    return datetime.now(_UTC)


def _utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise RuntimeError(f"{name}_must_be_utc")
    return value.astimezone(_UTC)


def validate_binding(binding: Binding, match: LiveTennisMatch) -> None:
    """Fail closed unless a reviewed binding proves the exact live identity."""
    if type(binding) is not Binding or type(match) is not LiveTennisMatch:
        raise RuntimeError("binding_or_match_invalid")
    if (
        binding.match_id != match.match_id
        or binding.player_a_id != match.player_a_id
        or binding.player_b_id != match.player_b_id
        or binding.player_a_name != match.player_a_name
        or binding.player_b_name != match.player_b_name
        or binding.tour != match.tour.upper()
        or binding.surface != match.surface.upper()
        or binding.scheduled_at != match.scheduled_at
        or match.player_a_id == match.player_b_id
        or match.best_of != 3
        or match.tour not in {"atp", "wta"}
        or match.status not in {"live", "completed"}
    ):
        raise RuntimeError("binding_identity_invalid")


@dataclass(frozen=True, slots=True)
class CollectionResult:
    observation: ProviderObservation
    transition: Transition | None
    opportunity: PaperOpportunity | None


class ShadowRuntime:
    """Coordinates captured inputs; it has no network or real-order capability."""

    __slots__ = (
        "_adaptive_artifact", "_binding", "_broker", "_clock", "_horizon_labeler",
        "_last", "_last_opportunity", "_manifest", "_match", "_opportunities", "_prematch_artifact", "_prematch_probability",
        "_sessions", "_settlement_labeler", "_sleep", "store",
        "_trade_value_artifact", "_poisoned",
    )

    def __init__(
        self,
        *,
        store: JsonlStore,
        binding: Binding,
        prematch_artifact: PrematchArtifact,
        adaptive_artifact: AdaptiveArtifact,
        trade_value_artifact: TradeValueArtifact,
        broker: PaperBroker,
        horizon_labeler: HorizonLabeler,
        settlement_labeler: SettlementLabeler,
        sleep: Callable[[float], None],
        clock: Callable[[], datetime] = _now,
    ) -> None:
        if not isinstance(store, JsonlStore) or type(broker) is not PaperBroker or type(horizon_labeler) is not HorizonLabeler or type(settlement_labeler) is not SettlementLabeler or not callable(sleep) or not callable(clock):
            raise RuntimeError("runtime_dependency_invalid")
        if type(prematch_artifact) is not PrematchArtifact or type(adaptive_artifact) is not AdaptiveArtifact or type(trade_value_artifact) is not TradeValueArtifact:
            raise RuntimeError("runtime_artifact_invalid")
        self._validate_artifacts(prematch_artifact, adaptive_artifact, trade_value_artifact)
        if type(binding) is not Binding:
            raise RuntimeError("runtime_binding_invalid")
        if binding.provider_id_namespace != "livetennisapi:v1":
            raise RuntimeError("binding_provider_namespace_invalid")
        if binding.model_id_namespace != prematch_artifact.id_namespace:
            raise RuntimeError("binding_model_namespace_mismatch")
        self.store = store
        self._binding = binding
        self._prematch_artifact = prematch_artifact
        self._adaptive_artifact = adaptive_artifact
        self._trade_value_artifact = trade_value_artifact
        self._broker = broker
        self._horizon_labeler = horizon_labeler
        self._settlement_labeler = settlement_labeler
        self._sleep = sleep
        self._clock = clock
        self._last: dict[str, tuple[LiveTennisScore, ProviderObservation]] = {}
        self._sessions: dict[str, AdaptiveSession] = {}
        self._manifest: MatchManifest | None = None
        self._match: LiveTennisMatch | None = None
        self._prematch_probability: Decimal | None = None
        self._last_opportunity: PaperOpportunity | None = None
        self._opportunities: dict[str, PaperOpportunity] = {}
        self._poisoned = False

    @staticmethod
    def _validate_artifacts(prematch: PrematchArtifact, adaptive: AdaptiveArtifact, trade_value: TradeValueArtifact) -> None:
        try:
            adaptive.__post_init__()
            trade_value.__post_init__()
        except ValueError as error:
            raise RuntimeError("runtime_artifact_invalid") from error
        if digest("prematch_artifact", _artifact_payload(prematch)) != prematch.artifact_digest:
            raise RuntimeError("prematch_artifact_digest_invalid")
        if prematch.id_namespace != "historical-csv-v1":
            raise RuntimeError("prematch_id_namespace_invalid")
        if adaptive.training_kind == "bootstrap" and (adaptive.source_digests or any(value != 0 for value in adaptive.coefficients) or any(value != 0 for value in adaptive.point_coefficients)):
            raise RuntimeError("adaptive_bootstrap_not_neutral")
        if prematch.training_kind == "bootstrap" and (
            prematch.source_digests or prematch.sample_count != 0 or prematch.match_count != 0
            or any(model.sample_count != 0 or model.match_count != 0 or any(value != 0 for value in model.coefficients) for model in prematch.tour_models)
        ):
            raise RuntimeError("prematch_bootstrap_not_neutral")

    def require_artifacts(self, prematch: PrematchArtifact, adaptive: AdaptiveArtifact, trade_value: TradeValueArtifact) -> None:
        """An active manifest is immutable even if callers present new objects."""
        if type(prematch) is not PrematchArtifact or type(adaptive) is not AdaptiveArtifact or type(trade_value) is not TradeValueArtifact:
            raise RuntimeError("artifact_invalid")
        if self._manifest is not None and (prematch.artifact_digest != self._prematch_artifact.artifact_digest or adaptive.artifact_digest != self._adaptive_artifact.artifact_digest or trade_value.artifact_digest != self._trade_value_artifact.artifact_digest):
            raise RuntimeError("active_match_artifact_change")

    def start(self, match: LiveTennisMatch) -> MatchManifest:
        validate_binding(self._binding, match)
        try:
            prematch_probability = predict_prematch(
                self._prematch_artifact,
                match_start=match.scheduled_at,
                tour=match.tour.upper(),
                surface=match.surface.upper(),
                player_a_id=self._binding.model_player_a_id,
                player_b_id=self._binding.model_player_b_id,
            )
        except ValueError as error:
            raise RuntimeError("prematch_provenance_invalid") from error
        if any(item["match_id"] != match.match_id for item in self.store.records("derived_match_manifests")):
            raise RuntimeError("one_match_per_store_required")
        if self._manifest is None:
            restored = self._restore(match, prematch_probability)
            if restored is not None:
                self._match = match
                return restored
        collector_started_at = _utc(self._clock(), "clock")
        started_at = match.scheduled_at
        if self._prematch_artifact.cutoff >= started_at or self._adaptive_artifact.cutoff >= started_at or self._trade_value_artifact.cutoff >= started_at:
            raise RuntimeError("artifact_cutoff_not_before_start")
        binding_digest = digest("binding_record", self._binding)
        pins = (("adaptive", self._adaptive_artifact.artifact_digest), ("prematch", self._prematch_artifact.artifact_digest), ("trade_value", self._trade_value_artifact.artifact_digest))
        surface = match.surface.upper()
        payload = {"match_id": match.match_id, "started_at": started_at, "collector_started_at": collector_started_at, "binding_digest": binding_digest, "prematch_probability": prematch_probability, "artifact_digests": pins, "surface": surface}
        manifest = MatchManifest(record_id=record_id("match_manifest", payload), match_id=match.match_id, started_at=started_at, collector_started_at=collector_started_at, binding_digest=binding_digest, prematch_probability=prematch_probability, artifact_digests=pins, surface=surface)
        if self._manifest is not None:
            if self._manifest.match_id != match.match_id or self._manifest.artifact_digests != manifest.artifact_digests or self._manifest.binding_digest != manifest.binding_digest:
                raise RuntimeError("active_match_manifest_change")
            return self._manifest
        self._persist_binding_and_config(binding_digest)
        self._persist_artifacts()
        self.store.append("derived_match_manifests", manifest)
        self._manifest = manifest
        self._match = match
        self._prematch_probability = prematch_probability
        return manifest

    def collect_once(self, snapshot: LiveTennisScore, *, raw_payload: object, books: tuple[Any, ...]) -> CollectionResult:
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
        if self._manifest is None or self._prematch_probability is None:
            raise RuntimeError("match_not_started")
        if type(snapshot) is not LiveTennisScore:
            raise RuntimeError("snapshot_invalid")
        validate_binding(self._binding, snapshot.match)
        if snapshot.received_at < self._manifest.started_at:
            raise RuntimeError("snapshot_before_manifest")
        raw_persisted = False
        try:
            observation = self._persist_raw_snapshot(snapshot, raw_payload)
            raw_persisted = True
            self._persist_raw_books(books)
        except Exception:
            if raw_persisted:
                self._poisoned = True
            raise
        prior = self._last.get(snapshot.match.match_id)
        if prior is None:
            self._sessions[snapshot.match.match_id] = AdaptiveSession(self._adaptive_artifact, prematch_probability=self._prematch_probability, started_at=self._manifest.started_at)
            self._last[snapshot.match.match_id] = (snapshot, observation)
            return CollectionResult(observation, None, None)
        previous, previous_observation = prior
        if snapshot == previous:
            return CollectionResult(observation, None, None)
        classification = classify_transition(previous, snapshot)
        transition = self._transition(previous_observation, observation, snapshot.received_at, classification.kind)
        try:
            self.store.append("derived_transitions", transition)
        except Exception:
            self._poisoned = True
            raise
        if not classification.actionable:
            self._sessions[snapshot.match.match_id].rebase(snapshot)
            self._last[snapshot.match.match_id] = (snapshot, observation)
            return CollectionResult(observation, transition, None)
        try:
            session = self._sessions[snapshot.match.match_id]
            prediction = session.predict(previous, snapshot)
            self.store.append("derived_adaptive_predictions", {"record_id": prediction.prediction_id, "prediction": prediction})
            opportunity = self._broker.simulate(
                match_id=snapshot.match.match_id, transition_digest=digest("derived_transition", transition),
                decided_at=snapshot.received_at, binding=self._binding, requested_quantity=Decimal("1"), books=books,
            )
            for action in opportunity.actions:
                self.store.append("derived_actions", action)
            for fill in opportunity.fills:
                self.store.append("derived_fills", fill)
            self._persist_broker_run(transition, books, opportunity)
            self._persist_decision_context(transition, prediction.prediction_id, opportunity, books)
        except Exception:
            self._poisoned = True
            raise
        self._last[snapshot.match.match_id] = (snapshot, observation)
        self._last_opportunity = opportunity
        self._opportunities[opportunity.opportunity_id] = opportunity
        return CollectionResult(observation, transition, opportunity)

    def run_polls(
        self, *, count: int, fetch_snapshot: Callable[[], LiveTennisScore], raw_payload: Callable[[LiveTennisScore], object], books_for: Callable[[LiveTennisScore], tuple[Any, ...]], sleep: Callable[[float], None] | None = None,
    ) -> tuple[CollectionResult, ...]:
        if type(count) is not int or count < 1 or not callable(fetch_snapshot) or not callable(raw_payload) or not callable(books_for):
            raise RuntimeError("poll_inputs_invalid")
        waiter = self._sleep if sleep is None else sleep
        if not callable(waiter):
            raise RuntimeError("sleep_invalid")
        outcomes: list[CollectionResult] = []
        for index in range(count):
            item = fetch_snapshot()
            outcomes.append(self.collect_once(item, raw_payload=raw_payload(item), books=books_for(item)))
            if index + 1 < count:
                waiter(POLL_INTERVAL_SECONDS)
        return tuple(outcomes)

    def run_transport_polls(
        self, *, count: int, transport: object, normalize: Callable[[object], LiveTennisScore], books_for: Callable[[LiveTennisScore], tuple[Any, ...]], monotonic: Callable[[], float], sleep: Callable[[float], None] | None = None,
    ) -> tuple[CollectionResult, ...]:
        """Poll the narrow injected transport on exact monotonic 30-second deadlines."""
        get_score = getattr(transport, "get_score", None)
        if type(count) is not int or count < 1 or not callable(get_score) or not callable(normalize) or not callable(books_for) or not callable(monotonic):
            raise RuntimeError("transport_poll_inputs_invalid")
        waiter = self._sleep if sleep is None else sleep
        if not callable(waiter):
            raise RuntimeError("sleep_invalid")
        deadline = monotonic()
        results: list[CollectionResult] = []
        for index in range(count):
            now = monotonic()
            if now < deadline:
                waiter(deadline - now)
            payload = get_score(self._binding.match_id)
            item = normalize(payload)
            results.append(self.collect_once(item, raw_payload=payload, books=books_for(item)))
            deadline += POLL_INTERVAL_SECONDS
            if index + 1 < count:
                completed = monotonic()
                while deadline <= completed:
                    deadline += POLL_INTERVAL_SECONDS
        return tuple(results)

    def label_horizons(self, *, books: tuple[Any, ...], markets: tuple[KalshiMarket, ...] = ()) -> tuple[Any, ...]:
        if not self._opportunities:
            raise RuntimeError("opportunity_missing")
        self._persist_raw_books(books)
        self._persist_raw_markets(markets)
        labels = tuple(label for opportunity in self._opportunities.values() for label in self._horizon_labeler.label(actions=opportunity.actions, fills=opportunity.fills, books=books, markets=markets))
        intent = self._reconciliation_intent("horizon", labels, books, markets, None)
        try:
            self.store.append("derived_reconciliation_intents", intent)
            for label in labels:
                self.store.append("derived_horizon_labels", label)
            self._complete_reconciliation(intent)
        except Exception:
            self._poisoned = True
            raise
        return labels

    def reconcile_settlement(
        self,
        *,
        markets: tuple[KalshiMarket, ...],
        terminal_payload: object,
        terminal_received_at: datetime,
    ) -> tuple[Any, ...]:
        """Reconcile only from provider-proven terminal evidence and sibling markets."""
        if not self._opportunities:
            raise RuntimeError("opportunity_missing")
        if self._match is None:
            raise RuntimeError("match_not_started")
        try:
            derivation = derive_terminal_evidence(
                self._match, terminal_payload, received_at=terminal_received_at,
            )
        except ValueError as error:
            raise RuntimeError("terminal_evidence_invalid") from error
        terminal = derivation.terminal
        raw_persisted = False
        try:
            self._persist_raw_markets(markets)
            raw_persisted = bool(markets)
            self.store.append(
                "raw_terminal_evidence",
                {
                    "record_id": derivation.evidence.record_id,
                    "match": self._match,
                    "evidence": derivation.evidence,
                    "raw_payload": terminal_payload,
                },
            )
            raw_persisted = True
        except Exception:
            if raw_persisted:
                self._poisoned = True
            raise
        admissible_markets = markets if self._settlement_pair_is_authoritative(markets, terminal) else ()
        labels = tuple(label for opportunity in self._opportunities.values() for label in self._settlement_labeler.reconcile(actions=opportunity.actions, fills=opportunity.fills, markets=admissible_markets))
        intent = self._reconciliation_intent("settlement", labels, (), admissible_markets, terminal)
        try:
            self.store.append("derived_reconciliation_intents", intent)
            self.store.append("derived_terminals", terminal)
            for label in labels:
                self.store.append("derived_settlement_labels", label)
            self._complete_reconciliation(intent)
        except Exception:
            self._poisoned = True
            raise
        self._manifest = None
        return labels

    def _settlement_pair_is_authoritative(self, markets: tuple[KalshiMarket, ...], terminal: Terminal | None) -> bool:
        """Only a mutually consistent event pair can settle either paper leg."""
        if type(markets) is not tuple or terminal is None or terminal.match_id != self._binding.match_id:
            return False
        if len(markets) != 2 or any(type(market) is not KalshiMarket for market in markets):
            return False
        by_ticker = {market.market_ticker: market for market in markets}
        if set(by_ticker) != {self._binding.player_a_ticker, self._binding.player_b_ticker}:
            return False
        first, second = by_ticker[self._binding.player_a_ticker], by_ticker[self._binding.player_b_ticker]
        if first.event_ticker != self._binding.event_ticker or second.event_ticker != self._binding.event_ticker:
            return False
        if first.settlement.state.name == "VOID" and second.settlement.state.name == "VOID":
            return first.settlement.settled_at is not None and second.settlement.settled_at is not None
        if terminal.status.name != "COMPLETED" or terminal.result is None:
            return False
        if first.settlement.state.name != "FINALIZED" or second.settlement.state.name != "FINALIZED":
            return False
        expected_a = Decimal("1") if terminal.result is PlayerSide.A else Decimal("0")
        return (
            first.settlement.yes_payout == expected_a
            and second.settlement.yes_payout == Decimal("1") - expected_a
            and first.settlement.settled_at is not None
            and second.settlement.settled_at is not None
        )

    def _reconciliation_intent(
        self,
        kind: str,
        labels: tuple[Any, ...],
        books: tuple[Any, ...],
        markets: tuple[KalshiMarket, ...],
        terminal: Terminal | None,
    ) -> dict[str, Any]:
        if kind not in {"horizon", "settlement"}:
            raise RuntimeError("reconciliation_kind_invalid")
        actions = tuple(action for opportunity in self._opportunities.values() for action in opportunity.actions)
        fills = tuple(fill for opportunity in self._opportunities.values() for fill in opportunity.fills)
        payload = {
            "match_id": self._binding.match_id,
            "kind": kind,
            "action_ids": tuple(action.record_id for action in actions),
            "fill_ids": tuple(fill.record_id for fill in fills),
            "book_ids": tuple(book.record_id for book in books),
            "market_ids": tuple(market.record_id for market in markets),
            "label_ids": tuple(label.record_id for label in labels),
            "terminal_id": None if terminal is None else terminal.record_id,
        }
        return {"record_id": record_id("label_reconciliation_intent", payload), **payload}

    def _complete_reconciliation(self, intent: dict[str, Any]) -> None:
        payload = {"intent_id": intent["record_id"]}
        self.store.append(
            "derived_reconciliation_completions",
            {"record_id": record_id("label_reconciliation_completion", payload), **payload},
        )

    def _persist_broker_run(self, transition: Transition, books: tuple[Any, ...], opportunity: PaperOpportunity) -> None:
        payload = {
            "match_id": transition.match_id,
            "transition_id": transition.record_id,
            "book_ids": tuple(book.record_id for book in books),
            "action_ids": tuple(action.record_id for action in opportunity.actions),
            "fill_ids": tuple(fill.record_id for fill in opportunity.fills),
        }
        self.store.append(
            "derived_broker_runs",
            {"record_id": record_id("paper_broker_run", payload), **payload},
        )

    def _persist_decision_context(self, transition: Transition, prediction_id: str, opportunity: PaperOpportunity, books: tuple[Any, ...]) -> None:
        """Pin only books observable no later than the transition decision."""
        decision_books = tuple(
            book.record_id for book in books
            if book.market_ticker in {self._binding.player_a_ticker, self._binding.player_b_ticker}
            and book.captured_at <= transition.occurred_at
        )
        payload = {
            "match_id": transition.match_id, "transition_id": transition.record_id,
            "prediction_id": prediction_id, "opportunity_id": opportunity.opportunity_id,
            "decided_at": transition.occurred_at, "decision_book_ids": decision_books,
            "artifact_digests": self._manifest.artifact_digests if self._manifest is not None else (),
            "action_ids": tuple(action.record_id for action in opportunity.actions),
        }
        self.store.append("derived_decision_contexts", {"record_id": record_id("decision_context", payload), **payload})

    def _persist_raw_snapshot(self, snapshot: LiveTennisScore, raw_payload: object) -> ProviderObservation:
        if snapshot.provider_at is None:
            raise RuntimeError("provider_time_required")
        raw_digest = digest("live_tennis_raw_payload", raw_payload)
        identity = to_primitive({"match_id": snapshot.match.match_id, "observed_at": snapshot.provider_at, "received_at": snapshot.received_at, "score": snapshot.score, "raw_digest": raw_digest})
        assert isinstance(identity, dict)
        observation = ProviderObservation(record_id=record_id("provider_observation", identity), match_id=snapshot.match.match_id, observed_at=snapshot.provider_at, received_at=snapshot.received_at, score=snapshot.score, raw_digest=raw_digest)
        # This append is deliberately before all transition/action/fill writes.
        self.store.append("raw_score_observations", {"record_id": observation.record_id, "match": snapshot.match, "observation": observation, "raw_payload": raw_payload})
        return observation

    def _persist_raw_books(self, books: tuple[Any, ...]) -> None:
        if type(books) is not tuple:
            raise RuntimeError("books_must_be_tuple")
        for book in books:
            self.store.append("raw_market_books", book)

    def _persist_raw_markets(self, markets: tuple[KalshiMarket, ...]) -> None:
        if type(markets) is not tuple:
            raise RuntimeError("markets_must_be_tuple")
        for market in markets:
            self.store.append("raw_kalshi_markets", market)

    def _persist_artifacts(self) -> None:
        for kind, artifact, artifact_digest in (
            ("adaptive", self._adaptive_artifact, self._adaptive_artifact.artifact_digest),
            ("prematch", self._prematch_artifact, self._prematch_artifact.artifact_digest),
            ("trade_value", self._trade_value_artifact, self._trade_value_artifact.artifact_digest),
        ):
            self.store.append("derived_artifacts", {"record_id": record_id("artifact_evidence", {"kind": kind, "artifact_digest": artifact_digest}), "kind": kind, "artifact_digest": artifact_digest, "artifact": artifact})

    def _persist_binding_and_config(self, binding_digest: str) -> None:
        self.store.append("derived_bindings", self._binding)
        payload = {
            "match_id": self._binding.match_id, "binding_digest": binding_digest, "requested_quantity": Decimal("1"),
            "latency_ms": int(self._broker._latency.total_seconds() * 1000),
            "max_staleness_ms": int(self._broker._max_staleness.total_seconds() * 1000),
            "depth_cap": self._broker._depth_cap,
            "horizon_max_lateness_ms": int(self._horizon_labeler._max_lateness.total_seconds() * 1000),
        }
        self.store.append("derived_runtime_configs", {"record_id": record_id("runtime_config", payload), **payload})

    def _restore(self, match: LiveTennisMatch, prematch_probability: Decimal) -> MatchManifest | None:
        """Restore a pinned active chain before accepting another snapshot."""
        manifests = tuple(item for item in self.store.records("derived_match_manifests") if item["match_id"] == match.match_id)
        if not manifests:
            return None
        completed = {row["intent_id"] for row in self.store.records("derived_reconciliation_completions")}
        if any(row.get("match_id") == match.match_id and row["record_id"] not in completed for row in self.store.records("derived_reconciliation_intents")):
            raise RuntimeError("reconciliation_incomplete")
        if len(manifests) != 1:
            raise RuntimeError("manifest_history_invalid")
        item = manifests[0]
        pins = tuple((pair[0], pair[1]) for pair in item["artifact_digests"])
        expected = (("adaptive", self._adaptive_artifact.artifact_digest), ("prematch", self._prematch_artifact.artifact_digest), ("trade_value", self._trade_value_artifact.artifact_digest))
        if item["binding_digest"] != digest("binding_record", self._binding) or pins != expected:
            raise RuntimeError("active_match_manifest_change")
        if item["prematch_probability"] != str(prematch_probability):
            raise RuntimeError("active_match_prematch_change")
        manifest = MatchManifest(
            record_id=item["record_id"], match_id=item["match_id"],
            started_at=self._parse_utc(item["started_at"]), collector_started_at=self._parse_utc(item["collector_started_at"]), binding_digest=item["binding_digest"], prematch_probability=Decimal(item["prematch_probability"]), artifact_digests=pins, surface=item["surface"],
        )
        self._manifest = manifest
        self._prematch_probability = prematch_probability
        if any(item["match_id"] == match.match_id for item in self.store.records("derived_terminals")):
            raise RuntimeError("match_already_terminal")
        snapshots = tuple(self._read_snapshot(row) for row in self.store.records("raw_score_observations") if row["observation"]["match_id"] == match.match_id)
        if snapshots:
            session = AdaptiveSession(self._adaptive_artifact, prematch_probability=prematch_probability, started_at=manifest.started_at)
            for (previous, _), (current, _) in zip(snapshots, snapshots[1:], strict=False):
                classification = classify_transition(previous, current)
                if classification.actionable:
                    session.predict(previous, current)
                else:
                    session.rebase(current)
            self._sessions[match.match_id] = session
            self._last[match.match_id] = snapshots[-1]
        self._restore_opportunities()
        return manifest

    def _restore_opportunities(self) -> None:
        """Rebuild the complete durable opportunity set for post-restart labels."""
        actions_by_opportunity: dict[str, list[Action]] = {}
        action_ids: set[str] = set()
        for item in self.store.records("derived_actions"):
            action = Action(item["record_id"], item["opportunity_id"], ActionKind(item["action"]), self._parse_utc(item["decided_at"]), Decimal(item["requested_quantity"]))
            actions_by_opportunity.setdefault(action.opportunity_id, []).append(action)
            action_ids.add(action.record_id)
        fills: dict[str, Fill] = {}
        for item in self.store.records("derived_fills"):
            levels = tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in item["depth_walk"])
            fill = Fill(
                item["record_id"], item["action_id"], item["market_ticker"], item["source_book_id"], item["source_book_raw_digest"],
                self._parse_utc(item["causal_target_at"]), item["simulated_latency_ms"], item["staleness_window_ms"], FillOutcome(item["outcome"]),
                self._parse_utc(item["filled_at"]), Decimal(item["quantity"]), None if item["vwap"] is None else Decimal(item["vwap"]), Decimal(item["fee"]), levels,
            )
            if fill.action_id not in action_ids or fill.action_id in fills:
                raise RuntimeError("stored_fill_invalid")
            fills[fill.action_id] = fill
        for opportunity_id, actions in actions_by_opportunity.items():
            by_kind = {action.action: action for action in actions}
            if len(actions) != 3 or set(by_kind) != {ActionKind.BUY_A, ActionKind.BUY_B, ActionKind.WAIT}:
                raise RuntimeError("stored_opportunity_invalid")
            try:
                opportunity = PaperOpportunity(opportunity_id, (by_kind[ActionKind.BUY_A], by_kind[ActionKind.BUY_B], by_kind[ActionKind.WAIT]), (fills[by_kind[ActionKind.BUY_A].record_id], fills[by_kind[ActionKind.BUY_B].record_id]))
            except KeyError as error:
                raise RuntimeError("stored_opportunity_invalid") from error
            self._opportunities[opportunity_id] = opportunity
            self._last_opportunity = opportunity

    @staticmethod
    def _parse_utc(value: object) -> datetime:
        if type(value) is not str:
            raise RuntimeError("stored_timestamp_invalid")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise RuntimeError("stored_timestamp_invalid") from None
        return _utc(parsed, "stored_timestamp")

    def _read_snapshot(self, row: dict[str, Any]) -> tuple[LiveTennisScore, ProviderObservation]:
        try:
            stored_match, stored_observation = row["match"], row["observation"]
            match = LiveTennisMatch(
                stored_match["match_id"], stored_match["tour"], stored_match["player_a_id"], stored_match["player_a_name"],
                stored_match["player_b_id"], stored_match["player_b_name"], stored_match["best_of"], stored_match["status"], stored_match["surface"], self._parse_utc(stored_match["scheduled_at"]),
            )
            score_row = stored_observation["score"]
            score = Score(score_row["sets_a"], score_row["sets_b"], score_row["games_a"], score_row["games_b"], score_row["points_a"], score_row["points_b"], PlayerSide(score_row["server"]))
            observation = ProviderObservation(
                stored_observation["record_id"], stored_observation["match_id"], self._parse_utc(stored_observation["observed_at"]),
                self._parse_utc(stored_observation["received_at"]), score, stored_observation["raw_digest"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("stored_observation_invalid") from error
        return LiveTennisScore(match, score, observation.observed_at, observation.received_at), observation

    @staticmethod
    def _transition(previous: ProviderObservation, current: ProviderObservation, occurred_at: datetime, kind: TransitionKind) -> Transition:
        payload = {"match_id": current.match_id, "previous_observation_digest": previous.raw_digest, "current_observation_digest": current.raw_digest, "occurred_at": occurred_at, "kind": kind}
        return Transition(record_id=record_id("score_transition", payload), match_id=current.match_id, previous_observation_digest=previous.raw_digest, current_observation_digest=current.raw_digest, occurred_at=occurred_at, kind=kind)
