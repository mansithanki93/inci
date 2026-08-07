from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import tempfile
from threading import Event, Thread
import unittest
from pathlib import Path

from inci_shadow_lab.adaptive import ADAPTIVE_FEATURE_ORDER, AdaptiveArtifact, AdaptiveTrainingRow, bootstrap_adaptive_artifact
from inci_shadow_lab.contracts import FillOutcome, LabelStatus, PlayerSide, Terminal, TerminalStatus
from inci_shadow_lab.training import (
    TRADE_FEATURE_ORDER,
    AtomicArtifactPublisher,
    CompletedMatchInput,
    ModelArtifacts,
    TradeValueArtifact,
    TradeValueRow,
    TrainingConfig,
    TrainingDataset,
    TrainingError,
    bootstrap_trade_value_artifact,
    partition_matches,
    predict_adaptive_match,
    predict_trade,
    train_and_publish,
    train_models,
)


UTC = timezone.utc
BASE = datetime(2025, 1, 1, tzinfo=UTC)
PINS = (("adaptive", "a" * 64), ("prematch", "b" * 64), ("trade_value", "c" * 64))
HORIZONS = (30, 60, 300)


def adaptive_row(match_id: str, index: int, *, winner_a: bool, conservation: bool = False) -> AdaptiveTrainingRow:
    point_a = (index % 2) == 0
    values = [Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER]
    values[ADAPTIVE_FEATURE_ORDER.index("point_winner_a")] = Decimal("1") if point_a else Decimal("-1")
    values[ADAPTIVE_FEATURE_ORDER.index("server_a")] = Decimal("1") if point_a else Decimal("-1")
    values[ADAPTIVE_FEATURE_ORDER.index("sets_advantage_a")] = Decimal("1") if winner_a else Decimal("-1")
    values[ADAPTIVE_FEATURE_ORDER.index("games_advantage_a")] = Decimal("2") if winner_a else Decimal("-2")
    values[ADAPTIVE_FEATURE_ORDER.index("surprise_a")] = Decimal("0.5") if point_a else Decimal("-0.5")
    values[ADAPTIVE_FEATURE_ORDER.index("conservation_returning_leader_low_pressure")] = Decimal("1") if conservation else Decimal("0")
    return AdaptiveTrainingRow(
        match_id=match_id,
        artifact_digest=dict(PINS)["adaptive"],
        prematch_probability=Decimal("0.8") if winner_a else Decimal("0.2"),
        transition_id=f"transition-{match_id}-{index}",
        features=tuple(values),
        label=1 if winner_a else 0,
        point_winner=PlayerSide.A if point_a else PlayerSide.B,
        point_weight=Decimal("1.25") if conservation else Decimal("1"),
        point_probability_a=Decimal("0.5"),
    )


def trade_features(*, profitable: bool, offset: Decimal = Decimal("0")) -> tuple[Decimal, ...]:
    sign = Decimal("1") if profitable else Decimal("-1")
    values = {
        "fair_value_edge": sign * Decimal("0.20") + offset,
        "spread": Decimal("0.04"),
        "ask_price": Decimal("0.45"),
        "visible_depth": Decimal("5"),
        "imbalance": sign * Decimal("0.25"),
        "recent_book_move": sign * Decimal("0.02"),
        "transition_age_seconds": Decimal("2"),
        "capture_staleness_seconds": Decimal("1"),
        "simulated_quantity": Decimal("2"),
        "latency_seconds": Decimal("5"),
        "fee": Decimal("0.04"),
    }
    return tuple(values[name] for name in TRADE_FEATURE_ORDER)


def trade_row(
    match_id: str,
    day: int,
    horizon: int,
    *,
    profitable: bool,
    status: LabelStatus = LabelStatus.AVAILABLE,
    fill_outcome: FillOutcome = FillOutcome.FILLED,
    offset: Decimal = Decimal("0"),
    conservation: bool = False,
) -> TradeValueRow:
    pnl = (Decimal("0.30") if profitable else Decimal("-0.20")) if status is LabelStatus.AVAILABLE else None
    return TradeValueRow(
        row_id=f"trade-{match_id}-{horizon}",
        match_id=match_id,
        action_id=f"action-{match_id}",
        observed_at=BASE + timedelta(days=day, seconds=horizon),
        tour="ATP" if day % 2 == 0 else "WTA",
        surface="HARD" if day % 3 else "CLAY",
        horizon_seconds=horizon,
        artifact_digests=PINS,
        features=trade_features(profitable=profitable, offset=offset),
        fill_outcome=fill_outcome,
        label_status=status,
        net_pnl=pnl,
        conservation_feature=Decimal("1") if conservation else Decimal("0"),
    )


