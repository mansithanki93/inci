from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from decimal import Decimal, localcontext
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from inci_shadow_lab.contracts import FillOutcome, LabelStatus
from inci_shadow_lab.report import (
    EvaluationLedger,
    ReportError,
    cluster_bootstrap_interval,
    evaluate_test_once,
)
from inci_shadow_lab.training import TrainingDataset, predict_adaptive_match, predict_trade, train_models
from tests.shadow_lab.test_training import CONFIG, dataset, trade_row


class ClusterBootstrapTests(unittest.TestCase):
    def test_bootstrap_arithmetic_is_pinned_against_ambient_decimal_context(self) -> None:
        values = (("a", Decimal("1")), ("b", Decimal("2")), ("c", Decimal("3")))
        with localcontext() as context:
            context.prec = 8
            low = cluster_bootstrap_interval(values, iterations=101, seed=9)
        with localcontext() as context:
            context.prec = 50
            high = cluster_bootstrap_interval(values, iterations=101, seed=9)
        self.assertEqual(low, high)

    def test_bootstrap_samples_independent_match_clusters_not_individual_rows(self) -> None:
        values = tuple(("match-heavy", Decimal("1")) for _ in range(100)) + (("match-light", Decimal("-1")),)

        first = cluster_bootstrap_interval(values, iterations=400, seed=7)
        second = cluster_bootstrap_interval(values, iterations=400, seed=7)

        self.assertEqual(first, second)
        self.assertEqual(first, (Decimal("-1"), Decimal("1")))

    def test_single_match_interval_is_the_observed_cluster_mean(self) -> None:
        self.assertEqual(
            cluster_bootstrap_interval((("m", Decimal("1")), ("m", Decimal("3"))), iterations=20, seed=1),
            (Decimal("2"), Decimal("2")),
        )


