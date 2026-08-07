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
    POINT_FEATURE_ORDER,
    AdaptiveArtifact,
    AdaptiveTrainingRow,
)
from .canonical import canonical_json_bytes, digest
from .contracts import FillOutcome, LabelStatus, PlayerSide, Terminal, TerminalStatus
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
)
TRADE_ARTIFACT_VERSION = "trade-value-artifact-v1"
MODEL_ARTIFACT_VERSION = "shadow-model-artifacts-v1"
NO_EDGE_CLAIM = "NO_EDGE_CLAIM"
HORIZONS = (30, 60, 300)
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_EPSILON = Decimal("1e-24")
_PRECISION = 50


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
    if tuple(sorted(value)) != value or not {"adaptive", "prematch", "trade_value"}.issubset(names):
        raise TrainingError("artifact_digests_invalid")
    return value


@dataclass(frozen=True, slots=True)
class TradeValueRow:
    row_id: str
    match_id: str
    action_id: str
    observed_at: datetime
    tour: str
    surface: str
    horizon_seconds: int
    artifact_digests: tuple[tuple[str, str], ...]
    features: tuple[Decimal, ...]
    fill_outcome: FillOutcome
    label_status: LabelStatus
    net_pnl: Decimal | None
    conservation_feature: Decimal

    def __post_init__(self) -> None:
        _text(self.row_id, "row_id")
        _text(self.match_id, "match_id")
        _text(self.action_id, "action_id")
        object.__setattr__(self, "observed_at", _utc(self.observed_at, "observed_at"))
        if self.tour not in {"ATP", "WTA"} or self.surface not in {"CLAY", "GRASS", "HARD"}:
            raise TrainingError("trade_scope_invalid")
        if type(self.horizon_seconds) is not int or self.horizon_seconds not in HORIZONS:
            raise TrainingError("horizon_invalid")
        _pins(self.artifact_digests)
        if type(self.features) is not tuple or len(self.features) != len(TRADE_FEATURE_ORDER):
            raise TrainingError("trade_features_invalid")
        for index, value in enumerate(self.features):
            _decimal(value, f"trade_feature_{index}")
        by_name = dict(zip(TRADE_FEATURE_ORDER, self.features, strict=True))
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
        ):
            raise TrainingError("trade_feature_domain_invalid")
        if not isinstance(self.fill_outcome, FillOutcome) or not isinstance(self.label_status, LabelStatus):
            raise TrainingError("trade_outcome_invalid")
        if self.label_status not in {LabelStatus.AVAILABLE, LabelStatus.PARTIAL, LabelStatus.CENSORED, LabelStatus.NO_FILL}:
            raise TrainingError("horizon_label_status_invalid")
        if _decimal(self.conservation_feature, "conservation_feature") not in {_ONE, _ZERO, -_ONE}:
            raise TrainingError("conservation_feature_invalid")
        no_fill = self.fill_outcome in {
            FillOutcome.NO_LATER_BOOK,
            FillOutcome.BOOK_OUTSIDE_WINDOW,
            FillOutcome.EMPTY_DEPTH,
        }
        if no_fill != (self.label_status is LabelStatus.NO_FILL):
            raise TrainingError("no_fill_target_mismatch")
        if self.label_status is LabelStatus.AVAILABLE:
            if self.net_pnl is None:
                raise TrainingError("pnl_target_missing")
            _decimal(self.net_pnl, "net_pnl")
        elif self.net_pnl is not None:
            raise TrainingError("unavailable_pnl_must_be_missing")