def completed_match(index: int) -> CompletedMatchInput:
    match_id = f"match-{index:02d}"
    winner_a = index % 2 == 0
    started = BASE + timedelta(days=index)
    terminal = Terminal(
        record_id=f"terminal-{index}", match_id=match_id,
        ended_at=started + timedelta(hours=2),
        status=TerminalStatus.COMPLETED,
        result=PlayerSide.A if winner_a else PlayerSide.B,
    )
    return CompletedMatchInput(
        match_id=match_id,
        started_at=started,
        tour="ATP" if index % 2 == 0 else "WTA",
        surface="HARD" if index % 3 else "CLAY",
        artifact_digests=PINS,
        terminal=terminal,
        adaptive_rows=(
            adaptive_row(match_id, 0, winner_a=winner_a, conservation=index % 3 == 0),
            adaptive_row(match_id, 1, winner_a=winner_a),
        ),
        trade_rows=tuple(
            trade_row(match_id, index, horizon, profitable=winner_a, conservation=index % 3 == 0)
            for horizon in HORIZONS
        ),
    )


def dataset(count: int = 8) -> TrainingDataset:
    return TrainingDataset(tuple(completed_match(index) for index in range(count)), active_match_ids=())


CONFIG = TrainingConfig(
    min_train_matches=3,
    validation_matches=2,
    test_matches=2,
    l2_candidates=(Decimal("0"), Decimal("0.05")),
    iterations=40,
)


class PartitionTests(unittest.TestCase):
    def test_partition_and_training_revalidate_a_tampered_frozen_config(self) -> None:
        config = replace(CONFIG)
        object.__setattr__(config, "validation_matches", 0)
        with self.assertRaises(TrainingError):
            partition_matches(dataset(), config)
        with self.assertRaises(TrainingError):
            train_models(dataset(), config)

    def test_partition_is_chronological_match_grouped_and_disjoint(self) -> None:
        partitions = partition_matches(dataset(), CONFIG)

        self.assertEqual(partitions.train_match_ids, ("match-00", "match-01", "match-02", "match-03"))
        self.assertEqual(partitions.validation_match_ids, ("match-04", "match-05"))
        self.assertEqual(partitions.test_match_ids, ("match-06", "match-07"))
        self.assertFalse(set(partitions.train_match_ids) & set(partitions.validation_match_ids))
        self.assertFalse(set(partitions.train_match_ids) & set(partitions.test_match_ids))
        self.assertEqual(len(partitions.partition_digest), 64)

    def test_minimum_independent_matches_and_causal_boundaries_are_enforced(self) -> None:
        with self.assertRaises(TrainingError):
            partition_matches(dataset(6), CONFIG)

        matches = list(dataset().matches)
        matches[3] = replace(matches[3], terminal=replace(matches[3].terminal, ended_at=matches[4].started_at + timedelta(hours=1)))
        with self.assertRaises(TrainingError):
            partition_matches(TrainingDataset(tuple(matches), ()), CONFIG)


