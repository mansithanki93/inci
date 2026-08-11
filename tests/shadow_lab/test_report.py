from __future__ import annotations

from dataclasses import FrozenInstanceError, fields, replace
from datetime import timedelta
from decimal import Decimal, localcontext
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from inci_shadow_lab.canonical import digest
from inci_shadow_lab.contracts import FillOutcome, LabelStatus
from inci_shadow_lab.report import (
    EvaluationLedger,
    FutureTestCohortPlan,
    ReportError,
    SealedTestEvidence,
    cluster_bootstrap_interval,
    evaluate_test_once,
)
from inci_shadow_lab.training import TrainingDataset, predict_adaptive_match, predict_trade, train_models
from tests.shadow_lab.test_training import CONFIG, PINS, completed_match, dataset, trade_row


def future_fixture(result: object) -> tuple[FutureTestCohortPlan, tuple[object, ...]]:
    artifact_pins = (
        ("adaptive", result.artifacts.adaptive.artifact_digest),
        ("prematch", dict(PINS)["prematch"]),
        ("trade_value", result.artifacts.trade_value.artifact_digest),
    )
    matches = []
    for index in (8, 9):
        match = completed_match(index)
        adaptive_rows = tuple(
            replace(row, artifact_digest=result.artifacts.adaptive.artifact_digest)
            for row in match.adaptive_rows
        )
        trade_rows = tuple(
            replace(row, predictor=replace(row.predictor, artifact_digests=artifact_pins))
            for row in match.trade_rows
        )
        matches.append(replace(match, artifact_digests=artifact_pins, adaptive_rows=adaptive_rows, trade_rows=trade_rows))
    planned_at = result.artifacts.adaptive.cutoff + timedelta(seconds=1)
    plan = FutureTestCohortPlan.create(
        result=result,
        artifact_digests=artifact_pins,
        planned_at=planned_at,
        matches=tuple((match.match_id, match.started_at) for match in matches),
    )
    return plan, tuple(matches)


def seal_evidence(
    plan: FutureTestCohortPlan,
    matches: tuple[object, ...],
    ledger: EvaluationLedger,
    *,
    raw: str = "d",
) -> SealedTestEvidence:
    intent_at = max(match.training_available_at for match in matches) + timedelta(seconds=1)
    intent = ledger.begin_label_read(
        plan=plan,
        raw_evidence_digest=raw * 64,
        raw_evidence_sealed_at=intent_at - timedelta(seconds=1),
        intended_at=intent_at,
    )
    return SealedTestEvidence.create(
        plan=plan,
        label_read_intent=intent,
        sealed_at=intent_at + timedelta(seconds=1),
        matches=matches,
    )


