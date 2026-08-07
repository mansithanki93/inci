"""Causal, deterministic prematch tennis strength artifacts.

This module estimates match-win probability only. Every artifact deliberately
carries ``NO_EDGE_CLAIM``; it is not evidence of short-horizon trading value.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
from io import StringIO
import re

from .canonical import digest
from .math_model import fit_logistic, fit_logistic_calibration, linear_score, sigmoid


class CsvSchemaError(ValueError):
    """Raised when normalized historical input violates its pinned schema."""


class PrematchTrainingError(ValueError):
    """Raised when a prematch artifact cannot be trained causally."""


class ArtifactUseError(ValueError):
    """Raised when an artifact is corrupt, noncausal, or outside its scope."""


BASE_COLUMNS = (
    "match_id",
    "start_time_utc",
    "tour",
    "surface",
    "player_a_id",
    "player_b_id",
    "winner_id",
)
ENRICHED_COLUMNS = BASE_COLUMNS + (
    "features_as_of_utc",
    "rank_a",
    "rank_b",
    "serve_win_rate_a",
    "serve_win_rate_b",
    "return_win_rate_a",
    "return_win_rate_b",
)
BASE_FEATURE_ORDER = (
    "overall_elo_diff",
    "surface_elo_diff",
    "recent_match_count_diff",
    "inactivity_days_advantage",
)
ENRICHED_FEATURE_ORDER = BASE_FEATURE_ORDER + (
    "rank_advantage",
    "serve_win_rate_diff",
    "return_win_rate_diff",
)
TOURS = ("ATP", "WTA")
SURFACES = ("CLAY", "GRASS", "HARD")
SCHEMA_VERSION = "normalized-prematch-csv-v1"
ARTIFACT_VERSION = "prematch-artifact-v1"
NO_EDGE_CLAIM = "NO_EDGE_CLAIM"
ID_NAMESPACE = "historical-csv-v1"

_UTC_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$")
_POSITIVE_INTEGER_PATTERN = re.compile(r"^[1-9][0-9]*$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_ZERO = Decimal("0")
_ONE = Decimal("1")


def _utc(value: object, name: str, error_type: type[ValueError]) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise error_type(f"{name}_must_be_utc")
    return value.astimezone(timezone.utc)


def _parse_utc(value: str, name: str) -> datetime:
    if not _UTC_PATTERN.fullmatch(value):
        raise CsvSchemaError(f"{name}_invalid")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00").astimezone(timezone.utc)
    except ValueError as error:
        raise CsvSchemaError(f"{name}_invalid") from error


def _identifier(value: str, name: str) -> str:
    if not value or value != value.strip() or not value.isascii() or any(char.isspace() or not char.isprintable() for char in value):
        raise CsvSchemaError(f"{name}_invalid")
    return value


def _rank(value: str, name: str) -> int:
    if not _POSITIVE_INTEGER_PATTERN.fullmatch(value):
        raise CsvSchemaError(f"{name}_invalid")
    return int(value)


def _rate(value: str, name: str) -> Decimal:
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError) as error:
        raise CsvSchemaError(f"{name}_invalid") from error
    if not number.is_finite() or number < 0 or number > 1 or value != value.strip():
        raise CsvSchemaError(f"{name}_invalid")
    return number


def _schema_digest(columns: tuple[str, ...]) -> str:
    return digest("prematch_csv_schema", {"version": SCHEMA_VERSION, "columns": columns})


@dataclass(frozen=True, slots=True)
class HistoricalMatch:
    match_id: str
    started_at: datetime
    tour: str
    surface: str
    player_a_id: str
    player_b_id: str
    winner_id: str
    features_as_of: datetime | None = None
    rank_a: int | None = None
    rank_b: int | None = None
    serve_win_rate_a: Decimal | None = None
    serve_win_rate_b: Decimal | None = None
    return_win_rate_a: Decimal | None = None
    return_win_rate_b: Decimal | None = None


@dataclass(frozen=True, slots=True)
class HistoricalDataset:
    id_namespace: str
    columns: tuple[str, ...]
    schema_digest: str
    source_digest: str
    matches: tuple[HistoricalMatch, ...]


@dataclass(frozen=True, slots=True)
class PrematchHyperparameters:
    initial_rating: Decimal = Decimal("1500")
    k_factor: Decimal = Decimal("32")
    elo_scale: Decimal = Decimal("400")
    recent_window_days: int = 180
    max_inactivity_days: int = 365
    logistic_l2: Decimal = Decimal("0.02")
    logistic_learning_rate: Decimal = Decimal("0.05")
    logistic_iterations: int = 200
    calibration_l2: Decimal = Decimal("0.02")
    calibration_learning_rate: Decimal = Decimal("0.05")
    calibration_iterations: int = 100

    def __post_init__(self) -> None:
        for name in ("initial_rating", "k_factor", "elo_scale", "logistic_l2", "logistic_learning_rate", "calibration_l2", "calibration_learning_rate"):
            value = getattr(self, name)
            if type(value) is not Decimal or not value.is_finite() or value < 0:
                raise ValueError(f"{name}_invalid")
        if self.k_factor == 0 or self.elo_scale == 0 or self.logistic_learning_rate == 0 or self.calibration_learning_rate == 0:
            raise ValueError("positive_hyperparameter_required")
        for name in ("recent_window_days", "max_inactivity_days", "logistic_iterations", "calibration_iterations"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name}_invalid")


@dataclass(frozen=True, slots=True)
class PrematchCovariates:
    as_of: datetime
    rank_a: int
    rank_b: int
    serve_win_rate_a: Decimal
    serve_win_rate_b: Decimal
    return_win_rate_a: Decimal
    return_win_rate_b: Decimal

    def __post_init__(self) -> None:
        _utc(self.as_of, "as_of", ValueError)
        for name in ("rank_a", "rank_b"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name}_invalid")
        for name in ("serve_win_rate_a", "serve_win_rate_b", "return_win_rate_a", "return_win_rate_b"):
            value = getattr(self, name)
            if type(value) is not Decimal or not value.is_finite() or value < 0 or value > 1:
                raise ValueError(f"{name}_invalid")


@dataclass(frozen=True, slots=True)
class TrainingExample:
    match_id: str
    started_at: datetime
    tour: str
    surface: str
    feature_order: tuple[str, ...]
    features: tuple[Decimal, ...]
    label: int


@dataclass(frozen=True, slots=True)
class PlayerRating:
    tour: str
    player_id: str
    overall: Decimal
    surface_ratings: tuple[tuple[str, Decimal], ...]
    last_match_at: datetime | None
    recent_match_times: tuple[datetime, ...]


@dataclass(frozen=True, slots=True)
class TourModel:
    tour: str
    coefficients: tuple[Decimal, ...]
    calibration_slope: Decimal
    calibration_intercept: Decimal
    sample_count: int
    match_count: int


@dataclass(frozen=True, slots=True)
class PrematchArtifact:
    artifact_version: str
    training_kind: str
    claim_status: str
    edge_claim: bool
    cutoff: datetime
    cutoff_digest: str
    id_namespace: str
    schema_columns: tuple[str, ...]
    schema_digest: str
    source_digests: tuple[str, ...]
    feature_order: tuple[str, ...]
    tour_models: tuple[TourModel, ...]
    hyperparameters: PrematchHyperparameters
    ratings: tuple[PlayerRating, ...]
    supported_tour_surfaces: tuple[tuple[str, str], ...]
    sample_count: int
    match_count: int
    artifact_digest: str


@dataclass(slots=True)
class _PlayerState:
    overall: Decimal
    surfaces: dict[str, Decimal]
    match_times: list[datetime]


def parse_historical_csv(raw: bytes) -> HistoricalDataset:
    """Parse one of the two exact normalized CSV schemas.

    The base schema has only match results. The enriched schema is an all-or-none
    extension with one explicit pre-start timestamp for ranks and aggregate
    service/return rates. Headers may not be reordered or extended.
    """
    if type(raw) is not bytes or not raw:
        raise CsvSchemaError("raw_csv_invalid")
    try:
        text = raw.decode("ascii")
        rows = list(csv.reader(StringIO(text, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as error:
        raise CsvSchemaError("raw_csv_invalid") from error
    if not rows:
        raise CsvSchemaError("header_missing")
    columns = tuple(rows[0])
    if columns not in (BASE_COLUMNS, ENRICHED_COLUMNS):
        raise CsvSchemaError("schema_not_supported")
    matches: list[HistoricalMatch] = []
    match_ids: set[str] = set()
    for row_number, cells in enumerate(rows[1:], start=2):
        if len(cells) != len(columns) or any(not cell or cell != cell.strip() for cell in cells):
            raise CsvSchemaError(f"row_{row_number}_shape_invalid")
        values = dict(zip(columns, cells, strict=True))
        match_id = _identifier(values["match_id"], f"row_{row_number}_match_id")
        if match_id in match_ids:
            raise CsvSchemaError("duplicate_match_id")
        match_ids.add(match_id)
        started_at = _parse_utc(values["start_time_utc"], f"row_{row_number}_start")
        tour = values["tour"]
        surface = values["surface"]
        if tour not in TOURS:
            raise CsvSchemaError(f"row_{row_number}_tour_invalid")
        if surface not in SURFACES:
            raise CsvSchemaError(f"row_{row_number}_surface_invalid")
        player_a = _identifier(values["player_a_id"], f"row_{row_number}_player_a")
        player_b = _identifier(values["player_b_id"], f"row_{row_number}_player_b")
        winner = _identifier(values["winner_id"], f"row_{row_number}_winner")
        if player_a == player_b or winner not in (player_a, player_b):
            raise CsvSchemaError(f"row_{row_number}_players_invalid")
        optional: dict[str, object] = {}
        if columns == ENRICHED_COLUMNS:
            as_of = _parse_utc(values["features_as_of_utc"], f"row_{row_number}_features_as_of")
            if as_of >= started_at:
                raise CsvSchemaError(f"row_{row_number}_features_not_pre_start")
            optional = {
                "features_as_of": as_of,
                "rank_a": _rank(values["rank_a"], f"row_{row_number}_rank_a"),
                "rank_b": _rank(values["rank_b"], f"row_{row_number}_rank_b"),
                "serve_win_rate_a": _rate(values["serve_win_rate_a"], f"row_{row_number}_serve_a"),
                "serve_win_rate_b": _rate(values["serve_win_rate_b"], f"row_{row_number}_serve_b"),
                "return_win_rate_a": _rate(values["return_win_rate_a"], f"row_{row_number}_return_a"),
                "return_win_rate_b": _rate(values["return_win_rate_b"], f"row_{row_number}_return_b"),
            }
        matches.append(HistoricalMatch(
            match_id=match_id,
            started_at=started_at,
            tour=tour,
            surface=surface,
            player_a_id=player_a,
            player_b_id=player_b,
            winner_id=winner,
            **optional,
        ))
    return HistoricalDataset(
        id_namespace=ID_NAMESPACE,
        columns=columns,
        schema_digest=_schema_digest(columns),
        source_digest=sha256(raw).hexdigest(),
        matches=tuple(matches),
    )


def _feature_order(columns: tuple[str, ...]) -> tuple[str, ...]:
    return ENRICHED_FEATURE_ORDER if columns == ENRICHED_COLUMNS else BASE_FEATURE_ORDER


def _feature_scales(order: tuple[str, ...], hyperparameters: PrematchHyperparameters) -> tuple[Decimal, ...]:
    by_name = {
        "overall_elo_diff": hyperparameters.elo_scale,
        "surface_elo_diff": hyperparameters.elo_scale,
        "recent_match_count_diff": Decimal("10"),
        "inactivity_days_advantage": Decimal(hyperparameters.max_inactivity_days),
        "rank_advantage": Decimal("1000"),
        "serve_win_rate_diff": _ONE,
        "return_win_rate_diff": _ONE,
    }
    return tuple(by_name[name] for name in order)


def _expected(rating_a: Decimal, rating_b: Decimal, scale: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        logit = (rating_a - rating_b) * Decimal(10).ln() / scale
        return sigmoid(+logit)


def _inactivity(state: _PlayerState, at: datetime, maximum_days: int) -> Decimal:
    if not state.match_times:
        return Decimal(maximum_days)
    seconds = Decimal(str((at - state.match_times[-1]).total_seconds()))
    return min(Decimal(maximum_days), seconds / Decimal("86400"))


def _recent_count(state: _PlayerState, at: datetime, window_days: int) -> int:
    threshold = at - timedelta(days=window_days)
    return sum(1 for played_at in state.match_times if threshold <= played_at < at)


def _match_features(
    match: HistoricalMatch,
    states: dict[tuple[str, str], _PlayerState],
    hyperparameters: PrematchHyperparameters,
    order: tuple[str, ...],
) -> tuple[Decimal, ...]:
    def state(player_id: str) -> _PlayerState:
        return states.setdefault((match.tour, player_id), _PlayerState(hyperparameters.initial_rating, {}, []))

    player_a = state(match.player_a_id)
    player_b = state(match.player_b_id)
    values: dict[str, Decimal] = {
        "overall_elo_diff": player_a.overall - player_b.overall,
        "surface_elo_diff": player_a.surfaces.get(match.surface, hyperparameters.initial_rating) - player_b.surfaces.get(match.surface, hyperparameters.initial_rating),
        "recent_match_count_diff": Decimal(_recent_count(player_a, match.started_at, hyperparameters.recent_window_days) - _recent_count(player_b, match.started_at, hyperparameters.recent_window_days)),
        "inactivity_days_advantage": _inactivity(player_b, match.started_at, hyperparameters.max_inactivity_days) - _inactivity(player_a, match.started_at, hyperparameters.max_inactivity_days),
    }
    if order == ENRICHED_FEATURE_ORDER:
        if any(value is None for value in (
            match.rank_a, match.rank_b, match.serve_win_rate_a, match.serve_win_rate_b,
            match.return_win_rate_a, match.return_win_rate_b,
        )):
            raise PrematchTrainingError("enriched_features_missing")
        values.update({
            "rank_advantage": Decimal(match.rank_b - match.rank_a),  # type: ignore[operator]
            "serve_win_rate_diff": match.serve_win_rate_a - match.serve_win_rate_b,  # type: ignore[operator]
            "return_win_rate_diff": match.return_win_rate_a - match.return_win_rate_b,  # type: ignore[operator]
        })
    return tuple(values[name] for name in order)


def _replay_in_context(
    dataset: HistoricalDataset,
    cutoff: datetime,
    hyperparameters: PrematchHyperparameters,
) -> tuple[tuple[TrainingExample, ...], dict[tuple[str, str], _PlayerState]]:
    order = _feature_order(dataset.columns)
    selected = sorted((match for match in dataset.matches if match.started_at < cutoff), key=lambda item: (item.started_at, item.match_id))
    states: dict[tuple[str, str], _PlayerState] = {}
    examples: list[TrainingExample] = []
    position = 0
    while position < len(selected):
        group_at = selected[position].started_at
        end = position
        while end < len(selected) and selected[end].started_at == group_at:
            end += 1
        group = selected[position:end]
        overall_deltas: dict[tuple[str, str], Decimal] = defaultdict(lambda: _ZERO)
        surface_deltas: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: _ZERO)
        for match in group:
            features = _match_features(match, states, hyperparameters, order)
            label = 1 if match.winner_id == match.player_a_id else 0
            examples.append(TrainingExample(match.match_id, match.started_at, match.tour, match.surface, order, features, label))
            state_a = states[(match.tour, match.player_a_id)]
            state_b = states[(match.tour, match.player_b_id)]
            overall_delta = hyperparameters.k_factor * (Decimal(label) - _expected(state_a.overall, state_b.overall, hyperparameters.elo_scale))
            overall_deltas[(match.tour, match.player_a_id)] += overall_delta
            overall_deltas[(match.tour, match.player_b_id)] -= overall_delta
            surface_a = state_a.surfaces.get(match.surface, hyperparameters.initial_rating)
            surface_b = state_b.surfaces.get(match.surface, hyperparameters.initial_rating)
            surface_delta = hyperparameters.k_factor * (Decimal(label) - _expected(surface_a, surface_b, hyperparameters.elo_scale))
            surface_deltas[(match.tour, match.player_a_id, match.surface)] += surface_delta
            surface_deltas[(match.tour, match.player_b_id, match.surface)] -= surface_delta
        for (tour, player_id), delta in overall_deltas.items():
            states[(tour, player_id)].overall += delta
        for (tour, player_id, surface), delta in surface_deltas.items():
            state = states[(tour, player_id)]
            state.surfaces[surface] = state.surfaces.get(surface, hyperparameters.initial_rating) + delta
        for match in group:
            states[(match.tour, match.player_a_id)].match_times.append(match.started_at)
            states[(match.tour, match.player_b_id)].match_times.append(match.started_at)
        position = end
    return tuple(examples), states


def _replay(
    dataset: HistoricalDataset,
    cutoff: datetime,
    hyperparameters: PrematchHyperparameters,
) -> tuple[tuple[TrainingExample, ...], dict[tuple[str, str], _PlayerState]]:
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        return _replay_in_context(dataset, cutoff, hyperparameters)


def build_training_examples(
    dataset: HistoricalDataset,
    *,
    cutoff: datetime,
    hyperparameters: PrematchHyperparameters = PrematchHyperparameters(),
) -> tuple[TrainingExample, ...]:
    """Build pre-update examples in chronological, timestamp-grouped order."""
    cutoff_at = _utc(cutoff, "cutoff", PrematchTrainingError)
    if type(dataset) is not HistoricalDataset or type(hyperparameters) is not PrematchHyperparameters:
        raise PrematchTrainingError("training_inputs_invalid")
    return _replay(dataset, cutoff_at, hyperparameters)[0]


def _artifact_payload(artifact: PrematchArtifact) -> dict[str, object]:
    return {
        "artifact_version": artifact.artifact_version,
        "training_kind": artifact.training_kind,
        "claim_status": artifact.claim_status,
        "edge_claim": artifact.edge_claim,
        "cutoff": artifact.cutoff,
        "cutoff_digest": artifact.cutoff_digest,
        "id_namespace": artifact.id_namespace,
        "schema_columns": artifact.schema_columns,
        "schema_digest": artifact.schema_digest,
        "source_digests": artifact.source_digests,
        "feature_order": artifact.feature_order,
        "tour_models": artifact.tour_models,
        "hyperparameters": artifact.hyperparameters,
        "ratings": artifact.ratings,
        "supported_tour_surfaces": artifact.supported_tour_surfaces,
        "sample_count": artifact.sample_count,
        "match_count": artifact.match_count,
    }


def _make_artifact(**values: object) -> PrematchArtifact:
    provisional = PrematchArtifact(artifact_digest="0" * 64, **values)  # type: ignore[arg-type]
    return PrematchArtifact(artifact_digest=digest("prematch_artifact", _artifact_payload(provisional)), **values)  # type: ignore[arg-type]


def train_prematch(
    dataset: HistoricalDataset,
    *,
    cutoff: datetime,
    hyperparameters: PrematchHyperparameters = PrematchHyperparameters(),
) -> PrematchArtifact:
    """Train a deterministic artifact from matches strictly before ``cutoff``."""
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        return _train_prematch_in_context(dataset, cutoff=cutoff, hyperparameters=hyperparameters)


def _train_prematch_in_context(
    dataset: HistoricalDataset,
    *,
    cutoff: datetime,
    hyperparameters: PrematchHyperparameters = PrematchHyperparameters(),
) -> PrematchArtifact:
    cutoff_at = _utc(cutoff, "cutoff", PrematchTrainingError)
    if type(dataset) is not HistoricalDataset or type(hyperparameters) is not PrematchHyperparameters:
        raise PrematchTrainingError("training_inputs_invalid")
    examples, states = _replay(dataset, cutoff_at, hyperparameters)
    if not examples:
        raise PrematchTrainingError("no_pre_cutoff_matches")
    order = _feature_order(dataset.columns)
    scales = _feature_scales(order, hyperparameters)
    tour_models: list[TourModel] = []
    for tour in TOURS:
        tour_examples = tuple(example for example in examples if example.tour == tour)
        if not tour_examples:
            continue
        feature_rows: list[tuple[Decimal, ...]] = []
        labels: list[int] = []
        for example in tour_examples:
            normalized = tuple(value / scale for value, scale in zip(example.features, scales, strict=True))
            feature_rows.extend((normalized, tuple(-value for value in normalized)))
            labels.extend((example.label, 1 - example.label))
        coefficients = fit_logistic(
            feature_rows,
            labels,
            l2=hyperparameters.logistic_l2,
            learning_rate=hyperparameters.logistic_learning_rate,
            iterations=hyperparameters.logistic_iterations,
        )
        logits = tuple(linear_score(coefficients, feature) for feature in feature_rows)
        calibration_slope = fit_logistic_calibration(
            logits,
            labels,
            l2=hyperparameters.calibration_l2,
            learning_rate=hyperparameters.calibration_learning_rate,
            iterations=hyperparameters.calibration_iterations,
        )
        tour_models.append(TourModel(
            tour=tour,
            coefficients=coefficients,
            calibration_slope=calibration_slope,
            calibration_intercept=_ZERO,
            sample_count=len(feature_rows),
            match_count=len(tour_examples),
        ))
    recent_threshold = cutoff_at - timedelta(days=hyperparameters.recent_window_days)
    ratings = tuple(
        PlayerRating(
            tour=tour,
            player_id=player_id,
            overall=state.overall,
            surface_ratings=tuple(sorted(state.surfaces.items())),
            last_match_at=state.match_times[-1],
            recent_match_times=tuple(at for at in state.match_times if at >= recent_threshold),
        )
        for (tour, player_id), state in sorted(states.items())
    )
    supported = tuple(sorted({(example.tour, example.surface) for example in examples}))
    cutoff_digest = digest("prematch_training_cutoff", {"cutoff": cutoff_at, "match_ids": tuple(example.match_id for example in examples)})
    return _make_artifact(
        artifact_version=ARTIFACT_VERSION,
        training_kind="trained",
        claim_status=NO_EDGE_CLAIM,
        edge_claim=False,
        cutoff=cutoff_at,
        cutoff_digest=cutoff_digest,
        id_namespace=dataset.id_namespace,
        schema_columns=dataset.columns,
        schema_digest=dataset.schema_digest,
        source_digests=(dataset.source_digest,),
        feature_order=order,
        tour_models=tuple(tour_models),
        hyperparameters=hyperparameters,
        ratings=ratings,
        supported_tour_surfaces=supported,
        sample_count=2 * len(examples),
        match_count=len(examples),
    )


def bootstrap_artifact(
    *,
    cutoff: datetime,
    supported_players: Sequence[tuple[str, str]],
    supported_surfaces: Sequence[str],
    hyperparameters: PrematchHyperparameters = PrematchHyperparameters(),
) -> PrematchArtifact:
    """Return an explicitly neutral, scoped artifact with no learned edge claim."""
    cutoff_at = _utc(cutoff, "cutoff", PrematchTrainingError)
    if type(hyperparameters) is not PrematchHyperparameters:
        raise PrematchTrainingError("hyperparameters_invalid")
    player_pairs = tuple(supported_players)
    surfaces = tuple(supported_surfaces)
    if not player_pairs or not surfaces or len(set(player_pairs)) != len(player_pairs) or len(set(surfaces)) != len(surfaces):
        raise PrematchTrainingError("bootstrap_scope_invalid")
    for pair in player_pairs:
        if type(pair) is not tuple or len(pair) != 2 or pair[0] not in TOURS or type(pair[1]) is not str or not pair[1]:
            raise PrematchTrainingError("bootstrap_player_invalid")
    if any(surface not in SURFACES for surface in surfaces):
        raise PrematchTrainingError("bootstrap_surface_invalid")
    ratings = tuple(
        PlayerRating(tour, player_id, hyperparameters.initial_rating, tuple((surface, hyperparameters.initial_rating) for surface in sorted(surfaces)), None, ())
        for tour, player_id in sorted(player_pairs)
    )
    supported = tuple(sorted({(tour, surface) for tour, _ in player_pairs for surface in surfaces}))
    tour_models = tuple(
        TourModel(
            tour=tour,
            coefficients=tuple(_ZERO for _ in BASE_FEATURE_ORDER),
            calibration_slope=_ONE,
            calibration_intercept=_ZERO,
            sample_count=0,
            match_count=0,
        )
        for tour in sorted({tour for tour, _ in player_pairs})
    )
    cutoff_digest = digest("prematch_training_cutoff", {"cutoff": cutoff_at, "match_ids": ()})
    return _make_artifact(
        artifact_version=ARTIFACT_VERSION,
        training_kind="bootstrap",
        claim_status=NO_EDGE_CLAIM,
        edge_claim=False,
        cutoff=cutoff_at,
        cutoff_digest=cutoff_digest,
        id_namespace=ID_NAMESPACE,
        schema_columns=BASE_COLUMNS,
        schema_digest=_schema_digest(BASE_COLUMNS),
        source_digests=(),
        feature_order=BASE_FEATURE_ORDER,
        tour_models=tour_models,
        hyperparameters=hyperparameters,
        ratings=ratings,
        supported_tour_surfaces=supported,
        sample_count=0,
        match_count=0,
    )


def _predict_features(
    artifact: PrematchArtifact,
    *,
    match_start: datetime,
    tour: str,
    surface: str,
    player_a: PlayerRating,
    player_b: PlayerRating,
    covariates: PrematchCovariates | None,
) -> tuple[Decimal, ...]:
    hyperparameters = artifact.hyperparameters

    def inactivity(rating: PlayerRating) -> Decimal:
        if rating.last_match_at is None:
            return Decimal(hyperparameters.max_inactivity_days)
        seconds = Decimal(str((match_start - rating.last_match_at).total_seconds()))
        if seconds < 0:
            raise ArtifactUseError("rating_history_after_match_start")
        return min(Decimal(hyperparameters.max_inactivity_days), seconds / Decimal("86400"))

    threshold = match_start - timedelta(days=hyperparameters.recent_window_days)
    recent_a = sum(1 for at in player_a.recent_match_times if threshold <= at < match_start)
    recent_b = sum(1 for at in player_b.recent_match_times if threshold <= at < match_start)
    values: dict[str, Decimal] = {
        "overall_elo_diff": player_a.overall - player_b.overall,
        "surface_elo_diff": dict(player_a.surface_ratings).get(surface, hyperparameters.initial_rating) - dict(player_b.surface_ratings).get(surface, hyperparameters.initial_rating),
        "recent_match_count_diff": Decimal(recent_a - recent_b),
        "inactivity_days_advantage": inactivity(player_b) - inactivity(player_a),
    }
    if artifact.feature_order == ENRICHED_FEATURE_ORDER:
        if type(covariates) is not PrematchCovariates or covariates.as_of >= match_start:
            raise ArtifactUseError("pre_start_covariates_required")
        values.update({
            "rank_advantage": Decimal(covariates.rank_b - covariates.rank_a),
            "serve_win_rate_diff": covariates.serve_win_rate_a - covariates.serve_win_rate_b,
            "return_win_rate_diff": covariates.return_win_rate_a - covariates.return_win_rate_b,
        })
    elif covariates is not None:
        raise ArtifactUseError("covariates_not_in_artifact_schema")
    return tuple(values[name] for name in artifact.feature_order)


def predict_prematch(
    artifact: PrematchArtifact,
    *,
    match_start: datetime,
    tour: str,
    surface: str,
    player_a_id: str,
    player_b_id: str,
    covariates: PrematchCovariates | None = None,
) -> Decimal:
    """Apply a valid frozen artifact to a supported match."""
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        return _predict_prematch_in_context(
            artifact,
            match_start=match_start,
            tour=tour,
            surface=surface,
            player_a_id=player_a_id,
            player_b_id=player_b_id,
            covariates=covariates,
        )


def _predict_prematch_in_context(
    artifact: PrematchArtifact,
    *,
    match_start: datetime,
    tour: str,
    surface: str,
    player_a_id: str,
    player_b_id: str,
    covariates: PrematchCovariates | None = None,
) -> Decimal:
    if type(artifact) is not PrematchArtifact:
        raise ArtifactUseError("artifact_type_invalid")
    if not _DIGEST_PATTERN.fullmatch(artifact.artifact_digest) or digest("prematch_artifact", _artifact_payload(artifact)) != artifact.artifact_digest:
        raise ArtifactUseError("artifact_digest_invalid")
    start = _utc(match_start, "match_start", ArtifactUseError)
    if artifact.cutoff >= start:
        raise ArtifactUseError("artifact_cutoff_not_before_match")
    if tour not in TOURS or surface not in SURFACES or (tour, surface) not in artifact.supported_tour_surfaces:
        raise ArtifactUseError("tour_or_surface_unsupported")
    if type(player_a_id) is not str or type(player_b_id) is not str or not player_a_id or not player_b_id or player_a_id == player_b_id:
        raise ArtifactUseError("players_invalid")
    by_player = {(rating.tour, rating.player_id): rating for rating in artifact.ratings}
    try:
        player_a = by_player[(tour, player_a_id)]
        player_b = by_player[(tour, player_b_id)]
    except KeyError as error:
        raise ArtifactUseError("player_unsupported") from error
    raw_features = _predict_features(
        artifact,
        match_start=start,
        tour=tour,
        surface=surface,
        player_a=player_a,
        player_b=player_b,
        covariates=covariates,
    )
    scales = _feature_scales(artifact.feature_order, artifact.hyperparameters)
    normalized = tuple(value / scale for value, scale in zip(raw_features, scales, strict=True))
    try:
        model = next(model for model in artifact.tour_models if model.tour == tour)
    except StopIteration as error:
        raise ArtifactUseError("tour_model_unsupported") from error
    base_logit = linear_score(model.coefficients, normalized)
    return sigmoid(model.calibration_slope * base_logit + model.calibration_intercept)