class TrainingInputTests(unittest.TestCase):
    def test_trade_rows_reject_settlement_statuses_and_noninteraction_conservation_values(self) -> None:
        value = dataset().matches[0].trade_rows[0]
        with self.assertRaises(TrainingError):
            replace(value, label_status=LabelStatus.UNRESOLVED, net_pnl=None)
        with self.assertRaises(TrainingError):
            replace(value, label_status=LabelStatus.VOID, net_pnl=None)
        with self.assertRaises(TrainingError):
            replace(value, conservation_feature=Decimal("0.5"))

    def test_trade_features_reject_impossible_price_depth_and_time_domains(self) -> None:
        value = dataset().matches[0].trade_rows[0]
        invalid = {
            "fair_value_edge": Decimal("1.01"),
            "spread": Decimal("-0.01"),
            "ask_price": Decimal("1.01"),
            "visible_depth": Decimal("-1"),
            "imbalance": Decimal("-1.01"),
            "recent_book_move": Decimal("1.01"),
            "transition_age_seconds": Decimal("-0.01"),
            "capture_staleness_seconds": Decimal("-0.01"),
            "simulated_quantity": Decimal("-1"),
            "latency_seconds": Decimal("-0.01"),
            "fee": Decimal("-0.01"),
        }
        for name, replacement in invalid.items():
            with self.subTest(name=name), self.assertRaises(TrainingError):
                features = list(value.features)
                features[TRADE_FEATURE_ORDER.index(name)] = replacement
                replace(value, features=tuple(features))

    def test_each_horizon_row_timestamp_is_causal_and_in_seconds(self) -> None:
        first = dataset().matches[0]
        self.assertEqual(
            tuple(row.observed_at - first.started_at for row in first.trade_rows),
            tuple(timedelta(seconds=horizon) for horizon in HORIZONS),
        )
        self.assertTrue(all(row.observed_at < first.terminal.ended_at for row in first.trade_rows))

    def test_training_refuses_any_active_or_noncompleted_match(self) -> None:
        with self.assertRaises(TrainingError):
            train_models(replace(dataset(), active_match_ids=("live-match",)), CONFIG)

        matches = list(dataset().matches)
        matches[0] = replace(matches[0], terminal=replace(matches[0].terminal, status=TerminalStatus.HALTED, result=None))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_training_revalidates_tampered_frozen_input_records(self) -> None:
        matches = list(dataset().matches)
        terminal = matches[1].terminal
        object.__setattr__(terminal, "result", "invalid-player")
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        trade = first.trade_rows[0]
        object.__setattr__(trade, "net_pnl", None)
        matches[0] = replace(first, trade_rows=(trade,) + first.trade_rows[1:])
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_frozen_artifact_provenance_is_mandatory(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        bad_adaptive = replace(first.adaptive_rows[0], artifact_digest="d" * 64)
        matches[0] = replace(first, adaptive_rows=(bad_adaptive,) + first.adaptive_rows[1:])
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_transition_and_action_source_ids_cannot_be_reused_across_matches(self) -> None:
        matches = list(dataset().matches)
        first, second = matches[0], matches[1]
        duplicate_transition = replace(
            second.adaptive_rows[0],
            transition_id=first.adaptive_rows[0].transition_id,
        )
        matches[1] = replace(second, adaptive_rows=(duplicate_transition,) + second.adaptive_rows[1:])
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first, second = matches[0], matches[1]
        duplicate_action = tuple(replace(row, action_id=first.trade_rows[0].action_id) for row in second.trade_rows)
        matches[1] = replace(second, trade_rows=duplicate_action)
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_prematch_probability_is_frozen_for_the_whole_match(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        changed_prior = replace(first.adaptive_rows[1], prematch_probability=Decimal("0.7"))
        matches[0] = replace(first, adaptive_rows=(first.adaptive_rows[0], changed_prior))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_adaptive_point_winner_and_conservation_features_are_semantically_strict(self) -> None:
        first = dataset().matches[0]
        row = first.adaptive_rows[0]
        features = list(row.features)
        features[ADAPTIVE_FEATURE_ORDER.index("point_winner_a")] *= Decimal("-1")
        bad_winner = replace(row, features=tuple(features))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset((replace(first, adaptive_rows=(bad_winner,) + first.adaptive_rows[1:]),) + dataset().matches[1:], ()), CONFIG)

        features = list(row.features)
        features[ADAPTIVE_FEATURE_ORDER.index("conservation_returning_leader_low_pressure")] = Decimal("0.5")
        bad_conservation = replace(row, features=tuple(features))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset((replace(first, adaptive_rows=(bad_conservation,) + first.adaptive_rows[1:]),) + dataset().matches[1:], ()), CONFIG)

        features = list(row.features)
        features[ADAPTIVE_FEATURE_ORDER.index("surprise_a")] = Decimal("0")
        bad_surprise = replace(row, features=tuple(features))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset((replace(first, adaptive_rows=(bad_surprise,) + first.adaptive_rows[1:]),) + dataset().matches[1:], ()), CONFIG)

    def test_every_action_has_every_required_horizon(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        split_action = replace(first.trade_rows[1], action_id="different-action")
        matches[0] = replace(first, trade_rows=(first.trade_rows[0], split_action, first.trade_rows[2]))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_horizon_observations_share_the_exact_action_target_clock(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        rows = list(first.trade_rows)
        rows[2] = replace(rows[2], observed_at=first.started_at + timedelta(seconds=301))
        matches[0] = replace(first, trade_rows=tuple(rows))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_action_time_must_be_in_match_but_later_targets_may_follow_terminal(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        prestart_action = first.started_at - timedelta(seconds=10)
        rows = tuple(
            replace(row, observed_at=prestart_action + timedelta(seconds=row.horizon_seconds))
            for row in first.trade_rows
        )
        matches[0] = replace(first, trade_rows=rows)
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        near_terminal_action = first.terminal.ended_at - timedelta(seconds=10)
        rows = tuple(
            replace(
                row,
                observed_at=near_terminal_action + timedelta(seconds=row.horizon_seconds),
                label_status=LabelStatus.CENSORED,
                net_pnl=None,
            )
            for row in first.trade_rows
        )
        matches[0] = replace(first, trade_rows=rows)
        train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_action_predictors_are_frozen_across_horizon_targets(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        rows = list(first.trade_rows)
        features = list(rows[2].features)
        features[TRADE_FEATURE_ORDER.index("fair_value_edge")] += Decimal("0.1")
        rows[2] = replace(rows[2], features=tuple(features))
        matches[0] = replace(first, trade_rows=tuple(rows))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_missing_required_pin_is_a_training_error_not_a_key_error(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        missing_trade = tuple(pin for pin in PINS if pin[0] != "trade_value")
        for row in first.trade_rows:
            object.__setattr__(row, "artifact_digests", missing_trade)
        matches[0] = replace(first, artifact_digests=missing_trade)
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        missing_adaptive = (("prematch", "b" * 64), ("trade_value", "c" * 64))
        matches[0] = replace(first, artifact_digests=missing_adaptive)
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        bad_trade = replace(first.trade_rows[0], artifact_digests=(("adaptive", "d" * 64),) + PINS[1:])
        matches[0] = replace(first, trade_rows=(bad_trade,) + first.trade_rows[1:])
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        after_terminal = replace(first.trade_rows[0], observed_at=first.terminal.ended_at + timedelta(seconds=1))
        matches[0] = replace(first, trade_rows=(after_terminal,) + first.trade_rows[1:])
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)


class ModelTrainingTests(unittest.TestCase):
    def test_nested_bundle_cutoffs_counts_and_bootstrap_neutrality_are_strict(self) -> None:
        result = train_models(dataset(), CONFIG)
        adaptive = result.artifacts.adaptive
        trade = result.artifacts.trade_value

        shifted_adaptive = AdaptiveArtifact.create(
            cutoff=adaptive.cutoff - timedelta(seconds=1),
            source_digests=adaptive.source_digests,
            coefficients=adaptive.coefficients,
            point_coefficients=adaptive.point_coefficients,
        )
        with self.assertRaises(TrainingError):
            ModelArtifacts.create(
                partition_digest=result.partitions.partition_digest,
                input_digest=result.artifacts.input_digest,
                chosen_l2=result.chosen_l2,
                adaptive=shifted_adaptive,
                trade_value=trade,
                adaptive_sample_count=result.artifacts.adaptive_sample_count,
                adaptive_match_count=result.artifacts.adaptive_match_count,
            )

        horizon_models = list(trade.horizon_models)
        horizon_models[0] = replace(
            horizon_models[0],
            classification_match_count=1,
            pnl_match_count=1,
        )
        with self.assertRaises(TrainingError):
            TradeValueArtifact.create(
                cutoff=trade.cutoff,
                source_digest=trade.source_digest,
                normalization=trade.normalization,
                horizon_models=tuple(horizon_models),
                chosen_l2=trade.chosen_l2,
                sample_count=trade.sample_count,
                match_count=trade.match_count,
            )

        bootstrap_trade = bootstrap_trade_value_artifact(cutoff=BASE - timedelta(days=1))
        nonneutral_adaptive = bootstrap_adaptive_artifact(cutoff=bootstrap_trade.cutoff)
        object.__setattr__(nonneutral_adaptive, "coefficients", tuple(Decimal("1") for _ in ADAPTIVE_FEATURE_ORDER))
        with self.assertRaises(TrainingError):
            ModelArtifacts.create(
                partition_digest="d" * 64,
                input_digest=bootstrap_trade.source_digest,
                chosen_l2=Decimal("0"),
                adaptive=nonneutral_adaptive,
                trade_value=bootstrap_trade,
                adaptive_sample_count=0,
                adaptive_match_count=0,
                training_kind="bootstrap",
            )

    def test_bootstrap_trade_value_artifact_is_deterministic_neutral_and_explicitly_no_edge(self) -> None:
        cutoff = BASE - timedelta(days=1)

        first = bootstrap_trade_value_artifact(cutoff=cutoff)
        second = bootstrap_trade_value_artifact(cutoff=cutoff)

        self.assertEqual(first, second)
        self.assertEqual((first.training_kind, first.claim_status, first.edge_claim), ("bootstrap", "NO_EDGE_CLAIM", False))
        self.assertEqual((first.sample_count, first.match_count), (0, 0))
        self.assertEqual(first.normalization.means, tuple(Decimal("0") for _ in TRADE_FEATURE_ORDER))
        self.assertEqual(first.normalization.scales, tuple(Decimal("1") for _ in TRADE_FEATURE_ORDER))
        self.assertEqual(tuple(model.horizon_seconds for model in first.horizon_models), HORIZONS)
        for model in first.horizon_models:
            self.assertEqual(
                (
                    model.classification_sample_count,
                    model.classification_match_count,
                    model.pnl_sample_count,
                    model.pnl_match_count,
                ),
                (0, 0, 0, 0),
            )
            for head in (model.profit_head, model.pnl_head, model.no_fill_head, model.censor_head):
                self.assertEqual(head.intercept, Decimal("0"))
                self.assertEqual(head.coefficients, tuple(Decimal("0") for _ in TRADE_FEATURE_ORDER))
        prediction = predict_trade(first, dataset().matches[0].trade_rows[0])
        self.assertEqual(
            (
                prediction.probability_profit,
                prediction.expected_net_pnl,
                prediction.probability_no_fill,
                prediction.probability_censored,
            ),
            (Decimal("0.5"), Decimal("0"), Decimal("0.5"), Decimal("0.5")),
        )
        with self.assertRaises(TrainingError):
            replace(first, training_kind="trained")

    def test_trade_artifact_refuses_inference_at_or_before_its_cutoff(self) -> None:
        result = train_models(dataset(), CONFIG)
        with self.assertRaises(TrainingError):
            predict_trade(result.artifacts.trade_value, dataset().matches[0].trade_rows[0])

    def test_match_head_keeps_each_rows_frozen_prematch_logit_offset(self) -> None:
        result = train_models(dataset(), CONFIG)
        high = replace(
            dataset().matches[0].adaptive_rows[0],
            features=tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER),
            prematch_probability=Decimal("0.8"),
        )
        low = replace(high, prematch_probability=Decimal("0.2"))

        high_probability = predict_adaptive_match(result.artifacts.adaptive, high)
        low_probability = predict_adaptive_match(result.artifacts.adaptive, low)

        self.assertLess(abs(high_probability - Decimal("0.8")), Decimal("1e-24"))
        self.assertLess(abs(low_probability - Decimal("0.2")), Decimal("1e-24"))
        self.assertEqual(high_probability + low_probability, Decimal("1"))

    def test_every_frozen_model_and_artifact_revalidates_tampering(self) -> None:
        result = train_models(dataset(), CONFIG)
        trade = result.artifacts.trade_value
        model = trade.horizon_models[0]

        self.assertEqual((result.artifacts.training_kind, trade.training_kind), ("trained", "trained"))

        with self.assertRaises(TrainingError):
            replace(trade.normalization, scales=(Decimal("0"),) + trade.normalization.scales[1:])
        with self.assertRaises(TrainingError):
            replace(model.profit_head, intercept=Decimal("NaN"))
        with self.assertRaises(TrainingError):
            replace(model, horizon_seconds=31)
        with self.assertRaises(TrainingError):
            replace(trade, artifact_digest="0" * 64)
        with self.assertRaises(TrainingError):
            replace(result.artifacts, adaptive_sample_count=-1)

        other_partitions = partition_matches(
            TrainingDataset(tuple(completed_match(index) for index in range(1, 9)), ()),
            CONFIG,
        )
        with self.assertRaises(TrainingError):
            replace(result, partitions=other_partitions)
        candidates = tuple(candidate for candidate, _ in result.validation_scores)
        reversed_choice = (
            (candidates[0], Decimal("999")),
            (candidates[1], Decimal("0")),
        )
        with self.assertRaises(TrainingError):
            replace(result, validation_scores=reversed_choice)
        with self.assertRaises(TrainingError):
            replace(result, validation_scores=((candidates[0],),))  # type: ignore[arg-type]

    def test_adaptive_point_match_and_each_horizon_are_fitted_with_counts(self) -> None:
        result = train_models(dataset(), CONFIG)

        self.assertEqual(result.artifacts.adaptive.feature_order, ADAPTIVE_FEATURE_ORDER)
        self.assertTrue(any(value != 0 for value in result.artifacts.adaptive.point_coefficients))
        self.assertTrue(any(value != 0 for value in result.artifacts.adaptive.coefficients))
        self.assertEqual((result.artifacts.adaptive_sample_count, result.artifacts.adaptive_match_count), (8, 4))
        self.assertEqual(tuple(model.horizon_seconds for model in result.artifacts.trade_value.horizon_models), HORIZONS)
        for model in result.artifacts.trade_value.horizon_models:
            self.assertEqual((model.pnl_sample_count, model.pnl_match_count), (4, 4))
            prediction = predict_trade(result.artifacts.trade_value, dataset().matches[-1].trade_rows[HORIZONS.index(model.horizon_seconds)])
            self.assertGreater(prediction.probability_profit, Decimal("0"))
            self.assertLess(prediction.probability_profit, Decimal("1"))
            self.assertGreater(prediction.probability_no_fill, Decimal("0"))
            self.assertLess(prediction.probability_censored, Decimal("1"))

    def test_no_fill_and_censored_rows_train_explicit_heads_but_not_pnl_magnitude(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        matches[0] = replace(first, trade_rows=tuple(
            trade_row(first.match_id, 0, horizon, profitable=False, status=LabelStatus.NO_FILL, fill_outcome=FillOutcome.EMPTY_DEPTH)
            for horizon in HORIZONS
        ))
        second = matches[1]
        second_rows = list(second.trade_rows)
        second_rows[1] = trade_row(second.match_id, 1, 60, profitable=False, status=LabelStatus.CENSORED, fill_outcome=FillOutcome.FILLED)
        matches[1] = replace(second, trade_rows=tuple(second_rows))

        result = train_models(TrainingDataset(tuple(matches), ()), CONFIG)
        by_horizon = {model.horizon_seconds: model for model in result.artifacts.trade_value.horizon_models}

        self.assertEqual(by_horizon[30].classification_sample_count, 4)
        self.assertEqual(by_horizon[30].pnl_sample_count, 3)
        self.assertEqual(by_horizon[60].classification_sample_count, 4)
        self.assertEqual(by_horizon[60].pnl_sample_count, 2)

    def test_hyperparameter_selection_and_artifacts_do_not_read_test_values(self) -> None:
        original = dataset()
        poisoned_matches = list(original.matches)
        for position in (-2, -1):
            item = poisoned_matches[position]
            adaptive = []
            for row in item.adaptive_rows:
                features = list(row.features)
                features[ADAPTIVE_FEATURE_ORDER.index("elapsed_seconds_proxy")] += Decimal("1000")
                adaptive.append(replace(row, features=tuple(features)))
            trade = tuple(replace(row, features=trade_features(profitable=False, offset=Decimal("0.1")), net_pnl=Decimal("-999")) for row in item.trade_rows)
            poisoned_matches[position] = replace(item, adaptive_rows=tuple(adaptive), trade_rows=trade)

        first = train_models(original, CONFIG)
        second = train_models(TrainingDataset(tuple(poisoned_matches), ()), CONFIG)

        self.assertEqual(first.chosen_l2, second.chosen_l2)
        self.assertEqual(first.validation_scores, second.validation_scores)
        self.assertEqual(first.artifacts, second.artifacts)

    def test_training_is_reproducible_across_ambient_decimal_context(self) -> None:
        with localcontext() as context:
            context.prec = 8
            low = train_models(dataset(), CONFIG)
        with localcontext() as context:
            context.prec = 50
            high = train_models(dataset(), CONFIG)

        self.assertEqual(low, high)

        row = dataset().matches[-1]
        with localcontext() as context:
            context.prec = 8
            low_adaptive = predict_adaptive_match(low.artifacts.adaptive, row.adaptive_rows[0])
            low_trade = predict_trade(low.artifacts.trade_value, row.trade_rows[0])
        with localcontext() as context:
            context.prec = 50
            high_adaptive = predict_adaptive_match(low.artifacts.adaptive, row.adaptive_rows[0])
            high_trade = predict_trade(low.artifacts.trade_value, row.trade_rows[0])
        self.assertEqual((low_adaptive, low_trade), (high_adaptive, high_trade))


class AtomicPublishTests(unittest.TestCase):
    def test_post_replace_failure_rolls_back_with_and_without_a_prior_artifact(self) -> None:
        class FailFirstDirectorySync(AtomicArtifactPublisher):
            def __init__(self, root: Path) -> None:
                super().__init__(root)
                self.calls = 0

            def _fsync_directory(self) -> None:
                self.calls += 1
                if self.calls == 1:
                    raise OSError("injected post-replace failure")
                super()._fsync_directory()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stable = AtomicArtifactPublisher(root)
            first = train_and_publish(dataset(), CONFIG, stable)
            prior = stable.current_bytes()
            changed = train_models(TrainingDataset(tuple(completed_match(index) for index in range(1, 9)), ()), CONFIG)
            with self.assertRaises(TrainingError):
                FailFirstDirectorySync(root).publish(changed.artifacts)
            self.assertEqual(stable.current_bytes(), prior)
            self.assertIn(first.artifacts.artifact_digest.encode("ascii"), prior)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(TrainingError):
                FailFirstDirectorySync(root).publish(train_models(dataset(), CONFIG).artifacts)
            self.assertFalse((root / "current-model-artifacts.json").exists())

    def test_concurrent_publishers_serialize_prior_read_replace_and_rollback(self) -> None:
        class FailFirstDirectorySync(AtomicArtifactPublisher):
            def __init__(self, root: Path, entered: Event) -> None:
                super().__init__(root, before_replace=entered.set)
                self.calls = 0

            def _fsync_directory(self) -> None:
                self.calls += 1
                if self.calls == 1:
                    raise OSError("injected post-replace failure")
                super()._fsync_directory()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            AtomicArtifactPublisher(root).publish(train_models(dataset(), CONFIG).artifacts)
            second_artifacts = train_models(TrainingDataset(tuple(completed_match(index) for index in range(1, 9)), ()), CONFIG).artifacts
            third_artifacts = train_models(TrainingDataset(tuple(completed_match(index) for index in range(2, 10)), ()), CONFIG).artifacts
            first_entered, release_first, second_entered = Event(), Event(), Event()
            errors: list[BaseException] = []

            def hold_before_replace() -> None:
                first_entered.set()
                if not release_first.wait(5):
                    raise RuntimeError("publisher test timeout")

            def publish_second() -> None:
                try:
                    AtomicArtifactPublisher(root, before_replace=hold_before_replace).publish(second_artifacts)
                except BaseException as error:
                    errors.append(error)

            def publish_third() -> None:
                try:
                    FailFirstDirectorySync(root, second_entered).publish(third_artifacts)
                except BaseException as error:
                    errors.append(error)

            first_thread = Thread(target=publish_second)
            second_thread = Thread(target=publish_third)
            first_thread.start()
            self.assertTrue(first_entered.wait(5))
            second_thread.start()
            self.assertFalse(second_entered.wait(0.1))
            release_first.set()
            first_thread.join(5)
            second_thread.join(5)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], TrainingError)
            current = AtomicArtifactPublisher(root).current_bytes()
            self.assertIn(second_artifacts.artifact_digest.encode("ascii"), current)

    def test_publish_occurs_only_after_success_and_every_failure_preserves_prior(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            publisher = AtomicArtifactPublisher(root)
            first = train_and_publish(dataset(), CONFIG, publisher)
            prior = publisher.current_bytes()
            self.assertIn(first.artifacts.artifact_digest.encode("ascii"), prior)

            with self.assertRaises(TrainingError):
                train_and_publish(replace(dataset(), active_match_ids=("live",)), CONFIG, publisher)
            self.assertEqual(publisher.current_bytes(), prior)

            def fail_before_replace() -> None:
                raise OSError("injected publish failure")

            failing = AtomicArtifactPublisher(root, before_replace=fail_before_replace)
            changed = TrainingDataset(tuple(completed_match(index) for index in range(1, 9)), ())
            with self.assertRaises(TrainingError):
                train_and_publish(changed, CONFIG, failing)
            self.assertEqual(publisher.current_bytes(), prior)


if __name__ == "__main__":
    unittest.main()
