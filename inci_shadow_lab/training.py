"""Chronological, match-held-out model training for the paper-only lab."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import fcntl
import os
from pathlib import Path
import re
import tempfile

from .adaptive import (
    ADAPTIVE_FEATURE_ORDER,
    ARTIFACT_DEPENDENT_FEATURES,
    POINT_ARTIFACT_DEPENDENT_FEATURES,
    POINT_FEATURE_ORDER,
    AdaptiveArtifact,
    AdaptiveTrainingRow,
)
from .canonical import canonical_json_bytes, digest
from .contracts import ActionKind, FillOutcome, LabelStatus, PlayerSide, Terminal, TerminalStatus
from .math_model import linear_score, sigmoid


class TrainingError(ValueError):
    """Raised when training would be noncausal, underpowered, or non-atomic."""


TRADE_FEATURE_ORDER = (
    "fair_value_edge",
    "spread",
    "ask_price",
    "visible_depth",
    "imbalance",
    "recent_book_move",
    "transition_age_seconds",
    "capture_staleness_seconds",
    "simulated_quantity",
    "latency_seconds",
    "fee",
    "conservation_context_x_point_outcome_for_action",
)
TRADE_ARTIFACT_VERSION = "trade-value-artifact-v2"
MODEL_ARTIFACT_VERSION = "shadow-model-artifacts-v2"
NO_EDGE_CLAIM = "NO_EDGE_CLAIM"
HORIZONS = (30, 60, 300)
ADAPTIVE_HEADS = ("adaptive_match", "adaptive_point")
TRADE_HEADS = tuple(
    f"trade_{horizon}_{head}"
    for horizon in HORIZONS
    for head in ("profit", "pnl", "no_fill", "censor")
)
ALL_HEADS = tuple(sorted(ADAPTIVE_HEADS + TRADE_HEADS))
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_EPSILON = Decimal("1e-24")
_PRECISION = 50
_ARTIFACT_PRECISION = 36
_TRADE_ARTIFACT_DEPENDENT_FEATURES = ("fair_value_edge",)


def _utc(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise TrainingError(f"{name}_must_be_utc")
    return value.astimezone(timezone.utc)


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise TrainingError(f"{name}_invalid")
    return value


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise TrainingError(f"{name}_invalid")
    return value


def _digest(value: object, name: str) -> str:
    if type(value) is not str or _DIGEST.fullmatch(value) is None:
        raise TrainingError(f"{name}_invalid")
    return value


def _artifact_decimal(value: Decimal) -> Decimal:
    if abs(value) < Decimal("1e-30"):
        return _ZERO
    with localcontext() as context:
        context.prec = _ARTIFACT_PRECISION
        context.rounding = ROUND_HALF_EVEN
        return +value


def _pins(value: object) -> tuple[tuple[str, str], ...]:
    if type(value) is not tuple or not value:
        raise TrainingError("artifact_digests_invalid")
    names: set[str] = set()
    for pair in value:
        if type(pair) is not tuple or len(pair) != 2:
            raise TrainingError("artifact_digests_invalid")
        name, artifact_digest = pair
        _text(name, "artifact_name")
        _digest(artifact_digest, "artifact_digest")
        if name in names:
            raise TrainingError("artifact_digests_duplicate")
        names.add(name)
    if tuple(sorted(value)) != value or names != {"adaptive", "prematch", "trade_value"}:
        raise TrainingError("artifact_digests_invalid")
    return value


def _validate_trade_features(features: object) -> tuple[Decimal, ...]:
    if type(features) is not tuple or len(features) != len(TRADE_FEATURE_ORDER):
        raise TrainingError("trade_features_invalid")
    for index, value in enumerate(features):
        _decimal(value, f"trade_feature_{index}")
    by_name = dict(zip(TRADE_FEATURE_ORDER, features, strict=True))
    if (
        abs(by_name["fair_value_edge"]) > _ONE
        or by_name["spread"] < _ZERO
        or by_name["spread"] > _ONE
        or by_name["ask_price"] <= _ZERO
        or by_name["ask_price"] > _ONE
        or by_name["visible_depth"] < _ZERO
        or abs(by_name["imbalance"]) > _ONE
        or abs(by_name["recent_book_move"]) > _ONE
        or by_name["transition_age_seconds"] < _ZERO
        or by_name["capture_staleness_seconds"] < _ZERO
        or by_name["simulated_quantity"] < _ZERO
        or by_name["latency_seconds"] < _ZERO
        or by_name["fee"] < _ZERO
        or by_name["conservation_context_x_point_outcome_for_action"] not in {-_ONE, _ZERO, _ONE}
    ):
        raise TrainingError("trade_feature_domain_invalid")
    return features


@dataclass(frozen=True, slots=True)
class TradePredictorInput:
    predictor_id: str
    opportunity_id: str
    action_id: str
    match_id: str
    decision_at: datetime
    tour: str
    surface: str
    artifact_digests: tuple[tuple[str, str], ...]
    action_kind: ActionKind
    features: tuple[Decimal, ...]

    def __post_init__(self) -> None:
        _text(self.predictor_id, "predictor_id")
        _text(self.opportunity_id, "opportunity_id")
        _text(self.action_id, "action_id")
        _text(self.match_id, "match_id")
        object.__setattr__(self, "decision_at", _utc(self.decision_at, "decision_at"))
        if self.tour not in {"ATP", "WTA"} or self.surface not in {"CLAY", "GRASS", "HARD"}:
            raise TrainingError("trade_scope_invalid")
        _pins(self.artifact_digests)
        if not isinstance(self.action_kind, ActionKind):
            raise TrainingError("trade_action_kind_invalid")
        _validate_trade_features(self.features)

    @property
    def conservation_feature(self) -> Decimal:
        return self.features[TRADE_FEATURE_ORDER.index("conservation_context_x_point_outcome_for_action")]


@dataclass(frozen=True, slots=True)
class TradeHorizonTarget:
    row_id: str
    predictor_id: str
    horizon_seconds: int
    target_at: datetime
    fill_outcome: FillOutcome
    label_status: LabelStatus
    net_pnl: Decimal | None

    def __post_init__(self) -> None:
        _text(self.row_id, "row_id")
        _text(self.predictor_id, "predictor_id")
        if type(self.horizon_seconds) is not int or self.horizon_seconds not in HORIZONS:
            raise TrainingError("horizon_invalid")
        object.__setattr__(self, "target_at", _utc(self.target_at, "target_at"))
        if not isinstance(self.fill_outcome, FillOutcome) or not isinstance(self.label_status, LabelStatus):
            raise TrainingError("trade_outcome_invalid")
        if self.label_status not in {LabelStatus.AVAILABLE, LabelStatus.PARTIAL, LabelStatus.CENSORED, LabelStatus.NO_FILL}:
            raise TrainingError("horizon_label_status_invalid")
        no_fill = self.fill_outcome in {
            FillOutcome.NO_LATER_BOOK,
            FillOutcome.BOOK_OUTSIDE_WINDOW,
            FillOutcome.EMPTY_DEPTH,
        }
        # Execution outcome is longitudinal; a fill may occur after an earlier
        # decision-relative horizon and is therefore NO_FILL only at that target.
        if no_fill and self.label_status is not LabelStatus.NO_FILL:
            raise TrainingError("no_fill_target_mismatch")
        if self.label_status is LabelStatus.AVAILABLE:
            if self.net_pnl is None:
                raise TrainingError("pnl_target_missing")
            _decimal(self.net_pnl, "net_pnl")
        elif self.net_pnl is not None:
            raise TrainingError("unavailable_pnl_must_be_missing")


@dataclass(frozen=True, slots=True)
class TradeTrainingRow:
    predictor: TradePredictorInput
    target: TradeHorizonTarget

    def __post_init__(self) -> None:
        if type(self.predictor) is not TradePredictorInput or type(self.target) is not TradeHorizonTarget:
            raise TrainingError("trade_training_row_invalid")
        self.predictor.__post_init__()
        self.target.__post_init__()
        if self.predictor.action_kind is ActionKind.WAIT:
            raise TrainingError("wait_has_no_buy_target")
        if self.target.predictor_id != self.predictor.predictor_id:
            raise TrainingError("trade_target_predictor_mismatch")
        if self.target.target_at != self.predictor.decision_at + timedelta(seconds=self.target.horizon_seconds):
            raise TrainingError("trade_target_clock_invalid")

    @property
    def row_id(self) -> str:
        return self.target.row_id

    @property
    def match_id(self) -> str:
        return self.predictor.match_id

    @property
    def action_id(self) -> str:
        return self.predictor.action_id

    @property
    def decision_at(self) -> datetime:
        return self.predictor.decision_at

    @property
    def target_at(self) -> datetime:
        return self.target.target_at

    @property
    def tour(self) -> str:
        return self.predictor.tour

    @property
    def surface(self) -> str:
        return self.predictor.surface

    @property
    def horizon_seconds(self) -> int:
        return self.target.horizon_seconds

    @property
    def artifact_digests(self) -> tuple[tuple[str, str], ...]:
        return self.predictor.artifact_digests

    @property
    def action_kind(self) -> ActionKind:
        return self.predictor.action_kind

    @property
    def features(self) -> tuple[Decimal, ...]:
        return self.predictor.features

    @property
    def fill_outcome(self) -> FillOutcome:
        return self.target.fill_outcome

    @property
    def label_status(self) -> LabelStatus:
        return self.target.label_status

    @property
    def net_pnl(self) -> Decimal | None:
        return self.target.net_pnl

    @property
    def conservation_feature(self) -> Decimal:
        return self.predictor.conservation_feature


@dataclass(frozen=True, slots=True)
class CompletedMatchInput:
    match_id: str
    started_at: datetime
    tour: str
    surface: str
    artifact_digests: tuple[tuple[str, str], ...]
    terminal: Terminal
    terminal_received_at: datetime
    training_available_at: datetime
    adaptive_rows: tuple[AdaptiveTrainingRow, ...]
    trade_rows: tuple[TradeTrainingRow, ...]


@dataclass(frozen=True, slots=True)
class TrainingDataset:
    matches: tuple[CompletedMatchInput, ...]
    active_match_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TrainingConfig:
    min_train_matches: int = 30
    validation_matches: int = 10
    test_matches: int = 10
    l2_candidates: tuple[Decimal, ...] = (Decimal("0.01"), Decimal("0.05"), Decimal("0.2"))
    iterations: int = 200

    def __post_init__(self) -> None:
        for name in ("min_train_matches", "validation_matches", "test_matches", "iterations"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise TrainingError(f"{name}_invalid")
        if type(self.l2_candidates) is not tuple or not self.l2_candidates:
            raise TrainingError("l2_candidates_invalid")
        previous: Decimal | None = None
        for candidate in self.l2_candidates:
            _decimal(candidate, "l2_candidate")
            if candidate < 0 or (previous is not None and candidate <= previous):
                raise TrainingError("l2_candidates_invalid")
            previous = candidate


@dataclass(frozen=True, slots=True)
class MatchPartitions:
    train_match_ids: tuple[str, ...]
    validation_match_ids: tuple[str, ...]
    test_match_ids: tuple[str, ...]
    partition_digest: str

    def __post_init__(self) -> None:
        groups = (self.train_match_ids, self.validation_match_ids, self.test_match_ids)
        if any(type(group) is not tuple or not group or len(group) != len(set(group)) for group in groups):
            raise TrainingError("partition_matches_invalid")
        if set(groups[0]) & set(groups[1]) or set(groups[0]) & set(groups[2]) or set(groups[1]) & set(groups[2]):
            raise TrainingError("partition_overlap")
        if any(type(match_id) is not str or not match_id for group in groups for match_id in group):
            raise TrainingError("partition_matches_invalid")
        payload = {"train": groups[0], "validation": groups[1], "test": groups[2]}
        if _DIGEST.fullmatch(self.partition_digest or "") is None or digest("match_partitions", payload) != self.partition_digest:
            raise TrainingError("partition_digest_invalid")


@dataclass(frozen=True, slots=True)
class FeatureNormalization:
    means: tuple[Decimal, ...]
    scales: tuple[Decimal, ...]

    def __post_init__(self) -> None:
        if type(self.means) is not tuple or type(self.scales) is not tuple or len(self.means) != len(TRADE_FEATURE_ORDER) or len(self.scales) != len(TRADE_FEATURE_ORDER):
            raise TrainingError("normalization_schema_invalid")
        for index, value in enumerate(self.means):
            _decimal(value, f"normalization_mean_{index}")
        for index, value in enumerate(self.scales):
            if _decimal(value, f"normalization_scale_{index}") <= 0:
                raise TrainingError("normalization_scale_invalid")


@dataclass(frozen=True, slots=True)
class HeadSelection:
    head_name: str
    objective: str
    chosen_l2: Decimal
    validation_scores: tuple[tuple[Decimal, Decimal], ...]

    def __post_init__(self) -> None:
        if self.head_name not in ALL_HEADS:
            raise TrainingError("selection_head_invalid")
        expected_objective = "equal_match_squared_error" if self.head_name.endswith("_pnl") else "equal_match_binary_log_loss"
        if self.objective != expected_objective:
            raise TrainingError("selection_objective_invalid")
        if type(self.validation_scores) is not tuple or not self.validation_scores:
            raise TrainingError("validation_scores_invalid")
        for item in self.validation_scores:
            if type(item) is not tuple or len(item) != 2:
                raise TrainingError("validation_scores_invalid")
            candidate, score = item
            if _decimal(candidate, "validation_candidate") < 0 or _decimal(score, "validation_score") < 0:
                raise TrainingError("validation_score_invalid")
        candidates = tuple(candidate for candidate, _ in self.validation_scores)
        if len(set(candidates)) != len(candidates) or tuple(sorted(candidates)) != candidates:
            raise TrainingError("validation_scores_invalid")
        if _decimal(self.chosen_l2, "selection_chosen_l2") != min(self.validation_scores, key=lambda item: (item[1], item[0]))[0]:
            raise TrainingError("selection_choice_invalid")


def _validate_selections(
    value: object,
    *,
    expected_heads: tuple[str, ...],
) -> tuple[HeadSelection, ...]:
    if type(value) is not tuple or tuple(item.head_name for item in value if type(item) is HeadSelection) != expected_heads:
        raise TrainingError("head_selections_invalid")
    for item in value:
        if type(item) is not HeadSelection:
            raise TrainingError("head_selections_invalid")
        item.__post_init__()
    return value


@dataclass(frozen=True, slots=True)
class LinearHead:
    coefficients: tuple[Decimal, ...]
    intercept: Decimal

    def __post_init__(self) -> None:
        if type(self.coefficients) is not tuple or len(self.coefficients) != len(TRADE_FEATURE_ORDER):
            raise TrainingError("linear_head_schema_invalid")
        for index, value in enumerate(self.coefficients):
            _decimal(value, f"linear_head_coefficient_{index}")
        _decimal(self.intercept, "linear_head_intercept")


@dataclass(frozen=True, slots=True)
class TradeHorizonModel:
    horizon_seconds: int
    profit_head: LinearHead
    pnl_head: LinearHead
    no_fill_head: LinearHead
    censor_head: LinearHead
    classification_sample_count: int
    classification_match_count: int
    pnl_sample_count: int
    pnl_match_count: int

    def __post_init__(self) -> None:
        if type(self.horizon_seconds) is not int or self.horizon_seconds not in HORIZONS:
            raise TrainingError("horizon_model_invalid")
        for name in ("profit_head", "pnl_head", "no_fill_head", "censor_head"):
            head = getattr(self, name)
            if type(head) is not LinearHead:
                raise TrainingError("horizon_head_invalid")
            head.__post_init__()
        for name in ("classification_sample_count", "classification_match_count", "pnl_sample_count", "pnl_match_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise TrainingError(f"{name}_invalid")
        if (
            self.classification_match_count > self.classification_sample_count
            or self.pnl_match_count > self.pnl_sample_count
            or self.pnl_sample_count > self.classification_sample_count
            or self.pnl_match_count > self.classification_match_count
        ):
            raise TrainingError("horizon_counts_invalid")


@dataclass(frozen=True, slots=True)
class TradeValueArtifact:
    artifact_version: str
    training_kind: str
    claim_status: str
    edge_claim: bool
    cutoff: datetime
    source_digest: str
    feature_order: tuple[str, ...]
    normalization: FeatureNormalization
    horizon_models: tuple[TradeHorizonModel, ...]
    selections: tuple[HeadSelection, ...]
    sample_count: int
    match_count: int
    artifact_digest: str

    def __post_init__(self) -> None:
        if (
            self.artifact_version != TRADE_ARTIFACT_VERSION
            or self.training_kind not in {"bootstrap", "trained"}
            or self.claim_status != NO_EDGE_CLAIM
            or self.edge_claim is not False
        ):
            raise TrainingError("trade_artifact_metadata_invalid")
        object.__setattr__(self, "cutoff", _utc(self.cutoff, "trade_artifact_cutoff"))
        _digest(self.source_digest, "trade_artifact_source_digest")
        if self.feature_order != TRADE_FEATURE_ORDER or type(self.normalization) is not FeatureNormalization:
            raise TrainingError("trade_artifact_schema_invalid")
        self.normalization.__post_init__()
        dependent_indices = tuple(TRADE_FEATURE_ORDER.index(name) for name in _TRADE_ARTIFACT_DEPENDENT_FEATURES)
        if any(
            self.normalization.means[index] != _ZERO or self.normalization.scales[index] != _ONE
            for index in dependent_indices
        ):
            raise TrainingError("artifact_dependent_trade_normalization_nonidentity")
        if type(self.horizon_models) is not tuple or tuple(model.horizon_seconds for model in self.horizon_models) != HORIZONS:
            raise TrainingError("trade_artifact_horizons_invalid")
        for model in self.horizon_models:
            if type(model) is not TradeHorizonModel:
                raise TrainingError("trade_artifact_horizons_invalid")
            model.__post_init__()
            if any(
                head.coefficients[index] != _ZERO
                for head in (model.profit_head, model.pnl_head, model.no_fill_head, model.censor_head)
                for index in dependent_indices
            ):
                raise TrainingError("artifact_dependent_trade_coefficient_nonzero")
        for name in ("sample_count", "match_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise TrainingError(f"trade_artifact_{name}_invalid")
        if self.match_count > self.sample_count:
            raise TrainingError("trade_artifact_counts_invalid")
        if sum(model.classification_sample_count for model in self.horizon_models) != self.sample_count:
            raise TrainingError("trade_artifact_sample_count_invalid")
        if self.sample_count % len(HORIZONS) != 0 or any(
            model.classification_sample_count != self.sample_count // len(HORIZONS)
            or model.classification_match_count != self.match_count
            for model in self.horizon_models
        ):
            raise TrainingError("trade_artifact_horizon_counts_invalid")
        if self.training_kind == "trained":
            _validate_selections(self.selections, expected_heads=tuple(sorted(TRADE_HEADS)))
            if self.sample_count < 1 or self.match_count < 1 or any(
                model.classification_sample_count < 1
                or model.classification_match_count < 1
                or model.pnl_sample_count < 1
                or model.pnl_match_count < 1
                for model in self.horizon_models
            ):
                raise TrainingError("trained_trade_counts_invalid")
        elif self.selections or not _is_neutral_bootstrap_trade(self):
            raise TrainingError("bootstrap_trade_artifact_not_neutral")
        values = _trade_artifact_values(self)
        if _DIGEST.fullmatch(self.artifact_digest or "") is None or digest("trade_value_artifact", values) != self.artifact_digest:
            raise TrainingError("trade_artifact_digest_invalid")

    @classmethod
    def create(
        cls,
        *,
        cutoff: datetime,
        source_digest: str,
        normalization: FeatureNormalization,
        horizon_models: tuple[TradeHorizonModel, ...],
        selections: tuple[HeadSelection, ...],
        sample_count: int,
        match_count: int,
        training_kind: str = "trained",
    ) -> "TradeValueArtifact":
        values = {
            "artifact_version": TRADE_ARTIFACT_VERSION,
            "training_kind": training_kind,
            "claim_status": NO_EDGE_CLAIM,
            "edge_claim": False,
            "cutoff": _utc(cutoff, "cutoff"),
            "source_digest": _digest(source_digest, "source_digest"),
            "feature_order": TRADE_FEATURE_ORDER,
            "normalization": normalization,
            "horizon_models": horizon_models,
            "selections": selections,
            "sample_count": sample_count,
            "match_count": match_count,
        }
        return cls(artifact_digest=digest("trade_value_artifact", values), **values)


@dataclass(frozen=True, slots=True)
class TradePrediction:
    probability_profit: Decimal
    expected_net_pnl: Decimal
    probability_no_fill: Decimal
    probability_censored: Decimal


@dataclass(frozen=True, slots=True)
class ModelArtifacts:
    artifact_version: str
    training_kind: str
    claim_status: str
    edge_claim: bool
    partition_digest: str
    input_digest: str
    selections: tuple[HeadSelection, ...]
    adaptive: AdaptiveArtifact
    trade_value: TradeValueArtifact
    adaptive_sample_count: int
    adaptive_match_count: int
    artifact_digest: str

    def __post_init__(self) -> None:
        if (
            self.artifact_version != MODEL_ARTIFACT_VERSION
            or self.training_kind not in {"bootstrap", "trained"}
            or self.claim_status != NO_EDGE_CLAIM
            or self.edge_claim is not False
        ):
            raise TrainingError("model_artifact_metadata_invalid")
        _digest(self.partition_digest, "partition_digest")
        _digest(self.input_digest, "input_digest")
        if type(self.adaptive) is not AdaptiveArtifact or type(self.trade_value) is not TradeValueArtifact:
            raise TrainingError("nested_artifact_invalid")
        try:
            self.adaptive.__post_init__()
        except ValueError as error:
            raise TrainingError("adaptive_artifact_invalid") from error
        self.trade_value.__post_init__()
        if self.trade_value.source_digest != self.input_digest:
            raise TrainingError("nested_artifact_identity_invalid")
        if self.adaptive.cutoff != self.trade_value.cutoff:
            raise TrainingError("nested_artifact_cutoff_mismatch")
        if type(self.adaptive_sample_count) is not int or self.adaptive_sample_count < 0 or type(self.adaptive_match_count) is not int or self.adaptive_match_count < 0:
            raise TrainingError("adaptive_counts_invalid")
        if self.adaptive_match_count > self.adaptive_sample_count:
            raise TrainingError("adaptive_counts_invalid")
        if self.training_kind == "trained":
            _validate_selections(self.selections, expected_heads=ALL_HEADS)
            if self.trade_value.selections != tuple(item for item in self.selections if item.head_name in TRADE_HEADS):
                raise TrainingError("nested_artifact_selection_mismatch")
            if (
                self.adaptive.training_kind != "trained"
                or self.trade_value.training_kind != "trained"
                or self.input_digest not in self.adaptive.source_digests
                or self.adaptive_sample_count < 1
                or self.adaptive_match_count < 1
                or self.adaptive_match_count != self.trade_value.match_count
            ):
                raise TrainingError("trained_model_artifact_invalid")
        elif (
            self.adaptive.training_kind != "bootstrap"
            or self.trade_value.training_kind != "bootstrap"
            or self.adaptive.source_digests
            or any(value != _ZERO for value in self.adaptive.coefficients)
            or any(value != _ZERO for value in self.adaptive.point_coefficients)
            or self.selections
            or self.adaptive_sample_count != 0
            or self.adaptive_match_count != 0
        ):
            raise TrainingError("bootstrap_model_artifact_invalid")
        values = _model_artifact_values(self)
        if _DIGEST.fullmatch(self.artifact_digest or "") is None or digest("model_artifacts", values) != self.artifact_digest:
            raise TrainingError("model_artifact_digest_invalid")

    @classmethod
    def create(
        cls,
        *,
        partition_digest: str,
        input_digest: str,
        selections: tuple[HeadSelection, ...],
        adaptive: AdaptiveArtifact,
        trade_value: TradeValueArtifact,
        adaptive_sample_count: int,
        adaptive_match_count: int,
        training_kind: str = "trained",
    ) -> "ModelArtifacts":
        values = {
            "artifact_version": MODEL_ARTIFACT_VERSION,
            "training_kind": training_kind,
            "claim_status": NO_EDGE_CLAIM,
            "edge_claim": False,
            "partition_digest": partition_digest,
            "input_digest": input_digest,
            "selections": selections,
            "adaptive": adaptive,
            "trade_value": trade_value,
            "adaptive_sample_count": adaptive_sample_count,
            "adaptive_match_count": adaptive_match_count,
        }
        return cls(artifact_digest=digest("model_artifacts", values), **values)


def _trade_artifact_values(artifact: TradeValueArtifact) -> dict[str, object]:
    return {
        "artifact_version": artifact.artifact_version,
        "training_kind": artifact.training_kind,
        "claim_status": artifact.claim_status,
        "edge_claim": artifact.edge_claim,
        "cutoff": artifact.cutoff,
        "source_digest": artifact.source_digest,
        "feature_order": artifact.feature_order,
        "normalization": artifact.normalization,
        "horizon_models": artifact.horizon_models,
        "selections": artifact.selections,
        "sample_count": artifact.sample_count,
        "match_count": artifact.match_count,
    }


def _bootstrap_trade_source_digest(cutoff: datetime) -> str:
    return digest("trade_value_bootstrap_source", {"cutoff": cutoff})


def _is_zero_head(head: LinearHead) -> bool:
    return head.intercept == _ZERO and all(coefficient == _ZERO for coefficient in head.coefficients)


def _is_neutral_bootstrap_trade(artifact: TradeValueArtifact) -> bool:
    return (
        artifact.source_digest == _bootstrap_trade_source_digest(artifact.cutoff)
        and not artifact.selections
        and artifact.sample_count == 0
        and artifact.match_count == 0
        and all(value == _ZERO for value in artifact.normalization.means)
        and all(value == _ONE for value in artifact.normalization.scales)
        and all(
            model.classification_sample_count == 0
            and model.classification_match_count == 0
            and model.pnl_sample_count == 0
            and model.pnl_match_count == 0
            and all(
                _is_zero_head(head)
                for head in (model.profit_head, model.pnl_head, model.no_fill_head, model.censor_head)
            )
            for model in artifact.horizon_models
        )
    )


def bootstrap_trade_value_artifact(*, cutoff: datetime) -> TradeValueArtifact:
    """Return a deterministic neutral trade artifact for cold-start collection."""
    cutoff_at = _utc(cutoff, "cutoff")
    zero_head = LinearHead(tuple(_ZERO for _ in TRADE_FEATURE_ORDER), _ZERO)
    horizon_models = tuple(
        TradeHorizonModel(
            horizon_seconds=horizon,
            profit_head=zero_head,
            pnl_head=zero_head,
            no_fill_head=zero_head,
            censor_head=zero_head,
            classification_sample_count=0,
            classification_match_count=0,
            pnl_sample_count=0,
            pnl_match_count=0,
        )
        for horizon in HORIZONS
    )
    return TradeValueArtifact.create(
        cutoff=cutoff_at,
        source_digest=_bootstrap_trade_source_digest(cutoff_at),
        normalization=FeatureNormalization(
            means=tuple(_ZERO for _ in TRADE_FEATURE_ORDER),
            scales=tuple(_ONE for _ in TRADE_FEATURE_ORDER),
        ),
        horizon_models=horizon_models,
        selections=(),
        sample_count=0,
        match_count=0,
        training_kind="bootstrap",
    )


def _model_artifact_values(artifacts: ModelArtifacts) -> dict[str, object]:
    return {
        "artifact_version": artifacts.artifact_version,
        "training_kind": artifacts.training_kind,
        "claim_status": artifacts.claim_status,
        "edge_claim": artifacts.edge_claim,
        "partition_digest": artifacts.partition_digest,
        "input_digest": artifacts.input_digest,
        "selections": artifacts.selections,
        "adaptive": artifacts.adaptive,
        "trade_value": artifacts.trade_value,
        "adaptive_sample_count": artifacts.adaptive_sample_count,
        "adaptive_match_count": artifacts.adaptive_match_count,
    }


@dataclass(frozen=True, slots=True)
class TrainingResult:
    partitions: MatchPartitions
    artifacts: ModelArtifacts
    selections: tuple[HeadSelection, ...]

    def __post_init__(self) -> None:
        if type(self.partitions) is not MatchPartitions or type(self.artifacts) is not ModelArtifacts:
            raise TrainingError("training_result_invalid")
        self.partitions.__post_init__()
        self.artifacts.__post_init__()
        if (
            self.artifacts.partition_digest != self.partitions.partition_digest
            or self.selections != self.artifacts.selections
        ):
            raise TrainingError("training_result_selection_invalid")
        _validate_selections(self.selections, expected_heads=ALL_HEADS)


def _validate_dataset(dataset: TrainingDataset) -> tuple[CompletedMatchInput, ...]:
    if type(dataset) is not TrainingDataset or type(dataset.matches) is not tuple or not dataset.matches:
        raise TrainingError("dataset_invalid")
    if type(dataset.active_match_ids) is not tuple or any(type(item) is not str or not item for item in dataset.active_match_ids):
        raise TrainingError("active_match_ids_invalid")
    if dataset.active_match_ids:
        raise TrainingError("active_matches_block_retraining")
    match_ids: set[str] = set()
    row_ids: set[str] = set()
    transition_ids: set[str] = set()
    action_matches: dict[str, str] = {}
    matches: list[CompletedMatchInput] = []
    for item in dataset.matches:
        if type(item) is not CompletedMatchInput:
            raise TrainingError("match_input_invalid")
        _text(item.match_id, "match_id")
        if item.match_id in match_ids:
            raise TrainingError("duplicate_match_id")
        match_ids.add(item.match_id)
        started_at = _utc(item.started_at, "started_at")
        if item.tour not in {"ATP", "WTA"} or item.surface not in {"CLAY", "GRASS", "HARD"}:
            raise TrainingError("match_scope_invalid")
        pins = _pins(item.artifact_digests)
        if type(item.terminal) is not Terminal or item.terminal.match_id != item.match_id:
            raise TrainingError("terminal_invalid")
        try:
            item.terminal.__post_init__()
        except ValueError as error:
            raise TrainingError("terminal_invalid") from error
        if item.terminal.status is not TerminalStatus.COMPLETED or item.terminal.result is None:
            raise TrainingError("completed_terminal_required")
        if item.terminal.ended_at <= started_at:
            raise TrainingError("terminal_time_invalid")
        terminal_received_at = _utc(
            item.terminal_received_at, "terminal_received_at",
        )
        if terminal_received_at < item.terminal.ended_at:
            raise TrainingError("terminal_receipt_time_invalid")
        training_available_at = _utc(
            item.training_available_at, "training_available_at",
        )
        if training_available_at < terminal_received_at:
            raise TrainingError("training_availability_time_invalid")
        if type(item.adaptive_rows) is not tuple or type(item.trade_rows) is not tuple:
            raise TrainingError("match_rows_invalid")
        if not item.adaptive_rows and not item.trade_rows:
            matches.append(item)
            continue
        if not item.adaptive_rows:
            raise TrainingError("adaptive_rows_missing")
        if not item.trade_rows:
            raise TrainingError("trade_rows_missing")
        try:
            adaptive_digest = dict(pins)["adaptive"]
        except KeyError as error:
            raise TrainingError("adaptive_pin_missing") from error
        prematch_probabilities: set[Decimal] = set()
        expected_label = 1 if item.terminal.result is PlayerSide.A else 0
        point_winner_index = ADAPTIVE_FEATURE_ORDER.index("point_winner_a")
        conservation_index = ADAPTIVE_FEATURE_ORDER.index("conservation_context_x_point_outcome_a")
        surprise_index = ADAPTIVE_FEATURE_ORDER.index("surprise_a")
        for row in item.adaptive_rows:
            if type(row) is not AdaptiveTrainingRow or row.match_id != item.match_id or row.artifact_digest != adaptive_digest:
                raise TrainingError("adaptive_provenance_invalid")
            try:
                row.__post_init__()
            except ValueError as error:
                raise TrainingError("adaptive_row_invalid") from error
            if row.transition_id in transition_ids or type(row.features) is not tuple or len(row.features) != len(ADAPTIVE_FEATURE_ORDER):
                raise TrainingError("adaptive_row_invalid")
            transition_ids.add(row.transition_id)
            if row.label != expected_label or not isinstance(row.point_winner, PlayerSide):
                raise TrainingError("adaptive_target_invalid")
            for feature_index, value in enumerate(row.features):
                _decimal(value, f"adaptive_feature_{feature_index}")
            expected_point_feature = _ONE if row.point_winner is PlayerSide.A else -_ONE
            if row.features[point_winner_index] != expected_point_feature:
                raise TrainingError("adaptive_point_winner_feature_mismatch")
            if row.features[conservation_index] not in {-_ONE, _ZERO, _ONE}:
                raise TrainingError("adaptive_conservation_feature_invalid")
            if row.features[conservation_index] not in {_ZERO, expected_point_feature}:
                raise TrainingError("adaptive_conservation_outcome_mismatch")
            if _decimal(row.point_weight, "point_weight") <= 0:
                raise TrainingError("point_weight_invalid")
            probability = _decimal(row.point_probability_a, "point_probability_a")
            if probability <= 0 or probability >= 1:
                raise TrainingError("point_probability_invalid")
            with localcontext() as context:
                context.prec = _PRECISION
                context.rounding = ROUND_HALF_EVEN
                expected_surprise = +(
                    (_ONE if row.point_winner is PlayerSide.A else _ZERO)
                    - probability
                )
            if row.features[surprise_index] != expected_surprise:
                raise TrainingError("adaptive_surprise_feature_mismatch")
            prematch_probability = _decimal(row.prematch_probability, "prematch_probability")
            if prematch_probability <= 0 or prematch_probability >= 1:
                raise TrainingError("prematch_probability_invalid")
            prematch_probabilities.add(prematch_probability)
        if len(prematch_probabilities) != 1:
            raise TrainingError("prematch_probability_changed_within_match")
        seen_action_horizon: set[tuple[str, int]] = set()
        action_horizons: dict[str, set[int]] = defaultdict(set)
        action_times: dict[str, dict[int, datetime]] = defaultdict(dict)
        action_signatures: dict[str, tuple[object, ...]] = {}
        for row in item.trade_rows:
            if type(row) is not TradeTrainingRow or row.match_id != item.match_id or row.artifact_digests != pins:
                raise TrainingError("trade_provenance_invalid")
            try:
                row.__post_init__()
            except ValueError as error:
                raise TrainingError("trade_row_invalid") from error
            if row.row_id in row_ids or (row.action_id, row.horizon_seconds) in seen_action_horizon:
                raise TrainingError("duplicate_trade_row")
            row_ids.add(row.row_id)
            seen_action_horizon.add((row.action_id, row.horizon_seconds))
            prior_match = action_matches.setdefault(row.action_id, item.match_id)
            if prior_match != item.match_id:
                raise TrainingError("action_id_reused_across_matches")
            action_horizons[row.action_id].add(row.horizon_seconds)
            action_times[row.action_id][row.horizon_seconds] = row.target_at
            signature = (
                row.predictor.predictor_id,
                row.predictor.opportunity_id,
                row.action_kind,
                row.decision_at,
                row.tour,
                row.surface,
                row.artifact_digests,
                row.features,
                row.conservation_feature,
            )
            prior_signature = action_signatures.setdefault(row.action_id, signature)
            if prior_signature != signature:
                raise TrainingError("action_features_changed_across_horizons")
            if row.tour != item.tour or row.surface != item.surface:
                raise TrainingError("trade_row_scope_mismatch")
        if any(horizons != set(HORIZONS) for horizons in action_horizons.values()):
            raise TrainingError("per_horizon_rows_required")
        for times in action_times.values():
            action_times_inferred = {times[horizon] - timedelta(seconds=horizon) for horizon in HORIZONS}
            if len(action_times_inferred) != 1:
                raise TrainingError("horizon_observation_order_invalid")
            action_at = next(iter(action_times_inferred))
            if not (started_at <= action_at < terminal_received_at):
                raise TrainingError("trade_action_time_not_causal")
        if item.trade_rows and training_available_at < max(
            row.target_at for row in item.trade_rows
        ):
            raise TrainingError("training_availability_before_target")
        matches.append(item)
    return tuple(sorted(matches, key=lambda match: (match.started_at, match.match_id)))


def partition_matches(dataset: TrainingDataset, config: TrainingConfig) -> MatchPartitions:
    if type(config) is not TrainingConfig:
        raise TrainingError("config_invalid")
    config.__post_init__()
    matches = _validate_dataset(dataset)
    required = config.min_train_matches + config.validation_matches + config.test_matches
    if len(matches) < required:
        raise TrainingError("insufficient_independent_matches")
    train_end = len(matches) - config.validation_matches - config.test_matches
    validation_end = len(matches) - config.test_matches
    train = matches[:train_end]
    validation = matches[train_end:validation_end]
    test = matches[validation_end:]
    if max(item.training_available_at for item in train) >= min(item.started_at for item in validation):
        raise TrainingError("train_validation_time_overlap")
    if max(item.training_available_at for item in validation) >= min(item.started_at for item in test):
        raise TrainingError("validation_test_time_overlap")
    values = {
        "train": tuple(item.match_id for item in train),
        "validation": tuple(item.match_id for item in validation),
        "test": tuple(item.match_id for item in test),
    }
    return MatchPartitions(
        train_match_ids=values["train"],
        validation_match_ids=values["validation"],
        test_match_ids=values["test"],
        partition_digest=digest("match_partitions", values),
    )


def _equal_match_weights(
    rows: Sequence[object],
    *,
    base_weights: Sequence[Decimal] | None = None,
) -> tuple[Decimal, ...]:
    if not rows:
        raise TrainingError("model_samples_invalid")
    raw = tuple(_ONE for _ in rows) if base_weights is None else tuple(base_weights)
    if len(raw) != len(rows) or any(value <= _ZERO for value in raw):
        raise TrainingError("model_weights_invalid")
    totals: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for row, weight in zip(rows, raw, strict=True):
        match_id = getattr(row, "match_id", None)
        if type(match_id) is not str or not match_id:
            raise TrainingError("model_match_identity_invalid")
        totals[match_id] += weight
    return tuple(weight / totals[getattr(row, "match_id")] for row, weight in zip(rows, raw, strict=True))


def _normalization(rows: Sequence[TradeTrainingRow]) -> FeatureNormalization:
    if not rows:
        raise TrainingError("normalization_rows_missing")
    grouped: dict[str, list[TradeTrainingRow]] = defaultdict(list)
    for row in rows:
        grouped[row.match_id].append(row)
    match_ids = tuple(sorted(grouped))
    means = tuple(
        sum(
            (
                sum((row.features[index] for row in grouped[match_id]), _ZERO)
                / Decimal(len(grouped[match_id]))
                for match_id in match_ids
            ),
            _ZERO,
        ) / Decimal(len(match_ids))
        for index in range(len(TRADE_FEATURE_ORDER))
    )
    scales: list[Decimal] = []
    for index, mean in enumerate(means):
        variance = sum(
            (
                sum(((row.features[index] - mean) ** 2 for row in grouped[match_id]), _ZERO)
                / Decimal(len(grouped[match_id]))
                for match_id in match_ids
            ),
            _ZERO,
        ) / Decimal(len(match_ids))
        scale = variance.sqrt()
        scales.append(_ONE if scale == 0 else scale)
    dependent_indices = {TRADE_FEATURE_ORDER.index(name) for name in _TRADE_ARTIFACT_DEPENDENT_FEATURES}
    return FeatureNormalization(
        tuple(_ZERO if index in dependent_indices else _artifact_decimal(value) for index, value in enumerate(means)),
        tuple(_ONE if index in dependent_indices else _artifact_decimal(value) for index, value in enumerate(scales)),
    )


def _normalized(features: tuple[Decimal, ...], normalization: FeatureNormalization) -> tuple[Decimal, ...]:
    return tuple(
        (value - mean) / scale
        for value, mean, scale in zip(features, normalization.means, normalization.scales, strict=True)
    )


def _fit_linear_head(
    features: Sequence[tuple[Decimal, ...]],
    targets: Sequence[Decimal],
    *,
    l2: Decimal,
    iterations: int,
    logistic: bool,
    weights: Sequence[Decimal] | None = None,
) -> LinearHead:
    if not features or len(features) != len(targets):
        raise TrainingError("model_samples_invalid")
    width = len(features[0])
    if width < 1 or any(len(row) != width for row in features):
        raise TrainingError("model_width_invalid")
    sample_weights = tuple(_ONE for _ in features) if weights is None else tuple(weights)
    if len(sample_weights) != len(features) or any(value <= 0 for value in sample_weights):
        raise TrainingError("model_weights_invalid")
    weight_total = sum(sample_weights, _ZERO)
    coefficients = [_ZERO for _ in range(width)]
    intercept = _ZERO
    learning_rate = Decimal("0.04") if logistic else Decimal("0.03")
    for _ in range(iterations):
        coefficient_gradients = [l2 * coefficient for coefficient in coefficients]
        intercept_gradient = _ZERO
        for row, target, sample_weight in zip(features, targets, sample_weights, strict=True):
            score = intercept + linear_score(coefficients, row)
            error = (sigmoid(score) - target) if logistic else (score - target)
            weighted_error = error * sample_weight / weight_total
            intercept_gradient += weighted_error
            for index, value in enumerate(row):
                coefficient_gradients[index] += weighted_error * value
        intercept -= learning_rate * intercept_gradient
        for index in range(width):
            coefficients[index] -= learning_rate * coefficient_gradients[index]
    return LinearHead(
        tuple(_artifact_decimal(value) for value in coefficients),
        _artifact_decimal(intercept),
    )


def _fit_signed_coefficients(
    features: Sequence[tuple[Decimal, ...]],
    labels: Sequence[int],
    *,
    l2: Decimal,
    iterations: int,
    weights: Sequence[Decimal] | None = None,
    offsets: Sequence[Decimal] | None = None,
) -> tuple[Decimal, ...]:
    width = len(features[0])
    scales = tuple(max(_ONE, max(abs(row[index]) for row in features)) for index in range(width))
    normalized = tuple(tuple(value / scale for value, scale in zip(row, scales, strict=True)) for row in features)
    sample_weights = tuple(_ONE for _ in features) if weights is None else tuple(weights)
    fixed_offsets = tuple(_ZERO for _ in features) if offsets is None else tuple(offsets)
    if len(labels) != len(features) or len(sample_weights) != len(features) or len(fixed_offsets) != len(features):
        raise TrainingError("adaptive_model_samples_invalid")
    weight_total = sum(sample_weights, _ZERO)
    coefficients = [_ZERO for _ in range(width)]
    for _ in range(iterations):
        gradients = [l2 * coefficient for coefficient in coefficients]
        for row, label, sample_weight, offset in zip(normalized, labels, sample_weights, fixed_offsets, strict=True):
            error = sigmoid(offset + linear_score(coefficients, row)) - Decimal(label)
            weighted_error = error * sample_weight / weight_total
            for index, value in enumerate(row):
                gradients[index] += weighted_error * value
        for index in range(width):
            coefficients[index] -= Decimal("0.04") * gradients[index]
    # AdaptiveSession applies raw signed features and the frozen prematch offset.
    return tuple(
        _artifact_decimal(coefficient / scale)
        for coefficient, scale in zip(coefficients, scales, strict=True)
    )


def _probability_logit(probability: Decimal) -> Decimal:
    if probability <= 0 or probability >= 1:
        raise TrainingError("probability_logit_invalid")
    return (probability / (_ONE - probability)).ln()


def _adaptive_artifact(
    train: tuple[CompletedMatchInput, ...],
    *,
    cutoff: datetime,
    source_digest: str,
    match_l2: Decimal,
    point_l2: Decimal,
    iterations: int,
) -> AdaptiveArtifact:
    rows = tuple(row for match in train for row in match.adaptive_rows)
    dependent_indices = {ADAPTIVE_FEATURE_ORDER.index(name) for name in ARTIFACT_DEPENDENT_FEATURES}
    match_features = tuple(
        tuple(_ZERO if index in dependent_indices else value for index, value in enumerate(row.features))
        for row in rows
    )
    match_labels = tuple(row.label for row in rows)
    match_weights = _equal_match_weights(rows, base_weights=tuple(row.point_weight for row in rows))
    prematch_offsets = tuple(_probability_logit(row.prematch_probability) for row in rows)
    match_coefficients = _fit_signed_coefficients(
        match_features,
        match_labels,
        l2=match_l2,
        iterations=iterations,
        weights=match_weights,
        offsets=prematch_offsets,
    )
    point_indices = tuple(ADAPTIVE_FEATURE_ORDER.index(name) for name in POINT_FEATURE_ORDER)
    point_dependent_indices = {POINT_FEATURE_ORDER.index(name) for name in POINT_ARTIFACT_DEPENDENT_FEATURES}
    point_features = tuple(
        tuple(
            _ZERO if output_index in point_dependent_indices else row.features[adaptive_index]
            for output_index, adaptive_index in enumerate(point_indices)
        )
        for row in rows
    )
    point_labels = tuple(1 if row.point_winner is PlayerSide.A else 0 for row in rows)
    point_weights = _equal_match_weights(rows)
    point_coefficients = _fit_signed_coefficients(
        point_features,
        point_labels,
        l2=point_l2,
        iterations=iterations,
        weights=point_weights,
    )
    return AdaptiveArtifact.create(
        cutoff=cutoff,
        source_digests=(source_digest,),
        coefficients=match_coefficients,
        point_coefficients=point_coefficients,
    )


def predict_adaptive_match(artifact: AdaptiveArtifact, row: AdaptiveTrainingRow) -> Decimal:
    """Apply a learned adjustment on top of the row's frozen prematch logit."""
    if type(artifact) is not AdaptiveArtifact or type(row) is not AdaptiveTrainingRow:
        raise TrainingError("adaptive_prediction_input_invalid")
    try:
        artifact.__post_init__()
    except ValueError as error:
        raise TrainingError("adaptive_artifact_invalid") from error
    try:
        row.__post_init__()
    except ValueError as error:
        raise TrainingError("adaptive_prediction_row_invalid") from error
    if row.artifact_digest != artifact.artifact_digest:
        raise TrainingError("adaptive_artifact_pin_mismatch")
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        probability = _decimal(row.prematch_probability, "prematch_probability")
        return sigmoid(_probability_logit(probability) + linear_score(artifact.coefficients, row.features))


