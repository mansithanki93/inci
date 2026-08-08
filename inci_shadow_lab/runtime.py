"""Injected, paper-only orchestration over durable shadow-lab evidence."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from .adaptive import AdaptiveArtifact, AdaptiveSession
from .canonical import digest, record_id, to_primitive
from .contracts import Action, ActionKind, Binding, BookLevel, Fill, FillOutcome, MarketBook, MatchManifest, PlayerSide, ProviderObservation, Score, Terminal, TerminalStatus, Transition, TransitionKind
from .kalshi_public import KalshiMarket, KalshiPublicResponseError, validate_market_evidence
from .labels import HorizonLabeler, SettlementLabeler
from .live_tennis import LiveTennisMatch, LiveTennisScore
from .paper_broker import PaperBroker, PaperDecision, PaperOpportunity
from .prematch import PrematchArtifact, _artifact_payload, predict_prematch
from .store import JsonlStore
from .tennis_transition import classify_transition
from .terminal_evidence import derive_terminal_evidence
from .trade_features import build_trade_predictors, predict_trade_horizons
from .training import TradeValueArtifact


POLL_INTERVAL_SECONDS = 30
BOOK_COHORT_MAX_SKEW = timedelta(seconds=5)
SCORE_GAP_REASONS = frozenset(
    {"provider_timestamp_missing", "provider_score_untrustworthy"}
)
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


@dataclass(frozen=True, slots=True)
class PendingExecution:
    """A durable, fill-free paper decision awaiting delayed book evidence."""

    pending_id: str
    observation: ProviderObservation
    transition: Transition
    decision: PaperDecision
    decision_books: tuple[MarketBook, MarketBook]
    decision_context_id: str
    decision_intent_id: str


class ShadowRuntime:
    """Coordinates captured inputs; it has no network or real-order capability."""

    __slots__ = (
        "_adaptive_artifact", "_binding", "_broker", "_clock", "_horizon_labeler",
        "_last", "_last_decision_books", "_last_opportunity", "_manifest", "_match", "_opportunities", "_prematch_artifact", "_prematch_probability",
        "_pending", "_sessions", "_settlement_labeler", "_sleep", "store",
        "_trade_value_artifact", "_poisoned", "_terminalized",
        "_score_gap_since_last",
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
        self._last_decision_books: tuple[MarketBook, ...] = ()
        self._sessions: dict[str, AdaptiveSession] = {}
        self._manifest: MatchManifest | None = None
        self._match: LiveTennisMatch | None = None
        self._prematch_probability: Decimal | None = None
        self._last_opportunity: PaperOpportunity | None = None
        self._opportunities: dict[str, PaperOpportunity] = {}
        self._pending: dict[str, PendingExecution] = {}
        self._poisoned = False
        self._terminalized = False
        self._score_gap_since_last = False

    @staticmethod
    def _validate_artifacts(prematch: PrematchArtifact, adaptive: AdaptiveArtifact, trade_value: TradeValueArtifact) -> None:
        try:
            prematch.__post_init__()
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
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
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
            try:
                restored = self._restore(match, prematch_probability)
            except Exception:
                self._manifest = None
                self._match = None
                self._prematch_probability = None
                self._last.clear()
                self._last_decision_books = ()
                self._sessions.clear()
                self._last_opportunity = None
                self._opportunities.clear()
                self._pending.clear()
                self._terminalized = False
                self._score_gap_since_last = False
                self._poisoned = True
                raise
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
        try:
            self._persist_binding_and_config(binding_digest)
            self._persist_artifacts()
            self.store.append("derived_match_manifests", manifest)
        except Exception:
            self._poisoned = True
            raise
        self._manifest = manifest
        self._match = match
        self._prematch_probability = prematch_probability
        return manifest

    def record_score_gap(
        self, raw_payload: object, *, received_at: datetime, reason: str,
    ) -> None:
        """Durably retain an untrusted poll without inventing a point event."""
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
        if self._terminalized:
            raise RuntimeError("match_already_terminal")
        if self._manifest is None or self._match is None:
            raise RuntimeError("match_not_started")
        if self._pending or self._execution_is_incomplete():
            raise RuntimeError("execution_incomplete")
        observed_at = _utc(received_at, "score_gap_received_at")
        clock_observed_at = _utc(self._clock(), "clock")
        if (
            type(reason) is not str
            or reason not in SCORE_GAP_REASONS
            or observed_at < self._manifest.started_at
            or observed_at > clock_observed_at
        ):
            raise RuntimeError("score_gap_invalid")
        try:
            raw_digest = digest("live_tennis_raw_payload", raw_payload)
        except (TypeError, ValueError) as error:
            raise RuntimeError("score_gap_invalid") from error
        payload = {
            "match_id": self._binding.match_id,
            "received_at": observed_at,
            "clock_observed_at": clock_observed_at,
            "raw_digest": raw_digest,
            "reason": reason,
        }
        row = {
            "record_id": record_id("raw_score_gap", payload),
            **payload,
            "raw_payload": raw_payload,
        }
        existing = tuple(self.store.records("raw_score_gaps"))
        if any(item.get("record_id") == row["record_id"] for item in existing):
            if row not in existing:
                raise RuntimeError("score_gap_history_invalid")
            self._score_gap_since_last = True
            return
        prior_times = [
            value[0].received_at for value in self._last.values()
        ] + [self._parse_utc(item["received_at"]) for item in existing]
        if prior_times and observed_at <= max(prior_times):
            raise RuntimeError("score_gap_clock_invalid")
        try:
            self.store.append("raw_score_gaps", row)
        except Exception:
            self._poisoned = True
            raise
        self._score_gap_since_last = True

    def collect_once(
        self,
        snapshot: LiveTennisScore,
        *,
        raw_payload: object,
        books: tuple[Any, ...] | None = None,
        decision_books: tuple[Any, ...] | None = None,
        execution_books: tuple[Any, ...] | None = None,
    ) -> CollectionResult:
        """Compatibility wrapper; positive-latency actions require two phases."""
        actionable = self._would_be_actionable(snapshot)
        if actionable and self._broker._latency > timedelta(0):
            raise RuntimeError("positive_latency_requires_two_phase_api")
        decision_input, execution_input = self._resolve_book_cohorts(
            books=books, decision_books=decision_books, execution_books=execution_books,
        )
        started = self.begin_decision(
            snapshot, raw_payload=raw_payload, decision_books=decision_input,
        )
        if isinstance(started, PendingExecution):
            return self.complete_execution(started, execution_books=execution_input)
        return started

    def begin_decision(
        self,
        snapshot: LiveTennisScore,
        *,
        raw_payload: object,
        decision_books: tuple[Any, ...],
    ) -> PendingExecution | CollectionResult:
        """Persist a fill-free choice before any delayed execution evidence is read."""
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
        if self._terminalized:
            raise RuntimeError("match_already_terminal")
        if self._manifest is None or self._prematch_probability is None:
            raise RuntimeError("match_not_started")
        if type(snapshot) is not LiveTennisScore:
            raise RuntimeError("snapshot_invalid")
        validate_binding(self._binding, snapshot.match)
        if snapshot.received_at < self._manifest.started_at:
            raise RuntimeError("snapshot_before_manifest")
        if type(decision_books) is not tuple:
            raise RuntimeError("decision_books_must_be_tuple")
        prior = self._last.get(snapshot.match.match_id)
        try:
            incoming_raw_digest = digest("live_tennis_raw_payload", raw_payload)
        except (TypeError, ValueError) as error:
            raise RuntimeError("snapshot_raw_payload_invalid") from error
        if (
            prior is not None
            and snapshot == prior[0]
            and incoming_raw_digest == prior[1].raw_digest
        ):
            return CollectionResult(prior[1], None, None)
        score_clock_observed_at = _utc(self._clock(), "clock")
        if snapshot.received_at > score_clock_observed_at:
            raise RuntimeError("snapshot_after_clock")
        prior_receipts = [
            value[0].received_at for value in self._last.values()
        ] + [
            self._parse_utc(row["received_at"])
            for row in self.store.records("raw_score_gaps")
        ]
        if prior_receipts and snapshot.received_at <= max(prior_receipts):
            raise RuntimeError("snapshot_clock_invalid")
        raw_persisted = False
        try:
            observation = self._persist_raw_snapshot(
                snapshot, raw_payload, score_clock_observed_at,
            )
            raw_persisted = True
            self._persist_raw_books(decision_books)
        except Exception:
            if raw_persisted:
                self._poisoned = True
            raise
        if prior is None:
            self._sessions[snapshot.match.match_id] = AdaptiveSession(self._adaptive_artifact, prematch_probability=self._prematch_probability, started_at=self._manifest.started_at)
            self._last[snapshot.match.match_id] = (snapshot, observation)
            self._score_gap_since_last = False
            return CollectionResult(observation, None, None)
        previous, previous_observation = prior
        if snapshot == previous:
            self._last[snapshot.match.match_id] = (snapshot, observation)
            self._score_gap_since_last = False
            return CollectionResult(observation, None, None)
        classification = classify_transition(previous, snapshot)
        forced_gap = self._score_gap_since_last
        transition_kind = TransitionKind.GAP if forced_gap else classification.kind
        transition = self._transition(
            previous_observation, observation, snapshot.received_at,
            transition_kind,
        )
        try:
            self.store.append("derived_transitions", transition)
        except Exception:
            self._poisoned = True
            raise
        self._score_gap_since_last = False
        if forced_gap or not classification.actionable:
            self._sessions[snapshot.match.match_id].rebase(snapshot)
            self._last[snapshot.match.match_id] = (snapshot, observation)
            return CollectionResult(observation, transition, None)
        try:
            ordered_decision, decided_at, decision_clock_observed_at = self._validate_decision_cohort(
                snapshot, decision_books, score_clock_observed_at,
            )
            session = self._sessions[snapshot.match.match_id]
            prediction = session.predict(previous, snapshot)
            decision = self._broker.decide(
                match_id=snapshot.match.match_id, transition_digest=digest("derived_transition", transition),
                decided_at=decided_at, binding=self._binding, requested_quantity=Decimal("1"),
            )
            trade_predictors = build_trade_predictors(
                binding=self._binding,
                transition=transition,
                adaptive_prediction=prediction,
                decision=decision,
                decision_books=ordered_decision,
                prior_decision_books=self._last_decision_books,
                artifact_digests=self._manifest.artifact_digests,
                latency=self._broker._latency,
            )
            trade_predictions = predict_trade_horizons(self._trade_value_artifact, trade_predictors)
            context = self._decision_context(
                transition, prediction.prediction_id, decision, decided_at,
                decision_clock_observed_at, ordered_decision,
                trade_predictors, trade_predictions,
            )
            intent = self._decision_intent(transition, prediction.prediction_id, decision, context)
            pending_payload = {
                "decision_intent_id": intent["record_id"],
                "context_id": context["record_id"],
                "opportunity_id": decision.opportunity_id,
            }
            pending = PendingExecution(
                pending_id=record_id("pending_execution", pending_payload),
                observation=observation,
                transition=transition,
                decision=decision,
                decision_books=ordered_decision,
                decision_context_id=context["record_id"],
                decision_intent_id=intent["record_id"],
            )
            # Intent is durable before every derived child it promises.
            self.store.append("derived_decision_intents", intent)
            self.store.append("derived_adaptive_predictions", {"record_id": prediction.prediction_id, "prediction": prediction})
            for action in decision.actions:
                self.store.append("derived_actions", action)
            self.store.append("derived_decision_contexts", context)
            for predictor in trade_predictors:
                self.store.append(
                    "derived_trade_predictors",
                    {"record_id": predictor.predictor_id, "predictor": predictor},
                )
            for trade_prediction in trade_predictions:
                self.store.append("derived_trade_predictions", trade_prediction)
            self._complete_decision(intent)
        except Exception:
            self._poisoned = True
            raise
        self._last[snapshot.match.match_id] = (snapshot, observation)
        self._last_decision_books = ordered_decision
        self._pending[pending.pending_id] = pending
        return pending

    def complete_execution(
        self,
        pending: PendingExecution,
        *,
        execution_books: tuple[Any, ...],
    ) -> CollectionResult:
        """Bind delayed paper fills to an already durable decision."""
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
        if type(pending) is not PendingExecution or self._pending.get(pending.pending_id) != pending:
            raise RuntimeError("pending_execution_invalid")
        try:
            ordered_execution, execution_clock_observed_at = self._validate_execution_cohort(
                pending.decision, execution_books,
            )
            opportunity = self._broker.execute(
                decision=pending.decision, binding=self._binding, books=ordered_execution,
            )
            broker_run = self._broker_run(
                pending.transition, pending.decision.decided_at, pending.decision_books,
                ordered_execution, opportunity,
            )
            intent = self._execution_intent(
                pending, ordered_execution, execution_clock_observed_at,
                opportunity, broker_run,
            )
            # Mark the decision incomplete before any execution evidence/output append.
            self.store.append("derived_execution_intents", intent)
            self._persist_raw_books(ordered_execution)
            for fill in opportunity.fills:
                self.store.append("derived_fills", fill)
            self.store.append("derived_broker_runs", broker_run)
            self._complete_execution(intent)
        except Exception:
            self._poisoned = True
            raise
        del self._pending[pending.pending_id]
        self._last_opportunity = opportunity
        self._opportunities[opportunity.opportunity_id] = opportunity
        return CollectionResult(pending.observation, pending.transition, opportunity)

    def _resolve_book_cohorts(
        self,
        *,
        books: tuple[Any, ...] | None,
        decision_books: tuple[Any, ...] | None,
        execution_books: tuple[Any, ...] | None,
    ) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
        if books is not None:
            if decision_books is not None or execution_books is not None or type(books) is not tuple:
                raise RuntimeError("book_cohort_arguments_invalid")
            if self._broker._latency != timedelta(0):
                raise RuntimeError("positive_latency_requires_two_book_cohorts")
            return books, books
        if type(decision_books) is not tuple or type(execution_books) is not tuple:
            raise RuntimeError("book_cohort_arguments_invalid")
        return decision_books, execution_books

    def _validate_decision_cohort(
        self,
        snapshot: LiveTennisScore,
        decision_books: tuple[Any, ...],
        clock_observed_at: datetime,
    ) -> tuple[tuple[MarketBook, MarketBook], datetime, datetime]:
        decision = self._ordered_book_pair(decision_books, "decision")
        if any(book.captured_at < snapshot.received_at for book in decision):
            raise RuntimeError("decision_book_before_score")
        if max(book.captured_at for book in decision) - min(book.captured_at for book in decision) > BOOK_COHORT_MAX_SKEW:
            raise RuntimeError("decision_book_sweep_too_wide")
        decided_at = max(book.captured_at for book in decision)
        if decided_at > clock_observed_at:
            raise RuntimeError("decision_book_after_clock")
        if self._last_decision_books and any(
            prior.captured_at >= current.captured_at
            for prior, current in zip(self._last_decision_books, decision, strict=True)
        ):
            raise RuntimeError("decision_book_not_after_prior")
        return decision, decided_at, clock_observed_at

    def _validate_execution_cohort(
        self,
        decision: PaperDecision,
        execution_books: tuple[Any, ...],
    ) -> tuple[tuple[MarketBook, MarketBook], datetime]:
        execution = self._ordered_book_pair(execution_books, "execution")
        target_at = decision.decided_at + self._broker._latency
        if any(book.captured_at < target_at for book in execution):
            raise RuntimeError("execution_book_before_latency_target")
        if max(book.captured_at for book in execution) - min(book.captured_at for book in execution) > BOOK_COHORT_MAX_SKEW:
            raise RuntimeError("execution_book_sweep_too_wide")
        clock_observed_at = _utc(self._clock(), "clock")
        if max(book.captured_at for book in execution) > clock_observed_at:
            raise RuntimeError("execution_book_after_clock")
        return execution, clock_observed_at

    def _ordered_book_pair(self, books: tuple[Any, ...], name: str) -> tuple[MarketBook, MarketBook]:
        if type(books) is not tuple or len(books) != 2 or any(type(book) is not MarketBook for book in books):
            raise RuntimeError(f"{name}_book_pair_invalid")
        by_ticker = {book.market_ticker: book for book in books}
        if len(by_ticker) != 2 or set(by_ticker) != {self._binding.player_a_ticker, self._binding.player_b_ticker}:
            raise RuntimeError(f"{name}_book_pair_invalid")
        return by_ticker[self._binding.player_a_ticker], by_ticker[self._binding.player_b_ticker]

    def run_polls(
        self,
        *,
        count: int,
        fetch_snapshot: Callable[[], LiveTennisScore],
        raw_payload: Callable[[LiveTennisScore], object],
        books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None = None,
        decision_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None = None,
        execution_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> tuple[CollectionResult, ...]:
        if type(count) is not int or count < 1 or not callable(fetch_snapshot) or not callable(raw_payload):
            raise RuntimeError("poll_inputs_invalid")
        waiter = self._sleep if sleep is None else sleep
        if not callable(waiter):
            raise RuntimeError("sleep_invalid")
        self._validate_book_callbacks(books_for, decision_books_for, execution_books_for)
        outcomes: list[CollectionResult] = []
        for index in range(count):
            item = fetch_snapshot()
            outcomes.append(self._collect_polled_item(
                item, raw_payload(item), books_for, decision_books_for,
                execution_books_for, waiter,
            ))
            if index + 1 < count:
                waiter(POLL_INTERVAL_SECONDS)
        return tuple(outcomes)

    def run_transport_polls(
        self,
        *,
        count: int,
        transport: object,
        normalize: Callable[[object], LiveTennisScore],
        monotonic: Callable[[], float],
        books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None = None,
        decision_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None = None,
        execution_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> tuple[CollectionResult, ...]:
        """Poll the narrow injected transport on exact monotonic 30-second deadlines."""
        get_score = getattr(transport, "get_score", None)
        if type(count) is not int or count < 1 or not callable(get_score) or not callable(normalize) or not callable(monotonic):
            raise RuntimeError("transport_poll_inputs_invalid")
        waiter = self._sleep if sleep is None else sleep
        if not callable(waiter):
            raise RuntimeError("sleep_invalid")
        self._validate_book_callbacks(books_for, decision_books_for, execution_books_for)
        deadline = monotonic()
        results: list[CollectionResult] = []
        for index in range(count):
            now = monotonic()
            if now < deadline:
                waiter(deadline - now)
            payload = get_score(self._binding.match_id)
            item = normalize(payload)
            results.append(self._collect_polled_item(
                item, payload, books_for, decision_books_for,
                execution_books_for, waiter,
            ))
            deadline += POLL_INTERVAL_SECONDS
            if index + 1 < count:
                completed = monotonic()
                while deadline <= completed:
                    deadline += POLL_INTERVAL_SECONDS
        return tuple(results)

    def _validate_book_callbacks(
        self,
        books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None,
        decision_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None,
        execution_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None,
    ) -> None:
        if books_for is not None:
            if not callable(books_for) or decision_books_for is not None or execution_books_for is not None:
                raise RuntimeError("book_callback_mode_invalid")
            if self._broker._latency != timedelta(0):
                raise RuntimeError("positive_latency_requires_two_book_callbacks")
            return
        if not callable(decision_books_for) or not callable(execution_books_for):
            raise RuntimeError("book_callback_mode_invalid")

    def _collect_polled_item(
        self,
        snapshot: LiveTennisScore,
        raw_payload: object,
        books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None,
        decision_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None,
        execution_books_for: Callable[[LiveTennisScore], tuple[Any, ...]] | None,
        waiter: Callable[[float], None],
    ) -> CollectionResult:
        actionable = self._would_be_actionable(snapshot)
        if books_for is not None:
            return self.collect_once(snapshot, raw_payload=raw_payload, books=books_for(snapshot))
        assert decision_books_for is not None and execution_books_for is not None
        decision_books = decision_books_for(snapshot) if actionable else ()
        started = self.begin_decision(
            snapshot, raw_payload=raw_payload, decision_books=decision_books,
        )
        if not isinstance(started, PendingExecution):
            return started
        try:
            if self._broker._latency > timedelta(0):
                waiter(self._broker._latency.total_seconds())
            execution_books = execution_books_for(snapshot)
        except Exception:
            self._poisoned = True
            raise
        return self.complete_execution(started, execution_books=execution_books)

    def _would_be_actionable(self, snapshot: object) -> bool:
        if type(snapshot) is not LiveTennisScore:
            return False
        prior = self._last.get(snapshot.match.match_id)
        return (
            prior is not None
            and not self._score_gap_since_last
            and snapshot != prior[0]
            and classify_transition(prior[0], snapshot).actionable
        )

    def label_horizons(
        self,
        *,
        books: tuple[Any, ...],
        as_of: datetime,
        markets: tuple[KalshiMarket, ...] = (),
    ) -> tuple[Any, ...]:
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
        if not self._opportunities:
            raise RuntimeError("opportunity_missing")
        finalized_at = _utc(as_of, "horizon_as_of")
        clock_observed_at = _utc(self._clock(), "clock")
        if finalized_at > clock_observed_at:
            raise RuntimeError("horizon_as_of_after_clock")
        if (
            type(books) is not tuple
            or any(type(book) is not MarketBook for book in books)
            or type(markets) is not tuple
            or any(type(market) is not KalshiMarket for market in markets)
        ):
            raise RuntimeError("horizon_evidence_invalid")
        if any(book.captured_at > finalized_at for book in books) or any(
            market.captured_at > finalized_at for market in markets
        ):
            raise RuntimeError("horizon_evidence_after_as_of")
        self._persist_raw_books(books)
        self._persist_raw_markets(markets)
        candidates = tuple(
            label
            for opportunity in self._opportunities.values()
            for label in self._horizon_labeler.label(
                actions=opportunity.actions, fills=opportunity.fills, books=books,
                as_of=finalized_at, markets=markets,
            )
        )
        existing = {
            (row["action_id"], row["horizon_seconds"]): row["record_id"]
            for row in self.store.records("derived_horizon_labels")
        }
        labels: list[Any] = []
        for label in candidates:
            key = (label.action_id, label.horizon_seconds)
            prior_id = existing.get(key)
            if prior_id is not None:
                if prior_id != label.record_id:
                    raise RuntimeError("horizon_label_already_finalized")
                continue
            existing[key] = label.record_id
            labels.append(label)
        if not labels:
            return ()
        finalized = tuple(labels)
        intent = self._reconciliation_intent(
            "horizon", finalized, books, markets, None, finalized_at,
            clock_observed_at,
        )
        try:
            self.store.append("derived_reconciliation_intents", intent)
            for label in finalized:
                self.store.append("derived_horizon_labels", label)
            self._complete_reconciliation(intent)
        except Exception:
            self._poisoned = True
            raise
        return finalized

    def reconcile_settlement(
        self,
        *,
        markets: tuple[KalshiMarket, ...],
        terminal_payload: object,
        terminal_received_at: datetime,
    ) -> tuple[Any, ...]:
        """Reconcile only from provider-proven terminal evidence and sibling markets."""
        if self._poisoned:
            raise RuntimeError("runtime_poisoned_reopen_required")
        if self._match is None:
            raise RuntimeError("match_not_started")
        terminal_rows = tuple(
            row for row in self.store.records("derived_terminals")
            if row.get("match_id") == self._binding.match_id
        )
        if len(terminal_rows) > 1 or (self._terminalized and not terminal_rows):
            raise RuntimeError("match_already_terminal")
        settlement_intents = tuple(
            row for row in self.store.records("derived_reconciliation_intents")
            if row.get("match_id") == self._binding.match_id
            and row.get("kind") == "settlement"
        )
        if settlement_intents:
            raise RuntimeError("settlement_already_finalized")
        if self._pending or self._execution_is_incomplete():
            raise RuntimeError("execution_incomplete")
        received_at = _utc(terminal_received_at, "terminal_received_at")
        clock_observed_at = _utc(self._clock(), "clock")
        if received_at > clock_observed_at:
            raise RuntimeError("terminal_received_after_clock")
        score_gap_receipts = tuple(
            self._parse_utc(row["received_at"])
            for row in self.store.records("raw_score_gaps")
            if row.get("match_id") == self._binding.match_id
        )
        if score_gap_receipts and received_at < max(score_gap_receipts):
            raise RuntimeError("terminal_before_score_evidence")
        if any(
            self._parse_utc(row["decided_at"]) >= received_at
            for row in self.store.records("derived_decision_contexts")
            if row.get("match_id") == self._binding.match_id
        ) or any(
            self._parse_utc(row["filled_at"]) > received_at
            for row in self.store.records("derived_fills")
        ):
            raise RuntimeError("terminal_before_trade_evidence")
        book_times = {
            row["record_id"]: self._parse_utc(row["captured_at"])
            for row in self.store.records("raw_market_books")
        }
        if any(
            row.get("source_book_id") is not None
            and book_times.get(row["source_book_id"], received_at) > received_at
            for row in self.store.records("derived_fills")
        ):
            raise RuntimeError("terminal_before_trade_evidence")
        original_received_at = received_at
        if terminal_rows:
            terminal_sources = tuple(
                item for item in self.store.records("raw_terminal_evidence")
                if item.get("evidence", {}).get("match_id")
                == self._binding.match_id
            )
            if len(terminal_sources) != 1:
                raise RuntimeError("terminal_evidence_changed")
            try:
                original_received_at = self._parse_utc(
                    terminal_sources[0]["evidence"]["received_at"],
                )
                row = terminal_rows[0]
                terminal = Terminal(
                    row["record_id"], row["match_id"],
                    self._parse_utc(row["ended_at"]), TerminalStatus(row["status"]),
                    None if row["result"] is None else PlayerSide(row["result"]),
                )
                current_derivation = derive_terminal_evidence(
                    self._match, terminal_payload, received_at=received_at,
                )
            except (KeyError, TypeError, ValueError) as error:
                raise RuntimeError("terminal_evidence_invalid") from error
            if received_at < original_received_at:
                raise RuntimeError("terminal_retry_before_original_receipt")
            if (
                current_derivation.terminal.match_id != terminal.match_id
                or current_derivation.terminal.ended_at != terminal.ended_at
                or current_derivation.terminal.status is not terminal.status
                or current_derivation.terminal.result is not terminal.result
                or digest("live_tennis_raw_payload", terminal_payload)
                != terminal_sources[0]["evidence"]["raw_payload_digest"]
            ):
                raise RuntimeError("terminal_evidence_changed")
        else:
            try:
                self._persist_raw_terminal_payload(
                    terminal_payload, received_at, clock_observed_at,
                )
            except Exception:
                self._poisoned = True
                raise
            try:
                derivation = derive_terminal_evidence(
                    self._match, terminal_payload, received_at=received_at,
                )
            except ValueError as error:
                raise RuntimeError("terminal_evidence_invalid") from error
            terminal = derivation.terminal
            # A valid provider completion payload proves the match is over even
            # when its clocks conflict with newer score evidence.  The persisted
            # store is fail-closed instead of accepting another score decision.
            self._terminalized = True
            latest = self._last.get(self._binding.match_id)
            if latest is not None and (
                terminal.ended_at < latest[0].provider_at
                or received_at < latest[0].received_at
            ):
                raise RuntimeError("terminal_before_score_evidence")
            try:
                self.store.append(
                    "raw_terminal_evidence",
                    {
                        "record_id": derivation.evidence.record_id,
                        "match": self._match,
                        "evidence": derivation.evidence,
                        "raw_payload": terminal_payload,
                    },
                )
                self.store.append("derived_terminals", terminal)
            except Exception:
                self._poisoned = True
                raise

        self._terminalized = True
        if type(markets) is not tuple:
            raise RuntimeError("settlement_evidence_invalid")
        try:
            for market in markets:
                validate_market_evidence(market)
        except KalshiPublicResponseError as error:
            raise RuntimeError("settlement_evidence_invalid") from error
        settlement_as_of = max(
            (received_at, original_received_at, *(market.captured_at for market in markets)),
        )
        if settlement_as_of > clock_observed_at:
            raise RuntimeError("settlement_evidence_after_clock")
        try:
            self._persist_raw_markets(markets)
        except Exception:
            self._poisoned = True
            raise
        if not self._settlement_pair_is_authoritative(markets, terminal):
            return ()
        try:
            labels = tuple(
                label
                for opportunity in self._opportunities.values()
                for label in self._settlement_labeler.reconcile(
                    actions=opportunity.actions,
                    fills=opportunity.fills,
                    markets=markets,
                )
            )
            intent = self._reconciliation_intent(
                "settlement", labels, (), markets, terminal,
                settlement_as_of, clock_observed_at,
            )
            self.store.append("derived_reconciliation_intents", intent)
            for label in labels:
                self.store.append("derived_settlement_labels", label)
            self._complete_reconciliation(intent)
        except Exception:
            self._poisoned = True
            raise
        return labels

    def _execution_is_incomplete(self) -> bool:
        decision_ids = tuple(
            row["record_id"]
            for row in self.store.records("derived_decision_intents")
            if row.get("match_id") == self._binding.match_id
        )
        execution_rows = tuple(
            row
            for row in self.store.records("derived_execution_intents")
            if row.get("match_id") == self._binding.match_id
        )
        completed = {
            row["intent_id"]
            for row in self.store.records("derived_execution_completions")
        }
        bound = tuple(row.get("decision_intent_id") for row in execution_rows)
        return (
            len(bound) != len(set(bound))
            or set(bound) != set(decision_ids)
            or any(row["record_id"] not in completed for row in execution_rows)
        )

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
        if first.settlement.state.name == "VOID" and second.settlement.state.name == "VOID":
            return (
                first.settlement.yes_payout is None
                and second.settlement.yes_payout is None
            )
        if terminal.status.name != "COMPLETED" or terminal.result is None:
            return False
        if first.settlement.state.name != "FINALIZED" or second.settlement.state.name != "FINALIZED":
            return False
        expected_a = Decimal("1") if terminal.result is PlayerSide.A else Decimal("0")
        return (
            first.settlement.yes_payout == expected_a
            and second.settlement.yes_payout == Decimal("1") - expected_a
        )

    def _reconciliation_intent(
        self,
        kind: str,
        labels: tuple[Any, ...],
        books: tuple[Any, ...],
        markets: tuple[KalshiMarket, ...],
        terminal: Terminal | None,
        as_of: datetime,
        clock_observed_at: datetime,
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
            "as_of": _utc(as_of, "reconciliation_as_of"),
            "clock_observed_at": _utc(clock_observed_at, "reconciliation_clock_observed_at"),
        }
        if payload["as_of"] > payload["clock_observed_at"]:
            raise RuntimeError("reconciliation_as_of_after_clock")
        return {"record_id": record_id("label_reconciliation_intent", payload), **payload}

    def _complete_reconciliation(self, intent: dict[str, Any]) -> None:
        payload = {"intent_id": intent["record_id"]}
        self.store.append(
            "derived_reconciliation_completions",
            {"record_id": record_id("label_reconciliation_completion", payload), **payload},
        )

    def _broker_run(
        self,
        transition: Transition,
        decided_at: datetime,
        decision_books: tuple[MarketBook, ...],
        execution_books: tuple[MarketBook, ...],
        opportunity: PaperOpportunity,
    ) -> dict[str, Any]:
        payload = {
            "match_id": transition.match_id,
            "transition_id": transition.record_id,
            "decided_at": decided_at,
            "decision_book_ids": tuple(book.record_id for book in decision_books),
            "execution_book_ids": tuple(book.record_id for book in execution_books),
            "action_ids": tuple(action.record_id for action in opportunity.actions),
            "fill_ids": tuple(fill.record_id for fill in opportunity.fills),
        }
        return {"record_id": record_id("paper_broker_run", payload), **payload}

    @staticmethod
    def _book_refs(books: tuple[MarketBook, ...]) -> tuple[dict[str, Any], ...]:
        return tuple({
            "market_ticker": book.market_ticker,
            "record_id": book.record_id,
            "captured_at": book.captured_at,
            "raw_digest": book.raw_digest,
        } for book in books)

    def _decision_context(
        self,
        transition: Transition,
        prediction_id: str,
        decision: PaperDecision,
        decided_at: datetime,
        decision_clock_observed_at: datetime,
        decision_books: tuple[MarketBook, ...],
        trade_predictors: tuple[Any, ...],
        trade_predictions: tuple[Any, ...],
    ) -> dict[str, Any]:
        """Bind only information available when the paper choice was frozen."""
        payload = {
            "match_id": transition.match_id, "transition_id": transition.record_id,
            "prediction_id": prediction_id, "opportunity_id": decision.opportunity_id,
            "score_received_at": transition.occurred_at, "decided_at": decided_at,
            "decision_clock_observed_at": decision_clock_observed_at,
            "decision_book_ids": tuple(book.record_id for book in decision_books),
            "decision_book_refs": self._book_refs(decision_books),
            "prior_decision_book_refs": self._book_refs(self._last_decision_books),
            "artifact_digests": self._manifest.artifact_digests if self._manifest is not None else (),
            "action_ids": tuple(action.record_id for action in decision.actions),
            "trade_predictor_ids": tuple(item.predictor_id for item in trade_predictors),
            "trade_prediction_ids": tuple(item.record_id for item in trade_predictions),
        }
        return {"record_id": record_id("decision_context", payload), **payload}

    @staticmethod
    def _decision_intent(
        transition: Transition,
        prediction_id: str,
        decision: PaperDecision,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            "match_id": transition.match_id,
            "transition_id": transition.record_id,
            "prediction_id": prediction_id,
            "opportunity_id": decision.opportunity_id,
            "context_id": context["record_id"],
            "decision_book_ids": context["decision_book_ids"],
            "action_ids": tuple(action.record_id for action in decision.actions),
            "trade_predictor_ids": context["trade_predictor_ids"],
            "trade_prediction_ids": context["trade_prediction_ids"],
        }
        return {"record_id": record_id("decision_intent", payload), **payload}

    def _execution_intent(
        self,
        pending: PendingExecution,
        execution_books: tuple[MarketBook, ...],
        execution_clock_observed_at: datetime,
        opportunity: PaperOpportunity,
        broker_run: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            "pending_id": pending.pending_id,
            "match_id": pending.transition.match_id,
            "transition_id": pending.transition.record_id,
            "decision_intent_id": pending.decision_intent_id,
            "context_id": pending.decision_context_id,
            "opportunity_id": pending.decision.opportunity_id,
            "execution_book_ids": tuple(book.record_id for book in execution_books),
            "execution_book_refs": self._book_refs(execution_books),
            "execution_clock_observed_at": execution_clock_observed_at,
            "fill_ids": tuple(fill.record_id for fill in opportunity.fills),
            "broker_run_id": broker_run["record_id"],
        }
        return {"record_id": record_id("execution_intent", payload), **payload}

    def _complete_decision(self, intent: dict[str, Any]) -> None:
        payload = {"intent_id": intent["record_id"]}
        self.store.append(
            "derived_decision_completions",
            {"record_id": record_id("decision_completion", payload), **payload},
        )

    def _complete_execution(self, intent: dict[str, Any]) -> None:
        payload = {"intent_id": intent["record_id"]}
        self.store.append(
            "derived_execution_completions",
            {"record_id": record_id("execution_completion", payload), **payload},
        )

    def _persist_raw_snapshot(
        self, snapshot: LiveTennisScore, raw_payload: object,
        clock_observed_at: datetime,
    ) -> ProviderObservation:
        if snapshot.provider_at is None:
            raise RuntimeError("provider_time_required")
        raw_digest = digest("live_tennis_raw_payload", raw_payload)
        identity = to_primitive({"match_id": snapshot.match.match_id, "observed_at": snapshot.provider_at, "received_at": snapshot.received_at, "score": snapshot.score, "raw_digest": raw_digest})
        assert isinstance(identity, dict)
        observation = ProviderObservation(record_id=record_id("provider_observation", identity), match_id=snapshot.match.match_id, observed_at=snapshot.provider_at, received_at=snapshot.received_at, score=snapshot.score, raw_digest=raw_digest)
        # This append is deliberately before all transition/action/fill writes.
        self.store.append("raw_score_observations", {
            "record_id": observation.record_id,
            "match": snapshot.match,
            "observation": observation,
            "clock_observed_at": _utc(clock_observed_at, "score_clock_observed_at"),
            "raw_payload": raw_payload,
        })
        return observation

    def _persist_raw_books(self, books: tuple[Any, ...]) -> None:
        if type(books) is not tuple:
            raise RuntimeError("books_must_be_tuple")
        for book in books:
            self.store.append("raw_market_books", book)

    def _persist_raw_markets(self, markets: tuple[KalshiMarket, ...]) -> None:
        if type(markets) is not tuple:
            raise RuntimeError("markets_must_be_tuple")
        try:
            for market in markets:
                validate_market_evidence(market)
        except KalshiPublicResponseError as error:
            raise RuntimeError("market_evidence_invalid") from error
        for market in markets:
            self.store.append("raw_kalshi_markets", market)

    def _persist_raw_terminal_payload(
        self,
        raw_payload: object,
        received_at: datetime,
        clock_observed_at: datetime,
    ) -> None:
        raw_digest = digest("live_tennis_raw_payload", raw_payload)
        existing = tuple(
            row for row in self.store.records("raw_terminal_payloads")
            if row.get("match_id") == self._binding.match_id
            and row.get("received_at") == to_primitive(received_at)
            and row.get("raw_digest") == raw_digest
        )
        if len(existing) > 1:
            raise RuntimeError("raw_terminal_payload_history_invalid")
        if existing:
            if existing[0].get("raw_payload") != to_primitive(raw_payload):
                raise RuntimeError("raw_terminal_payload_history_invalid")
            return
        payload = {
            "match_id": self._binding.match_id,
            "received_at": received_at,
            "clock_observed_at": clock_observed_at,
            "raw_digest": raw_digest,
        }
        self.store.append(
            "raw_terminal_payloads",
            {
                "record_id": record_id("raw_terminal_payload", payload),
                **payload,
                "raw_payload": raw_payload,
            },
        )

    def _persist_artifacts(self) -> None:
        for kind, artifact, artifact_digest in (
            ("adaptive", self._adaptive_artifact, self._adaptive_artifact.artifact_digest),
            ("prematch", self._prematch_artifact, self._prematch_artifact.artifact_digest),
            ("trade_value", self._trade_value_artifact, self._trade_value_artifact.artifact_digest),
        ):
            self.store.append("derived_artifacts", {"record_id": record_id("artifact_evidence", {"kind": kind, "artifact_digest": artifact_digest}), "kind": kind, "artifact_digest": artifact_digest, "artifact": artifact})

    def _persist_binding_and_config(self, binding_digest: str) -> None:
        self.store.append("derived_bindings", self._binding)
        payload = self._runtime_config_payload(binding_digest)
        self.store.append("derived_runtime_configs", {"record_id": record_id("runtime_config", payload), **payload})

    def _runtime_config_payload(self, binding_digest: str) -> dict[str, Any]:
        return {
            "match_id": self._binding.match_id, "binding_digest": binding_digest, "requested_quantity": Decimal("1"),
            "latency_ms": int(self._broker._latency.total_seconds() * 1000),
            "max_staleness_ms": int(self._broker._max_staleness.total_seconds() * 1000),
            "book_cohort_max_skew_ms": int(BOOK_COHORT_MAX_SKEW.total_seconds() * 1000),
            "depth_cap": self._broker._depth_cap,
            "horizon_max_lateness_ms": int(self._horizon_labeler._max_lateness.total_seconds() * 1000),
        }

    def _restore(self, match: LiveTennisMatch, prematch_probability: Decimal) -> MatchManifest | None:
        """Restore a pinned active chain before accepting another snapshot."""
        manifests = tuple(item for item in self.store.records("derived_match_manifests") if item["match_id"] == match.match_id)
        if not manifests:
            if any(
                path.stat().st_size > 0
                for category in ("raw", "derived")
                for path in (self.store.root / category).glob("*.jsonl")
            ):
                raise RuntimeError("manifest_creation_incomplete")
            return None
        terminal_sources = tuple(
            row for row in self.store.records("raw_terminal_evidence")
            if row.get("evidence", {}).get("match_id") == match.match_id
        )
        terminal_rows = tuple(
            row for row in self.store.records("derived_terminals")
            if row.get("match_id") == match.match_id
        )
        terminal_payloads = tuple(self.store.records("raw_terminal_payloads"))
        if (
            len(terminal_sources) != len(terminal_rows)
            or len(terminal_sources) > 1
        ):
            raise RuntimeError("terminal_reconciliation_incomplete")
        if terminal_sources:
            self._validate_stored_terminal(terminal_sources[0], terminal_rows[0])
        source_keys = {
            (
                row["evidence"]["match_id"], row["evidence"]["received_at"],
                row["evidence"]["raw_payload_digest"],
            )
            for row in terminal_sources
        }
        for row in terminal_payloads:
            try:
                received_at = self._parse_utc(row["received_at"])
                clock_observed_at = self._parse_utc(row["clock_observed_at"])
                raw_digest = digest("live_tennis_raw_payload", row["raw_payload"])
                payload = {
                    "match_id": row["match_id"], "received_at": received_at,
                    "clock_observed_at": clock_observed_at,
                    "raw_digest": raw_digest,
                }
                if (
                    row["match_id"] != match.match_id
                    or received_at > clock_observed_at
                    or row["raw_digest"] != raw_digest
                    or row != {
                        "record_id": record_id("raw_terminal_payload", payload),
                        **to_primitive(payload), "raw_payload": row["raw_payload"],
                    }
                ):
                    raise RuntimeError("stored_terminal_invalid")
            except (KeyError, TypeError, ValueError) as error:
                if isinstance(error, RuntimeError) and str(error) == "stored_terminal_invalid":
                    raise
                raise RuntimeError("stored_terminal_invalid") from error
            key = (match.match_id, row["received_at"], raw_digest)
            if key in source_keys:
                continue
            try:
                derive_terminal_evidence(
                    match, row["raw_payload"], received_at=received_at,
                )
            except ValueError:
                continue
            raise RuntimeError("terminal_reconciliation_incomplete")
        completed = {row["intent_id"] for row in self.store.records("derived_reconciliation_completions")}
        if any(row.get("match_id") == match.match_id and row["record_id"] not in completed for row in self.store.records("derived_reconciliation_intents")):
            raise RuntimeError("reconciliation_incomplete")
        decision_completed = {row["intent_id"] for row in self.store.records("derived_decision_completions")}
        decision_intents = tuple(
            row for row in self.store.records("derived_decision_intents")
            if row.get("match_id") == match.match_id
        )
        if any(row["record_id"] not in decision_completed for row in decision_intents):
            raise RuntimeError("decision_incomplete")
        execution_intents = tuple(
            row for row in self.store.records("derived_execution_intents")
            if row.get("match_id") == match.match_id
        )
        execution_completed = {
            row["intent_id"] for row in self.store.records("derived_execution_completions")
        }
        if any(row["record_id"] not in execution_completed for row in execution_intents):
            raise RuntimeError("execution_incomplete")
        bound_decisions = tuple(row.get("decision_intent_id") for row in execution_intents)
        expected_decisions = tuple(row["record_id"] for row in decision_intents)
        if len(bound_decisions) != len(set(bound_decisions)) or set(bound_decisions) != set(expected_decisions):
            raise RuntimeError("execution_incomplete")
        if len(manifests) != 1:
            raise RuntimeError("manifest_history_invalid")
        item = manifests[0]
        pins = tuple((pair[0], pair[1]) for pair in item["artifact_digests"])
        expected = (("adaptive", self._adaptive_artifact.artifact_digest), ("prematch", self._prematch_artifact.artifact_digest), ("trade_value", self._trade_value_artifact.artifact_digest))
        if item["binding_digest"] != digest("binding_record", self._binding) or pins != expected:
            raise RuntimeError("active_match_manifest_change")
        if item["prematch_probability"] != str(prematch_probability):
            raise RuntimeError("active_match_prematch_change")
        binding_digest = digest("binding_record", self._binding)
        expected_config_payload = self._runtime_config_payload(binding_digest)
        expected_config = {
            "record_id": record_id("runtime_config", expected_config_payload),
            **to_primitive(expected_config_payload),
        }
        stored_configs = tuple(self.store.records("derived_runtime_configs"))
        if len(stored_configs) != 1 or stored_configs[0] != expected_config:
            raise RuntimeError("active_match_runtime_config_change")
        manifest = MatchManifest(
            record_id=item["record_id"], match_id=item["match_id"],
            started_at=self._parse_utc(item["started_at"]), collector_started_at=self._parse_utc(item["collector_started_at"]), binding_digest=item["binding_digest"], prematch_probability=Decimal(item["prematch_probability"]), artifact_digests=pins, surface=item["surface"],
        )
        score_gap_times = self._read_score_gaps(match)
        terminalized = bool(terminal_rows)
        restored_session: AdaptiveSession | None = None
        restored_last: tuple[LiveTennisScore, ProviderObservation] | None = None
        snapshots = tuple(
            self._read_snapshot(row)
            for row in self.store.records("raw_score_observations")
        )
        if snapshots:
            session = AdaptiveSession(self._adaptive_artifact, prematch_probability=prematch_probability, started_at=manifest.started_at)
            expected_decisions: set[str] = set()
            expected_transitions: list[dict[str, Any]] = []
            for (previous, prior_observation), (current, current_observation) in zip(snapshots, snapshots[1:], strict=False):
                if current == previous:
                    continue
                classification = classify_transition(previous, current)
                forced_gap = any(
                    previous.received_at < gap_at < current.received_at
                    for gap_at in score_gap_times
                )
                transition = self._transition(
                    prior_observation, current_observation, current.received_at,
                    TransitionKind.GAP if forced_gap else classification.kind,
                )
                primitive = to_primitive(transition)
                assert isinstance(primitive, dict)
                expected_transitions.append(primitive)
                if classification.actionable and not forced_gap:
                    expected_decisions.add(transition.record_id)
                    session.predict(previous, current)
                else:
                    session.rebase(current)
            stored_transitions = tuple(
                row for row in self.store.records("derived_transitions")
                if row.get("match_id") == match.match_id
            )
            if tuple(expected_transitions) != stored_transitions:
                raise RuntimeError("transition_history_invalid")
            stored_decision_transitions = tuple(row["transition_id"] for row in decision_intents)
            if len(stored_decision_transitions) != len(set(stored_decision_transitions)) or set(stored_decision_transitions) != expected_decisions:
                raise RuntimeError("actionable_transition_incomplete")
            restored_session = session
            restored_last = snapshots[-1]
        try:
            from .replay import ReplayVerifier

            ReplayVerifier(self.store.root).verify()
        except ValueError as error:
            raise RuntimeError("stored_evidence_invalid") from error
        self._manifest = manifest
        self._prematch_probability = prematch_probability
        if restored_session is not None and restored_last is not None:
            self._sessions[match.match_id] = restored_session
            self._last[match.match_id] = restored_last
        self._score_gap_since_last = bool(
            score_gap_times
            and (
                restored_last is None
                or score_gap_times[-1] > restored_last[0].received_at
            )
        )
        self._restore_opportunities()
        self._restore_last_decision_books()
        self._terminalized = terminalized
        return manifest

    def _read_score_gaps(self, match: LiveTennisMatch) -> tuple[datetime, ...]:
        times: list[datetime] = []
        for row in self.store.records("raw_score_gaps"):
            try:
                received_at = self._parse_utc(row["received_at"])
                clock_observed_at = self._parse_utc(row["clock_observed_at"])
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
                    or row["match_id"] != match.match_id
                    or row["reason"] not in SCORE_GAP_REASONS
                    or received_at > clock_observed_at
                    or (times and received_at <= times[-1])
                ):
                    raise RuntimeError("stored_score_gap_invalid")
            except (KeyError, TypeError, ValueError) as error:
                if isinstance(error, RuntimeError):
                    raise
                raise RuntimeError("stored_score_gap_invalid") from error
            times.append(received_at)
        return tuple(times)

    def _restore_last_decision_books(self) -> None:
        contexts = tuple(self.store.records("derived_decision_contexts"))
        if not contexts:
            self._last_decision_books = ()
            return
        books_by_id = {
            row["record_id"]: self._read_market_book(row)
            for row in self.store.records("raw_market_books")
        }
        try:
            selected = tuple(books_by_id[value] for value in contexts[-1]["decision_book_ids"])
        except (KeyError, TypeError) as error:
            raise RuntimeError("stored_decision_context_invalid") from error
        self._last_decision_books = self._ordered_book_pair(selected, "stored_decision")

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

    def _read_market_book(self, row: dict[str, Any]) -> MarketBook:
        try:
            return MarketBook(
                row["record_id"], row["market_ticker"], self._parse_utc(row["captured_at"]),
                tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["bids"]),
                tuple(BookLevel(Decimal(level["price"]), Decimal(level["quantity"])) for level in row["asks"]),
                row["raw_digest"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("stored_market_book_invalid") from error

    def _validate_stored_terminal(
        self, source: dict[str, Any], terminal_row: dict[str, Any],
    ) -> None:
        try:
            match_row = source["match"]
            stored_match = LiveTennisMatch(
                match_row["match_id"], match_row["tour"],
                match_row["player_a_id"], match_row["player_a_name"],
                match_row["player_b_id"], match_row["player_b_name"],
                match_row["best_of"], match_row["status"], match_row["surface"],
                self._parse_utc(match_row["scheduled_at"]),
            )
            validate_binding(self._binding, stored_match)
            derivation = derive_terminal_evidence(
                stored_match, source["raw_payload"],
                received_at=self._parse_utc(source["evidence"]["received_at"]),
            )
            expected_source = to_primitive({
                "record_id": derivation.evidence.record_id,
                "match": stored_match,
                "evidence": derivation.evidence,
                "raw_payload": source["raw_payload"],
            })
            if (
                source != expected_source
                or terminal_row != to_primitive(derivation.terminal)
            ):
                raise RuntimeError("stored_terminal_invalid")
        except (KeyError, TypeError, ValueError) as error:
            if isinstance(error, RuntimeError) and str(error) == "stored_terminal_invalid":
                raise
            raise RuntimeError("stored_terminal_invalid") from error

    def _read_snapshot(self, row: dict[str, Any]) -> tuple[LiveTennisScore, ProviderObservation]:
        try:
            if set(row) != {
                "record_id", "match", "observation", "clock_observed_at",
                "raw_payload",
            }:
                raise RuntimeError("stored_observation_invalid")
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
            clock_observed_at = self._parse_utc(row["clock_observed_at"])
            raw_digest = digest("live_tennis_raw_payload", row["raw_payload"])
            identity = to_primitive({
                "match_id": match.match_id, "observed_at": observation.observed_at,
                "received_at": observation.received_at, "score": score,
                "raw_digest": raw_digest,
            })
            expected_id = record_id("provider_observation", identity)
            if (
                observation.match_id != match.match_id
                or observation.raw_digest != raw_digest
                or observation.record_id != expected_id
                or row["record_id"] != expected_id
                or stored_observation != to_primitive(observation)
                or observation.received_at > clock_observed_at
            ):
                raise RuntimeError("stored_observation_invalid")
            validate_binding(self._binding, match)
        except (KeyError, TypeError, ValueError) as error:
            if isinstance(error, RuntimeError) and str(error) == "stored_observation_invalid":
                raise
            raise RuntimeError("stored_observation_invalid") from error
        return LiveTennisScore(match, score, observation.observed_at, observation.received_at), observation

    @staticmethod
    def _transition(previous: ProviderObservation, current: ProviderObservation, occurred_at: datetime, kind: TransitionKind) -> Transition:
        payload = {"match_id": current.match_id, "previous_observation_digest": previous.raw_digest, "current_observation_digest": current.raw_digest, "occurred_at": occurred_at, "kind": kind}
        return Transition(record_id=record_id("score_transition", payload), match_id=current.match_id, previous_observation_digest=previous.raw_digest, current_observation_digest=current.raw_digest, occurred_at=occurred_at, kind=kind)
