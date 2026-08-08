from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from inci_shadow_lab.canonical import record_id
from inci_shadow_lab.contracts import ActionKind, Binding, FillOutcome, LabelStatus
from inci_shadow_lab.kalshi_public import (
    KalshiMarket,
    KalshiSettlement,
    SettlementState,
)
from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
from inci_shadow_lab.paper_broker import PaperBroker
from inci_shadow_lab.runtime import ShadowRuntime
from inci_shadow_lab.store import JsonlStore
from tests.shadow_lab.test_runtime_cli import (
    START,
    artifacts,
    binding,
    books,
    completed_match_payload,
    match,
    priced_books,
    snapshot,
)


def _runtime(
    root: Path,
    *,
    enrolled_binding: Binding | None = None,
    latency: timedelta = timedelta(0),
) -> ShadowRuntime:
    prematch, adaptive, trade_value = artifacts()
    return ShadowRuntime(
        store=JsonlStore(root),
        binding=binding() if enrolled_binding is None else enrolled_binding,
        prematch_artifact=prematch,
        adaptive_artifact=adaptive,
        trade_value_artifact=trade_value,
        broker=PaperBroker(
            latency=latency, max_staleness=timedelta(seconds=5)
        ),
        horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
        settlement_labeler=SettlementLabeler(),
        sleep=lambda _: None,
        clock=lambda: START + timedelta(days=1),
    )


def _complete_without_opportunities(root: Path) -> None:
    runtime = _runtime(root)
    runtime.start(match())
    runtime.reconcile_settlement(
        markets=_final_markets(),
        terminal_payload=completed_match_payload(),
        terminal_received_at=START + timedelta(seconds=400),
    )
    runtime.store.close()


def _complete_with_one_opportunity(
    root: Path, *, include_horizon_labels: bool = True
) -> None:
    runtime = _runtime(root)
    runtime.start(match())
    runtime.collect_once(
        snapshot("0", 0), raw_payload={"sample": 0}, books=books(0)
    )
    runtime.collect_once(
        snapshot("15", 30), raw_payload={"sample": 1}, books=books(30)
    )
    if include_horizon_labels:
        runtime.label_horizons(
            books=books(60) + books(90) + books(330),
            as_of=START + timedelta(seconds=335),
        )
    runtime.reconcile_settlement(
        markets=_final_markets(),
        terminal_payload=completed_match_payload(),
        terminal_received_at=START + timedelta(seconds=400),
    )
    runtime.store.close()


def _final_markets() -> tuple[KalshiMarket, KalshiMarket]:
    return (
        KalshiMarket(
            "market-a",
            "a-yes",
            "event-1",
            "finalized",
            START + timedelta(seconds=400),
            KalshiSettlement(
                SettlementState.FINALIZED,
                Decimal("1"),
                START + timedelta(seconds=390),
            ),
            "d" * 64,
        ),
        KalshiMarket(
            "market-b",
            "b-yes",
            "event-1",
            "finalized",
            START + timedelta(seconds=400),
            KalshiSettlement(
                SettlementState.FINALIZED,
                Decimal("0"),
                START + timedelta(seconds=390),
            ),
            "e" * 64,
        ),
    )


def _complete_with_delayed_execution(
    root: Path, *, latency_seconds: int = 2, execution_seconds: int = 33,
) -> None:
    runtime = _runtime(root, latency=timedelta(seconds=latency_seconds))
    runtime.start(match())
    runtime.collect_once(
        snapshot("0", 0),
        raw_payload={"sample": 0},
        decision_books=(),
        execution_books=(),
    )
    pending = runtime.begin_decision(
        snapshot("15", 30),
        raw_payload={"sample": 1},
        decision_books=priced_books(
            31, ask_a="0.54", ask_b="0.56", prefix="decision"
        ),
    )
    assert pending is not None
    runtime.complete_execution(
        pending,
        execution_books=priced_books(
            execution_seconds, ask_a="0.60", ask_b="0.40", prefix="execution"
        ),
    )
    runtime.label_horizons(
        books=(
            priced_books(63, ask_a="0.58", ask_b="0.42", prefix="h30")
            + priced_books(93, ask_a="0.57", ask_b="0.43", prefix="h60")
            + priced_books(333, ask_a="0.56", ask_b="0.44", prefix="h300")
        ),
        as_of=START + timedelta(seconds=338),
    )
    runtime.reconcile_settlement(
        markets=_final_markets(),
        terminal_payload=completed_match_payload(),
        terminal_received_at=START + timedelta(seconds=400),
    )
    runtime.store.close()