def _predict_adaptive_candidate(artifact: AdaptiveArtifact, row: AdaptiveTrainingRow) -> Decimal:
    """Score artifact-independent validation state under a not-yet-deployed candidate."""
    dependent_indices = {ADAPTIVE_FEATURE_ORDER.index(name) for name in ARTIFACT_DEPENDENT_FEATURES}
    features = tuple(
        _ZERO if index in dependent_indices else value
        for index, value in enumerate(row.features)
    )
    return sigmoid(
        _probability_logit(row.prematch_probability)
        + linear_score(artifact.coefficients, features)
    )


def _trade_artifact(
    train: tuple[CompletedMatchInput, ...],
    *,
    cutoff: datetime,
    source_digest: str,
    l2_by_head: dict[str, Decimal],
    selections: tuple[HeadSelection, ...],
    iterations: int,
) -> TradeValueArtifact:
    all_rows = tuple(row for match in train for row in match.trade_rows)
    normalization = _normalization(all_rows)
    models: list[TradeHorizonModel] = []
    for horizon in HORIZONS:
        rows = tuple(row for row in all_rows if row.horizon_seconds == horizon)
        pnl_rows = tuple(row for row in rows if row.label_status is LabelStatus.AVAILABLE)
        if not pnl_rows:
            raise TrainingError("available_pnl_rows_required")
        dependent_indices = {TRADE_FEATURE_ORDER.index(name) for name in _TRADE_ARTIFACT_DEPENDENT_FEATURES}
        all_features = tuple(
            tuple(_ZERO if index in dependent_indices else value for index, value in enumerate(_normalized(row.features, normalization)))
            for row in rows
        )
        pnl_features = tuple(
            tuple(_ZERO if index in dependent_indices else value for index, value in enumerate(_normalized(row.features, normalization)))
            for row in pnl_rows
        )
        all_weights = _equal_match_weights(rows)
        pnl_weights = _equal_match_weights(pnl_rows)
        profit_targets = tuple(_ONE if row.net_pnl > 0 else _ZERO for row in pnl_rows)  # type: ignore[operator]
        pnl_targets = tuple(row.net_pnl for row in pnl_rows)  # type: ignore[misc]
        no_fill_targets = tuple(_ONE if row.label_status is LabelStatus.NO_FILL else _ZERO for row in rows)
        censor_targets = tuple(_ONE if row.label_status in {LabelStatus.CENSORED, LabelStatus.PARTIAL} else _ZERO for row in rows)
        models.append(TradeHorizonModel(
            horizon_seconds=horizon,
            profit_head=_fit_linear_head(
                pnl_features, profit_targets,
                l2=l2_by_head[f"trade_{horizon}_profit"], iterations=iterations,
                logistic=True, weights=pnl_weights,
            ),
            pnl_head=_fit_linear_head(
                pnl_features, pnl_targets,
                l2=l2_by_head[f"trade_{horizon}_pnl"], iterations=iterations,
                logistic=False, weights=pnl_weights,
            ),
            no_fill_head=_fit_linear_head(
                all_features, no_fill_targets,
                l2=l2_by_head[f"trade_{horizon}_no_fill"], iterations=iterations,
                logistic=True, weights=all_weights,
            ),
            censor_head=_fit_linear_head(
                all_features, censor_targets,
                l2=l2_by_head[f"trade_{horizon}_censor"], iterations=iterations,
                logistic=True, weights=all_weights,
            ),
            classification_sample_count=len(rows),
            classification_match_count=len({row.match_id for row in rows}),
            pnl_sample_count=len(pnl_rows),
            pnl_match_count=len({row.match_id for row in pnl_rows}),
        ))
    return TradeValueArtifact.create(
        cutoff=cutoff,
        source_digest=source_digest,
        normalization=normalization,
        horizon_models=tuple(models),
        selections=selections,
        sample_count=len(all_rows),
        match_count=len({row.match_id for row in all_rows}),
    )


