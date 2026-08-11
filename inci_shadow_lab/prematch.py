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
    "is_doubles",
    "best_of",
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
SCHEMA_VERSION = "normalized-prematch-csv-v2"
ARTIFACT_VERSION = "prematch-artifact-v2"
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


def _artifact_identifier(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip() or not value.isascii() or any(char.isspace() or not char.isprintable() for char in value):
        raise ArtifactUseError(f"{name}_invalid")
    return value


def _artifact_decimal(value: object, name: str, *, minimum: Decimal | None = None) -> Decimal:
    if type(value) is not Decimal or not value.is_finite() or (minimum is not None and value < minimum):
        raise ArtifactUseError(f"{name}_invalid")
    return value


def _artifact_count(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ArtifactUseError(f"{name}_invalid")
    return value


def _artifact_sha256(value: object, name: str) -> str:
    if type(value) is not str or _DIGEST_PATTERN.fullmatch(value) is None:
        raise ArtifactUseError(f"{name}_invalid")
    return value


@dataclass(frozen=True, slots=True)
class HistoricalMatch:
    match_id: str
    started_at: datetime
    tour: str
    surface: str
    is_doubles: bool
    best_of: int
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

    def __post_init__(self) -> None:
        object.__setattr__(self, "started_at", _utc(self.started_at, "started_at", CsvSchemaError))
        if self.tour not in TOURS or self.surface not in SURFACES:
            raise CsvSchemaError("historical_match_scope_invalid")
        if self.is_doubles is not False or type(self.best_of) is not int or self.best_of != 3:
            raise CsvSchemaError("historical_match_eligibility_invalid")
        for name in ("match_id", "player_a_id", "player_b_id", "winner_id"):
            value = getattr(self, name)
            if type(value) is not str:
                raise CsvSchemaError(f"historical_{name}_invalid")
            _identifier(value, f"historical_{name}")
        if self.player_a_id == self.player_b_id or self.winner_id not in (self.player_a_id, self.player_b_id):
            raise CsvSchemaError("historical_match_players_invalid")
        optional = (
            self.features_as_of, self.rank_a, self.rank_b, self.serve_win_rate_a,
            self.serve_win_rate_b, self.return_win_rate_a, self.return_win_rate_b,
        )
        if all(value is None for value in optional):
            return
        if any(value is None for value in optional):
            raise CsvSchemaError("historical_enriched_values_partial")
        object.__setattr__(self, "features_as_of", _utc(self.features_as_of, "features_as_of", CsvSchemaError))
        if self.features_as_of >= self.started_at:  # type: ignore[operator]
            raise CsvSchemaError("historical_features_not_pre_start")
        for name in ("rank_a", "rank_b"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise CsvSchemaError(f"historical_{name}_invalid")
        for name in ("serve_win_rate_a", "serve_win_rate_b", "return_win_rate_a", "return_win_rate_b"):
            value = getattr(self, name)
            if type(value) is not Decimal or not value.is_finite() or value < _ZERO or value > _ONE:
                raise CsvSchemaError(f"historical_{name}_invalid")


@dataclass(frozen=True, slots=True)
class HistoricalDataset:
    id_namespace: str
    columns: tuple[str, ...]
    schema_digest: str
    source_digest: str
    raw_source: bytes
    matches: tuple[HistoricalMatch, ...]

    def __post_init__(self) -> None:
        if self.id_namespace != ID_NAMESPACE or type(self.columns) is not tuple or self.columns not in (BASE_COLUMNS, ENRICHED_COLUMNS):
            raise CsvSchemaError("historical_dataset_schema_invalid")
        if self.schema_digest != _schema_digest(self.columns):
            raise CsvSchemaError("historical_dataset_schema_digest_invalid")
        if type(self.source_digest) is not str or _DIGEST_PATTERN.fullmatch(self.source_digest) is None:
            raise CsvSchemaError("historical_dataset_source_digest_invalid")
        if type(self.raw_source) is not bytes or sha256(self.raw_source).hexdigest() != self.source_digest:
            raise CsvSchemaError("historical_dataset_raw_source_invalid")
        if type(self.matches) is not tuple or any(type(match) is not HistoricalMatch for match in self.matches):
            raise CsvSchemaError("historical_dataset_matches_invalid")
        seen: set[str] = set()
        for match in self.matches:
            match.__post_init__()
            if match.match_id in seen:
                raise CsvSchemaError("duplicate_match_id")
            seen.add(match.match_id)
            enriched = match.features_as_of is not None
            if (self.columns == ENRICHED_COLUMNS) != enriched:
                raise CsvSchemaError("historical_dataset_row_schema_mismatch")
        parsed_columns, parsed_matches = _parse_historical_source(self.raw_source)
        if parsed_columns != self.columns or parsed_matches != self.matches:
            raise CsvSchemaError("historical_dataset_raw_content_mismatch")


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

    def __post_init__(self) -> None:
        if self.tour not in TOURS:
            raise ArtifactUseError("rating_tour_invalid")
        _artifact_identifier(self.player_id, "rating_player_id")
        _artifact_decimal(self.overall, "rating_overall")
        if type(self.surface_ratings) is not tuple or not self.surface_ratings:
            raise ArtifactUseError("rating_surfaces_invalid")
        normalized_surfaces: list[tuple[str, Decimal]] = []
        for pair in self.surface_ratings:
            if type(pair) is not tuple or len(pair) != 2 or pair[0] not in SURFACES:
                raise ArtifactUseError("rating_surface_invalid")
            normalized_surfaces.append((pair[0], _artifact_decimal(pair[1], "rating_surface_value")))
        if tuple(normalized_surfaces) != tuple(sorted(normalized_surfaces)) or len({surface for surface, _ in normalized_surfaces}) != len(normalized_surfaces):
            raise ArtifactUseError("rating_surfaces_not_sorted_unique")
        if self.last_match_at is not None:
            object.__setattr__(self, "last_match_at", _utc(self.last_match_at, "rating_last_match_at", ArtifactUseError))
        if type(self.recent_match_times) is not tuple:
            raise ArtifactUseError("rating_recent_times_invalid")
        normalized_times = tuple(_utc(value, "rating_recent_match_at", ArtifactUseError) for value in self.recent_match_times)
        if normalized_times != tuple(sorted(normalized_times)) or (self.last_match_at is None and normalized_times) or (normalized_times and normalized_times[-1] > self.last_match_at):
            raise ArtifactUseError("rating_recent_times_invalid")
        object.__setattr__(self, "recent_match_times", normalized_times)


@dataclass(frozen=True, slots=True)
class TourModel:
    tour: str
    coefficients: tuple[Decimal, ...]
    calibration_slope: Decimal
    calibration_intercept: Decimal
    sample_count: int
    match_count: int

    def __post_init__(self) -> None:
        if self.tour not in TOURS or type(self.coefficients) is not tuple or not self.coefficients:
            raise ArtifactUseError("tour_model_invalid")
        for index, coefficient in enumerate(self.coefficients):
            _artifact_decimal(coefficient, f"tour_model_coefficient_{index}")
        _artifact_decimal(self.calibration_slope, "calibration_slope", minimum=_ZERO)
        _artifact_decimal(self.calibration_intercept, "calibration_intercept")
        sample_count = _artifact_count(self.sample_count, "tour_model_sample_count")
        match_count = _artifact_count(self.match_count, "tour_model_match_count")
        if sample_count != 2 * match_count:
            raise ArtifactUseError("tour_model_counts_inconsistent")


@dataclass(frozen=True, slots=True)
class PrematchArtifact:
    artifact_version: str
    training_kind: str
    claim_status: str
    edge_claim: bool
    cutoff: datetime
    cutoff_digest: str
    training_match_ids: tuple[str, ...]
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

    def __post_init__(self) -> None:
        if (
            self.artifact_version != ARTIFACT_VERSION
            or self.training_kind not in {"trained", "bootstrap"}
            or self.claim_status != NO_EDGE_CLAIM
            or self.edge_claim is not False
            or self.id_namespace != ID_NAMESPACE
        ):
            raise ArtifactUseError("artifact_metadata_invalid")
        object.__setattr__(self, "cutoff", _utc(self.cutoff, "artifact_cutoff", ArtifactUseError))
        if type(self.training_match_ids) is not tuple:
            raise ArtifactUseError("training_match_ids_invalid")
        for match_id in self.training_match_ids:
            _artifact_identifier(match_id, "training_match_id")
        if len(set(self.training_match_ids)) != len(self.training_match_ids):
            raise ArtifactUseError("training_match_ids_not_unique")
        expected_cutoff_digest = digest(
            "prematch_training_cutoff",
            {"cutoff": self.cutoff, "match_ids": self.training_match_ids},
        )
        if self.cutoff_digest != expected_cutoff_digest:
            raise ArtifactUseError("cutoff_digest_invalid")
        if type(self.schema_columns) is not tuple or self.schema_columns not in (BASE_COLUMNS, ENRICHED_COLUMNS):
            raise ArtifactUseError("artifact_schema_invalid")
        if self.schema_digest != _schema_digest(self.schema_columns) or self.feature_order != _feature_order(self.schema_columns):
            raise ArtifactUseError("artifact_schema_mismatch")
        if type(self.source_digests) is not tuple:
            raise ArtifactUseError("source_digests_invalid")
        for index, source_digest in enumerate(self.source_digests):
            _artifact_sha256(source_digest, f"source_digest_{index}")
        if self.source_digests != tuple(sorted(self.source_digests)) or len(set(self.source_digests)) != len(self.source_digests):
            raise ArtifactUseError("source_digests_not_sorted_unique")
        if type(self.hyperparameters) is not PrematchHyperparameters:
            raise ArtifactUseError("hyperparameters_invalid")
        try:
            self.hyperparameters.__post_init__()
        except ValueError as error:
            raise ArtifactUseError("hyperparameters_invalid") from error
        if type(self.tour_models) is not tuple or not self.tour_models or any(type(model) is not TourModel for model in self.tour_models):
            raise ArtifactUseError("tour_models_invalid")
        for model in self.tour_models:
            model.__post_init__()
            if len(model.coefficients) != len(self.feature_order) or model.calibration_intercept != _ZERO:
                raise ArtifactUseError("tour_model_schema_invalid")
        model_tours = tuple(model.tour for model in self.tour_models)
        if model_tours != tuple(sorted(model_tours)) or len(set(model_tours)) != len(model_tours):
            raise ArtifactUseError("tour_models_not_sorted_unique")
        if type(self.ratings) is not tuple or not self.ratings or any(type(rating) is not PlayerRating for rating in self.ratings):
            raise ArtifactUseError("ratings_invalid")
        for rating in self.ratings:
            rating.__post_init__()
            if rating.last_match_at is not None and rating.last_match_at >= self.cutoff:
                raise ArtifactUseError("rating_not_pre_cutoff")
            if any(played_at >= self.cutoff for played_at in rating.recent_match_times):
                raise ArtifactUseError("rating_recent_time_not_pre_cutoff")
        rating_keys = tuple((rating.tour, rating.player_id) for rating in self.ratings)
        if rating_keys != tuple(sorted(rating_keys)) or len(set(rating_keys)) != len(rating_keys):
            raise ArtifactUseError("ratings_not_sorted_unique")
        if type(self.supported_tour_surfaces) is not tuple or not self.supported_tour_surfaces:
            raise ArtifactUseError("supported_scope_invalid")
        for pair in self.supported_tour_surfaces:
            if type(pair) is not tuple or len(pair) != 2 or pair[0] not in TOURS or pair[1] not in SURFACES:
                raise ArtifactUseError("supported_scope_invalid")
        if self.supported_tour_surfaces != tuple(sorted(self.supported_tour_surfaces)) or len(set(self.supported_tour_surfaces)) != len(self.supported_tour_surfaces):
            raise ArtifactUseError("supported_scope_not_sorted_unique")
        supported_from_ratings = {
            (rating.tour, surface)
            for rating in self.ratings
            for surface, _ in rating.surface_ratings
        }
        supported_tours = {tour for tour, _ in self.supported_tour_surfaces}
        if (
            set(self.supported_tour_surfaces) != supported_from_ratings
            or set(model_tours) != supported_tours
            or {rating.tour for rating in self.ratings} != supported_tours
        ):
            raise ArtifactUseError("artifact_scope_inconsistent")
        sample_count = _artifact_count(self.sample_count, "artifact_sample_count")
        match_count = _artifact_count(self.match_count, "artifact_match_count")
        if (
            sample_count != 2 * match_count
            or len(self.training_match_ids) != match_count
            or sum(model.sample_count for model in self.tour_models) != sample_count
            or sum(model.match_count for model in self.tour_models) != match_count
        ):
            raise ArtifactUseError("artifact_counts_inconsistent")
        if self.training_kind == "bootstrap":
            if (
                self.schema_columns != BASE_COLUMNS
                or self.source_digests
                or self.training_match_ids
                or sample_count != 0
                or match_count != 0
                or any(
                    model.sample_count != 0
                    or model.match_count != 0
                    or any(coefficient != _ZERO for coefficient in model.coefficients)
                    or model.calibration_slope != _ONE
                    or model.calibration_intercept != _ZERO
                    for model in self.tour_models
                )
                or any(
                    rating.overall != self.hyperparameters.initial_rating
                    or any(value != self.hyperparameters.initial_rating for _, value in rating.surface_ratings)
                    or rating.last_match_at is not None
                    or rating.recent_match_times
                    for rating in self.ratings
                )
            ):
                raise ArtifactUseError("bootstrap_artifact_not_neutral")
        elif (
            not self.source_digests
            or not self.training_match_ids
            or match_count == 0
            or any(model.match_count == 0 for model in self.tour_models)
            or any(rating.last_match_at is None for rating in self.ratings)
        ):
            raise ArtifactUseError("trained_artifact_incomplete")
        _artifact_sha256(self.artifact_digest, "artifact_digest")
        if digest("prematch_artifact", _artifact_payload(self)) != self.artifact_digest:
            raise ArtifactUseError("artifact_digest_invalid")


@dataclass(slots=True)
class _PlayerState:
    overall: Decimal
    surfaces: dict[str, Decimal]
    match_times: list[datetime]


def _parse_historical_source(raw: bytes) -> tuple[tuple[str, ...], tuple[HistoricalMatch, ...]]:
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
        if values["is_doubles"] != "false" or values["best_of"] != "3":
            raise CsvSchemaError(f"row_{row_number}_eligibility_invalid")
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
            is_doubles=False,
            best_of=3,
            player_a_id=player_a,
            player_b_id=player_b,
            winner_id=winner,
            **optional,
        ))
    return columns, tuple(matches)


def parse_historical_csv(raw: bytes) -> HistoricalDataset:
    """Parse one of the two exact normalized CSV schemas.

    The base schema has only match results. The enriched schema is an all-or-none
    extension with one explicit pre-start timestamp for ranks and aggregate
    service/return rates. Headers may not be reordered or extended.  The raw
    bytes remain attached so every later training boundary can reparse them and
    prove that the typed rows still match their advertised SHA-256 source.
    """
    columns, matches = _parse_historical_source(raw)
    return HistoricalDataset(
        id_namespace=ID_NAMESPACE,
        columns=columns,
        schema_digest=_schema_digest(columns),
        source_digest=sha256(raw).hexdigest(),
        raw_source=raw,
        matches=matches,
    )


def _validate_training_dataset(dataset: object) -> HistoricalDataset:
    if type(dataset) is not HistoricalDataset:
        raise PrematchTrainingError("training_dataset_invalid")
    try:
        dataset.__post_init__()
    except ValueError as error:
        raise PrematchTrainingError("training_dataset_invalid") from error
    return dataset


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
    _validate_training_dataset(dataset)
    return _replay(dataset, cutoff_at, hyperparameters)[0]


def _artifact_payload(artifact: PrematchArtifact) -> dict[str, object]:
    return {
        "artifact_version": artifact.artifact_version,
        "training_kind": artifact.training_kind,
        "claim_status": artifact.claim_status,
        "edge_claim": artifact.edge_claim,
        "cutoff": artifact.cutoff,
        "cutoff_digest": artifact.cutoff_digest,
        "training_match_ids": artifact.training_match_ids,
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
    return PrematchArtifact(
        artifact_digest=digest("prematch_artifact", values),
        **values,  # type: ignore[arg-type]
    )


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
    _validate_training_dataset(dataset)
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
    training_match_ids = tuple(example.match_id for example in examples)
    cutoff_digest = digest("prematch_training_cutoff", {"cutoff": cutoff_at, "match_ids": training_match_ids})
    return _make_artifact(
        artifact_version=ARTIFACT_VERSION,
        training_kind="trained",
        claim_status=NO_EDGE_CLAIM,
        edge_claim=False,
        cutoff=cutoff_at,
        cutoff_digest=cutoff_digest,
        training_match_ids=training_match_ids,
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
        training_match_ids=(),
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
    artifact.__post_init__()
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
