"""One-time unseen-match evaluation and deterministic research reporting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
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
    _validate_dataset,
    predict_adaptive_match,
    predict_trade,
)


class ReportError(ValueError):
    """Raised when unseen evaluation is repeated or lacks valid evidence."""


_ZERO = Decimal("0")
_ONE = Decimal("1")
_PRECISION = 50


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
class EvaluationReport:
    record_id: str
    artifact_digest: str
    partition_digest: str
    test_input_digest: str
    generated_at: datetime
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
            ("partition_digest", self.partition_digest),
            ("test_input_digest", self.test_input_digest),
            ("report_digest", self.report_digest),
        ):
            if type(value) is not str or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise ReportError(f"{name}_invalid")
        for name in ("adaptive_sample_count", "adaptive_match_count", "trade_sample_count", "trade_match_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ReportError(f"{name}_invalid")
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
        "partition_digest": report.partition_digest,
        "test_input_digest": report.test_input_digest,
        "generated_at": report.generated_at,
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

    def _path(self, artifact_digest: str, partition_digest: str) -> Path:
        if any(
            type(value) is not str
            or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
            for value in (artifact_digest, partition_digest)
        ):
            raise ReportError("evaluation_key_invalid")
        key = digest("test_evaluation_key", {
            "artifact_digest": artifact_digest,
            "partition_digest": partition_digest,
        })
        return self._root / f"{key}.evaluation"

    def reserve(self, artifact_digest: str, partition_digest: str) -> Path:
        """Atomically reserve a test partition before any prediction is scored."""
        path = self._path(artifact_digest, partition_digest)
        descriptor: int | None = None
        created = False
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            payload = canonical_json_bytes({
                "artifact_digest": artifact_digest,
                "partition_digest": partition_digest,
                "state": "consumed",
            }) + b"\n"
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
            return path
        except FileExistsError as error:
            raise ReportError("test_partition_already_evaluated") from error
        except OSError as error:
            if descriptor is not None:
                os.close(descriptor)
            if created:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise ReportError("evaluation_ledger_write_failed") from error

    def complete(self, report: EvaluationReport, reservation: Path) -> None:
        if type(report) is not EvaluationReport or reservation != self._path(report.artifact_digest, report.partition_digest):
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


def _test_matches(result: TrainingResult, dataset: TrainingDataset) -> tuple[CompletedMatchInput, ...]:
    if type(result) is not TrainingResult or type(dataset) is not TrainingDataset:
        raise ReportError("evaluation_inputs_invalid")
    try:
        result.__post_init__()
        matches = _validate_dataset(dataset)
    except ValueError as error:
        raise ReportError("evaluation_inputs_invalid") from error
    if result.artifacts.partition_digest != result.partitions.partition_digest:
        raise ReportError("partition_artifact_mismatch")
    by_id = {match.match_id: match for match in matches}
    try:
        source = tuple(
            by_id[match_id]
            for match_id in result.partitions.train_match_ids + result.partitions.validation_match_ids
        )
        selected = tuple(by_id[match_id] for match_id in result.partitions.test_match_ids)
    except KeyError as error:
        raise ReportError("test_match_missing") from error
    if digest("training_inputs", source) != result.artifacts.input_digest:
        raise ReportError("training_inputs_changed")
    if len(selected) != len(set(result.partitions.test_match_ids)) or not selected:
        raise ReportError("test_partition_invalid")
    if result.artifacts.adaptive.cutoff >= min(match.started_at for match in selected):
        raise ReportError("artifact_not_pre_test")
    return selected


def _evaluate_in_context(
    result: TrainingResult,
    dataset: TrainingDataset,
    *,
    generated_at: datetime,
    bootstrap_iterations: int,
    matches: tuple[CompletedMatchInput, ...] | None = None,
) -> EvaluationReport:
    if matches is None:
        matches = _test_matches(result, dataset)
    generated = _utc(generated_at, "generated_at")
    if generated <= max(match.terminal.ended_at for match in matches):
        raise ReportError("report_before_test_completion")
    if type(bootstrap_iterations) is not int or bootstrap_iterations < 1:
        raise ReportError("bootstrap_iterations_invalid")
    metrics: dict[str, Decimal] = {}
    adaptive_rows = tuple(row for match in matches for row in match.adaptive_rows)
    point_indices = tuple(ADAPTIVE_FEATURE_ORDER.index(name) for name in POINT_FEATURE_ORDER)
    point_probabilities = tuple(
        sigmoid(linear_score(result.artifacts.adaptive.point_coefficients, tuple(row.features[index] for index in point_indices)))
        for row in adaptive_rows
    )
    point_labels = tuple(_ONE if row.point_winner is PlayerSide.A else _ZERO for row in adaptive_rows)
    match_probabilities = tuple(predict_adaptive_match(result.artifacts.adaptive, row) for row in adaptive_rows)
    match_labels = tuple(Decimal(row.label) for row in adaptive_rows)
    metrics["adaptive_point_brier"] = _brier(point_probabilities, point_labels)
    metrics["adaptive_match_brier"] = _brier(match_probabilities, match_labels)

    conservation_index = ADAPTIVE_FEATURE_ORDER.index("conservation_returning_leader_low_pressure")
    conservation = tuple(
        (row, probability)
        for row, probability in zip(adaptive_rows, match_probabilities, strict=True)
        if row.features[conservation_index] != 0
    )
    metrics["conservation_sample_count"] = Decimal(len(conservation))
    metrics["conservation_match_count"] = Decimal(len({row.match_id for row, _ in conservation}))
    if conservation:
        metrics["conservation_match_brier"] = _brier(
            tuple(probability for _, probability in conservation),
            tuple(Decimal(row.label) for row, _ in conservation),
        )

    trade_rows = tuple(row for match in matches for row in match.trade_rows)
    seed_base = int(result.artifacts.artifact_digest[:16], 16)
    for horizon in HORIZONS:
        rows = tuple(row for row in trade_rows if row.horizon_seconds == horizon)
        predictions = tuple(predict_trade(result.artifacts.trade_value, row) for row in rows)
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
        metrics[f"{prefix}_coverage"] = Decimal(len(available)) / Decimal(len(rows))
        metrics[f"{prefix}_no_fill_brier"] = _brier(
            tuple(prediction.probability_no_fill for prediction in predictions),
            tuple(_ONE if row.label_status is LabelStatus.NO_FILL else _ZERO for row in rows),
        )
        metrics[f"{prefix}_censor_brier"] = _brier(
            tuple(prediction.probability_censored for prediction in predictions),
            tuple(_ONE if row.label_status in {LabelStatus.CENSORED, LabelStatus.PARTIAL} else _ZERO for row in rows),
        )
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
            conservation_pnl = tuple(row.net_pnl for row, _ in conservation_available)  # type: ignore[misc]
            metrics[f"{conservation_prefix}_mean_net_pnl"] = _mean(conservation_pnl)
            metrics[f"{conservation_prefix}_profitable_fraction"] = _mean(tuple(_ONE if value > 0 else _ZERO for value in conservation_pnl))
            conservation_lower, conservation_upper = cluster_bootstrap_interval(
                tuple((row.match_id, row.net_pnl) for row, _ in conservation_available),  # type: ignore[misc]
                iterations=bootstrap_iterations,
                seed=seed_base + 10_000 + horizon,
            )
            metrics[f"{conservation_prefix}_cluster_mean_lower_95"] = conservation_lower
            metrics[f"{conservation_prefix}_cluster_mean_upper_95"] = conservation_upper
        if not available:
            continue
        pnl_values = tuple(row.net_pnl for row, _ in available)  # type: ignore[misc]
        metrics[f"{prefix}_mean_net_pnl"] = _mean(pnl_values)
        metrics[f"{prefix}_profitable_fraction"] = _mean(tuple(_ONE if value > 0 else _ZERO for value in pnl_values))
        metrics[f"{prefix}_profit_brier"] = _brier(
            tuple(prediction.probability_profit for _, prediction in available),
            tuple(_ONE if row.net_pnl > 0 else _ZERO for row, _ in available),  # type: ignore[operator]
        )
        metrics[f"{prefix}_expected_pnl_mae"] = _mean(tuple(
            abs(prediction.expected_net_pnl - row.net_pnl)  # type: ignore[operator]
            for row, prediction in available
        ))
        chronological = tuple(
            row.net_pnl for row, _ in sorted(available, key=lambda item: (item[0].observed_at, item[0].row_id))
        )  # type: ignore[misc]
        metrics[f"{prefix}_max_drawdown"] = _drawdown(chronological)
        lower, upper = cluster_bootstrap_interval(
            tuple((row.match_id, row.net_pnl) for row, _ in available),  # type: ignore[misc]
            iterations=bootstrap_iterations,
            seed=seed_base + horizon,
        )
        metrics[f"{prefix}_cluster_mean_lower_95"] = lower
        metrics[f"{prefix}_cluster_mean_upper_95"] = upper
        for dimension in ("tour", "surface"):
            values: dict[str, list[Decimal]] = defaultdict(list)
            for row, _ in available:
                values[getattr(row, dimension)].append(row.net_pnl)  # type: ignore[arg-type]
            for name in sorted(values):
                metrics[f"{prefix}_{dimension}_{name}_mean_net_pnl"] = _mean(tuple(values[name]))

    test_input_digest = digest("test_evaluation_inputs", matches)
    payload = {
        "artifact_digest": result.artifacts.artifact_digest,
        "partition_digest": result.partitions.partition_digest,
        "test_input_digest": test_input_digest,
        "generated_at": generated,
        "adaptive_sample_count": len(adaptive_rows),
        "adaptive_match_count": len(matches),
        "trade_sample_count": len(trade_rows),
        "trade_match_count": len({row.match_id for row in trade_rows}),
        "metrics": tuple(sorted(metrics.items())),
    }
    report_digest = digest("evaluation_report", payload)
    return EvaluationReport(
        record_id=record_id("evaluation_report", payload),
        artifact_digest=result.artifacts.artifact_digest,
        partition_digest=result.partitions.partition_digest,
        test_input_digest=test_input_digest,
        generated_at=generated,
        adaptive_sample_count=len(adaptive_rows),
        adaptive_match_count=len(matches),
        trade_sample_count=len(trade_rows),
        trade_match_count=len({row.match_id for row in trade_rows}),
        metrics=tuple(sorted(metrics.items())),
        report_digest=report_digest,
    )


def evaluate_test_once(
    result: TrainingResult,
    dataset: TrainingDataset,
    ledger: EvaluationLedger,
    *,
    generated_at: datetime,
    bootstrap_iterations: int = 1_000,
) -> EvaluationReport:
    """Evaluate the untouched test partition and durably refuse a second run."""
    if type(ledger) is not EvaluationLedger:
        raise ReportError("ledger_invalid")
    generated = _utc(generated_at, "generated_at")
    if type(bootstrap_iterations) is not int or bootstrap_iterations < 1:
        raise ReportError("bootstrap_iterations_invalid")
    if type(result) is not TrainingResult:
        raise ReportError("evaluation_inputs_invalid")
    try:
        result.__post_init__()
    except ValueError as error:
        raise ReportError("evaluation_inputs_invalid") from error
    matches = _test_matches(result, dataset)
    if generated <= max(match.terminal.ended_at for match in matches):
        raise ReportError("report_before_test_completion")
    reservation = ledger.reserve(result.artifacts.artifact_digest, result.partitions.partition_digest)
    with localcontext() as context:
        context.prec = _PRECISION
        context.rounding = ROUND_HALF_EVEN
        report = _evaluate_in_context(
            result,
            dataset,
            generated_at=generated,
            bootstrap_iterations=bootstrap_iterations,
            matches=matches,
        )
    ledger.complete(report, reservation)
    return report