def _head_probability(head: LinearHead, features: tuple[Decimal, ...]) -> Decimal:
    return sigmoid(head.intercept + linear_score(head.coefficients, features))


def _head_value(head: LinearHead, features: tuple[Decimal, ...]) -> Decimal:
    return head.intercept + linear_score(head.coefficients, features)


def _predict_trade_unchecked(
    artifact: TradeValueArtifact,
    predictor: TradePredictorInput,
    horizon_seconds: int,
) -> TradePrediction:
    try:
        model = next(model for model in artifact.horizon_models if model.horizon_seconds == horizon_seconds)
    except StopIteration as error:
        raise TrainingError("trade_horizon_unsupported") from error
    features = _normalized(predictor.features, artifact.normalization)
    return TradePrediction(
        probability_profit=_head_probability(model.profit_head, features),
        expected_net_pnl=_head_value(model.pnl_head, features),
        probability_no_fill=_head_probability(model.no_fill_head, features),
        probability_censored=_head_probability(model.censor_head, features),
    )


def _predict_trade_candidate(
    artifact: TradeValueArtifact,
    predictor: TradePredictorInput,
    horizon_seconds: int,
) -> TradePrediction:
    """Score only the artifact-independent subspace during model selection."""
    artifact.__post_init__()
    return _predict_trade_unchecked(artifact, predictor, horizon_seconds)


