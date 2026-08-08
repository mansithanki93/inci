from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import tempfile
from threading import Event, Thread
import unittest
from pathlib import Path

from inci_shadow_lab.adaptive import ADAPTIVE_FEATURE_ORDER, POINT_FEATURE_ORDER, AdaptiveArtifact, AdaptiveTrainingRow, bootstrap_adaptive_artifact
from inci_shadow_lab.contracts import ActionKind, FillOutcome, LabelStatus, PlayerSide, Terminal, TerminalStatus
from inci_shadow_lab.training import (
    TRADE_FEATURE_ORDER,
    AtomicArtifactPublisher,
    CompletedMatchInput,
    ModelArtifacts,
    TradeHorizonTarget,
    TradePredictorInput,
    TradeTrainingRow,
    TradeValueArtifact,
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
    if conservation:
        outcome = Decimal("1") if point_a else Decimal("-1")
        leader = Decimal("1") if winner_a else Decimal("-1")
        values[ADAPTIVE_FEATURE_ORDER.index("server_a")] = -leader
        values[ADAPTIVE_FEATURE_ORDER.index("break_advantage_a")] = leader
        values[ADAPTIVE_FEATURE_ORDER.index("deciding_set")] = outcome
        values[ADAPTIVE_FEATURE_ORDER.index("conservation_context_x_point_outcome_a")] = outcome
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
        "conservation_context_x_point_outcome_for_action": Decimal("0"),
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
) -> TradeTrainingRow:
    pnl = (Decimal("0.30") if profitable else Decimal("-0.20")) if status is LabelStatus.AVAILABLE else None
    features = list(trade_features(profitable=profitable, offset=offset))
    features[TRADE_FEATURE_ORDER.index("conservation_context_x_point_outcome_for_action")] = Decimal("1") if conservation else Decimal("0")
    predictor = TradePredictorInput(
        predictor_id=f"predictor-{match_id}",
        opportunity_id=f"opportunity-{match_id}",
        action_id=f"action-{match_id}",
        match_id=match_id,
        decision_at=BASE + timedelta(days=day),
        tour="ATP" if day % 2 == 0 else "WTA",
        surface="HARD" if day % 3 else "CLAY",
        artifact_digests=PINS,
        action_kind=ActionKind.BUY_A if profitable else ActionKind.BUY_B,
        features=tuple(features),
    )
    target = TradeHorizonTarget(
        row_id=f"trade-{match_id}-{horizon}",
        predictor_id=predictor.predictor_id,
        horizon_seconds=horizon,
        target_at=predictor.decision_at + timedelta(seconds=horizon),
        fill_outcome=fill_outcome,
        label_status=status,
        net_pnl=pnl,
    )
    return TradeTrainingRow(predictor, target)


def with_predictor(row: TradeTrainingRow, **changes: object) -> TradeTrainingRow:
    return replace(row, predictor=replace(row.predictor, **changes))


def with_target(row: TradeTrainingRow, **changes: object) -> TradeTrainingRow:
    return replace(row, target=replace(row.target, **changes))


def with_decision(row: TradeTrainingRow, decision_at: datetime) -> TradeTrainingRow:
    return TradeTrainingRow(
        replace(row.predictor, decision_at=decision_at),
        replace(row.target, target_at=decision_at + timedelta(seconds=row.horizon_seconds)),
    )


