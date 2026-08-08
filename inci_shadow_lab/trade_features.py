"""Causal decision-time features and frozen paper trade predictions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from fees import fee_usd

from .adaptive import ADAPTIVE_FEATURE_ORDER, AdaptivePrediction
from .canonical import digest, record_id
from .contracts import Action, ActionKind, Binding, MarketBook, Transition
from .paper_broker import PaperDecision
from .training import (
    HORIZONS,
    TRADE_FEATURE_ORDER,
    TradePrediction,
    TradePredictorInput,
    TradeValueArtifact,
    predict_trade,
)


_ZERO = Decimal("0")
_ONE = Decimal("1")
_HALF = Decimal("0.5")
_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)


class TradeFeatureError(ValueError):
    """Decision evidence cannot safely become a predictor input."""


@dataclass(frozen=True, slots=True)
class TradePredictionEvidence:
    record_id: str
    predictor_id: str
    action_kind: ActionKind
    horizon_seconds: int
    artifact_digest: str
    prediction: TradePrediction

    def __post_init__(self) -> None:
        if (
            type(self.record_id) is not str or not self.record_id
            or type(self.predictor_id) is not str or not self.predictor_id
            or not isinstance(self.action_kind, ActionKind)
            or type(self.horizon_seconds) is not int or self.horizon_seconds not in HORIZONS
            or type(self.artifact_digest) is not str or len(self.artifact_digest) != 64
            or type(self.prediction) is not TradePrediction
        ):
            raise TradeFeatureError("trade_prediction_evidence_invalid")
        payload = {
            "predictor_id": self.predictor_id,
            "action_kind": self.action_kind,
            "horizon_seconds": self.horizon_seconds,
            "artifact_digest": self.artifact_digest,
            "prediction": self.prediction,
        }
        if self.record_id != record_id("trade_prediction_evidence", payload):
            raise TradeFeatureError("trade_prediction_evidence_id_invalid")


def _pair(binding: Binding, books: tuple[MarketBook, ...], name: str, *, allow_empty: bool = False) -> tuple[MarketBook, ...]:
    if allow_empty and books == ():
        return ()
    if type(books) is not tuple or len(books) != 2 or any(type(book) is not MarketBook for book in books):
        raise TradeFeatureError(f"{name}_books_invalid")
    by_ticker = {book.market_ticker: book for book in books}
    if len(by_ticker) != 2 or set(by_ticker) != {binding.player_a_ticker, binding.player_b_ticker}:
        raise TradeFeatureError(f"{name}_books_invalid")
    return by_ticker[binding.player_a_ticker], by_ticker[binding.player_b_ticker]


def _book_values(book: MarketBook) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    with localcontext(_CONTEXT):
        bid = book.bids[0].price if book.bids else _ZERO
        ask = book.asks[0].price if book.asks else _ONE
        if ask < bid:
            raise TradeFeatureError("decision_book_crossed")
        bid_depth = sum((level.quantity for level in book.bids), _ZERO)
        ask_depth = sum((level.quantity for level in book.asks), _ZERO)
        total = bid_depth + ask_depth
        imbalance = _ZERO if total == _ZERO else +(bid_depth - ask_depth) / total
        midpoint = +(bid + ask) * _HALF
        return ask, +(ask - bid), ask_depth, +imbalance, +midpoint


def _features(
    *,
    fair_probability: Decimal,
    book: MarketBook,
    prior: MarketBook | None,
    decision_at,
    transition_at,
    quantity: Decimal,
    latency: timedelta,
    conservation: Decimal,
) -> tuple[Decimal, ...]:
    ask, spread, ask_depth, imbalance, midpoint = _book_values(book)
    prior_midpoint = midpoint if prior is None else _book_values(prior)[4]
    with localcontext(_CONTEXT):
        values = {
            "fair_value_edge": +(fair_probability - ask),
            "spread": spread,
            "ask_price": ask,
            "visible_depth": ask_depth,
            "imbalance": imbalance,
            "recent_book_move": +(midpoint - prior_midpoint),
            "transition_age_seconds": Decimal(str((decision_at - transition_at).total_seconds())),
            "capture_staleness_seconds": Decimal(str((decision_at - book.captured_at).total_seconds())),
            "simulated_quantity": quantity,
            "latency_seconds": Decimal(str(latency.total_seconds())),
            "fee": fee_usd(ask * Decimal("100"), quantity, side="BUY"),
            "conservation_context_x_point_outcome_for_action": conservation,
        }
        return tuple(values[name] for name in TRADE_FEATURE_ORDER)


def build_trade_predictors(
    *,
    binding: Binding,
    transition: Transition,
    adaptive_prediction: AdaptivePrediction,
    decision: PaperDecision,
    decision_books: tuple[MarketBook, ...],
    prior_decision_books: tuple[MarketBook, ...],
    artifact_digests: tuple[tuple[str, str], ...],
    latency: timedelta,
) -> tuple[TradePredictorInput, TradePredictorInput, TradePredictorInput]:
    """Build A, B, and WAIT inputs exclusively from decision-time evidence."""
    if type(binding) is not Binding or type(transition) is not Transition or type(adaptive_prediction) is not AdaptivePrediction or type(decision) is not PaperDecision:
        raise TradeFeatureError("trade_feature_input_invalid")
    if not isinstance(latency, timedelta) or latency < timedelta(0):
        raise TradeFeatureError("trade_latency_invalid")
    current = _pair(binding, decision_books, "decision")
    prior = _pair(binding, prior_decision_books, "prior", allow_empty=True)
    if (
        transition.match_id != binding.match_id
        or adaptive_prediction.match_id != binding.match_id
        or adaptive_prediction.artifact_digest != dict(artifact_digests).get("adaptive")
        or adaptive_prediction.prediction_id == ""
        or decision.match_id != binding.match_id
        or decision.transition_digest != digest("derived_transition", transition)
        or decision.binding_digest != binding.reviewed_digest
        or len(decision.actions) != 3
    ):
        raise TradeFeatureError("trade_feature_identity_invalid")
    decided_at = max(book.captured_at for book in current)
    if decided_at < transition.occurred_at or decision.decided_at != decided_at or any(action.decided_at != decided_at for action in decision.actions):
        raise TradeFeatureError("trade_feature_clock_invalid")
    if prior and any(
        prior_book.captured_at >= current_book.captured_at
        for prior_book, current_book in zip(prior, current, strict=True)
    ):
        raise TradeFeatureError("prior_decision_book_not_prior")
    by_action = {action.action: action for action in decision.actions}
    if set(by_action) != {ActionKind.BUY_A, ActionKind.BUY_B, ActionKind.WAIT}:
        raise TradeFeatureError("trade_feature_actions_invalid")
    feature_map = dict(adaptive_prediction.features)
    if set(feature_map) != set(ADAPTIVE_FEATURE_ORDER) or len(adaptive_prediction.features) != len(ADAPTIVE_FEATURE_ORDER):
        raise TradeFeatureError("adaptive_prediction_features_invalid")
    conservation_a = feature_map["conservation_context_x_point_outcome_a"]
    if conservation_a not in {-_ONE, _ZERO, _ONE}:
        raise TradeFeatureError("conservation_feature_invalid")
    prior_by_ticker = {book.market_ticker: book for book in prior}
    current_by_ticker = {book.market_ticker: book for book in current}
    with localcontext(_CONTEXT):
        fair_a = +adaptive_prediction.probability_a
        fair_b = +(_ONE - adaptive_prediction.probability_a)
        conservation_b = +(-conservation_a)
    specs = (
        (ActionKind.BUY_A, fair_a, binding.player_a_ticker, conservation_a),
        (ActionKind.BUY_B, fair_b, binding.player_b_ticker, conservation_b),
        (ActionKind.WAIT, fair_a, binding.player_a_ticker, _ZERO),
    )
    outputs: list[TradePredictorInput] = []
    for kind, fair_probability, ticker, conservation in specs:
        action: Action = by_action[kind]
        features = _features(
            fair_probability=fair_probability,
            book=current_by_ticker[ticker],
            prior=prior_by_ticker.get(ticker),
            decision_at=decided_at,
            transition_at=transition.occurred_at,
            quantity=action.requested_quantity,
            latency=latency,
            conservation=conservation,
        )
        payload = {
            "opportunity_id": decision.opportunity_id,
            "action_id": action.record_id,
            "match_id": binding.match_id,
            "decision_at": decided_at,
            "tour": binding.tour,
            "surface": binding.surface,
            "artifact_digests": artifact_digests,
            "action_kind": kind,
            "features": features,
        }
        outputs.append(TradePredictorInput(
            predictor_id=record_id("trade_predictor_input", payload),
            **payload,
        ))
    return outputs[0], outputs[1], outputs[2]


def predict_trade_horizons(
    artifact: TradeValueArtifact,
    predictors: tuple[TradePredictorInput, ...],
) -> tuple[TradePredictionEvidence, ...]:
    if type(artifact) is not TradeValueArtifact or type(predictors) is not tuple or len(predictors) != 3:
        raise TradeFeatureError("trade_prediction_inputs_invalid")
    if {item.action_kind for item in predictors} != {ActionKind.BUY_A, ActionKind.BUY_B, ActionKind.WAIT}:
        raise TradeFeatureError("trade_prediction_actions_invalid")
    evidence: list[TradePredictionEvidence] = []
    for predictor in predictors:
        if dict(predictor.artifact_digests).get("trade_value") != artifact.artifact_digest:
            raise TradeFeatureError("trade_prediction_artifact_pin_mismatch")
        for horizon in HORIZONS:
            prediction = predict_trade(artifact, predictor, horizon)
            payload = {
                "predictor_id": predictor.predictor_id,
                "action_kind": predictor.action_kind,
                "horizon_seconds": horizon,
                "artifact_digest": artifact.artifact_digest,
                "prediction": prediction,
            }
            evidence.append(TradePredictionEvidence(
                record_id=record_id("trade_prediction_evidence", payload),
                predictor_id=predictor.predictor_id,
                action_kind=predictor.action_kind,
                horizon_seconds=horizon,
                artifact_digest=artifact.artifact_digest,
                prediction=prediction,
            ))
    return tuple(evidence)