@dataclass(frozen=True, slots=True)
class CompletedMatchInput:
    match_id: str
    started_at: datetime
    tour: str
    surface: str
    artifact_digests: tuple[tuple[str, str], ...]
    terminal: Terminal
    adaptive_rows: tuple[AdaptiveTrainingRow, ...]
    trade_rows: tuple[TradeValueRow, ...]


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
    chosen_l2: Decimal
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
        if type(self.horizon_models) is not tuple or tuple(model.horizon_seconds for model in self.horizon_models) != HORIZONS:
            raise TrainingError("trade_artifact_horizons_invalid")
        for model in self.horizon_models:
            if type(model) is not TradeHorizonModel:
                raise TrainingError("trade_artifact_horizons_invalid")
            model.__post_init__()
        if _decimal(self.chosen_l2, "trade_artifact_l2") < 0:
            raise TrainingError("trade_artifact_l2_invalid")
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
            if self.sample_count < 1 or self.match_count < 1 or any(
                model.classification_sample_count < 1
                or model.classification_match_count < 1
                or model.pnl_sample_count < 1
                or model.pnl_match_count < 1
                for model in self.horizon_models
            ):
                raise TrainingError("trained_trade_counts_invalid")
        elif not _is_neutral_bootstrap_trade(self):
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
        chosen_l2: Decimal,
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
            "chosen_l2": chosen_l2,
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
    chosen_l2: Decimal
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
        if _decimal(self.chosen_l2, "chosen_l2") < 0:
            raise TrainingError("chosen_l2_invalid")
        if type(self.adaptive) is not AdaptiveArtifact or type(self.trade_value) is not TradeValueArtifact:
            raise TrainingError("nested_artifact_invalid")
        try:
            self.adaptive.__post_init__()
        except ValueError as error:
            raise TrainingError("adaptive_artifact_invalid") from error
        self.trade_value.__post_init__()
        if self.trade_value.chosen_l2 != self.chosen_l2 or self.trade_value.source_digest != self.input_digest:
            raise TrainingError("nested_artifact_identity_invalid")
        if self.adaptive.cutoff != self.trade_value.cutoff:
            raise TrainingError("nested_artifact_cutoff_mismatch")
        if type(self.adaptive_sample_count) is not int or self.adaptive_sample_count < 0 or type(self.adaptive_match_count) is not int or self.adaptive_match_count < 0:
            raise TrainingError("adaptive_counts_invalid")
        if self.adaptive_match_count > self.adaptive_sample_count:
            raise TrainingError("adaptive_counts_invalid")
        if self.training_kind == "trained":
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
            or self.chosen_l2 != _ZERO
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
        chosen_l2: Decimal,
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
            "chosen_l2": chosen_l2,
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
        "chosen_l2": artifact.chosen_l2,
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
        and artifact.chosen_l2 == _ZERO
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
        chosen_l2=_ZERO,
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
        "chosen_l2": artifacts.chosen_l2,
        "adaptive": artifacts.adaptive,
        "trade_value": artifacts.trade_value,
        "adaptive_sample_count": artifacts.adaptive_sample_count,
        "adaptive_match_count": artifacts.adaptive_match_count,
    }