def predict_trade(
    artifact: TradeValueArtifact,
    predictor: TradePredictorInput,
    horizon_seconds: int,
) -> TradePrediction:
    """Predict from causal decision-time inputs; future targets are inaccessible."""
    if type(artifact) is not TradeValueArtifact or type(predictor) is not TradePredictorInput:
        raise TrainingError("trade_prediction_input_invalid")
    artifact.__post_init__()
    predictor.__post_init__()
    if type(horizon_seconds) is not int or horizon_seconds not in HORIZONS:
        raise TrainingError("trade_horizon_unsupported")
    if artifact.cutoff >= predictor.decision_at:
        raise TrainingError("trade_artifact_not_pre_decision")
    if dict(predictor.artifact_digests)["trade_value"] != artifact.artifact_digest:
        raise TrainingError("trade_artifact_pin_mismatch")
    if predictor.action_kind is ActionKind.WAIT:
        return TradePrediction(_ZERO, _ZERO, _ZERO, _ZERO)
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        return _predict_trade_unchecked(artifact, predictor, horizon_seconds)


def _binary_loss(probability: Decimal, label: Decimal) -> Decimal:
    bounded = min(_ONE - _EPSILON, max(_EPSILON, probability))
    return -(label * bounded.ln() + (_ONE - label) * (_ONE - bounded).ln())


