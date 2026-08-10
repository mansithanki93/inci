"""Strict, canonical JSON files for paper-lab operator inputs and artifacts."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import tempfile

from .adaptive import AdaptiveArtifact
from .canonical import canonical_json_bytes, digest, to_primitive
from .contracts import Binding
from .match_setup import (
    ApprovalPointer,
    MatchProposal,
    StateIdentity,
    WorkspaceManifest,
)
from .prematch import (
    PlayerRating,
    PrematchArtifact,
    PrematchHyperparameters,
    TourModel,
)
from .report import EvaluationReport, FutureTestCohortPlan
from .training import (
    FeatureNormalization,
    HeadSelection,
    LinearHead,
    MatchPartitions,
    ModelArtifacts,
    TradeHorizonModel,
    TradeValueArtifact,
    TrainingResult,
)


MAX_OPERATOR_JSON_BYTES = 32 * 1024 * 1024
_UTC = timezone.utc


class OperatorJsonError(ValueError):
    """A local operator file is ambiguous, corrupt, or has the wrong type."""


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    output: dict[str, object] = {}
    for key, value in pairs:
        if key in output:
            raise OperatorJsonError("operator_json_duplicate_key")
        output[key] = value
    return output


def _reject_float(_value: str) -> object:
    raise OperatorJsonError("operator_json_float_forbidden")


def _reject_constant(_value: str) -> object:
    raise OperatorJsonError("operator_json_constant_forbidden")


def load_plain_json(path: Path | str) -> object:
    """Load canonical JSON with duplicate keys and floating numbers rejected."""
    source = Path(path)
    try:
        raw = source.read_bytes()
    except OSError as error:
        raise OperatorJsonError("operator_json_unavailable") from error
    if not raw or len(raw) > MAX_OPERATOR_JSON_BYTES:
        raise OperatorJsonError("operator_json_size_invalid")
    try:
        text = raw.decode("ascii")
        return json.loads(
            text,
            object_pairs_hook=_object,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
        )
    except OperatorJsonError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OperatorJsonError("operator_json_invalid") from None


def _kind(value: object) -> str:
    if type(value) is MatchProposal:
        return "match_proposal"
    if type(value) is WorkspaceManifest:
        return "workspace_manifest"
    if type(value) is ApprovalPointer:
        return "approval_pointer"
    if type(value) is StateIdentity:
        return "workspace_state_identity"
    if type(value) is Binding:
        return "binding"
    if type(value) is PrematchArtifact:
        return "prematch_artifact"
    if type(value) is AdaptiveArtifact:
        return "adaptive_artifact"
    if type(value) is TradeValueArtifact:
        return "trade_value_artifact"
    if type(value) is TrainingResult:
        return "training_result"
    if type(value) is FutureTestCohortPlan:
        return "future_test_cohort"
    if type(value) is EvaluationReport:
        return "evaluation_report"
    raise OperatorJsonError("operator_json_type_unsupported")


def write_operator_json(
    path: Path | str,
    value: object,
    *,
    temporary_directory: Path | str | None = None,
) -> None:
    """Atomically write one typed value with an independent envelope digest."""
    kind = _kind(value)
    payload = to_primitive(value)
    envelope = {
        "kind": kind,
        "payload": payload,
        "payload_digest": digest(
            "operator_json_payload", {"kind": kind, "payload": payload},
        ),
    }
    encoded = canonical_json_bytes(envelope) + b"\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    stage_parent = target.parent if temporary_directory is None else Path(temporary_directory)
    try:
        if (
            not stage_parent.is_dir()
            or stage_parent.is_symlink()
            or stage_parent.stat().st_dev != target.parent.stat().st_dev
        ):
            raise OperatorJsonError("operator_json_stage_invalid")
    except OSError as error:
        raise OperatorJsonError("operator_json_stage_invalid") from error
    descriptor, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=stage_parent)
    stage = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if stream.write(encoded) != len(encoded):
                raise OSError("short_operator_json_write")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            stage.unlink()
        except OSError:
            pass
        raise


def _envelope(path: Path | str, expected_kind: str) -> dict[str, object]:
    value = load_plain_json(path)
    if type(value) is not dict or set(value) != {"kind", "payload", "payload_digest"}:
        raise OperatorJsonError("operator_json_envelope_invalid")
    if value["kind"] != expected_kind or type(value["payload"]) is not dict:
        raise OperatorJsonError("operator_json_kind_invalid")
    expected = digest(
        "operator_json_payload",
        {"kind": value["kind"], "payload": value["payload"]},
    )
    if value["payload_digest"] != expected:
        raise OperatorJsonError("operator_json_digest_invalid")
    if Path(path).read_bytes() != canonical_json_bytes(value) + b"\n":
        raise OperatorJsonError("operator_json_not_canonical")
    return value["payload"]  # type: ignore[return-value]


def _mapping(value: object, keys: set[str], name: str) -> dict[str, object]:
    if type(value) is not dict or set(value) != keys:
        raise OperatorJsonError(f"{name}_schema_invalid")
    return value


def _sequence(value: object, name: str) -> tuple[object, ...]:
    if type(value) is not list:
        raise OperatorJsonError(f"{name}_invalid")
    return tuple(value)


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not str:
        raise OperatorJsonError(f"{name}_invalid")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        raise OperatorJsonError(f"{name}_invalid") from None
    if not parsed.is_finite():
        raise OperatorJsonError(f"{name}_invalid")
    return parsed


def parse_utc(value: object, name: str) -> datetime:
    if type(value) is not str or not value.endswith("Z"):
        raise OperatorJsonError(f"{name}_invalid")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise OperatorJsonError(f"{name}_invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise OperatorJsonError(f"{name}_invalid")
    return parsed.astimezone(_UTC)


_BINDING_FIELDS = {
    "record_id", "provider_id_namespace", "match_id", "player_a_name",
    "event_ticker", "player_a_ticker", "player_b_ticker", "player_a_id",
    "player_b_name", "player_b_id", "model_id_namespace", "model_player_a_id",
    "model_player_b_id", "tour", "surface", "scheduled_at", "reviewed_at",
    "reviewed_by", "reviewed_digest",
}
_BINDING_SPEC_FIELDS = _BINDING_FIELDS - {"record_id", "reviewed_digest"}


def load_binding_spec(path: Path | str) -> Binding:
    """Create a digest-bound reviewed binding from one strict local JSON spec."""
    row = _mapping(load_plain_json(path), _BINDING_SPEC_FIELDS, "binding_spec")
    values = dict(row)
    values["scheduled_at"] = parse_utc(values["scheduled_at"], "scheduled_at")
    values["reviewed_at"] = parse_utc(values["reviewed_at"], "reviewed_at")
    try:
        return Binding.create(**values)  # type: ignore[arg-type]
    except ValueError as error:
        raise OperatorJsonError("binding_spec_invalid") from error


def load_binding(path: Path | str) -> Binding:
    row = _mapping(_envelope(path, "binding"), _BINDING_FIELDS, "binding")
    values = dict(row)
    values["scheduled_at"] = parse_utc(values["scheduled_at"], "scheduled_at")
    values["reviewed_at"] = parse_utc(values["reviewed_at"], "reviewed_at")
    try:
        binding = Binding(**values)  # type: ignore[arg-type]
        binding.__post_init__()
        return binding
    except ValueError as error:
        raise OperatorJsonError("binding_invalid") from error


def load_match_proposal(path: Path | str) -> MatchProposal:
    try:
        payload = _envelope(path, "match_proposal")
        proposal = MatchProposal.from_dict(payload)
    except ValueError as error:
        raise OperatorJsonError("match_proposal_invalid") from error
    if payload != to_primitive(proposal):
        raise OperatorJsonError("match_proposal_not_canonical")
    return proposal


def load_workspace_manifest(path: Path | str) -> WorkspaceManifest:
    try:
        payload = _envelope(path, "workspace_manifest")
        manifest = WorkspaceManifest.from_dict(payload)
    except ValueError as error:
        raise OperatorJsonError("workspace_manifest_invalid") from error
    if payload != to_primitive(manifest):
        raise OperatorJsonError("workspace_manifest_not_canonical")
    return manifest


def load_approval_pointer(path: Path | str) -> ApprovalPointer:
    try:
        payload = _envelope(path, "approval_pointer")
        pointer = ApprovalPointer.from_dict(payload)
    except ValueError as error:
        raise OperatorJsonError("approval_pointer_invalid") from error
    if payload != to_primitive(pointer):
        raise OperatorJsonError("approval_pointer_not_canonical")
    return pointer


def load_state_identity(path: Path | str) -> StateIdentity:
    try:
        payload = _envelope(path, "workspace_state_identity")
        identity = StateIdentity.from_dict(payload)
    except ValueError as error:
        raise OperatorJsonError("workspace_state_identity_invalid") from error
    if payload != to_primitive(identity):
        raise OperatorJsonError("workspace_state_identity_not_canonical")
    return identity


_PREMATCH_FIELDS = {
    "artifact_version", "training_kind", "claim_status", "edge_claim", "cutoff",
    "cutoff_digest", "training_match_ids", "id_namespace", "schema_columns",
    "schema_digest", "source_digests", "feature_order", "tour_models",
    "hyperparameters", "ratings", "supported_tour_surfaces", "sample_count",
    "match_count", "artifact_digest",
}
_HYPERPARAMETER_DECIMALS = {
    "initial_rating", "k_factor", "elo_scale", "logistic_l2",
    "logistic_learning_rate", "calibration_l2", "calibration_learning_rate",
}
_HYPERPARAMETER_INTS = {
    "recent_window_days", "max_inactivity_days", "logistic_iterations",
    "calibration_iterations",
}


def _prematch_hyperparameters(value: object) -> PrematchHyperparameters:
    row = _mapping(value, _HYPERPARAMETER_DECIMALS | _HYPERPARAMETER_INTS, "hyperparameters")
    values = {
        key: _decimal(item, key) if key in _HYPERPARAMETER_DECIMALS else item
        for key, item in row.items()
    }
    try:
        return PrematchHyperparameters(**values)  # type: ignore[arg-type]
    except ValueError as error:
        raise OperatorJsonError("hyperparameters_invalid") from error


def _tour_model(value: object) -> TourModel:
    row = _mapping(value, {
        "tour", "coefficients", "calibration_slope", "calibration_intercept",
        "sample_count", "match_count",
    }, "tour_model")
    return TourModel(
        tour=row["tour"],  # type: ignore[arg-type]
        coefficients=tuple(_decimal(item, "coefficient") for item in _sequence(row["coefficients"], "coefficients")),
        calibration_slope=_decimal(row["calibration_slope"], "calibration_slope"),
        calibration_intercept=_decimal(row["calibration_intercept"], "calibration_intercept"),
        sample_count=row["sample_count"],  # type: ignore[arg-type]
        match_count=row["match_count"],  # type: ignore[arg-type]
    )


def _rating(value: object) -> PlayerRating:
    row = _mapping(value, {
        "tour", "player_id", "overall", "surface_ratings", "last_match_at",
        "recent_match_times",
    }, "rating")
    surfaces = tuple(
        (pair[0], _decimal(pair[1], "surface_rating"))
        for pair in _sequence(row["surface_ratings"], "surface_ratings")
        if type(pair) is list and len(pair) == 2
    )
    if len(surfaces) != len(row["surface_ratings"]):  # type: ignore[arg-type]
        raise OperatorJsonError("surface_ratings_invalid")
    return PlayerRating(
        tour=row["tour"],  # type: ignore[arg-type]
        player_id=row["player_id"],  # type: ignore[arg-type]
        overall=_decimal(row["overall"], "rating_overall"),
        surface_ratings=surfaces,
        last_match_at=None if row["last_match_at"] is None else parse_utc(row["last_match_at"], "last_match_at"),
        recent_match_times=tuple(parse_utc(item, "recent_match_at") for item in _sequence(row["recent_match_times"], "recent_match_times")),
    )


def _tour_surfaces(value: object) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for pair in _sequence(value, "supported_tour_surfaces"):
        if (
            type(pair) is not list
            or len(pair) != 2
            or type(pair[0]) is not str
            or type(pair[1]) is not str
        ):
            raise OperatorJsonError("supported_tour_surfaces_invalid")
        pairs.append((pair[0], pair[1]))
    return tuple(pairs)


def load_prematch_artifact(path: Path | str) -> PrematchArtifact:
    row = _mapping(_envelope(path, "prematch_artifact"), _PREMATCH_FIELDS, "prematch_artifact")
    try:
        artifact = PrematchArtifact(
            artifact_version=row["artifact_version"],  # type: ignore[arg-type]
            training_kind=row["training_kind"],  # type: ignore[arg-type]
            claim_status=row["claim_status"],  # type: ignore[arg-type]
            edge_claim=row["edge_claim"],  # type: ignore[arg-type]
            cutoff=parse_utc(row["cutoff"], "cutoff"),
            cutoff_digest=row["cutoff_digest"],  # type: ignore[arg-type]
            training_match_ids=tuple(_sequence(row["training_match_ids"], "training_match_ids")),  # type: ignore[arg-type]
            id_namespace=row["id_namespace"],  # type: ignore[arg-type]
            schema_columns=tuple(_sequence(row["schema_columns"], "schema_columns")),  # type: ignore[arg-type]
            schema_digest=row["schema_digest"],  # type: ignore[arg-type]
            source_digests=tuple(_sequence(row["source_digests"], "source_digests")),  # type: ignore[arg-type]
            feature_order=tuple(_sequence(row["feature_order"], "feature_order")),  # type: ignore[arg-type]
            tour_models=tuple(_tour_model(item) for item in _sequence(row["tour_models"], "tour_models")),
            hyperparameters=_prematch_hyperparameters(row["hyperparameters"]),
            ratings=tuple(_rating(item) for item in _sequence(row["ratings"], "ratings")),
            supported_tour_surfaces=_tour_surfaces(row["supported_tour_surfaces"]),
            sample_count=row["sample_count"],  # type: ignore[arg-type]
            match_count=row["match_count"],  # type: ignore[arg-type]
            artifact_digest=row["artifact_digest"],  # type: ignore[arg-type]
        )
        artifact.__post_init__()
        return artifact
    except ValueError as error:
        raise OperatorJsonError("prematch_artifact_invalid") from error


_ADAPTIVE_FIELDS = {
    "artifact_version", "training_kind", "claim_status", "edge_claim", "cutoff",
    "source_digests", "feature_order", "coefficients", "point_coefficients",
    "artifact_digest",
}


def load_adaptive_artifact(path: Path | str) -> AdaptiveArtifact:
    return _adaptive_artifact(_envelope(path, "adaptive_artifact"))


def _adaptive_artifact(value: object) -> AdaptiveArtifact:
    row = _mapping(value, _ADAPTIVE_FIELDS, "adaptive_artifact")
    try:
        artifact = AdaptiveArtifact(
            artifact_version=row["artifact_version"],  # type: ignore[arg-type]
            training_kind=row["training_kind"],  # type: ignore[arg-type]
            claim_status=row["claim_status"],  # type: ignore[arg-type]
            edge_claim=row["edge_claim"],  # type: ignore[arg-type]
            cutoff=parse_utc(row["cutoff"], "cutoff"),
            source_digests=tuple(_sequence(row["source_digests"], "source_digests")),  # type: ignore[arg-type]
            feature_order=tuple(_sequence(row["feature_order"], "feature_order")),  # type: ignore[arg-type]
            coefficients=tuple(_decimal(item, "coefficient") for item in _sequence(row["coefficients"], "coefficients")),
            point_coefficients=tuple(_decimal(item, "point_coefficient") for item in _sequence(row["point_coefficients"], "point_coefficients")),
            artifact_digest=row["artifact_digest"],  # type: ignore[arg-type]
        )
        artifact.__post_init__()
        return artifact
    except ValueError as error:
        raise OperatorJsonError("adaptive_artifact_invalid") from error


def _head_selection(value: object) -> HeadSelection:
    row = _mapping(value, {"head_name", "objective", "chosen_l2", "validation_scores"}, "selection")
    scores: list[tuple[Decimal, Decimal]] = []
    for pair in _sequence(row["validation_scores"], "validation_scores"):
        if type(pair) is not list or len(pair) != 2:
            raise OperatorJsonError("validation_scores_invalid")
        scores.append((_decimal(pair[0], "validation_candidate"), _decimal(pair[1], "validation_score")))
    return HeadSelection(
        head_name=row["head_name"],  # type: ignore[arg-type]
        objective=row["objective"],  # type: ignore[arg-type]
        chosen_l2=_decimal(row["chosen_l2"], "chosen_l2"),
        validation_scores=tuple(scores),
    )


def _linear_head(value: object) -> LinearHead:
    row = _mapping(value, {"coefficients", "intercept"}, "linear_head")
    return LinearHead(
        tuple(_decimal(item, "coefficient") for item in _sequence(row["coefficients"], "coefficients")),
        _decimal(row["intercept"], "intercept"),
    )


def _horizon_model(value: object) -> TradeHorizonModel:
    row = _mapping(value, {
        "horizon_seconds", "profit_head", "pnl_head", "no_fill_head", "censor_head",
        "classification_sample_count", "classification_match_count", "pnl_sample_count",
        "pnl_match_count",
    }, "horizon_model")
    return TradeHorizonModel(
        horizon_seconds=row["horizon_seconds"],  # type: ignore[arg-type]
        profit_head=_linear_head(row["profit_head"]),
        pnl_head=_linear_head(row["pnl_head"]),
        no_fill_head=_linear_head(row["no_fill_head"]),
        censor_head=_linear_head(row["censor_head"]),
        classification_sample_count=row["classification_sample_count"],  # type: ignore[arg-type]
        classification_match_count=row["classification_match_count"],  # type: ignore[arg-type]
        pnl_sample_count=row["pnl_sample_count"],  # type: ignore[arg-type]
        pnl_match_count=row["pnl_match_count"],  # type: ignore[arg-type]
    )


_TRADE_FIELDS = {
    "artifact_version", "training_kind", "claim_status", "edge_claim", "cutoff",
    "source_digest", "feature_order", "normalization", "horizon_models",
    "selections", "sample_count", "match_count", "artifact_digest",
}


def load_trade_value_artifact(path: Path | str) -> TradeValueArtifact:
    return _trade_value_artifact(_envelope(path, "trade_value_artifact"))


def _trade_value_artifact(value: object) -> TradeValueArtifact:
    row = _mapping(value, _TRADE_FIELDS, "trade_artifact")
    normalization = _mapping(row["normalization"], {"means", "scales"}, "normalization")
    try:
        artifact = TradeValueArtifact(
            artifact_version=row["artifact_version"],  # type: ignore[arg-type]
            training_kind=row["training_kind"],  # type: ignore[arg-type]
            claim_status=row["claim_status"],  # type: ignore[arg-type]
            edge_claim=row["edge_claim"],  # type: ignore[arg-type]
            cutoff=parse_utc(row["cutoff"], "cutoff"),
            source_digest=row["source_digest"],  # type: ignore[arg-type]
            feature_order=tuple(_sequence(row["feature_order"], "feature_order")),  # type: ignore[arg-type]
            normalization=FeatureNormalization(
                means=tuple(_decimal(item, "normalization_mean") for item in _sequence(normalization["means"], "normalization_means")),
                scales=tuple(_decimal(item, "normalization_scale") for item in _sequence(normalization["scales"], "normalization_scales")),
            ),
            horizon_models=tuple(_horizon_model(item) for item in _sequence(row["horizon_models"], "horizon_models")),
            selections=tuple(_head_selection(item) for item in _sequence(row["selections"], "selections")),
            sample_count=row["sample_count"],  # type: ignore[arg-type]
            match_count=row["match_count"],  # type: ignore[arg-type]
            artifact_digest=row["artifact_digest"],  # type: ignore[arg-type]
        )
        artifact.__post_init__()
        return artifact
    except ValueError as error:
        raise OperatorJsonError("trade_value_artifact_invalid") from error


_MODEL_FIELDS = {
    "artifact_version", "training_kind", "claim_status", "edge_claim",
    "partition_digest", "input_digest", "selections", "adaptive", "trade_value",
    "adaptive_sample_count", "adaptive_match_count", "artifact_digest",
}


def _model_artifacts(value: object) -> ModelArtifacts:
    row = _mapping(value, _MODEL_FIELDS, "model_artifacts")
    try:
        artifacts = ModelArtifacts(
            artifact_version=row["artifact_version"],  # type: ignore[arg-type]
            training_kind=row["training_kind"],  # type: ignore[arg-type]
            claim_status=row["claim_status"],  # type: ignore[arg-type]
            edge_claim=row["edge_claim"],  # type: ignore[arg-type]
            partition_digest=row["partition_digest"],  # type: ignore[arg-type]
            input_digest=row["input_digest"],  # type: ignore[arg-type]
            selections=tuple(_head_selection(item) for item in _sequence(row["selections"], "selections")),
            adaptive=_adaptive_artifact(row["adaptive"]),
            trade_value=_trade_value_artifact(row["trade_value"]),
            adaptive_sample_count=row["adaptive_sample_count"],  # type: ignore[arg-type]
            adaptive_match_count=row["adaptive_match_count"],  # type: ignore[arg-type]
            artifact_digest=row["artifact_digest"],  # type: ignore[arg-type]
        )
        artifacts.__post_init__()
        return artifacts
    except ValueError as error:
        raise OperatorJsonError("model_artifacts_invalid") from error


def load_training_result(path: Path | str) -> TrainingResult:
    row = _mapping(
        _envelope(path, "training_result"),
        {"partitions", "artifacts", "selections"},
        "training_result",
    )
    partitions = _mapping(
        row["partitions"],
        {"train_match_ids", "validation_match_ids", "test_match_ids", "partition_digest"},
        "partitions",
    )
    try:
        result = TrainingResult(
            partitions=MatchPartitions(
                train_match_ids=tuple(_sequence(partitions["train_match_ids"], "train_match_ids")),  # type: ignore[arg-type]
                validation_match_ids=tuple(_sequence(partitions["validation_match_ids"], "validation_match_ids")),  # type: ignore[arg-type]
                test_match_ids=tuple(_sequence(partitions["test_match_ids"], "test_match_ids")),  # type: ignore[arg-type]
                partition_digest=partitions["partition_digest"],  # type: ignore[arg-type]
            ),
            artifacts=_model_artifacts(row["artifacts"]),
            selections=tuple(_head_selection(item) for item in _sequence(row["selections"], "selections")),
        )
        result.__post_init__()
        return result
    except ValueError as error:
        raise OperatorJsonError("training_result_invalid") from error


def load_future_test_cohort(path: Path | str) -> FutureTestCohortPlan:
    row = _mapping(
        _envelope(path, "future_test_cohort"),
        {
            "artifact_digest", "artifact_digests", "training_input_digest",
            "development_match_ids", "candidate_cutoff", "planned_at", "matches",
            "claim_status", "edge_claim", "cohort_digest",
        },
        "future_test_cohort",
    )
    artifact_digests: list[tuple[str, str]] = []
    for pair in _sequence(row["artifact_digests"], "artifact_digests"):
        if type(pair) is not list or len(pair) != 2:
            raise OperatorJsonError("artifact_digests_invalid")
        artifact_digests.append((pair[0], pair[1]))  # type: ignore[arg-type]
    matches: list[tuple[str, datetime]] = []
    for pair in _sequence(row["matches"], "matches"):
        if type(pair) is not list or len(pair) != 2:
            raise OperatorJsonError("cohort_matches_invalid")
        matches.append((pair[0], parse_utc(pair[1], "cohort_match_start")))  # type: ignore[arg-type]
    try:
        plan = FutureTestCohortPlan(
            artifact_digest=row["artifact_digest"],  # type: ignore[arg-type]
            artifact_digests=tuple(artifact_digests),
            training_input_digest=row["training_input_digest"],  # type: ignore[arg-type]
            development_match_ids=tuple(_sequence(row["development_match_ids"], "development_match_ids")),  # type: ignore[arg-type]
            candidate_cutoff=parse_utc(row["candidate_cutoff"], "candidate_cutoff"),
            planned_at=parse_utc(row["planned_at"], "planned_at"),
            matches=tuple(matches),
            claim_status=row["claim_status"],  # type: ignore[arg-type]
            edge_claim=row["edge_claim"],  # type: ignore[arg-type]
            cohort_digest=row["cohort_digest"],  # type: ignore[arg-type]
        )
        plan.__post_init__()
        return plan
    except ValueError as error:
        raise OperatorJsonError("future_test_cohort_invalid") from error


def _evaluation_report(value: object) -> EvaluationReport:
    row = _mapping(
        value,
        {
            "record_id", "artifact_digest", "cohort_digest", "raw_evidence_digest",
            "test_input_digest", "generated_at", "cohort_match_count",
            "adaptive_sample_count", "adaptive_match_count", "trade_sample_count",
            "trade_match_count", "metrics", "report_digest",
        },
        "evaluation_report",
    )
    metrics: list[tuple[str, Decimal]] = []
    for pair in _sequence(row["metrics"], "metrics"):
        if type(pair) is not list or len(pair) != 2:
            raise OperatorJsonError("report_metrics_invalid")
        metrics.append((pair[0], _decimal(pair[1], "report_metric")))  # type: ignore[arg-type]
    try:
        report = EvaluationReport(
            record_id=row["record_id"],  # type: ignore[arg-type]
            artifact_digest=row["artifact_digest"],  # type: ignore[arg-type]
            cohort_digest=row["cohort_digest"],  # type: ignore[arg-type]
            raw_evidence_digest=row["raw_evidence_digest"],  # type: ignore[arg-type]
            test_input_digest=row["test_input_digest"],  # type: ignore[arg-type]
            generated_at=parse_utc(row["generated_at"], "generated_at"),
            cohort_match_count=row["cohort_match_count"],  # type: ignore[arg-type]
            adaptive_sample_count=row["adaptive_sample_count"],  # type: ignore[arg-type]
            adaptive_match_count=row["adaptive_match_count"],  # type: ignore[arg-type]
            trade_sample_count=row["trade_sample_count"],  # type: ignore[arg-type]
            trade_match_count=row["trade_match_count"],  # type: ignore[arg-type]
            metrics=tuple(metrics),
            report_digest=row["report_digest"],  # type: ignore[arg-type]
        )
        report.__post_init__()
        return report
    except ValueError as error:
        raise OperatorJsonError("evaluation_report_invalid") from error


def load_evaluation_report(path: Path | str) -> EvaluationReport:
    return _evaluation_report(_envelope(path, "evaluation_report"))


def load_ledger_evaluation_report(path: Path | str) -> EvaluationReport:
    """Load the ledger's canonical raw report after an output-write crash."""
    value = load_plain_json(path)
    if Path(path).read_bytes() != canonical_json_bytes(value) + b"\n":
        raise OperatorJsonError("operator_json_not_canonical")
    return _evaluation_report(value)