@dataclass(frozen=True, slots=True)
class TrainingResult:
    partitions: MatchPartitions
    artifacts: ModelArtifacts
    chosen_l2: Decimal
    validation_scores: tuple[tuple[Decimal, Decimal], ...]

    def __post_init__(self) -> None:
        if type(self.partitions) is not MatchPartitions or type(self.artifacts) is not ModelArtifacts:
            raise TrainingError("training_result_invalid")
        self.partitions.__post_init__()
        self.artifacts.__post_init__()
        if (
            self.artifacts.partition_digest != self.partitions.partition_digest
            or self.chosen_l2 != self.artifacts.chosen_l2
            or type(self.validation_scores) is not tuple
            or not self.validation_scores
        ):
            raise TrainingError("training_result_selection_invalid")
        if any(type(item) is not tuple or len(item) != 2 for item in self.validation_scores):
            raise TrainingError("validation_scores_invalid")
        for candidate, score in self.validation_scores:
            if _decimal(candidate, "validation_candidate") < 0 or _decimal(score, "validation_score") < 0:
                raise TrainingError("validation_score_invalid")
        candidates = tuple(candidate for candidate, _ in self.validation_scores)
        if len(set(candidates)) != len(candidates) or tuple(sorted(candidates)) != candidates:
            raise TrainingError("validation_scores_invalid")
        selected = min(self.validation_scores, key=lambda item: (item[1], item[0]))[0]
        if selected != self.chosen_l2:
            raise TrainingError("training_result_selection_invalid")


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
        if type(item.adaptive_rows) is not tuple or not item.adaptive_rows:
            raise TrainingError("adaptive_rows_missing")
        try:
            adaptive_digest = dict(pins)["adaptive"]
        except KeyError as error:
            raise TrainingError("adaptive_pin_missing") from error
        prematch_probabilities: set[Decimal] = set()
        expected_label = 1 if item.terminal.result is PlayerSide.A else 0
        point_winner_index = ADAPTIVE_FEATURE_ORDER.index("point_winner_a")
        conservation_index = ADAPTIVE_FEATURE_ORDER.index("conservation_returning_leader_low_pressure")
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
            if _decimal(row.point_weight, "point_weight") <= 0:
                raise TrainingError("point_weight_invalid")
            probability = _decimal(row.point_probability_a, "point_probability_a")
            if probability <= 0 or probability >= 1:
                raise TrainingError("point_probability_invalid")
            expected_surprise = (_ONE if row.point_winner is PlayerSide.A else _ZERO) - probability
            if row.features[surprise_index] != expected_surprise:
                raise TrainingError("adaptive_surprise_feature_mismatch")
            prematch_probability = _decimal(row.prematch_probability, "prematch_probability")
            if prematch_probability <= 0 or prematch_probability >= 1:
                raise TrainingError("prematch_probability_invalid")
            prematch_probabilities.add(prematch_probability)
        if len(prematch_probabilities) != 1:
            raise TrainingError("prematch_probability_changed_within_match")
        if type(item.trade_rows) is not tuple or not item.trade_rows:
            raise TrainingError("trade_rows_missing")
        seen_action_horizon: set[tuple[str, int]] = set()
        action_horizons: dict[str, set[int]] = defaultdict(set)
        action_times: dict[str, dict[int, datetime]] = defaultdict(dict)
        action_signatures: dict[str, tuple[object, ...]] = {}
        for row in item.trade_rows:
            if type(row) is not TradeValueRow or row.match_id != item.match_id or row.artifact_digests != pins:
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
            action_times[row.action_id][row.horizon_seconds] = row.observed_at
            signature = (
                row.tour,
                row.surface,
                row.artifact_digests,
                row.features,
                row.fill_outcome,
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
            if not (started_at <= action_at < item.terminal.ended_at):
                raise TrainingError("trade_action_time_not_causal")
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
    if max(item.terminal.ended_at for item in train) >= min(item.started_at for item in validation):
        raise TrainingError("train_validation_time_overlap")
    if max(item.terminal.ended_at for item in validation) >= min(item.started_at for item in test):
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


def _normalization(rows: Sequence[TradeValueRow]) -> FeatureNormalization:
    if not rows:
        raise TrainingError("normalization_rows_missing")
    count = Decimal(len(rows))
    means = tuple(sum((row.features[index] for row in rows), _ZERO) / count for index in range(len(TRADE_FEATURE_ORDER)))
    scales: list[Decimal] = []
    for index, mean in enumerate(means):
        variance = sum(((row.features[index] - mean) ** 2 for row in rows), _ZERO) / count
        scale = variance.sqrt()
        scales.append(_ONE if scale == 0 else scale)
    return FeatureNormalization(means, tuple(scales))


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
    return LinearHead(tuple(+value for value in coefficients), +intercept)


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
    return tuple(coefficient / scale for coefficient, scale in zip(coefficients, scales, strict=True))


def _probability_logit(probability: Decimal) -> Decimal:
    if probability <= 0 or probability >= 1:
        raise TrainingError("probability_logit_invalid")
    return (probability / (_ONE - probability)).ln()


def _adaptive_artifact(
    train: tuple[CompletedMatchInput, ...],
    *,
    cutoff: datetime,
    source_digest: str,
    l2: Decimal,
    iterations: int,
) -> AdaptiveArtifact:
    rows = tuple(row for match in train for row in match.adaptive_rows)
    by_match_count = {match.match_id: len(match.adaptive_rows) for match in train}
    match_features = tuple(row.features for row in rows)
    match_labels = tuple(row.label for row in rows)
    match_weights = tuple(row.point_weight / Decimal(by_match_count[row.match_id]) for row in rows)
    prematch_offsets = tuple(_probability_logit(row.prematch_probability) for row in rows)
    match_coefficients = _fit_signed_coefficients(
        match_features,
        match_labels,
        l2=l2,
        iterations=iterations,
        weights=match_weights,
        offsets=prematch_offsets,
    )
    point_indices = tuple(ADAPTIVE_FEATURE_ORDER.index(name) for name in POINT_FEATURE_ORDER)
    point_features = tuple(tuple(row.features[index] for index in point_indices) for row in rows)
    point_labels = tuple(1 if row.point_winner is PlayerSide.A else 0 for row in rows)
    point_weights = tuple(_ONE / Decimal(by_match_count[row.match_id]) for row in rows)
    point_coefficients = _fit_signed_coefficients(
        point_features,
        point_labels,
        l2=l2,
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
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        probability = _decimal(row.prematch_probability, "prematch_probability")
        return sigmoid(_probability_logit(probability) + linear_score(artifact.coefficients, row.features))


def _trade_artifact(
    train: tuple[CompletedMatchInput, ...],
    *,
    cutoff: datetime,
    source_digest: str,
    l2: Decimal,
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
        all_features = tuple(_normalized(row.features, normalization) for row in rows)
        pnl_features = tuple(_normalized(row.features, normalization) for row in pnl_rows)
        profit_targets = tuple(_ONE if row.net_pnl > 0 else _ZERO for row in pnl_rows)  # type: ignore[operator]
        pnl_targets = tuple(row.net_pnl for row in pnl_rows)  # type: ignore[misc]
        no_fill_targets = tuple(_ONE if row.label_status is LabelStatus.NO_FILL else _ZERO for row in rows)
        censor_targets = tuple(_ONE if row.label_status in {LabelStatus.CENSORED, LabelStatus.PARTIAL} else _ZERO for row in rows)
        models.append(TradeHorizonModel(
            horizon_seconds=horizon,
            profit_head=_fit_linear_head(pnl_features, profit_targets, l2=l2, iterations=iterations, logistic=True),
            pnl_head=_fit_linear_head(pnl_features, pnl_targets, l2=l2, iterations=iterations, logistic=False),
            no_fill_head=_fit_linear_head(all_features, no_fill_targets, l2=l2, iterations=iterations, logistic=True),
            censor_head=_fit_linear_head(all_features, censor_targets, l2=l2, iterations=iterations, logistic=True),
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
        chosen_l2=l2,
        sample_count=len(all_rows),
        match_count=len(train),
    )


def _head_probability(head: LinearHead, features: tuple[Decimal, ...]) -> Decimal:
    return sigmoid(head.intercept + linear_score(head.coefficients, features))


def _head_value(head: LinearHead, features: tuple[Decimal, ...]) -> Decimal:
    return head.intercept + linear_score(head.coefficients, features)


def _predict_trade_unchecked(artifact: TradeValueArtifact, row: TradeValueRow) -> TradePrediction:
    try:
        model = next(model for model in artifact.horizon_models if model.horizon_seconds == row.horizon_seconds)
    except StopIteration as error:
        raise TrainingError("trade_horizon_unsupported") from error
    features = _normalized(row.features, artifact.normalization)
    return TradePrediction(
        probability_profit=_head_probability(model.profit_head, features),
        expected_net_pnl=_head_value(model.pnl_head, features),
        probability_no_fill=_head_probability(model.no_fill_head, features),
        probability_censored=_head_probability(model.censor_head, features),
    )


def predict_trade(artifact: TradeValueArtifact, row: TradeValueRow) -> TradePrediction:
    if type(artifact) is not TradeValueArtifact or type(row) is not TradeValueRow:
        raise TrainingError("trade_prediction_input_invalid")
    artifact.__post_init__()
    row.__post_init__()
    if artifact.cutoff >= row.observed_at:
        raise TrainingError("trade_artifact_not_pre_observation")
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        return _predict_trade_unchecked(artifact, row)


def _binary_loss(probability: Decimal, label: Decimal) -> Decimal:
    bounded = min(_ONE - _EPSILON, max(_EPSILON, probability))
    return -(label * bounded.ln() + (_ONE - label) * (_ONE - bounded).ln())


def _validation_score(
    adaptive: AdaptiveArtifact,
    trade: TradeValueArtifact,
    validation: tuple[CompletedMatchInput, ...],
) -> Decimal:
    losses: list[Decimal] = []
    point_indices = tuple(ADAPTIVE_FEATURE_ORDER.index(name) for name in POINT_FEATURE_ORDER)
    for match in validation:
        for row in match.adaptive_rows:
            point_features = tuple(row.features[index] for index in point_indices)
            point_probability = sigmoid(linear_score(adaptive.point_coefficients, point_features))
            match_probability = predict_adaptive_match(adaptive, row)
            losses.append(_binary_loss(point_probability, _ONE if row.point_winner is PlayerSide.A else _ZERO))
            losses.append(_binary_loss(match_probability, Decimal(row.label)))
        for row in match.trade_rows:
            prediction = _predict_trade_unchecked(trade, row)
            losses.append(_binary_loss(prediction.probability_no_fill, _ONE if row.label_status is LabelStatus.NO_FILL else _ZERO))
            losses.append(_binary_loss(prediction.probability_censored, _ONE if row.label_status in {LabelStatus.CENSORED, LabelStatus.PARTIAL} else _ZERO))
            if row.label_status is LabelStatus.AVAILABLE:
                losses.append(_binary_loss(prediction.probability_profit, _ONE if row.net_pnl > 0 else _ZERO))  # type: ignore[operator]
                losses.append((prediction.expected_net_pnl - row.net_pnl) ** 2)  # type: ignore[operator]
    if not losses:
        raise TrainingError("validation_targets_missing")
    return sum(losses, _ZERO) / Decimal(len(losses))


def _train_models_in_context(dataset: TrainingDataset, config: TrainingConfig) -> TrainingResult:
    matches = _validate_dataset(dataset)
    partitions = partition_matches(dataset, config)
    by_id = {match.match_id: match for match in matches}
    train = tuple(by_id[match_id] for match_id in partitions.train_match_ids)
    validation = tuple(by_id[match_id] for match_id in partitions.validation_match_ids)
    source_matches = train + validation
    input_digest = digest("training_inputs", source_matches)
    cutoff = max(match.terminal.ended_at for match in validation)
    candidates: list[tuple[Decimal, Decimal, AdaptiveArtifact, TradeValueArtifact]] = []
    for candidate in config.l2_candidates:
        adaptive = _adaptive_artifact(
            train,
            cutoff=cutoff,
            source_digest=input_digest,
            l2=candidate,
            iterations=config.iterations,
        )
        trade = _trade_artifact(
            train,
            cutoff=cutoff,
            source_digest=input_digest,
            l2=candidate,
            iterations=config.iterations,
        )
        score = _validation_score(adaptive, trade, validation)
        candidates.append((score, candidate, adaptive, trade))
    chosen_score, chosen_l2, adaptive, trade = min(candidates, key=lambda item: (item[0], item[1]))
    del chosen_score
    artifacts = ModelArtifacts.create(
        partition_digest=partitions.partition_digest,
        input_digest=input_digest,
        chosen_l2=chosen_l2,
        adaptive=adaptive,
        trade_value=trade,
        adaptive_sample_count=sum(len(match.adaptive_rows) for match in train),
        adaptive_match_count=len(train),
    )
    return TrainingResult(
        partitions=partitions,
        artifacts=artifacts,
        chosen_l2=chosen_l2,
        validation_scores=tuple((candidate, score) for score, candidate, _, _ in candidates),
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