def _objective_for(head_name: str) -> str:
    return "equal_match_squared_error" if head_name.endswith("_pnl") else "equal_match_binary_log_loss"


def _single_candidate_selections(l2: Decimal) -> tuple[HeadSelection, ...]:
    return tuple(
        HeadSelection(
            head_name=head_name,
            objective=_objective_for(head_name),
            chosen_l2=l2,
            validation_scores=((l2, _ZERO),),
        )
        for head_name in tuple(sorted(TRADE_HEADS))
    )


def _equal_match_loss(values: tuple[tuple[str, Decimal], ...]) -> Decimal:
    if not values:
        raise TrainingError("validation_targets_missing")
    grouped: dict[str, list[Decimal]] = defaultdict(list)
    for match_id, value in values:
        grouped[match_id].append(value)
    return sum(
        (sum(grouped[match_id], _ZERO) / Decimal(len(grouped[match_id])) for match_id in sorted(grouped)),
        _ZERO,
    ) / Decimal(len(grouped))


def _validation_scores(
    adaptive: AdaptiveArtifact,
    trade: TradeValueArtifact,
    validation: tuple[CompletedMatchInput, ...],
) -> dict[str, Decimal]:
    losses: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    point_indices = tuple(ADAPTIVE_FEATURE_ORDER.index(name) for name in POINT_FEATURE_ORDER)
    for match in validation:
        for row in match.adaptive_rows:
            point_features = tuple(row.features[index] for index in point_indices)
            point_probability = sigmoid(linear_score(adaptive.point_coefficients, point_features))
            match_probability = _predict_adaptive_candidate(adaptive, row)
            losses["adaptive_point"].append((match.match_id, _binary_loss(point_probability, _ONE if row.point_winner is PlayerSide.A else _ZERO)))
            losses["adaptive_match"].append((match.match_id, _binary_loss(match_probability, Decimal(row.label))))
        for row in match.trade_rows:
            prediction = _predict_trade_candidate(trade, row.predictor, row.horizon_seconds)
            prefix = f"trade_{row.horizon_seconds}"
            losses[f"{prefix}_no_fill"].append((match.match_id, _binary_loss(prediction.probability_no_fill, _ONE if row.label_status is LabelStatus.NO_FILL else _ZERO)))
            losses[f"{prefix}_censor"].append((match.match_id, _binary_loss(prediction.probability_censored, _ONE if row.label_status in {LabelStatus.CENSORED, LabelStatus.PARTIAL} else _ZERO)))
            if row.label_status is LabelStatus.AVAILABLE:
                losses[f"{prefix}_profit"].append((match.match_id, _binary_loss(prediction.probability_profit, _ONE if row.net_pnl > 0 else _ZERO)))  # type: ignore[operator]
                losses[f"{prefix}_pnl"].append((match.match_id, (prediction.expected_net_pnl - row.net_pnl) ** 2))  # type: ignore[operator]
    if set(losses) != set(ALL_HEADS):
        raise TrainingError("validation_targets_missing")
    return {head_name: _equal_match_loss(tuple(losses[head_name])) for head_name in ALL_HEADS}