def future_evidence(result: object, ledger: EvaluationLedger) -> SealedTestEvidence:
    plan, matches = future_fixture(result)
    return seal_evidence(plan, matches, ledger)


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
    def test_label_read_intent_cannot_predate_horizon_label_availability(self) -> None:
        result = train_models(dataset(), CONFIG)
        plan, matches = future_fixture(result)
        latest_receipt = max(match.terminal_received_at for match in matches)
        delayed = replace(
            matches[0],
            training_available_at=latest_receipt + timedelta(minutes=5),
        )
        early = latest_receipt + timedelta(seconds=1)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            intent = ledger.begin_label_read(
                plan=plan,
                raw_evidence_digest="d" * 64,
                raw_evidence_sealed_at=early - timedelta(seconds=1),
                intended_at=early,
            )
            with self.assertRaisesRegex(
                ReportError, "sealed_test_label_read_order_invalid",
            ):
                SealedTestEvidence.create(
                    plan=plan, label_read_intent=intent,
                    sealed_at=early + timedelta(seconds=1),
                    matches=(delayed, matches[1]),
                )

    def test_predeclared_zero_opportunity_match_stays_in_cohort_denominator(self) -> None:
        result = train_models(dataset(), CONFIG)
        plan, matches = future_fixture(result)
        empty = replace(matches[0], adaptive_rows=(), trade_rows=())
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = seal_evidence(plan, (empty, matches[1]), ledger)
            report = evaluate_test_once(
                result,
                evidence,
                ledger,
                generated_at=evidence.sealed_at + timedelta(seconds=1),
                bootstrap_iterations=10,
            )

        self.assertEqual(report.cohort_match_count, 2)
        self.assertEqual(report.adaptive_match_count, 1)
        self.assertEqual(report.trade_match_count, 1)
        self.assertEqual(dict(report.metrics)["trade_opportunity_match_coverage"], Decimal("0.5"))

    def test_raw_tape_is_durably_pinned_once_before_label_rows_are_read(self) -> None:
        result = train_models(dataset(), CONFIG)
        plan, matches = future_fixture(result)
        intent_at = max(match.terminal.ended_at for match in matches) + timedelta(seconds=1)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            intent = ledger.begin_label_read(
                plan=plan,
                raw_evidence_digest="d" * 64,
                raw_evidence_sealed_at=intent_at - timedelta(seconds=1),
                intended_at=intent_at,
            )
            self.assertEqual(intent.raw_evidence_digest, "d" * 64)
            with self.assertRaises(ReportError):
                ledger.begin_label_read(
                    plan=plan,
                    raw_evidence_digest="f" * 64,
                    raw_evidence_sealed_at=intent_at - timedelta(seconds=1),
                    intended_at=intent_at,
                )

    def test_candidate_cannot_rekey_the_same_test_by_changing_cohort_metadata(self) -> None:
        result = train_models(dataset(), CONFIG)
        plan, matches = future_fixture(result)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = seal_evidence(plan, matches, ledger)
            evaluate_test_once(
                result,
                evidence,
                ledger,
                generated_at=evidence.sealed_at + timedelta(seconds=1),
                bootstrap_iterations=10,
            )
            values = {
                field.name: getattr(plan, field.name)
                for field in fields(FutureTestCohortPlan)
                if field.name != "cohort_digest"
            }
            values["planned_at"] = plan.planned_at + timedelta(microseconds=1)
            rekeyed = FutureTestCohortPlan(
                cohort_digest=digest("future_test_cohort", values),
                **values,
            )
            intent_at = max(match.terminal.ended_at for match in matches) + timedelta(seconds=1)
            with self.assertRaises(ReportError):
                ledger.begin_label_read(
                    plan=rekeyed,
                    raw_evidence_digest="f" * 64,
                    raw_evidence_sealed_at=intent_at - timedelta(seconds=1),
                    intended_at=intent_at,
                )
            self.assertEqual(len(tuple(Path(directory).glob("*.evaluation"))), 1)

    def test_self_attested_labeled_matches_without_durable_intent_are_rejected(self) -> None:
        result = train_models(dataset(), CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = future_evidence(result, EvaluationLedger(root / "attacker-registry"))
            with self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    evidence,
                    EvaluationLedger(root / "trusted-registry"),
                    generated_at=evidence.sealed_at + timedelta(seconds=1),
                    bootstrap_iterations=10,
                )

    def test_future_cohort_is_predeclared_exactly_pinned_and_substitution_proof(self) -> None:
        result = train_models(dataset(), CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            evidence = future_evidence(result, EvaluationLedger(Path(directory)))

            self.assertLess(evidence.plan.planned_at, min(started for _, started in evidence.plan.matches))
            self.assertEqual(dict(evidence.plan.artifact_digests)["adaptive"], result.artifacts.adaptive.artifact_digest)
            self.assertEqual(dict(evidence.plan.artifact_digests)["trade_value"], result.artifacts.trade_value.artifact_digest)
            self.assertFalse(set(evidence.plan.development_match_ids) & {match_id for match_id, _ in evidence.plan.matches})

            changed = list(evidence.matches)
            first = changed[0]
            row = first.trade_rows[0]
            features = list(row.features)
            features[0] += Decimal("0.01")
            changed[0] = replace(
                first,
                trade_rows=(replace(row, predictor=replace(row.predictor, features=tuple(features))),) + first.trade_rows[1:],
            )
            with self.assertRaises(ReportError):
                replace(evidence, matches=tuple(changed))

    def test_future_cohort_rejects_old_artifact_dependent_rows(self) -> None:
        result = train_models(dataset(), CONFIG)
        artifact_pins = (
            ("adaptive", result.artifacts.adaptive.artifact_digest),
            ("prematch", dict(PINS)["prematch"]),
            ("trade_value", result.artifacts.trade_value.artifact_digest),
        )
        match = completed_match(8)
        plan = FutureTestCohortPlan.create(
            result=result,
            artifact_digests=artifact_pins,
            planned_at=result.artifacts.adaptive.cutoff + timedelta(seconds=1),
            matches=((match.match_id, match.started_at),),
        )
        intent_at = match.terminal.ended_at + timedelta(seconds=1)

        with tempfile.TemporaryDirectory() as directory:
            intent = EvaluationLedger(Path(directory)).begin_label_read(
                plan=plan,
                raw_evidence_digest="d" * 64,
                raw_evidence_sealed_at=intent_at - timedelta(seconds=1),
                intended_at=intent_at,
            )
            with self.assertRaises(ReportError):
                SealedTestEvidence.create(
                    plan=plan,
                    label_read_intent=intent,
                    sealed_at=intent_at + timedelta(seconds=1),
                    matches=(match,),
                )

    def test_evaluator_rebinds_every_component_pin_to_the_candidate_bundle(self) -> None:
        result = train_models(dataset(), CONFIG)
        plan, matches = future_fixture(result)
        forged_pins = tuple(
            (name, "a" * 64 if name == "adaptive" else value)
            for name, value in plan.artifact_digests
        )
        plan_values = {
            field.name: getattr(plan, field.name)
            for field in fields(FutureTestCohortPlan)
            if field.name != "cohort_digest"
        }
        plan_values["artifact_digests"] = forged_pins
        forged_plan = FutureTestCohortPlan(
            cohort_digest=digest("future_test_cohort", plan_values),
            **plan_values,
        )
        forged_matches = tuple(
            replace(
                match,
                artifact_digests=forged_pins,
                adaptive_rows=tuple(replace(row, artifact_digest="a" * 64) for row in match.adaptive_rows),
                trade_rows=tuple(
                    replace(row, predictor=replace(row.predictor, artifact_digests=forged_pins))
                    for row in match.trade_rows
                ),
            )
            for match in matches
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = EvaluationLedger(root)
            evidence = seal_evidence(forged_plan, forged_matches, ledger)
            with self.assertRaisesRegex(ReportError, "evaluation_candidate_mismatch"):
                evaluate_test_once(
                    result,
                    evidence,
                    ledger,
                    generated_at=evidence.sealed_at + timedelta(seconds=1),
                    bootstrap_iterations=10,
                )
            self.assertEqual(tuple(root.glob("*.evaluation")), ())
    def test_report_has_calibration_pnl_group_and_conservation_metrics_with_counts(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = future_evidence(result, ledger)
            report = evaluate_test_once(
                result,
                evidence,
                ledger,
                generated_at=evidence.sealed_at + timedelta(days=1),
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
        self.assertEqual(metrics["conservation_trade_30_mean_net_pnl"], Decimal("-0.2"))
        self.assertEqual(metrics["conservation_trade_30_profitable_fraction"], Decimal("0"))
        self.assertEqual(metrics["conservation_trade_30_cluster_mean_lower_95"], Decimal("-0.2"))
        self.assertEqual(metrics["conservation_leader_lost_sample_count"], Decimal("1"))
        self.assertIn("conservation_adaptive_brier_delta_full_minus_ablated", metrics)
        self.assertIn("conservation_trade_30_expected_pnl_delta_full_minus_ablated", metrics)
        self.assertEqual(len(report.report_digest), 64)
        self.assertEqual(len(report.test_input_digest), 64)
        self.assertEqual(report.cohort_digest, evidence.plan.cohort_digest)
        self.assertEqual(report.raw_evidence_digest, evidence.raw_evidence_digest)
        with self.assertRaises(FrozenInstanceError):
            report.trade_sample_count = 0  # type: ignore[misc]
        with self.assertRaises(ReportError):
            replace(report, report_digest="0" * 64)

    def test_adaptive_match_calibration_uses_each_test_rows_frozen_prematch_offset(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = future_evidence(result, ledger)
            test_rows = tuple(row for match in evidence.matches for row in match.adaptive_rows)
            with localcontext() as context:
                context.prec = 50
                expected = sum(
                    (predict_adaptive_match(result.artifacts.adaptive, row) - Decimal(row.label)) ** 2
                    for row in test_rows
                ) / Decimal(len(test_rows))
            report = evaluate_test_once(
                result,
                evidence,
                ledger,
                generated_at=evidence.sealed_at + timedelta(days=1),
                bootstrap_iterations=20,
            )

        self.assertEqual(dict(report.metrics)["adaptive_match_brier"], expected)

    def test_censored_and_no_fill_rows_reduce_coverage_without_becoming_zero_pnl(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        plan, fixture_matches = future_fixture(result)
        matches = list(fixture_matches)
        first_test = matches[0]
        rows = tuple(
            replace(
                row,
                target=replace(
                    row.target,
                    fill_outcome=FillOutcome.EMPTY_DEPTH,
                    label_status=LabelStatus.NO_FILL,
                    net_pnl=None,
                ),
            )
            for row in first_test.trade_rows
        )
        matches[0] = replace(first_test, trade_rows=rows)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            changed = seal_evidence(plan, tuple(matches), ledger, raw="f")
            report = evaluate_test_once(
                result,
                changed,
                ledger,
                generated_at=changed.sealed_at + timedelta(days=1),
                bootstrap_iterations=40,
            )

        metrics = dict(report.metrics)
        self.assertEqual(metrics["trade_30_coverage"], Decimal("0.5"))
        self.assertEqual(metrics["trade_60_coverage"], Decimal("0.5"))
        self.assertEqual(metrics["trade_30_available_sample_count"], Decimal("1"))
        self.assertEqual(metrics["trade_30_mean_net_pnl"], Decimal("-0.2"))

    def test_headline_pnl_point_estimate_matches_equal_match_cluster_estimand(self) -> None:
        result = train_models(dataset(), CONFIG)
        plan, fixture_matches = future_fixture(result)
        matches = list(fixture_matches)
        first = matches[0]
        duplicates = tuple(
            replace(
                row,
                predictor=replace(
                    row.predictor,
                    predictor_id=f"{row.predictor.predictor_id}-duplicate",
                    opportunity_id=f"{row.predictor.opportunity_id}-duplicate",
                    action_id=f"{row.predictor.action_id}-duplicate",
                ),
                target=replace(
                    row.target,
                    row_id=f"{row.row_id}-duplicate",
                    predictor_id=f"{row.predictor.predictor_id}-duplicate",
                ),
            )
            for row in first.trade_rows
        )
        matches[0] = replace(first, trade_rows=first.trade_rows + duplicates)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            changed = seal_evidence(plan, tuple(matches), ledger, raw="a")
            report = evaluate_test_once(
                result,
                changed,
                ledger,
                generated_at=changed.sealed_at + timedelta(seconds=1),
                bootstrap_iterations=40,
            )

        metrics = dict(report.metrics)
        # Match 8 contributes +0.30 regardless of its duplicate action; match 9
        # contributes -0.20.  The independent-match estimand is therefore .05,
        # not the row-weighted (0.30 + 0.30 - 0.20) / 3.
        self.assertEqual(metrics["trade_30_mean_net_pnl"], Decimal("0.05"))
        self.assertLessEqual(metrics["trade_30_cluster_mean_lower_95"], Decimal("0.05"))
        self.assertGreaterEqual(metrics["trade_30_cluster_mean_upper_95"], Decimal("0.05"))

    def test_test_partition_is_evaluated_exactly_once_across_ledger_reopen(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = EvaluationLedger(root)
            evidence = future_evidence(result, ledger)
            first = evaluate_test_once(
                result,
                evidence,
                ledger,
                generated_at=evidence.sealed_at + timedelta(days=1),
                bootstrap_iterations=20,
            )
            with self.assertRaises(ReportError):
                with patch("inci_shadow_lab.report.predict_trade", side_effect=AssertionError("test partition reread")):
                    evaluate_test_once(
                        result,
                        evidence,
                        EvaluationLedger(root),
                        generated_at=evidence.sealed_at + timedelta(days=2),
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
            evidence = future_evidence(result, ledger)
            with patch("inci_shadow_lab.report.predict_trade", side_effect=fail_after_one), self.assertRaises(RuntimeError):
                evaluate_test_once(
                    result,
                    evidence,
                    ledger,
                    generated_at=evidence.sealed_at + timedelta(days=1),
                    bootstrap_iterations=20,
                )
            self.assertEqual(calls, 2)
            with patch("inci_shadow_lab.report.predict_trade", side_effect=AssertionError("test partition reread")), self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    evidence,
                    EvaluationLedger(Path(directory)),
                    generated_at=evidence.sealed_at + timedelta(days=2),
                    bootstrap_iterations=20,
                )

    def test_preflight_failure_does_not_consume_the_test_partition(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = EvaluationLedger(root)
            evidence = future_evidence(result, ledger)
            with self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    evidence,
                    ledger,
                    generated_at=evidence.sealed_at - timedelta(seconds=1),
                    bootstrap_iterations=20,
                )
            self.assertEqual(tuple(root.glob("*.evaluation")), ())
            report = evaluate_test_once(
                result,
                evidence,
                ledger,
                generated_at=evidence.sealed_at + timedelta(seconds=1),
                bootstrap_iterations=20,
            )
            self.assertEqual(len(report.report_digest), 64)

    def test_evaluation_rejects_changed_frozen_candidate_provenance(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = future_evidence(result, ledger)
            object.__setattr__(evidence.plan, "training_input_digest", "0" * 64)
            with self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    evidence,
                    ledger,
                    generated_at=evidence.sealed_at + timedelta(days=1),
                    bootstrap_iterations=20,
                )

    def test_evaluation_revalidates_a_tampered_frozen_training_result(self) -> None:
        data = dataset()
        result = train_models(data, CONFIG)
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = future_evidence(result, ledger)
            object.__setattr__(result.artifacts, "artifact_digest", "0" * 64)
            with self.assertRaises(ReportError):
                evaluate_test_once(
                    result,
                    evidence,
                    ledger,
                    generated_at=evidence.sealed_at + timedelta(days=1),
                    bootstrap_iterations=20,
                )


if __name__ == "__main__":
    unittest.main()