def _start_active(root: Path) -> None:
    active_match = replace(match(), match_id="active-1")
    active_binding = Binding.create(
        provider_id_namespace="livetennisapi:v1",
        match_id="active-1",
        player_a_id="a",
        player_a_name="A",
        player_b_id="b",
        player_b_name="B",
        model_id_namespace="historical-csv-v1",
        model_player_a_id="a",
        model_player_b_id="b",
        tour="ATP",
        surface="HARD",
        scheduled_at=active_match.scheduled_at,
        event_ticker="active-event",
        player_a_ticker="active-a",
        player_b_ticker="active-b",
        reviewed_at=START - timedelta(days=2),
        reviewed_by="reviewer",
    )
    runtime = _runtime(root, enrolled_binding=active_binding)
    runtime.start(active_match)
    runtime.store.close()


class DatasetBuilderTests(unittest.TestCase):
    def test_completed_match_without_opportunities_preserves_match_identity(self) -> None:
        from inci_shadow_lab.dataset_builder import verify_and_build_match

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_without_opportunities(root)

            completed = verify_and_build_match(root)

            self.assertEqual(completed.match_id, "match-1")
            self.assertEqual(completed.adaptive_rows, ())
            self.assertEqual(completed.trade_rows, ())
            self.assertEqual(completed.terminal.result.value, "a")
            self.assertEqual(
                completed.terminal_received_at,
                START + timedelta(seconds=400),
            )
            self.assertEqual(
                completed.training_available_at,
                START + timedelta(days=1),
            )

    def test_provider_terminal_without_authoritative_pair_is_not_trainable(self) -> None:
        from inci_shadow_lab.dataset_builder import (
            DatasetBuilderError,
            verify_and_build_match,
        )
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = _runtime(root)
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            runtime.store.close()
            self.assertEqual(ReplayVerifier(root).verify().settlement_label_count, 0)
            with self.assertRaisesRegex(
                DatasetBuilderError, "authoritative_settlement_required",
            ):
                verify_and_build_match(root)

    def test_builds_adaptive_and_buy_horizon_rows_only_from_linked_evidence(self) -> None:
        from inci_shadow_lab.dataset_builder import verify_and_build_match

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_with_one_opportunity(root)

            completed = verify_and_build_match(root)

            self.assertEqual(len(completed.adaptive_rows), 1)
            adaptive = completed.adaptive_rows[0]
            self.assertEqual(adaptive.match_id, "match-1")
            self.assertEqual(adaptive.label, 1)
            self.assertEqual(len(completed.trade_rows), 6)
            self.assertEqual(
                {row.action_kind for row in completed.trade_rows},
                {ActionKind.BUY_A, ActionKind.BUY_B},
            )
            self.assertEqual(
                {row.horizon_seconds for row in completed.trade_rows},
                {30, 60, 300},
            )
            self.assertTrue(
                all(row.artifact_digests == completed.artifact_digests for row in completed.trade_rows)
            )
            with JsonlStore(root) as store:
                prediction = next(store.records("derived_adaptive_predictions"))[
                    "prediction"
                ]
                labels = {
                    (row["action_id"], row["horizon_seconds"]): row
                    for row in store.records("derived_horizon_labels")
                }
            self.assertEqual(
                adaptive.features,
                tuple(Decimal(pair[1]) for pair in prediction["features"]),
            )
            self.assertTrue(
                all(
                    row.net_pnl
                    == Decimal(labels[(row.action_id, row.horizon_seconds)]["net_pnl"])
                    for row in completed.trade_rows
                )
            )

    def test_replay_and_dataset_require_wait_at_every_horizon(self) -> None:
        from inci_shadow_lab.dataset_builder import (
            DatasetBuilderError,
            _build_completed,
        )
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            forged = root / "forged"
            _complete_with_one_opportunity(source)
            with JsonlStore(source) as store:
                wait_id = next(
                    row["record_id"]
                    for row in store.records("derived_actions")
                    if row["action"] == "wait"
                )
                labels = tuple(store.records("derived_horizon_labels"))
                horizon_intent = next(
                    row
                    for row in store.records("derived_reconciliation_intents")
                    if row["kind"] == "horizon"
                )
                old_intent_id = horizon_intent["record_id"]
                wait_label_ids = {
                    row["record_id"] for row in labels
                    if row["action_id"] == wait_id
                }
                payload = {
                    key: value for key, value in horizon_intent.items()
                    if key != "record_id"
                }
                payload["action_ids"] = [
                    value for value in payload["action_ids"] if value != wait_id
                ]
                payload["label_ids"] = [
                    value for value in payload["label_ids"]
                    if value not in wait_label_ids
                ]
                new_intent = {
                    "record_id": record_id("label_reconciliation_intent", payload),
                    **payload,
                }
                streams = tuple(
                    path.stem
                    for category in ("raw", "derived")
                    for path in sorted((source / category).glob("*.jsonl"))
                )
                rows = {
                    stream: tuple(store.records(stream)) for stream in streams
                }
            with JsonlStore(forged) as store:
                for stream in streams:
                    for row in rows[stream]:
                        if (
                            stream == "derived_horizon_labels"
                            and row["action_id"] == wait_id
                        ):
                            continue
                        if (
                            stream == "derived_reconciliation_intents"
                            and row["record_id"] == old_intent_id
                        ):
                            store.append(stream, new_intent)
                            continue
                        if (
                            stream == "derived_reconciliation_completions"
                            and row["intent_id"] == old_intent_id
                        ):
                            completion = {"intent_id": new_intent["record_id"]}
                            store.append(stream, {
                                "record_id": record_id(
                                    "label_reconciliation_completion", completion,
                                ),
                                **completion,
                            })
                            continue
                        store.append(stream, row)
            with self.assertRaisesRegex(
                ValueError, "horizon_action_coverage_invalid",
            ):
                ReplayVerifier(forged).verify()
            with JsonlStore(forged) as store:
                with self.assertRaisesRegex(
                    DatasetBuilderError, "all_wait_horizon_labels_required",
                ):
                    _build_completed(store)

    def test_dataset_keeps_verified_nonterminal_store_as_active(self) -> None:
        from inci_shadow_lab.dataset_builder import build_training_dataset

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active = root / "active"
            completed = root / "completed"
            _start_active(active)
            _complete_without_opportunities(completed)

            dataset = build_training_dataset((active, completed))

            self.assertEqual(tuple(item.match_id for item in dataset.matches), ("match-1",))
            self.assertEqual(dataset.active_match_ids, ("active-1",))

    def test_dataset_rejects_duplicate_match_identity(self) -> None:
        from inci_shadow_lab.dataset_builder import (
            DatasetBuilderError,
            build_training_dataset,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_without_opportunities(root)

            with self.assertRaisesRegex(DatasetBuilderError, "duplicate_match_id"):
                build_training_dataset((root, root))

    def test_completed_match_requires_all_three_final_horizon_labels_per_buy(self) -> None:
        from inci_shadow_lab.dataset_builder import (
            DatasetBuilderError,
            verify_and_build_match,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_with_one_opportunity(root, include_horizon_labels=False)

            with self.assertRaisesRegex(
                DatasetBuilderError, "all_buy_horizon_labels_required"
            ):
                verify_and_build_match(root)

    def test_delayed_execution_still_uses_decision_relative_horizon_targets(self) -> None:
        from inci_shadow_lab.dataset_builder import verify_and_build_match

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_with_delayed_execution(root)

            completed = verify_and_build_match(root)

            self.assertEqual(len(completed.trade_rows), 6)
            self.assertTrue(
                all(
                    row.target_at
                    == row.decision_at + timedelta(seconds=row.horizon_seconds)
                    for row in completed.trade_rows
                )
            )

    def test_fill_after_30_seconds_is_no_fill_only_for_that_horizon(self) -> None:
        from inci_shadow_lab.dataset_builder import verify_and_build_match

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_with_delayed_execution(
                root, latency_seconds=31, execution_seconds=62,
            )

            completed = verify_and_build_match(root)

            thirty_second = tuple(
                row for row in completed.trade_rows if row.horizon_seconds == 30
            )
            self.assertEqual(len(thirty_second), 2)
            self.assertTrue(
                all(row.label_status is LabelStatus.NO_FILL for row in thirty_second)
            )
            self.assertTrue(
                all(row.fill_outcome is FillOutcome.FILLED for row in thirty_second)
            )


if __name__ == "__main__":
    unittest.main()