class EvaluationReportTests(unittest.TestCase):
    def test_report_has_calibration_pnl_group_and_conservation_metrics_with_counts(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            report = evaluate_test_once(
                result,
                data,
                EvaluationLedger(Path(directory)),
                generated_at=data.matches[-1].terminal.ended_at + timedelta(days=1),
                bootstrap_iterations=80,
            )

        metrics = dict(report.metrics)
        self.assertEqual((report.adaptive_sample_count, report.adaptive_match_count), (4, 2))
        self.assertEqual((report.trade_sample_count, report.trade_match_count), (6, 2))
        self.assertEqual(metrics["trade_30_coverage"], Decimal("1"))
        self.assertEqual(metrics["trade_30_available_match_count"], Decimal("2"))
        self.assertEqual(metrics["trade_30_mean_net_pnl"], Decimal("0.05"))
        self.assertEqual(metrics["trade_30_profitable_fraction"], Decimal("0.5"))
        self.assertIn("adaptive_match_brier", metrics)
        self.assertIn("adaptive_point_brier", metrics)
        self.assertIn("trade_30_profit_brier", metrics)
        self.assertIn("trade_30_expected_pnl_mae", metrics)
        self.assertIn("trade_30_tour_ATP_mean_net_pnl", metrics)
        self.assertIn("trade_30_tour_WTA_mean_net_pnl", metrics)
        self.assertIn("trade_30_surface_CLAY_mean_net_pnl", metrics)
        self.assertEqual(metrics["conservation_sample_count"], Decimal("1"))
        self.assertEqual(metrics["conservation_match_count"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_sample_count"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_match_count"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_available_sample_count"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_available_match_count"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_coverage"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_mean_net_pnl"], Decimal("0.3"))
        self.assertEqual(metrics["conservation_trade_30_profitable_fraction"], Decimal("1"))
        self.assertEqual(metrics["conservation_trade_30_cluster_mean_lower_95"], Decimal("0.3"))
        self.assertEqual(len(report.report_digest), 64)
        self.assertEqual(len(report.test_input_digest), 64)
        with self.assertRaises(FrozenInstanceError):
            report.trade_sample_count = 0  # type: ignore[misc]
        with self.assertRaises(ReportError):
            replace(report, report_digest="0" * 64)

    def test_adaptive_match_calibration_uses_each_test_rows_frozen_prematch_offset(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        test_rows = tuple(row for match in data.matches[-2:] for row in match.adaptive_rows)
        with localcontext() as context:
            context.prec = 50
            expected = sum(
                (predict_adaptive_match(result.artifacts.adaptive, row) - Decimal(row.label)) ** 2
                for row in test_rows
            ) / Decimal(len(test_rows))
        with tempfile.TemporaryDirectory() as directory:
            report = evaluate_test_once(
                result,
                data,
                EvaluationLedger(Path(directory)),
                generated_at=data.matches[-1].terminal.ended_at + timedelta(days=1),
                bootstrap_iterations=20,
            )

        self.assertEqual(dict(report.metrics)["adaptive_match_brier"], expected)

    def test_censored_and_no_fill_rows_reduce_coverage_without_becoming_zero_pnl(self) -> None:
        data = dataset()
        matches = list(data.matches)
        first_test = matches[-2]
        rows = tuple(
            trade_row(first_test.match_id, 6, horizon, profitable=False, status=LabelStatus.NO_FILL, fill_outcome=FillOutcome.EMPTY_DEPTH)
            for horizon in (30, 60, 300)
        )
        matches[-2] = replace(first_test, trade_rows=rows)
        changed = TrainingDataset(tuple(matches), ())
        result = train_models(changed, CONFIG)

        with tempfile.TemporaryDirectory() as directory:
            report = evaluate_test_once(
                result,
                changed,
                EvaluationLedger(Path(directory)),
                generated_at=changed.matches[-1].terminal.ended_at + timedelta(days=1),
                bootstrap_iterations=40,
            )

        metrics = dict(report.metrics)
        self.assertEqual(metrics["trade_30_coverage"], Decimal("0.5"))
        self.assertEqual(metrics["trade_60_coverage"], Decimal("0.5"))
        self.assertEqual(metrics["trade_30_available_sample_count"], Decimal("1"))
        self.assertEqual(metrics["trade_30_mean_net_pnl"], Decimal("-0.2"))

    def test_test_partition_is_evaluated_exactly_once_across_ledger_reopen(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = evaluate_test_once(
                result,
                data,
                EvaluationLedger(root),
                generated_at=data.matches[-1].terminal.ended_at + timedelta(days=1),
                bootstrap_iterations=20,
            )
            with self.assertRaises(ReportError):
                with patch("inci_shadow_lab.report.predict_trade", side_effect=AssertionError("test partition reread")):
                    evaluate_test_once(
                        result,
                        data,
                        EvaluationLedger(root),
                        generated_at=data.matches[-1].terminal.ended_at + timedelta(days=2),
                        bootstrap_iterations=20,
                    )
            self.assertEqual(len(tuple(root.glob("*.evaluation"))), 1)
            self.assertEqual(len(first.report_digest), 64)

    def test_partial_evaluation_failure_durably_consumes_the_test_partition(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        calls = 0

        def fail_after_one(*args: object) -> object:
            nonlocal calls
            calls += 1
            if calls > 1:
                raise RuntimeError("injected scoring failure")
            return predict_trade(*args)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            with patch("inci_shadow_lab.report.predict_trade", side_effect=fail_after_one), self.assertRaises(RuntimeError):
                evaluate_test_once(
                    result,
                    data,
                    ledger,
                    generated_at=data.matches[-1].terminal.ended_at + timedelta(days=1),
                    bootstrap_iterations=20,
                )
            self.assertEqual(calls, 2)
            with patch("inci_shadow_lab.report.predict_trade", side_effect=AssertionError("test partition reread")), self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    data,
                    EvaluationLedger(Path(directory)),
                    generated_at=data.matches[-1].terminal.ended_at + timedelta(days=2),
                    bootstrap_iterations=20,
                )

    def test_preflight_failure_does_not_consume_the_test_partition(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    data,
                    EvaluationLedger(root),
                    generated_at=data.matches[-1].terminal.ended_at - timedelta(seconds=1),
                    bootstrap_iterations=20,
                )
            self.assertEqual(tuple(root.glob("*.evaluation")), ())
            report = evaluate_test_once(
                result,
                data,
                EvaluationLedger(root),
                generated_at=data.matches[-1].terminal.ended_at + timedelta(seconds=1),
                bootstrap_iterations=20,
            )
            self.assertEqual(len(report.report_digest), 64)

    def test_evaluation_rejects_changed_frozen_training_inputs(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        matches = list(data.matches)
        first = matches[0]
        row = first.adaptive_rows[0]
        features = (row.features[0] + Decimal("0.1"),) + row.features[1:]
        matches[0] = replace(first, adaptive_rows=(replace(row, features=features),) + first.adaptive_rows[1:])
        changed = TrainingDataset(tuple(matches), ())

        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ReportError):
            evaluate_test_once(
                result,
                changed,
                EvaluationLedger(Path(directory)),
                generated_at=changed.matches[-1].terminal.ended_at + timedelta(days=1),
                bootstrap_iterations=20,
            )

    def test_evaluation_revalidates_a_tampered_frozen_training_result(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        object.__setattr__(result.artifacts, "artifact_digest", "0" * 64)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ReportError):
            evaluate_test_once(
                result,
                data,
                EvaluationLedger(Path(directory)),
                generated_at=data.matches[-1].terminal.ended_at + timedelta(days=1),
                bootstrap_iterations=20,
            )


if __name__ == "__main__":
    unittest.main()