def _train_models_in_context(dataset: TrainingDataset, config: TrainingConfig) -> TrainingResult:
    matches = _validate_dataset(dataset)
    partitions = partition_matches(dataset, config)
    by_id = {match.match_id: match for match in matches}
    train = tuple(by_id[match_id] for match_id in partitions.train_match_ids)
    validation = tuple(by_id[match_id] for match_id in partitions.validation_match_ids)
    sampled_train = tuple(match for match in train if match.adaptive_rows and match.trade_rows)
    sampled_validation = tuple(match for match in validation if match.adaptive_rows and match.trade_rows)
    if len(sampled_train) < config.min_train_matches:
        raise TrainingError("insufficient_sampled_train_matches")
    if not sampled_validation:
        raise TrainingError("validation_targets_missing")
    source_matches = train + validation
    input_digest = digest("training_inputs", source_matches)
    selection_digest = digest("selection_training_inputs", train)
    selection_cutoff = max(match.training_available_at for match in train)
    if selection_cutoff >= min(match.started_at for match in validation):
        raise TrainingError("selection_artifact_not_pre_validation")
    candidate_scores: dict[Decimal, dict[str, Decimal]] = {}
    for candidate in config.l2_candidates:
        adaptive = _adaptive_artifact(
            train,
            cutoff=selection_cutoff,
            source_digest=selection_digest,
            match_l2=candidate,
            point_l2=candidate,
            iterations=config.iterations,
        )
        trade = _trade_artifact(
            train,
            cutoff=selection_cutoff,
            source_digest=selection_digest,
            l2_by_head={head_name: candidate for head_name in TRADE_HEADS},
            selections=_single_candidate_selections(candidate),
            iterations=config.iterations,
        )
        candidate_scores[candidate] = _validation_scores(adaptive, trade, validation)
    selections = tuple(
        HeadSelection(
            head_name=head_name,
            objective=_objective_for(head_name),
            chosen_l2=min(
                ((candidate, candidate_scores[candidate][head_name]) for candidate in config.l2_candidates),
                key=lambda item: (item[1], item[0]),
            )[0],
            validation_scores=tuple(
                (candidate, candidate_scores[candidate][head_name])
                for candidate in config.l2_candidates
            ),
        )
        for head_name in ALL_HEADS
    )
    selected_l2 = {selection.head_name: selection.chosen_l2 for selection in selections}
    cutoff = max(match.training_available_at for match in validation)
    adaptive = _adaptive_artifact(
        source_matches,
        cutoff=cutoff,
        source_digest=input_digest,
        match_l2=selected_l2["adaptive_match"],
        point_l2=selected_l2["adaptive_point"],
        iterations=config.iterations,
    )
    trade_selections = tuple(selection for selection in selections if selection.head_name in TRADE_HEADS)
    trade = _trade_artifact(
        source_matches,
        cutoff=cutoff,
        source_digest=input_digest,
        l2_by_head={head_name: selected_l2[head_name] for head_name in TRADE_HEADS},
        selections=trade_selections,
        iterations=config.iterations,
    )
    artifacts = ModelArtifacts.create(
        partition_digest=partitions.partition_digest,
        input_digest=input_digest,
        selections=selections,
        adaptive=adaptive,
        trade_value=trade,
        adaptive_sample_count=sum(len(match.adaptive_rows) for match in source_matches),
        adaptive_match_count=len({row.match_id for match in source_matches for row in match.adaptive_rows}),
    )
    return TrainingResult(
        partitions=partitions,
        artifacts=artifacts,
        selections=selections,
    )