def predictor_for_artifact(row: TradeTrainingRow, artifact: TradeValueArtifact) -> TradePredictorInput:
    pins = tuple(
        (name, artifact.artifact_digest if name == "trade_value" else value)
        for name, value in row.artifact_digests
    )
    return replace(row.predictor, artifact_digests=pins)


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
        terminal_received_at=terminal.ended_at,
        training_available_at=terminal.ended_at,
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

    def test_partition_boundaries_include_late_horizon_label_availability(self) -> None:
        matches = list(dataset().matches)
        matches[3] = replace(
            matches[3],
            training_available_at=matches[4].started_at + timedelta(seconds=1),
        )
        with self.assertRaisesRegex(TrainingError, "train_validation_time_overlap"):
            partition_matches(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        matches[5] = replace(
            matches[5],
            training_available_at=matches[6].started_at + timedelta(seconds=1),
        )
        with self.assertRaisesRegex(TrainingError, "validation_test_time_overlap"):
            partition_matches(TrainingDataset(tuple(matches), ()), CONFIG)


class TrainingInputTests(unittest.TestCase):
    def test_trade_prediction_input_is_unlabeled_and_targets_are_future_bound(self) -> None:
        decision_at = BASE + timedelta(hours=1)
        predictor = TradePredictorInput(
            predictor_id="predictor-1",
            opportunity_id="opportunity-1",
            action_id="action-1",
            match_id="match-1",
            decision_at=decision_at,
            tour="ATP",
            surface="HARD",
            artifact_digests=PINS,
            action_kind=ActionKind.BUY_A,
            features=trade_features(profitable=True),
        )
        target = TradeHorizonTarget(
            row_id="target-1",
            predictor_id=predictor.predictor_id,
            horizon_seconds=30,
            target_at=decision_at + timedelta(seconds=30),
            fill_outcome=FillOutcome.FILLED,
            label_status=LabelStatus.AVAILABLE,
            net_pnl=Decimal("0.3"),
        )

        joined = TradeTrainingRow(predictor=predictor, target=target)

        self.assertEqual(joined.predictor.decision_at, decision_at)
        self.assertEqual(joined.target.target_at, decision_at + timedelta(seconds=30))
        self.assertNotIn("net_pnl", TradePredictorInput.__dataclass_fields__)
        self.assertNotIn("label_status", TradePredictorInput.__dataclass_fields__)
        with self.assertRaises(TrainingError):
            TradeTrainingRow(
                predictor=predictor,
                target=replace(target, target_at=decision_at + timedelta(seconds=31)),
            )

    def test_artifact_pin_set_is_exact_and_rejects_unreviewed_components(self) -> None:
        row = dataset().matches[0].trade_rows[0]
        extra_pins = tuple(sorted(row.artifact_digests + (("unreviewed_model", "d" * 64),)))

        with self.assertRaises(TrainingError):
            replace(row.predictor, artifact_digests=extra_pins)

    def test_predict_trade_uses_decision_time_and_wait_is_zero_baseline(self) -> None:
        artifact = bootstrap_trade_value_artifact(cutoff=BASE - timedelta(seconds=1))
        exact_pins = tuple(
            (name, artifact.artifact_digest if name == "trade_value" else value)
            for name, value in PINS
        )
        common = dict(
            predictor_id="predictor-1",
            opportunity_id="opportunity-1",
            action_id="action-1",
            match_id="match-1",
            decision_at=BASE,
            tour="ATP",
            surface="HARD",
            artifact_digests=exact_pins,
            features=trade_features(profitable=True),
        )
        buy = TradePredictorInput(action_kind=ActionKind.BUY_A, **common)
        wait = TradePredictorInput(action_kind=ActionKind.WAIT, **{**common, "predictor_id": "predictor-wait", "action_id": "action-wait"})

        buy_prediction = predict_trade(artifact, buy, 30)
        wait_prediction = predict_trade(artifact, wait, 30)

        self.assertEqual(buy_prediction.expected_net_pnl, Decimal("0"))
        self.assertEqual(
            (
                wait_prediction.probability_profit,
                wait_prediction.expected_net_pnl,
                wait_prediction.probability_no_fill,
                wait_prediction.probability_censored,
            ),
            (Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")),
        )
        with self.assertRaises(TrainingError):
            predict_trade(replace(artifact, cutoff=BASE), buy, 30)
        with self.assertRaises(TrainingError):
            predict_trade(artifact, replace(buy, artifact_digests=PINS), 30)

    def test_trade_rows_reject_settlement_statuses_and_noninteraction_conservation_values(self) -> None:
        value = dataset().matches[0].trade_rows[0]
        with self.assertRaises(TrainingError):
            with_target(value, label_status=LabelStatus.UNRESOLVED, net_pnl=None)
        with self.assertRaises(TrainingError):
            with_target(value, label_status=LabelStatus.VOID, net_pnl=None)
        with self.assertRaises(TrainingError):
            features = list(value.features)
            features[TRADE_FEATURE_ORDER.index("conservation_context_x_point_outcome_for_action")] = Decimal("0.5")
            with_predictor(value, features=tuple(features))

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
                with_predictor(value, features=tuple(features))

    def test_each_horizon_row_timestamp_is_causal_and_in_seconds(self) -> None:
        first = dataset().matches[0]
        self.assertEqual(
            tuple(row.target_at - first.started_at for row in first.trade_rows),
            tuple(timedelta(seconds=horizon) for horizon in HORIZONS),
        )
        self.assertTrue(all(row.decision_at == first.started_at for row in first.trade_rows))
        self.assertTrue(all(row.target_at < first.terminal.ended_at for row in first.trade_rows))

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
        object.__setattr__(trade.target, "net_pnl", None)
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
        duplicate_action = tuple(with_predictor(row, action_id=first.trade_rows[0].action_id) for row in second.trade_rows)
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
        features[ADAPTIVE_FEATURE_ORDER.index("conservation_context_x_point_outcome_a")] = Decimal("0.5")
        with self.assertRaises(ValueError):
            replace(row, features=tuple(features))

        features = list(row.features)
        features[ADAPTIVE_FEATURE_ORDER.index("surprise_a")] = Decimal("0")
        bad_surprise = replace(row, features=tuple(features))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset((replace(first, adaptive_rows=(bad_surprise,) + first.adaptive_rows[1:]),) + dataset().matches[1:], ()), CONFIG)

    def test_every_action_has_every_required_horizon(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        split_action = with_predictor(first.trade_rows[1], action_id="different-action")
        matches[0] = replace(first, trade_rows=(first.trade_rows[0], split_action, first.trade_rows[2]))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_horizon_observations_share_the_exact_action_target_clock(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        rows = list(first.trade_rows)
        with self.assertRaises(TrainingError):
            rows[2] = with_target(rows[2], target_at=first.started_at + timedelta(seconds=301))

    def test_action_time_must_be_in_match_but_later_targets_may_follow_terminal(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        prestart_action = first.started_at - timedelta(seconds=10)
        rows = tuple(
            with_decision(row, prestart_action)
            for row in first.trade_rows
        )
        matches[0] = replace(first, trade_rows=rows)
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        near_terminal_action = first.terminal.ended_at - timedelta(seconds=10)
        rows = tuple(
            with_target(
                with_decision(row, near_terminal_action),
                label_status=LabelStatus.CENSORED,
                net_pnl=None,
            )
            for row in first.trade_rows
        )
        matches[0] = replace(
            first, trade_rows=rows,
            training_available_at=max(row.target_at for row in rows),
        )
        train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_delayed_terminal_uses_receipt_time_for_action_causality(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        received_at = first.terminal.ended_at + timedelta(seconds=10)
        available_at = received_at + timedelta(seconds=400)
        before_receipt = first.terminal.ended_at + timedelta(seconds=5)
        allowed = tuple(
            with_decision(row, before_receipt) for row in first.trade_rows
        )
        matches[0] = replace(
            first, terminal_received_at=received_at,
            training_available_at=available_at, trade_rows=allowed,
        )
        train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        after_receipt = received_at + timedelta(seconds=1)
        rejected = tuple(
            with_decision(row, after_receipt) for row in first.trade_rows
        )
        matches[0] = replace(
            first, terminal_received_at=received_at,
            training_available_at=available_at, trade_rows=rejected,
        )
        with self.assertRaisesRegex(TrainingError, "trade_action_time_not_causal"):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_surprise_validation_is_independent_of_ambient_decimal_precision(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        row = first.adaptive_rows[0]
        probability = Decimal(
            "0.52448553299652965858159909934751230123186428088598"
        )
        with localcontext() as context:
            context.prec = 50
            surprise = Decimal("1") - probability
        features = list(row.features)
        features[ADAPTIVE_FEATURE_ORDER.index("surprise_a")] = surprise
        changed = replace(
            row, point_probability_a=probability, features=tuple(features),
        )
        matches[0] = replace(
            first, adaptive_rows=(changed,) + first.adaptive_rows[1:],
        )

        with localcontext() as context:
            context.prec = 8
            partition_matches(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_action_predictors_are_frozen_across_horizon_targets(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        rows = list(first.trade_rows)
        features = list(rows[2].features)
        features[TRADE_FEATURE_ORDER.index("fair_value_edge")] += Decimal("0.1")
        rows[2] = with_predictor(rows[2], features=tuple(features))
        matches[0] = replace(first, trade_rows=tuple(rows))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        rows = list(first.trade_rows)
        rows[1] = TradeTrainingRow(
            replace(rows[1].predictor, predictor_id="different-predictor", opportunity_id="different-opportunity"),
            replace(rows[1].target, predictor_id="different-predictor"),
        )
        matches[0] = replace(first, trade_rows=tuple(rows))
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_missing_required_pin_is_a_training_error_not_a_key_error(self) -> None:
        matches = list(dataset().matches)
        first = matches[0]
        missing_trade = tuple(pin for pin in PINS if pin[0] != "trade_value")
        for row in first.trade_rows:
            object.__setattr__(row.predictor, "artifact_digests", missing_trade)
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
        bad_trade = with_predictor(first.trade_rows[0], artifact_digests=(("adaptive", "d" * 64),) + PINS[1:])
        matches[0] = replace(first, trade_rows=(bad_trade,) + first.trade_rows[1:])
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        matches = list(dataset().matches)
        first = matches[0]
        after_terminal_at = first.terminal.ended_at + timedelta(seconds=1)
        after_terminal = tuple(
            with_decision(row, after_terminal_at)
            for row in first.trade_rows
        )
        matches[0] = replace(first, trade_rows=after_terminal)
        with self.assertRaises(TrainingError):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)


class ModelTrainingTests(unittest.TestCase):
    def test_zero_opportunity_matches_remain_in_partitions_without_fabricated_samples(self) -> None:
        original = dataset()
        matches = list(original.matches)
        matches[0] = replace(matches[0], adaptive_rows=(), trade_rows=())

        result = train_models(TrainingDataset(tuple(matches), ()), CONFIG)

        self.assertIn(matches[0].match_id, result.partitions.train_match_ids)
        self.assertEqual(result.artifacts.adaptive_match_count, 5)
        self.assertEqual(result.artifacts.trade_value.match_count, 5)

        matches[1] = replace(matches[1], adaptive_rows=(), trade_rows=())
        with self.assertRaisesRegex(TrainingError, "insufficient_sampled_train_matches"):
            train_models(TrainingDataset(tuple(matches), ()), CONFIG)

    def test_each_model_head_has_its_own_predeclared_validation_objective(self) -> None:
        result = train_models(dataset(), CONFIG)
        expected = {
            "adaptive_match",
            "adaptive_point",
            *(f"trade_{horizon}_{head}" for horizon in HORIZONS for head in ("profit", "pnl", "no_fill", "censor")),
        }

        self.assertEqual({selection.head_name for selection in result.selections}, expected)
        self.assertEqual(tuple(selection.head_name for selection in result.selections), tuple(sorted(expected)))
        for selection in result.selections:
            self.assertIn(selection.objective, {"equal_match_binary_log_loss", "equal_match_squared_error"})
            self.assertEqual(
                selection.chosen_l2,
                min(selection.validation_scores, key=lambda item: (item[1], item[0]))[0],
            )
        self.assertFalse(hasattr(result, "chosen_l2"))

    def test_trade_fitting_gives_each_independent_match_equal_total_weight(self) -> None:
        original = dataset()
        first = original.matches[0]
        duplicate_rows = tuple(
            TradeTrainingRow(
                replace(
                    row.predictor,
                    predictor_id=f"{row.predictor.predictor_id}-duplicate",
                    opportunity_id=f"{row.predictor.opportunity_id}-duplicate",
                    action_id=f"{row.predictor.action_id}-duplicate",
                ),
                replace(
                    row.target,
                    row_id=f"{row.row_id}-duplicate",
                    predictor_id=f"{row.predictor.predictor_id}-duplicate",
                ),
            )
            for row in first.trade_rows
        )
        duplicated = TrainingDataset(
            (replace(first, trade_rows=first.trade_rows + duplicate_rows),) + original.matches[1:],
            (),
        )

        base_artifact = train_models(original, CONFIG).artifacts.trade_value
        duplicated_artifact = train_models(duplicated, CONFIG).artifacts.trade_value

        self.assertEqual(base_artifact.normalization, duplicated_artifact.normalization)
        for base_model, duplicated_model in zip(base_artifact.horizon_models, duplicated_artifact.horizon_models, strict=True):
            self.assertEqual(
                (base_model.profit_head, base_model.pnl_head, base_model.no_fill_head, base_model.censor_head),
                (duplicated_model.profit_head, duplicated_model.pnl_head, duplicated_model.no_fill_head, duplicated_model.censor_head),
            )

    def test_adaptive_leverage_weights_are_normalized_within_each_match(self) -> None:
        original = dataset()
        first = original.matches[0]
        scaled = replace(
            first,
            adaptive_rows=tuple(replace(row, point_weight=row.point_weight * Decimal("100")) for row in first.adaptive_rows),
        )

        base = train_models(original, CONFIG).artifacts.adaptive
        changed = train_models(TrainingDataset((scaled,) + original.matches[1:], ()), CONFIG).artifacts.adaptive

        self.assertEqual(base.coefficients, changed.coefficients)
        self.assertEqual(base.point_coefficients, changed.point_coefficients)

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
                selections=result.selections,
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
                selections=trade.selections,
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
                selections=(),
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
        row = dataset().matches[0].trade_rows[0]
        prediction = predict_trade(first, predictor_for_artifact(row, first), row.horizon_seconds)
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
        row = dataset().matches[0].trade_rows[0]
        with self.assertRaises(TrainingError):
            predict_trade(result.artifacts.trade_value, row.predictor, row.horizon_seconds)

    def test_match_head_keeps_each_rows_frozen_prematch_logit_offset(self) -> None:
        result = train_models(dataset(), CONFIG)
        high = replace(
            dataset().matches[0].adaptive_rows[0],
            artifact_digest=result.artifacts.adaptive.artifact_digest,
            features=tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER),
            prematch_probability=Decimal("0.8"),
        )
        low = replace(high, prematch_probability=Decimal("0.2"))

        high_probability = predict_adaptive_match(result.artifacts.adaptive, high)
        low_probability = predict_adaptive_match(result.artifacts.adaptive, low)

        self.assertLess(abs(high_probability - Decimal("0.8")), Decimal("1e-24"))
        self.assertLess(abs(low_probability - Decimal("0.2")), Decimal("1e-24"))
        self.assertEqual(high_probability + low_probability, Decimal("1"))

    def test_public_adaptive_prediction_requires_the_exact_candidate_pin(self) -> None:
        result = train_models(dataset(), CONFIG)
        historical_row = dataset().matches[0].adaptive_rows[0]

        with self.assertRaises(TrainingError):
            predict_adaptive_match(result.artifacts.adaptive, historical_row)

        pinned = replace(historical_row, artifact_digest=result.artifacts.adaptive.artifact_digest)
        self.assertTrue(Decimal("0") < predict_adaptive_match(result.artifacts.adaptive, pinned) < Decimal("1"))

    def test_selection_ignores_prior_artifact_dependent_validation_features(self) -> None:
        original = dataset()
        changed_matches = list(original.matches)
        for position in (4, 5):
            match = changed_matches[position]
            adaptive_rows = []
            for row in match.adaptive_rows:
                features = list(row.features)
                features[ADAPTIVE_FEATURE_ORDER.index("recent_server_residual_a")] += Decimal("7")
                features[ADAPTIVE_FEATURE_ORDER.index("recent_return_residual_a")] -= Decimal("5")
                adaptive_rows.append(replace(row, features=tuple(features)))
            trade_rows = []
            for row in match.trade_rows:
                features = list(row.features)
                features[TRADE_FEATURE_ORDER.index("fair_value_edge")] *= Decimal("-1")
                trade_rows.append(with_predictor(row, features=tuple(features)))
            changed_matches[position] = replace(
                match,
                adaptive_rows=tuple(adaptive_rows),
                trade_rows=tuple(trade_rows),
            )

        base = train_models(original, CONFIG)
        changed = train_models(TrainingDataset(tuple(changed_matches), ()), CONFIG)

        dependent_adaptive = {
            ADAPTIVE_FEATURE_ORDER.index("recent_server_residual_a"),
            ADAPTIVE_FEATURE_ORDER.index("recent_return_residual_a"),
            ADAPTIVE_FEATURE_ORDER.index("surprise_a"),
        }
        self.assertEqual(base.selections, changed.selections)
        self.assertEqual(base.artifacts.adaptive.coefficients, changed.artifacts.adaptive.coefficients)
        self.assertTrue(all(
            base.artifacts.adaptive.coefficients[index] == Decimal("0")
            for index in dependent_adaptive
        ))
        self.assertTrue(all(
            base.artifacts.adaptive.point_coefficients[
                POINT_FEATURE_ORDER.index(name)
            ] == Decimal("0")
            for name in {"recent_server_residual_a", "recent_return_residual_a"}
        ))
        edge_index = TRADE_FEATURE_ORDER.index("fair_value_edge")
        self.assertEqual(base.artifacts.trade_value.normalization.means[edge_index], Decimal("0"))
        self.assertEqual(base.artifacts.trade_value.normalization.scales[edge_index], Decimal("1"))
        for base_model, changed_model in zip(
            base.artifacts.trade_value.horizon_models,
            changed.artifacts.trade_value.horizon_models,
            strict=True,
        ):
            self.assertEqual(base_model, changed_model)
            for head in (
                base_model.profit_head,
                base_model.pnl_head,
                base_model.no_fill_head,
                base_model.censor_head,
            ):
                self.assertEqual(head.coefficients[edge_index], Decimal("0"))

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
        selection = result.selections[0]
        candidates = tuple(candidate for candidate, _ in selection.validation_scores)
        reversed_choice = tuple(
            (candidate, Decimal("0") if candidate != selection.chosen_l2 else Decimal("999"))
            for candidate in candidates
        )
        with self.assertRaises(TrainingError):
            replace(selection, validation_scores=reversed_choice)
        with self.assertRaises(TrainingError):
            replace(selection, validation_scores=((candidates[0],),))  # type: ignore[arg-type]

    def test_adaptive_point_match_and_each_horizon_are_fitted_with_counts(self) -> None:
        result = train_models(dataset(), CONFIG)

        self.assertEqual(result.artifacts.adaptive.feature_order, ADAPTIVE_FEATURE_ORDER)
        self.assertTrue(any(value != 0 for value in result.artifacts.adaptive.point_coefficients))
        self.assertTrue(any(value != 0 for value in result.artifacts.adaptive.coefficients))
        self.assertEqual((result.artifacts.adaptive_sample_count, result.artifacts.adaptive_match_count), (12, 6))
        self.assertEqual(tuple(model.horizon_seconds for model in result.artifacts.trade_value.horizon_models), HORIZONS)
        for model in result.artifacts.trade_value.horizon_models:
            self.assertEqual((model.pnl_sample_count, model.pnl_match_count), (6, 6))
            row = dataset().matches[-1].trade_rows[HORIZONS.index(model.horizon_seconds)]
            prediction = predict_trade(result.artifacts.trade_value, predictor_for_artifact(row, result.artifacts.trade_value), row.horizon_seconds)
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

        self.assertEqual(by_horizon[30].classification_sample_count, 6)
        self.assertEqual(by_horizon[30].pnl_sample_count, 5)
        self.assertEqual(by_horizon[60].classification_sample_count, 6)
        self.assertEqual(by_horizon[60].pnl_sample_count, 4)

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
            trade = tuple(
                with_target(
                    with_predictor(row, features=trade_features(profitable=False, offset=Decimal("0.1"))),
                    net_pnl=Decimal("-999"),
                )
                for row in item.trade_rows
            )
            poisoned_matches[position] = replace(item, adaptive_rows=tuple(adaptive), trade_rows=trade)

        first = train_models(original, CONFIG)
        second = train_models(TrainingDataset(tuple(poisoned_matches), ()), CONFIG)

        self.assertEqual(first.selections, second.selections)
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
        pinned_adaptive_row = replace(
            row.adaptive_rows[0],
            artifact_digest=low.artifacts.adaptive.artifact_digest,
        )
        with localcontext() as context:
            context.prec = 8
            low_adaptive = predict_adaptive_match(low.artifacts.adaptive, pinned_adaptive_row)
            low_trade = predict_trade(low.artifacts.trade_value, predictor_for_artifact(row.trade_rows[0], low.artifacts.trade_value), row.trade_rows[0].horizon_seconds)
        with localcontext() as context:
            context.prec = 50
            high_adaptive = predict_adaptive_match(low.artifacts.adaptive, pinned_adaptive_row)
            high_trade = predict_trade(low.artifacts.trade_value, predictor_for_artifact(row.trade_rows[0], low.artifacts.trade_value), row.trade_rows[0].horizon_seconds)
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
