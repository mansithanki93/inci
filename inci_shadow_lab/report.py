"""One-time unseen-match evaluation and deterministic research reporting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import os
from pathlib import Path
import random
import tempfile

from .adaptive import ADAPTIVE_FEATURE_ORDER, POINT_FEATURE_ORDER
from .canonical import canonical_json_bytes, digest, record_id
from .contracts import LabelStatus, PlayerSide
from .math_model import linear_score, sigmoid
from .training import (
    HORIZONS,
    CompletedMatchInput,
    TrainingDataset,
    TrainingResult,
    _pins,
    _validate_dataset,
    predict_adaptive_match,
    predict_trade,
)


class ReportError(ValueError):
    """Raised when unseen evaluation is repeated or lacks valid evidence."""


_ZERO = Decimal("0")
_ONE = Decimal("1")
_PRECISION = 50
_NO_EDGE_CLAIM = "NO_EDGE_CLAIM"


def _digest_value(value: object, name: str) -> str:
    if type(value) is not str or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ReportError(f"{name}_invalid")
    return value


def _utc(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ReportError(f"{name}_must_be_utc")
    return value.astimezone(timezone.utc)


def _mean(values: tuple[Decimal, ...]) -> Decimal:
    if not values:
        raise ReportError("metric_samples_missing")
    return sum(values, _ZERO) / Decimal(len(values))


def cluster_bootstrap_interval(
    values: tuple[tuple[str, Decimal], ...],
    *,
    iterations: int,
    seed: int,
) -> tuple[Decimal, Decimal]:
    """Return a 95% interval by resampling independent match-cluster means."""
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        return _cluster_bootstrap_interval_in_context(values, iterations=iterations, seed=seed)


def _cluster_bootstrap_interval_in_context(
    values: tuple[tuple[str, Decimal], ...],
    *,
    iterations: int,
    seed: int,
) -> tuple[Decimal, Decimal]:
    if type(values) is not tuple or not values or type(iterations) is not int or iterations < 1 or type(seed) is not int:
        raise ReportError("bootstrap_inputs_invalid")
    grouped: dict[str, list[Decimal]] = defaultdict(list)
    for match_id, value in values:
        if type(match_id) is not str or not match_id or type(value) is not Decimal or not value.is_finite():
            raise ReportError("bootstrap_values_invalid")
        grouped[match_id].append(value)
    cluster_means = tuple(_mean(tuple(grouped[match_id])) for match_id in sorted(grouped))
    generator = random.Random(seed)
    samples: list[Decimal] = []
    for _ in range(iterations):
        selected = tuple(cluster_means[generator.randrange(len(cluster_means))] for _ in cluster_means)
        samples.append(_mean(selected))
    samples.sort()
    lower_index = int(Decimal("0.025") * Decimal(len(samples) - 1))
    upper_index = int(Decimal("0.975") * Decimal(len(samples) - 1))
    return samples[lower_index], samples[upper_index]


@dataclass(frozen=True, slots=True)
class FutureTestCohortPlan:
    artifact_digest: str
    artifact_digests: tuple[tuple[str, str], ...]
    training_input_digest: str
    development_match_ids: tuple[str, ...]
    candidate_cutoff: datetime
    planned_at: datetime
    matches: tuple[tuple[str, datetime], ...]
    claim_status: str
    edge_claim: bool
    cohort_digest: str

    def __post_init__(self) -> None:
        _digest_value(self.artifact_digest, "artifact_digest")
        _digest_value(self.training_input_digest, "training_input_digest")
        try:
            pins = _pins(self.artifact_digests)
        except ValueError as error:
            raise ReportError("cohort_artifact_pins_invalid") from error
        if dict(pins)["adaptive"] == dict(pins)["trade_value"]:
            raise ReportError("cohort_artifact_pins_invalid")
        cutoff = _utc(self.candidate_cutoff, "candidate_cutoff")
        planned = _utc(self.planned_at, "planned_at")
        object.__setattr__(self, "candidate_cutoff", cutoff)
        object.__setattr__(self, "planned_at", planned)
        if planned <= cutoff:
            raise ReportError("cohort_not_planned_after_artifact")
        if (
            type(self.development_match_ids) is not tuple
            or not self.development_match_ids
            or tuple(sorted(self.development_match_ids)) != self.development_match_ids
            or len(set(self.development_match_ids)) != len(self.development_match_ids)
            or any(type(match_id) is not str or not match_id for match_id in self.development_match_ids)
        ):
            raise ReportError("development_match_ids_invalid")
        if type(self.matches) is not tuple or not self.matches:
            raise ReportError("cohort_matches_invalid")
        normalized: list[tuple[str, datetime]] = []
        for item in self.matches:
            if type(item) is not tuple or len(item) != 2 or type(item[0]) is not str or not item[0]:
                raise ReportError("cohort_matches_invalid")
            normalized.append((item[0], _utc(item[1], "cohort_match_start")))
        normalized_tuple = tuple(normalized)
        if (
            normalized_tuple != tuple(sorted(normalized_tuple, key=lambda item: (item[1], item[0])))
            or len({match_id for match_id, _ in normalized_tuple}) != len(normalized_tuple)
            or set(self.development_match_ids) & {match_id for match_id, _ in normalized_tuple}
            or any(not (cutoff < planned < started_at) for _, started_at in normalized_tuple)
        ):
            raise ReportError("cohort_matches_invalid")
        object.__setattr__(self, "matches", normalized_tuple)
        if self.claim_status != _NO_EDGE_CLAIM or self.edge_claim is not False:
            raise ReportError("cohort_claim_invalid")
        payload = {
            "artifact_digest": self.artifact_digest,
            "artifact_digests": self.artifact_digests,
            "training_input_digest": self.training_input_digest,
            "development_match_ids": self.development_match_ids,
            "candidate_cutoff": self.candidate_cutoff,
            "planned_at": self.planned_at,
            "matches": self.matches,
            "claim_status": self.claim_status,
            "edge_claim": self.edge_claim,
        }
        if _digest_value(self.cohort_digest, "cohort_digest") != digest("future_test_cohort", payload):
            raise ReportError("cohort_digest_invalid")

    @classmethod
    def create(
        cls,
        *,
        result: TrainingResult,
        artifact_digests: tuple[tuple[str, str], ...],
        planned_at: datetime,
        matches: tuple[tuple[str, datetime], ...],
    ) -> "FutureTestCohortPlan":
        if type(result) is not TrainingResult:
            raise ReportError("cohort_training_result_invalid")
        try:
            result.__post_init__()
            pins = _pins(artifact_digests)
        except ValueError as error:
            raise ReportError("cohort_training_result_invalid") from error
        by_name = dict(pins)
        if (
            by_name["adaptive"] != result.artifacts.adaptive.artifact_digest
            or by_name["trade_value"] != result.artifacts.trade_value.artifact_digest
        ):
            raise ReportError("cohort_candidate_pins_mismatch")
        values = {
            "artifact_digest": result.artifacts.artifact_digest,
            "artifact_digests": pins,
            "training_input_digest": result.artifacts.input_digest,
            "development_match_ids": tuple(sorted(
                result.partitions.train_match_ids
                + result.partitions.validation_match_ids
                + result.partitions.test_match_ids
            )),
            "candidate_cutoff": result.artifacts.adaptive.cutoff,
            "planned_at": _utc(planned_at, "planned_at"),
            "matches": matches,
            "claim_status": _NO_EDGE_CLAIM,
            "edge_claim": False,
        }
        return cls(cohort_digest=digest("future_test_cohort", values), **values)


@dataclass(frozen=True, slots=True)
class LabelReadIntent:
    """Durable pre-label-read binding for one candidate/cohort/raw tape."""

    artifact_digest: str
    cohort_digest: str
    raw_evidence_digest: str
    raw_evidence_sealed_at: datetime
    intended_at: datetime
    intent_digest: str

    def __post_init__(self) -> None:
        _digest_value(self.artifact_digest, "intent_artifact_digest")
        _digest_value(self.cohort_digest, "intent_cohort_digest")
        _digest_value(self.raw_evidence_digest, "raw_evidence_digest")
        raw_sealed = _utc(self.raw_evidence_sealed_at, "raw_evidence_sealed_at")
        intended = _utc(self.intended_at, "label_read_intended_at")
        object.__setattr__(self, "raw_evidence_sealed_at", raw_sealed)
        object.__setattr__(self, "intended_at", intended)
        if raw_sealed >= intended:
            raise ReportError("label_read_intent_order_invalid")
        payload = {
            "artifact_digest": self.artifact_digest,
            "cohort_digest": self.cohort_digest,
            "raw_evidence_digest": self.raw_evidence_digest,
            "raw_evidence_sealed_at": self.raw_evidence_sealed_at,
            "intended_at": self.intended_at,
        }
        if _digest_value(self.intent_digest, "label_read_intent_digest") != digest("label_read_intent", payload):
            raise ReportError("label_read_intent_digest_invalid")


@dataclass(frozen=True, slots=True)
class SealedTestEvidence:
    plan: FutureTestCohortPlan
    label_read_intent: LabelReadIntent
    sealed_at: datetime
    matches: tuple[CompletedMatchInput, ...]
    input_digest: str
    evidence_digest: str

    def __post_init__(self) -> None:
        if type(self.plan) is not FutureTestCohortPlan:
            raise ReportError("test_plan_invalid")
        self.plan.__post_init__()
        if type(self.label_read_intent) is not LabelReadIntent:
            raise ReportError("label_read_intent_invalid")
        self.label_read_intent.__post_init__()
        if (
            self.label_read_intent.artifact_digest != self.plan.artifact_digest
            or self.label_read_intent.cohort_digest != self.plan.cohort_digest
        ):
            raise ReportError("label_read_intent_candidate_mismatch")
        intent_at = self.label_read_intent.intended_at
        sealed_at = _utc(self.sealed_at, "sealed_at")
        object.__setattr__(self, "sealed_at", sealed_at)
        try:
            validated = _validate_dataset(TrainingDataset(self.matches, ()))
        except ValueError as error:
            raise ReportError("sealed_test_rows_invalid") from error
        expected = self.plan.matches
        observed = tuple((match.match_id, match.started_at) for match in validated)
        if observed != expected or any(match.artifact_digests != self.plan.artifact_digests for match in validated):
            raise ReportError("sealed_test_cohort_mismatch")
        adaptive_digest = dict(self.plan.artifact_digests)["adaptive"]
        if any(
            row.artifact_digest != adaptive_digest
            for match in validated
            for row in match.adaptive_rows
        ):
            raise ReportError("sealed_test_candidate_pins_mismatch")
        if any(
            self.plan.candidate_cutoff >= row.decision_at
            for match in validated
            for row in match.trade_rows
        ):
            raise ReportError("sealed_test_candidate_not_pre_decision")
        latest_terminal = max(match.training_available_at for match in validated)
        if (
            self.label_read_intent.raw_evidence_sealed_at < latest_terminal
            or intent_at <= latest_terminal
            or sealed_at < intent_at
        ):
            raise ReportError("sealed_test_label_read_order_invalid")
        expected_input_digest = digest("sealed_test_rows", validated)
        if _digest_value(self.input_digest, "test_input_digest") != expected_input_digest:
            raise ReportError("sealed_test_rows_changed")
        payload = {
            "cohort_digest": self.plan.cohort_digest,
            "label_read_intent_digest": self.label_read_intent.intent_digest,
            "sealed_at": self.sealed_at,
            "input_digest": self.input_digest,
        }
        if _digest_value(self.evidence_digest, "evidence_digest") != digest("sealed_test_evidence", payload):
            raise ReportError("sealed_test_evidence_digest_invalid")

    @classmethod
    def create(
        cls,
        *,
        plan: FutureTestCohortPlan,
        label_read_intent: LabelReadIntent,
        sealed_at: datetime,
        matches: tuple[CompletedMatchInput, ...],
    ) -> "SealedTestEvidence":
        input_digest = digest("sealed_test_rows", matches)
        values = {
            "plan": plan,
            "label_read_intent": label_read_intent,
            "sealed_at": sealed_at,
            "matches": matches,
            "input_digest": input_digest,
        }
        payload = {
            "cohort_digest": plan.cohort_digest,
            "label_read_intent_digest": label_read_intent.intent_digest,
            "sealed_at": sealed_at,
            "input_digest": input_digest,
        }
        return cls(evidence_digest=digest("sealed_test_evidence", payload), **values)

    @property
    def raw_evidence_digest(self) -> str:
        return self.label_read_intent.raw_evidence_digest

    @property
    def label_read_intent_digest(self) -> str:
        return self.label_read_intent.intent_digest

    @property
    def label_read_intent_at(self) -> datetime:
        return self.label_read_intent.intended_at


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    record_id: str
    artifact_digest: str
    cohort_digest: str
    raw_evidence_digest: str
    test_input_digest: str
    generated_at: datetime
    cohort_match_count: int
    adaptive_sample_count: int
    adaptive_match_count: int
    trade_sample_count: int
    trade_match_count: int
    metrics: tuple[tuple[str, Decimal], ...]
    report_digest: str

    def __post_init__(self) -> None:
        generated = _utc(self.generated_at, "generated_at")
        object.__setattr__(self, "generated_at", generated)
        for name, value in (
            ("artifact_digest", self.artifact_digest),
            ("cohort_digest", self.cohort_digest),
            ("raw_evidence_digest", self.raw_evidence_digest),
            ("test_input_digest", self.test_input_digest),
            ("report_digest", self.report_digest),
        ):
            if type(value) is not str or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ReportError(f"{name}_invalid")
        for name in ("cohort_match_count", "adaptive_sample_count", "adaptive_match_count", "trade_sample_count", "trade_match_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ReportError(f"{name}_invalid")
        if self.adaptive_match_count > self.cohort_match_count or self.trade_match_count > self.cohort_match_count:
            raise ReportError("report_match_counts_invalid")
        if type(self.metrics) is not tuple or not self.metrics or tuple(sorted(self.metrics)) != self.metrics:
            raise ReportError("report_metrics_invalid")
        metric_names: set[str] = set()
        for metric in self.metrics:
            if type(metric) is not tuple or len(metric) != 2 or type(metric[0]) is not str or not metric[0] or metric[0] in metric_names:
                raise ReportError("report_metrics_invalid")
            metric_names.add(metric[0])
            if type(metric[1]) is not Decimal or not metric[1].is_finite():
                raise ReportError("report_metrics_invalid")
        payload = _report_payload(self)
        if digest("evaluation_report", payload) != self.report_digest or record_id("evaluation_report", payload) != self.record_id:
            raise ReportError("report_digest_invalid")


def _report_payload(report: EvaluationReport) -> dict[str, object]:
    return {
        "artifact_digest": report.artifact_digest,
        "cohort_digest": report.cohort_digest,
        "raw_evidence_digest": report.raw_evidence_digest,
        "test_input_digest": report.test_input_digest,
        "generated_at": report.generated_at,
        "cohort_match_count": report.cohort_match_count,
        "adaptive_sample_count": report.adaptive_sample_count,
        "adaptive_match_count": report.adaptive_match_count,
        "trade_sample_count": report.trade_sample_count,
        "trade_match_count": report.trade_match_count,
        "metrics": report.metrics,
    }


class EvaluationLedger:
    """Durable exclusive markers preventing a second test-partition report."""

    def __init__(self, root: Path) -> None:
        if not isinstance(root, Path):
            raise ReportError("ledger_root_invalid")
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)

    def _key(self, artifact_digest: str, cohort_digest: str) -> str:
        if any(
            type(value) is not str
            or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
            for value in (artifact_digest, cohort_digest)
        ):
            raise ReportError("evaluation_key_invalid")
        # A candidate gets exactly one unseen evaluation.  Cohort/raw metadata
        # remains in the durable intent and report, but must never be able to
        # re-key the one-time boundary after labels have been inspected.
        return digest("test_evaluation_key", {"artifact_digest": artifact_digest})

    def _path(self, artifact_digest: str, cohort_digest: str, suffix: str) -> Path:
        return self._root / f"{self._key(artifact_digest, cohort_digest)}.{suffix}"

    def _write_exclusive(self, path: Path, payload: bytes, *, exists_error: str) -> None:
        descriptor: int | None = None
        created = False
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                if stream.write(payload) != len(payload):
                    raise OSError("short_write")
                stream.flush()
                os.fsync(stream.fileno())
            directory = os.open(self._root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except FileExistsError as error:
            raise ReportError(exists_error) from error
        except OSError as error:
            if descriptor is not None:
                os.close(descriptor)
            if created:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise ReportError("evaluation_ledger_write_failed") from error

    def begin_label_read(
        self,
        *,
        plan: FutureTestCohortPlan,
        raw_evidence_digest: str,
        raw_evidence_sealed_at: datetime,
        intended_at: datetime,
    ) -> LabelReadIntent:
        """Persist the exact candidate/cohort/raw tape before labels are read."""
        if type(plan) is not FutureTestCohortPlan:
            raise ReportError("label_read_plan_invalid")
        plan.__post_init__()
        values = {
            "artifact_digest": plan.artifact_digest,
            "cohort_digest": plan.cohort_digest,
            "raw_evidence_digest": _digest_value(raw_evidence_digest, "raw_evidence_digest"),
            "raw_evidence_sealed_at": _utc(raw_evidence_sealed_at, "raw_evidence_sealed_at"),
            "intended_at": _utc(intended_at, "label_read_intended_at"),
        }
        intent = LabelReadIntent(intent_digest=digest("label_read_intent", values), **values)
        path = self._path(intent.artifact_digest, intent.cohort_digest, "intent")
        self._write_exclusive(
            path,
            canonical_json_bytes(intent) + b"\n",
            exists_error="label_read_intent_already_exists",
        )
        return intent

    def _require_intent(self, intent: LabelReadIntent) -> None:
        if type(intent) is not LabelReadIntent:
            raise ReportError("label_read_intent_invalid")
        intent.__post_init__()
        path = self._path(intent.artifact_digest, intent.cohort_digest, "intent")
        try:
            actual = path.read_bytes()
        except OSError as error:
            raise ReportError("durable_label_read_intent_missing") from error
        if actual != canonical_json_bytes(intent) + b"\n":
            raise ReportError("durable_label_read_intent_mismatch")

    def claim(self, intent: LabelReadIntent) -> Path:
        """Consume one precommitted label-read intent before model scoring."""
        self._require_intent(intent)
        path = self._path(intent.artifact_digest, intent.cohort_digest, "evaluation")
        payload = canonical_json_bytes({
            "artifact_digest": intent.artifact_digest,
            "cohort_digest": intent.cohort_digest,
            "raw_evidence_digest": intent.raw_evidence_digest,
            "intent_digest": intent.intent_digest,
            "state": "consumed",
        }) + b"\n"
        self._write_exclusive(path, payload, exists_error="test_partition_already_evaluated")
        return path

    def complete(self, report: EvaluationReport, reservation: Path, intent: LabelReadIntent) -> None:
        if (
            type(report) is not EvaluationReport
            or type(intent) is not LabelReadIntent
            or reservation != self._path(report.artifact_digest, report.cohort_digest, "evaluation")
            or report.raw_evidence_digest != intent.raw_evidence_digest
        ):
            raise ReportError("evaluation_report_invalid")
        report.__post_init__()
        if not reservation.is_file():
            raise ReportError("evaluation_reservation_missing")
        descriptor, name = tempfile.mkstemp(prefix=".evaluation-report-", suffix=".tmp", dir=self._root)
        stage = Path(name)
        try:
            payload = canonical_json_bytes(report) + b"\n"
            with os.fdopen(descriptor, "wb") as stream:
                if stream.write(payload) != len(payload):
                    raise OSError("short_write")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stage, reservation)
            directory = os.open(self._root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as error:
            try:
                stage.unlink()
            except OSError:
                pass
            raise ReportError("evaluation_ledger_write_failed") from error


def _brier(probabilities: tuple[Decimal, ...], labels: tuple[Decimal, ...]) -> Decimal:
    if not probabilities or len(probabilities) != len(labels):
        raise ReportError("calibration_samples_missing")
    return _mean(tuple((probability - label) ** 2 for probability, label in zip(probabilities, labels, strict=True)))


def _drawdown(values: tuple[Decimal, ...]) -> Decimal:
    cumulative = _ZERO
    peak = _ZERO
    maximum = _ZERO
    for value in values:
        cumulative += value
        peak = max(peak, cumulative)
        maximum = max(maximum, peak - cumulative)
    return maximum


def _cluster_mean(values: tuple[tuple[str, Decimal], ...]) -> Decimal:
    if not values:
        raise ReportError("metric_samples_missing")
    grouped: dict[str, list[Decimal]] = defaultdict(list)
    for match_id, value in values:
        grouped[match_id].append(value)
    return _mean(tuple(_mean(tuple(grouped[match_id])) for match_id in sorted(grouped)))


def _probability_logit(probability: Decimal) -> Decimal:
    if probability <= _ZERO or probability >= _ONE:
        raise ReportError("prematch_probability_invalid")
    return (probability / (_ONE - probability)).ln()


def _evaluate_in_context(
    result: TrainingResult,
    evidence: SealedTestEvidence,
    *,
    generated_at: datetime,
    bootstrap_iterations: int,
    matches: tuple[CompletedMatchInput, ...],
) -> EvaluationReport:
    generated = _utc(generated_at, "generated_at")
    if generated <= evidence.sealed_at:
        raise ReportError("report_before_test_completion")
    if type(bootstrap_iterations) is not int or bootstrap_iterations < 1:
        raise ReportError("bootstrap_iterations_invalid")
    metrics: dict[str, Decimal] = {}
    adaptive_rows = tuple(row for match in matches for row in match.adaptive_rows)
    adaptive_match_ids = {row.match_id for row in adaptive_rows}
    trade_match_ids = {row.match_id for match in matches for row in match.trade_rows}
    metrics["cohort_match_count"] = Decimal(len(matches))
    metrics["adaptive_opportunity_match_coverage"] = Decimal(len(adaptive_match_ids)) / Decimal(len(matches))
    metrics["trade_opportunity_match_coverage"] = Decimal(len(trade_match_ids)) / Decimal(len(matches))
    point_indices = tuple(ADAPTIVE_FEATURE_ORDER.index(name) for name in POINT_FEATURE_ORDER)
    point_probabilities = tuple(
        sigmoid(linear_score(result.artifacts.adaptive.point_coefficients, tuple(row.features[index] for index in point_indices)))
        for row in adaptive_rows
    )
    point_labels = tuple(_ONE if row.point_winner is PlayerSide.A else _ZERO for row in adaptive_rows)
    match_probabilities = tuple(predict_adaptive_match(result.artifacts.adaptive, row) for row in adaptive_rows)
    match_labels = tuple(Decimal(row.label) for row in adaptive_rows)
    point_losses = tuple(
        (row.match_id, (probability - label) ** 2)
        for row, probability, label in zip(adaptive_rows, point_probabilities, point_labels, strict=True)
    )
    match_losses = tuple(
        (row.match_id, (probability - label) ** 2)
        for row, probability, label in zip(adaptive_rows, match_probabilities, match_labels, strict=True)
    )
    metrics["adaptive_point_brier"] = _cluster_mean(point_losses)
    metrics["adaptive_match_brier"] = _cluster_mean(match_losses)

    seed_base = int(result.artifacts.artifact_digest[:16], 16)
    for name, values, seed in (
        ("adaptive_point_brier", point_losses, seed_base + 1),
        ("adaptive_match_brier", match_losses, seed_base + 2),
    ):
        lower, upper = cluster_bootstrap_interval(values, iterations=bootstrap_iterations, seed=seed)
        metrics[f"{name}_cluster_lower_95"] = lower
        metrics[f"{name}_cluster_upper_95"] = upper

    conservation_index = ADAPTIVE_FEATURE_ORDER.index("conservation_context_x_point_outcome_a")
    games_index = ADAPTIVE_FEATURE_ORDER.index("games_advantage_a")
    conservation = tuple(
        (row, probability)
        for row, probability in zip(adaptive_rows, match_probabilities, strict=True)
        if row.features[conservation_index] != 0
    )
    metrics["conservation_sample_count"] = Decimal(len(conservation))
    metrics["conservation_match_count"] = Decimal(len({row.match_id for row, _ in conservation}))
    if conservation:
        conservation_losses = tuple(
            (row.match_id, (probability - Decimal(row.label)) ** 2)
            for row, probability in conservation
        )
        metrics["conservation_match_brier"] = _cluster_mean(conservation_losses)
        ablation_deltas: list[tuple[str, Decimal]] = []
        for row, probability in conservation:
            features = list(row.features)
            features[conservation_index] = _ZERO
            ablated = sigmoid(
                _probability_logit(row.prematch_probability)
                + linear_score(result.artifacts.adaptive.coefficients, tuple(features))
            )
            label = Decimal(row.label)
            ablation_deltas.append((row.match_id, (probability - label) ** 2 - (ablated - label) ** 2))
        paired = tuple(ablation_deltas)
        metrics["conservation_adaptive_brier_delta_full_minus_ablated"] = _cluster_mean(paired)
        lower, upper = cluster_bootstrap_interval(paired, iterations=bootstrap_iterations, seed=seed_base + 3)
        metrics["conservation_adaptive_brier_delta_cluster_lower_95"] = lower
        metrics["conservation_adaptive_brier_delta_cluster_upper_95"] = upper
        for context_name, predicate in (
            ("leader_lost", lambda row: row.features[conservation_index] * row.features[games_index] < _ZERO),
            ("leader_won", lambda row: row.features[conservation_index] * row.features[games_index] > _ZERO),
        ):
            selected = tuple((row, probability) for row, probability in conservation if predicate(row))
            metrics[f"conservation_{context_name}_sample_count"] = Decimal(len(selected))
            metrics[f"conservation_{context_name}_match_count"] = Decimal(len({row.match_id for row, _ in selected}))
            if selected:
                metrics[f"conservation_{context_name}_match_brier"] = _cluster_mean(tuple(
                    (row.match_id, (probability - Decimal(row.label)) ** 2)
                    for row, probability in selected
                ))

    trade_rows = tuple(row for match in matches for row in match.trade_rows)
    for horizon in HORIZONS:
        rows = tuple(row for row in trade_rows if row.horizon_seconds == horizon)
        predictions = tuple(predict_trade(result.artifacts.trade_value, row.predictor, horizon) for row in rows)
        available = tuple(
            (row, prediction)
            for row, prediction in zip(rows, predictions, strict=True)
            if row.label_status is LabelStatus.AVAILABLE
        )
        prefix = f"trade_{horizon}"
        metrics[f"{prefix}_sample_count"] = Decimal(len(rows))
        metrics[f"{prefix}_match_count"] = Decimal(len({row.match_id for row in rows}))
        metrics[f"{prefix}_available_sample_count"] = Decimal(len(available))
        metrics[f"{prefix}_available_match_count"] = Decimal(len({row.match_id for row, _ in available}))
        metrics[f"{prefix}_coverage"] = _cluster_mean(tuple(
            (row.match_id, _ONE if row.label_status is LabelStatus.AVAILABLE else _ZERO)
            for row in rows
        ))
        metrics[f"{prefix}_no_fill_brier"] = _cluster_mean(tuple(
            (row.match_id, (prediction.probability_no_fill - (_ONE if row.label_status is LabelStatus.NO_FILL else _ZERO)) ** 2)
            for row, prediction in zip(rows, predictions, strict=True)
        ))
        metrics[f"{prefix}_censor_brier"] = _cluster_mean(tuple(
            (row.match_id, (prediction.probability_censored - (_ONE if row.label_status in {LabelStatus.CENSORED, LabelStatus.PARTIAL} else _ZERO)) ** 2)
            for row, prediction in zip(rows, predictions, strict=True)
        ))
        conservation_rows = tuple(
            (row, prediction)
            for row, prediction in zip(rows, predictions, strict=True)
            if row.conservation_feature != 0
        )
        conservation_available = tuple(
            (row, prediction)
            for row, prediction in conservation_rows
            if row.label_status is LabelStatus.AVAILABLE
        )
        conservation_prefix = f"conservation_trade_{horizon}"
        metrics[f"{conservation_prefix}_sample_count"] = Decimal(len(conservation_rows))
        metrics[f"{conservation_prefix}_match_count"] = Decimal(len({row.match_id for row, _ in conservation_rows}))
        metrics[f"{conservation_prefix}_available_sample_count"] = Decimal(len(conservation_available))
        metrics[f"{conservation_prefix}_available_match_count"] = Decimal(len({row.match_id for row, _ in conservation_available}))
        if conservation_rows:
            metrics[f"{conservation_prefix}_coverage"] = Decimal(len(conservation_available)) / Decimal(len(conservation_rows))
        if conservation_available:
            conservation_pnl = tuple((row.match_id, row.net_pnl) for row, _ in conservation_available)  # type: ignore[misc]
            metrics[f"{conservation_prefix}_mean_net_pnl"] = _cluster_mean(conservation_pnl)
            metrics[f"{conservation_prefix}_profitable_fraction"] = _cluster_mean(tuple(
                (match_id, _ONE if value > 0 else _ZERO) for match_id, value in conservation_pnl
            ))
            conservation_lower, conservation_upper = cluster_bootstrap_interval(
                conservation_pnl,
                iterations=bootstrap_iterations,
                seed=seed_base + 10_000 + horizon,
            )
            metrics[f"{conservation_prefix}_cluster_mean_lower_95"] = conservation_lower
            metrics[f"{conservation_prefix}_cluster_mean_upper_95"] = conservation_upper
        if not available:
            continue
        pnl_values = tuple((row.match_id, row.net_pnl) for row, _ in available)  # type: ignore[misc]
        metrics[f"{prefix}_mean_net_pnl"] = _cluster_mean(pnl_values)
        metrics[f"{prefix}_profitable_fraction"] = _cluster_mean(tuple(
            (match_id, _ONE if value > 0 else _ZERO) for match_id, value in pnl_values
        ))
        metrics[f"{prefix}_profit_brier"] = _cluster_mean(tuple(
            (row.match_id, (prediction.probability_profit - (_ONE if row.net_pnl > 0 else _ZERO)) ** 2)  # type: ignore[operator]
            for row, prediction in available
        ))
        metrics[f"{prefix}_expected_pnl_mae"] = _cluster_mean(tuple(
            (row.match_id, abs(prediction.expected_net_pnl - row.net_pnl))  # type: ignore[operator]
            for row, prediction in available
        ))
        chronological = tuple(
            row.net_pnl for row, _ in sorted(available, key=lambda item: (item[0].target_at, item[0].row_id))
        )  # type: ignore[misc]
        metrics[f"{prefix}_max_drawdown"] = _drawdown(chronological)
        lower, upper = cluster_bootstrap_interval(
            pnl_values,
            iterations=bootstrap_iterations,
            seed=seed_base + horizon,
        )
        metrics[f"{prefix}_cluster_mean_lower_95"] = lower
        metrics[f"{prefix}_cluster_mean_upper_95"] = upper
        for dimension in ("tour", "surface"):
            values: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
            for row, _ in available:
                values[getattr(row, dimension)].append((row.match_id, row.net_pnl))  # type: ignore[arg-type]
            for name in sorted(values):
                metrics[f"{prefix}_{dimension}_{name}_mean_net_pnl"] = _cluster_mean(tuple(values[name]))

        conservation_feature_index = result.artifacts.trade_value.feature_order.index("conservation_context_x_point_outcome_for_action")
        ablation_rows = tuple((row, prediction) for row, prediction in conservation_available)
        if ablation_rows:
            pnl_deltas: list[tuple[str, Decimal]] = []
            profit_deltas: list[tuple[str, Decimal]] = []
            for row, prediction in ablation_rows:
                features = list(row.predictor.features)
                features[conservation_feature_index] = _ZERO
                ablated_predictor = replace(row.predictor, features=tuple(features))
                ablated = predict_trade(result.artifacts.trade_value, ablated_predictor, horizon)
                pnl_deltas.append((row.match_id, prediction.expected_net_pnl - ablated.expected_net_pnl))
                profit_deltas.append((row.match_id, prediction.probability_profit - ablated.probability_profit))
            metrics[f"{conservation_prefix}_expected_pnl_delta_full_minus_ablated"] = _cluster_mean(tuple(pnl_deltas))
            metrics[f"{conservation_prefix}_profit_probability_delta_full_minus_ablated"] = _cluster_mean(tuple(profit_deltas))
            lower, upper = cluster_bootstrap_interval(
                tuple(pnl_deltas), iterations=bootstrap_iterations, seed=seed_base + 20_000 + horizon,
            )
            metrics[f"{conservation_prefix}_expected_pnl_delta_cluster_lower_95"] = lower
            metrics[f"{conservation_prefix}_expected_pnl_delta_cluster_upper_95"] = upper

    test_input_digest = evidence.input_digest
    payload = {
        "artifact_digest": result.artifacts.artifact_digest,
        "cohort_digest": evidence.plan.cohort_digest,
        "raw_evidence_digest": evidence.raw_evidence_digest,
        "test_input_digest": test_input_digest,
        "generated_at": generated,
        "cohort_match_count": len(matches),
        "adaptive_sample_count": len(adaptive_rows),
        "adaptive_match_count": len(adaptive_match_ids),
        "trade_sample_count": len(trade_rows),
        "trade_match_count": len({row.match_id for row in trade_rows}),
        "metrics": tuple(sorted(metrics.items())),
    }
    report_digest = digest("evaluation_report", payload)
    return EvaluationReport(
        record_id=record_id("evaluation_report", payload),
        artifact_digest=result.artifacts.artifact_digest,
        cohort_digest=evidence.plan.cohort_digest,
        raw_evidence_digest=evidence.raw_evidence_digest,
        test_input_digest=test_input_digest,
        generated_at=generated,
        cohort_match_count=len(matches),
        adaptive_sample_count=len(adaptive_rows),
        adaptive_match_count=len(adaptive_match_ids),
        trade_sample_count=len(trade_rows),
        trade_match_count=len({row.match_id for row in trade_rows}),
        metrics=tuple(sorted(metrics.items())),
        report_digest=report_digest,
    )


def evaluate_test_once(
    result: TrainingResult,
    evidence: SealedTestEvidence,
    ledger: EvaluationLedger,
    *,
    generated_at: datetime,
    bootstrap_iterations: int = 1_000,
) -> EvaluationReport:
    """Evaluate one predeclared future cohort and durably refuse a second read."""
    if type(ledger) is not EvaluationLedger:
        raise ReportError("ledger_invalid")
    generated = _utc(generated_at, "generated_at")
    if type(bootstrap_iterations) is not int or bootstrap_iterations < 1:
        raise ReportError("bootstrap_iterations_invalid")
    if type(result) is not TrainingResult or type(evidence) is not SealedTestEvidence:
        raise ReportError("evaluation_inputs_invalid")
    try:
        result.__post_init__()
    except ValueError as error:
        raise ReportError("evaluation_inputs_invalid") from error
    if generated <= evidence.sealed_at:
        raise ReportError("report_before_test_completion")
    if type(evidence.plan) is not FutureTestCohortPlan:
        raise ReportError("evaluation_inputs_invalid")
    try:
        evidence.plan.__post_init__()
    except ValueError as error:
        raise ReportError("evaluation_inputs_invalid") from error
    if (
        evidence.plan.artifact_digest != result.artifacts.artifact_digest
        or evidence.plan.training_input_digest != result.artifacts.input_digest
        or dict(evidence.plan.artifact_digests)["adaptive"] != result.artifacts.adaptive.artifact_digest
        or dict(evidence.plan.artifact_digests)["trade_value"] != result.artifacts.trade_value.artifact_digest
    ):
        raise ReportError("evaluation_candidate_mismatch")
    if type(evidence.label_read_intent) is not LabelReadIntent:
        raise ReportError("evaluation_inputs_invalid")
    reservation = ledger.claim(evidence.label_read_intent)
    # From this point every failure remains consumed: the evaluator has crossed
    # the durable label-read boundary for this exact candidate/cohort/raw tape.
    evidence.__post_init__()
    matches = evidence.matches
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        report = _evaluate_in_context(
            result,
            evidence,
            generated_at=generated,
            bootstrap_iterations=bootstrap_iterations,
            matches=matches,
        )
    ledger.complete(report, reservation, evidence.label_read_intent)
    return report