def train_models(dataset: TrainingDataset, config: TrainingConfig) -> TrainingResult:
    """Select on validation and return artifacts that have never read test values."""
    if type(config) is not TrainingConfig:
        raise TrainingError("config_invalid")
    config.__post_init__()
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        return _train_models_in_context(dataset, config)


class AtomicArtifactPublisher:
    """Publish one canonical artifact bundle without exposing a partial file."""

    def __init__(self, root: Path, *, before_replace: Callable[[], None] | None = None) -> None:
        if not isinstance(root, Path):
            raise TrainingError("publish_root_invalid")
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        self._current = self._root / "current-model-artifacts.json"
        self._lock = self._root / ".model-artifacts.lock"
        self._before_replace = before_replace

    def current_bytes(self) -> bytes:
        try:
            return self._current.read_bytes()
        except OSError as error:
            raise TrainingError("published_artifact_unavailable") from error

    def _write_stage(self, payload: bytes) -> Path:
        descriptor, name = tempfile.mkstemp(prefix=".model-artifacts-", suffix=".tmp", dir=self._root)
        path = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                if stream.write(payload) != len(payload):
                    raise OSError("short_write")
                stream.flush()
                os.fsync(stream.fileno())
            return path
        except BaseException:
            try:
                path.unlink()
            except OSError:
                pass
            raise

    def _fsync_directory(self) -> None:
        descriptor = os.open(self._root, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def publish(self, artifacts: ModelArtifacts) -> None:
        if type(artifacts) is not ModelArtifacts:
            raise TrainingError("publish_artifacts_invalid")
        artifacts.__post_init__()
        payload = canonical_json_bytes(artifacts) + b"\n"
        lock_descriptor: int | None = None
        try:
            lock_descriptor = os.open(self._lock, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
        except OSError as error:
            if lock_descriptor is not None:
                os.close(lock_descriptor)
            raise TrainingError("atomic_publish_lock_failed") from error
        try:
            self._publish_locked(payload)
        finally:
            try:
                fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
            finally:
                os.close(lock_descriptor)

    def _publish_locked(self, payload: bytes) -> None:
        stage: Path | None = None
        replaced = False
        try:
            previous = self._current.read_bytes() if self._current.exists() else None
            stage = self._write_stage(payload)
            if self._before_replace is not None:
                self._before_replace()
            os.replace(stage, self._current)
            stage = None
            replaced = True
            self._fsync_directory()
        except BaseException as error:
            if stage is not None:
                try:
                    stage.unlink()
                except OSError:
                    pass
            if replaced:
                try:
                    if previous is None:
                        self._current.unlink(missing_ok=True)
                    else:
                        rollback = self._write_stage(previous)
                        os.replace(rollback, self._current)
                    self._fsync_directory()
                except BaseException as rollback_error:
                    raise TrainingError("atomic_publish_rollback_failed") from rollback_error
            raise TrainingError("atomic_publish_failed") from error


def train_and_publish(
    dataset: TrainingDataset,
    config: TrainingConfig,
    publisher: AtomicArtifactPublisher,
) -> TrainingResult:
    if type(publisher) is not AtomicArtifactPublisher:
        raise TrainingError("publisher_invalid")
    result = train_models(dataset, config)
    publisher.publish(result.artifacts)
    return result
