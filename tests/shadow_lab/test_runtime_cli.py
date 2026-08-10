from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from io import StringIO
import tempfile
import unittest

from inci_shadow_lab.adaptive import bootstrap_adaptive_artifact
from inci_shadow_lab.contracts import (
    Binding, BookLevel, PlayerSide, Score, TransitionKind,
)
from inci_shadow_lab.kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
from inci_shadow_lab.live_tennis import LiveTennisMatch, LiveTennisScore
from inci_shadow_lab.paper_broker import PaperBroker
from inci_shadow_lab.prematch import bootstrap_artifact
from inci_shadow_lab.store import JsonlStore
from inci_shadow_lab.training import TRADE_FEATURE_ORDER, bootstrap_trade_value_artifact


UTC = timezone.utc
START = datetime(2026, 8, 7, 12, tzinfo=UTC)


def match() -> LiveTennisMatch:
    return LiveTennisMatch("match-1", "atp", "a", "A", "b", "B", 3, "live", "hard", START - timedelta(minutes=1))


def binding() -> Binding:
    return Binding.create(provider_id_namespace="livetennisapi:v1", match_id="match-1", player_a_id="a", player_a_name="A", player_b_id="b", player_b_name="B", model_id_namespace="historical-csv-v1", model_player_a_id="a", model_player_b_id="b", tour="ATP", surface="HARD", scheduled_at=START - timedelta(minutes=1), event_ticker="event-1", player_a_ticker="a-yes", player_b_ticker="b-yes", reviewed_at=START - timedelta(days=2), reviewed_by="reviewer")


def snapshot(points_a: str, seconds: int) -> LiveTennisScore:
    at = START + timedelta(seconds=seconds)
    return LiveTennisScore(match(), Score(0, 0, 0, 0, points_a, "0", PlayerSide.A), at, at)


def artifacts():
    return (
        bootstrap_artifact(cutoff=START - timedelta(days=1), supported_players=(("ATP", "a"), ("ATP", "b")), supported_surfaces=("HARD",)),
        bootstrap_adaptive_artifact(cutoff=START - timedelta(days=1)),
        bootstrap_trade_value_artifact(cutoff=START - timedelta(days=1)),
    )


def books(seconds: int):
    from inci_shadow_lab.contracts import MarketBook
    at = START + timedelta(seconds=seconds)
    return tuple(
        MarketBook(
            f"{ticker}-{seconds}", ticker, at,
            (BookLevel(Decimal("0.50"), Decimal("3")),),
            (BookLevel(Decimal("0.55"), Decimal("3")),),
            digest * 64,
        )
        for ticker, digest in (("a-yes", "b"), ("b-yes", "c"))
    )


def priced_books(
    seconds: int,
    *,
    ask_a: str,
    ask_b: str,
    prefix: str,
):
    from inci_shadow_lab.contracts import MarketBook
    at = START + timedelta(seconds=seconds)
    return tuple(
        MarketBook(
            f"{prefix}-{ticker}-{seconds}", ticker, at,
            (BookLevel(Decimal("0.45"), Decimal("3")),),
            (BookLevel(Decimal(ask), Decimal("3")),),
            raw * 64,
        )
        for ticker, ask, raw in (("a-yes", ask_a, "d"), ("b-yes", ask_b, "e"))
    )


def completed_match_payload(*, winner: int = 1) -> dict[str, object]:
    return {
        "id": "match-1",
        "tournament": "Synthetic Open",
        "tour": "atp",
        "tournament_id": "synthetic-open-atp",
        "surface": "hard",
        "indoor": False,
        "format": "BO3",
        "round": "Quarterfinal",
        "round_code": "QF",
        "status": "completed",
        "event_status": None,
        "is_doubles": False,
        "scheduled_time": "2026-08-07T11:59:00Z",
        "players": {
            "p1": {"id": "a", "name": "A"},
            "p2": {"id": "b", "name": "B"},
        },
        "score": {
            "sets": [2, 0] if winner == 1 else [0, 2],
            "games": [[6, 6], [4, 3]] if winner == 1 else [[4, 3], [6, 6]],
            "points": [None, None],
            "server": None,
            "is_tiebreak": False,
            "timestamp": "2026-08-07T12:06:30Z",
        },
        "winner": winner,
        "withdrew": None,
    }


class RuntimeCollectionTests(unittest.TestCase):
    def make_runtime(self, root: Path, *, store=None, latency: timedelta = timedelta(0), clock=None):
        from inci_shadow_lab.runtime import ShadowRuntime
        prematch, adaptive, trade_value = artifacts()
        runtime = ShadowRuntime(
            store=JsonlStore(root) if store is None else store, binding=binding(), prematch_artifact=prematch,
            adaptive_artifact=adaptive, trade_value_artifact=trade_value,
            broker=PaperBroker(latency=latency, max_staleness=timedelta(seconds=5)),
            horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
            settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
            clock=(lambda: START + timedelta(days=1)) if clock is None else clock,
        )
        self.addCleanup(runtime.store.close)
        return runtime

    def test_positive_latency_separates_decision_features_from_execution_fill_books(self) -> None:
        """A later fill price must never masquerade as information known at decision time."""
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory), latency=timedelta(seconds=2))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0},
                decision_books=(), execution_books=(),
            )
            decision = priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision")
            execution = priced_books(33, ask_a="0.60", ask_b="0.40", prefix="execution")
            pending = runtime.begin_decision(
                snapshot("15", 30), raw_payload={"n": 1}, decision_books=decision,
            )

            # The entire decision is durable before execution evidence exists.
            self.assertIsNotNone(pending)
            self.assertEqual(len(tuple(runtime.store.records("derived_actions"))), 3)
            self.assertEqual(len(tuple(runtime.store.records("derived_trade_predictors"))), 3)
            self.assertEqual(len(tuple(runtime.store.records("derived_trade_predictions"))), 9)
            self.assertEqual(len(tuple(runtime.store.records("derived_decision_completions"))), 1)
            self.assertEqual(tuple(runtime.store.records("derived_fills")), ())
            self.assertEqual(tuple(runtime.store.records("derived_broker_runs")), ())
            self.assertEqual(tuple(runtime.store.records("derived_execution_intents")), ())
            self.assertEqual(
                tuple(item["record_id"] for item in runtime.store.records("raw_market_books")),
                tuple(item.record_id for item in decision),
            )

            result = runtime.complete_execution(pending, execution_books=execution)

            self.assertIsNotNone(result.opportunity)
            assert result.opportunity is not None
            context = next(runtime.store.records("derived_decision_contexts"))
            self.assertEqual(context["score_received_at"], "2026-08-07T12:00:30.000000Z")
            self.assertEqual(context["decided_at"], "2026-08-07T12:00:31.000000Z")
            self.assertEqual(
                tuple(item["record_id"] for item in context["decision_book_refs"]),
                tuple(item.record_id for item in decision),
            )
            self.assertNotIn("execution_book_refs", context)
            self.assertEqual(context["prior_decision_book_refs"], [])
            self.assertEqual(
                tuple(fill.source_book_id for fill in result.opportunity.fills),
                tuple(item.record_id for item in execution),
            )
            self.assertEqual(tuple(fill.vwap for fill in result.opportunity.fills), (Decimal("0.60"), Decimal("0.40")))
            self.assertEqual(len(tuple(runtime.store.records("derived_decision_intents"))), 1)
            self.assertEqual(len(tuple(runtime.store.records("derived_decision_completions"))), 1)
            self.assertEqual(len(tuple(runtime.store.records("derived_execution_intents"))), 1)
            self.assertEqual(len(tuple(runtime.store.records("derived_execution_completions"))), 1)
            predictors = tuple(runtime.store.records("derived_trade_predictors"))
            predictions = tuple(runtime.store.records("derived_trade_predictions"))
            self.assertEqual((len(predictors), len(predictions)), (3, 9))
            predictor_a = next(item["predictor"] for item in predictors if item["predictor"]["action_kind"] == "buy_a")
            feature_a = dict(zip(TRADE_FEATURE_ORDER, map(Decimal, predictor_a["features"]), strict=True))
            self.assertEqual(feature_a["ask_price"], Decimal("0.54"))
            self.assertNotEqual(feature_a["ask_price"], Decimal("0.60"))
            runtime.store.close()
            from inci_shadow_lab.replay import ReplayVerifier
            self.assertEqual(ReplayVerifier(Path(directory)).verify().action_count, 3)

    def test_execution_cohort_before_latency_target_fails_after_frozen_decision(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory), latency=timedelta(seconds=2))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0},
                decision_books=(), execution_books=(),
            )
            decision = priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision")
            too_early = priced_books(32, ask_a="0.60", ask_b="0.40", prefix="early")
            pending = runtime.begin_decision(
                snapshot("15", 30), raw_payload={"n": 1}, decision_books=decision,
            )
            with self.assertRaises(ShadowRuntimeError):
                runtime.complete_execution(pending, execution_books=too_early)
            self.assertEqual(len(tuple(runtime.store.records("derived_actions"))), 3)
            self.assertEqual(len(tuple(runtime.store.records("derived_decision_intents"))), 1)
            self.assertEqual(tuple(runtime.store.records("derived_fills")), ())
            runtime.store.close()
            restarted = self.make_runtime(Path(directory), latency=timedelta(seconds=2))
            with self.assertRaises(ShadowRuntimeError):
                restarted.start(match())

    def test_decision_books_after_runtime_clock_are_not_causal(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(
                Path(directory), latency=timedelta(seconds=2),
                clock=lambda: START + timedelta(seconds=30),
            )
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0},
                decision_books=(), execution_books=(),
            )
            with self.assertRaisesRegex(ShadowRuntimeError, "decision_book_after_clock"):
                runtime.begin_decision(
                    snapshot("15", 30), raw_payload={"n": 1},
                    decision_books=priced_books(31, ask_a="0.54", ask_b="0.56", prefix="future"),
                )
            self.assertEqual(tuple(runtime.store.records("derived_actions")), ())

    def test_score_receipt_after_runtime_clock_is_not_causal(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(
                Path(directory), clock=lambda: START + timedelta(seconds=10),
            )
            runtime.start(match())
            with self.assertRaisesRegex(
                ShadowRuntimeError, "snapshot_after_clock",
            ):
                runtime.collect_once(
                    snapshot("0", 100), raw_payload={"future": True}, books=(),
                )
            self.assertEqual(
                tuple(runtime.store.records("raw_score_observations")), (),
            )

    def test_execution_books_after_runtime_clock_are_not_causal(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            clocks = iter((
                START,
                START,
                START + timedelta(seconds=31),
                START + timedelta(seconds=32),
            ))
            runtime = self.make_runtime(
                Path(directory), latency=timedelta(seconds=2), clock=clocks.__next__,
            )
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0},
                decision_books=(), execution_books=(),
            )
            pending = runtime.begin_decision(
                snapshot("15", 30), raw_payload={"n": 1},
                decision_books=priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision"),
            )
            with self.assertRaisesRegex(ShadowRuntimeError, "execution_book_after_clock"):
                runtime.complete_execution(
                    pending,
                    execution_books=priced_books(33, ask_a="0.60", ask_b="0.40", prefix="future"),
                )
            self.assertEqual(tuple(runtime.store.records("derived_fills")), ())

    def test_incomplete_decision_intent_poisoned_and_refused_on_restart(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        class FailingDecisionStore(JsonlStore):
            def append(self, stream, record):
                if stream == "derived_actions":
                    raise OSError("action durability failure")
                return super().append(stream, record)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root, store=FailingDecisionStore(root))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            with self.assertRaises(OSError):
                runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            self.assertEqual(len(tuple(runtime.store.records("derived_decision_intents"))), 1)
            self.assertEqual(tuple(runtime.store.records("derived_decision_completions")), ())
            runtime.store.close()
            restarted = self.make_runtime(root)
            with self.assertRaises(ShadowRuntimeError):
                restarted.start(match())

    def test_binding_manifest_raw_before_derived_and_exact_poll_cadence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            manifest = runtime.start(match())
            self.assertEqual(manifest.prematch_probability, Decimal("0.5"))
            self.assertEqual(dict(manifest.artifact_digests)["prematch"], artifacts()[0].artifact_digest)
            self.assertEqual(dict(manifest.artifact_digests)["trade_value"], artifacts()[2].artifact_digest)
            snapshots = iter((snapshot("0", 0), snapshot("15", 30)))
            sleeps: list[float] = []
            runtime.run_polls(count=2, fetch_snapshot=lambda: next(snapshots), raw_payload=lambda item: {"at": item.received_at}, books_for=lambda _: books(30), sleep=sleeps.append)
            self.assertEqual(sleeps, [30])
            self.assertEqual(len(tuple(runtime.store.records("raw_score_observations"))), 2)
            self.assertEqual(len(tuple(runtime.store.records("derived_transitions"))), 1)
            self.assertEqual(len(tuple(runtime.store.records("derived_actions"))), 3)
            self.assertEqual(len(tuple(runtime.store.records("derived_fills"))), 2)
            context = next(runtime.store.records("derived_decision_contexts"))
            self.assertEqual(context["decided_at"], "2026-08-07T12:00:30.000000Z")
            self.assertEqual(len(context["decision_book_ids"]), 2)

    def test_active_manifest_refuses_artifact_change_and_restart_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            action_count = len(tuple(runtime.store.records("derived_actions")))
            runtime.store.close()
            restarted = self.make_runtime(root)
            restarted.start(match())
            self.assertEqual(len(tuple(restarted.store.records("derived_match_manifests"))), 1)
            restarted.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            self.assertEqual(len(tuple(restarted.store.records("derived_actions"))), action_count)
            restarted.collect_once(snapshot("30", 60), raw_payload={"n": 2}, books=books(60))
            self.assertEqual(len(tuple(restarted.store.records("derived_actions"))), action_count + 3)
            restarted.collect_once(snapshot("30", 60), raw_payload={"n": 2}, books=books(60))
            self.assertEqual(len(tuple(restarted.store.records("derived_actions"))), action_count + 3)
            from inci_shadow_lab.adaptive import AdaptiveArtifact
            changed = AdaptiveArtifact.create(
                cutoff=START - timedelta(days=1), source_digests=("f" * 64,),
                coefficients=tuple(
                    Decimal("1") if index == 0 else Decimal("0")
                    for index, _ in enumerate(artifacts()[1].coefficients)
                ),
            )
            with self.assertRaises(ValueError):
                restarted.require_artifacts(artifacts()[0], changed, artifacts()[2])

    def test_restart_refuses_runtime_configuration_change(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root, latency=timedelta(0))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0}, books=books(0),
            )
            runtime.collect_once(
                snapshot("15", 30), raw_payload={"n": 1}, books=books(30),
            )
            runtime.store.close()

            changed = self.make_runtime(root, latency=timedelta(seconds=2))
            with self.assertRaisesRegex(
                ShadowRuntimeError, "active_match_runtime_config_change",
            ):
                changed.start(match())

    def test_restart_refuses_pre_manifest_crash_prefix(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        class FailingManifestStore(JsonlStore):
            def append(self, stream, record):
                if stream == "derived_match_manifests":
                    raise OSError("manifest write failed")
                return super().append(stream, record)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(
                root, store=FailingManifestStore(root), latency=timedelta(0),
            )
            with self.assertRaisesRegex(OSError, "manifest write failed"):
                runtime.start(match())
            runtime.store.close()

            changed = self.make_runtime(root, latency=timedelta(seconds=2))
            with self.assertRaisesRegex(
                ShadowRuntimeError, "manifest_creation_incomplete",
            ):
                changed.start(match())

    def test_nonactionable_transition_and_adaptive_prediction_are_durable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.collect_once(snapshot("15", 60), raw_payload={"n": 2}, books=books(60))
            transitions = tuple(runtime.store.records("derived_transitions"))
            self.assertEqual(tuple(item["kind"] for item in transitions), ("adjacent_a", "duplicate"))
            self.assertEqual(len(tuple(runtime.store.records("derived_adaptive_predictions"))), 1)

    def test_untrusted_score_gap_is_durable_and_forces_nonactionable_transition(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0}, books=books(0),
            )
            runtime.record_score_gap(
                {"score": {"points": ["15", "0"], "timestamp": None}},
                received_at=START + timedelta(seconds=30),
                reason="provider_timestamp_missing",
            )
            result = runtime.collect_once(
                snapshot("15", 60), raw_payload={"n": 2}, books=books(60),
            )

            self.assertEqual(result.transition.kind, TransitionKind.GAP)
            self.assertIsNone(result.opportunity)
            self.assertEqual(tuple(runtime.store.records("derived_actions")), ())
            gaps = tuple(runtime.store.records("raw_score_gaps"))
            self.assertEqual(len(gaps), 1)
            self.assertEqual(gaps[0]["reason"], "provider_timestamp_missing")
            runtime.store.close()
            summary = ReplayVerifier(root).verify()
            self.assertEqual((summary.transition_count, summary.action_count), (1, 0))

    def test_score_gap_append_failure_poisons_runtime(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        class FailingGapStore(JsonlStore):
            def append(self, stream, record):
                if stream == "raw_score_gaps":
                    raise OSError("gap durability failure")
                return super().append(stream, record)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root, store=FailingGapStore(root))
            runtime.start(match())
            with self.assertRaisesRegex(OSError, "gap durability failure"):
                runtime.record_score_gap(
                    {"score": {"timestamp": None}},
                    received_at=START + timedelta(seconds=30),
                    reason="provider_timestamp_missing",
                )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "runtime_poisoned_reopen_required",
            ):
                runtime.collect_once(
                    snapshot("0", 60), raw_payload={"n": 1}, books=books(60),
                )

    def test_terminal_receipt_cannot_precede_a_durable_score_gap(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.record_score_gap(
                {"score": {"timestamp": None}},
                received_at=START + timedelta(seconds=500),
                reason="provider_timestamp_missing",
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_before_score_evidence",
            ):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            self.assertEqual(
                tuple(runtime.store.records("raw_terminal_payloads")), (),
            )

    def test_trusted_score_receipt_must_follow_durable_gap_receipt(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0}, books=books(0),
            )
            runtime.record_score_gap(
                {"score": {"timestamp": None}},
                received_at=START + timedelta(seconds=60),
                reason="provider_timestamp_missing",
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "snapshot_clock_invalid",
            ):
                runtime.collect_once(
                    snapshot("15", 30), raw_payload={"n": 1}, books=books(30),
                )
            self.assertEqual(
                len(tuple(runtime.store.records("raw_score_observations"))), 1,
            )

    def test_gap_rebases_adaptive_chain_before_the_next_legal_point(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.collect_once(snapshot("40", 60), raw_payload={"n": 2}, books=books(60))
            at = START + timedelta(seconds=90)
            next_score = LiveTennisScore(match(), Score(0, 0, 1, 0, "0", "0", PlayerSide.B), at, at)
            result = runtime.collect_once(next_score, raw_payload={"n": 3}, books=books(90))
            self.assertIsNotNone(result.opportunity)

    def test_duplicate_rebases_adaptive_chain_before_the_next_legal_point(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.collect_once(snapshot("15", 60), raw_payload={"n": 2}, books=books(60))
            self.assertIsNotNone(runtime.collect_once(snapshot("30", 90), raw_payload={"n": 3}, books=books(90)).opportunity)

    def test_restart_rebuilds_prior_opportunities_for_horizon_labels(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.store.close()
            restarted = self.make_runtime(root)
            restarted.start(match())
            self.assertEqual(len(restarted.label_horizons(books=books(60) + books(90) + books(330), as_of=START + timedelta(seconds=335))), 9)

    def test_raw_failure_prevents_every_derived_record(self) -> None:
        class FailingRawStore(JsonlStore):
            def append(self, stream, record):
                if stream == "raw_score_observations":
                    raise OSError("durability failure")
                return super().append(stream, record)

        with tempfile.TemporaryDirectory() as directory:
            store = FailingRawStore(Path(directory))
            runtime = self.make_runtime(Path(directory), store=store)
            runtime.start(match())
            with self.assertRaises(OSError):
                runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            self.assertEqual(tuple(store.records("derived_transitions")), ())
            self.assertEqual(tuple(store.records("derived_actions")), ())
            self.assertEqual(tuple(store.records("derived_fills")), ())

    def test_incomplete_horizon_reconciliation_poisoned_and_refused_on_restart(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        class FailingLabelStore(JsonlStore):
            def append(self, stream, record):
                if stream == "derived_horizon_labels":
                    raise OSError("label durability failure")
                return super().append(stream, record)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root, store=FailingLabelStore(root))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            with self.assertRaises(OSError):
                runtime.label_horizons(books=books(60) + books(90) + books(330), as_of=START + timedelta(seconds=335))
            with self.assertRaises(ShadowRuntimeError):
                runtime.collect_once(snapshot("30", 60), raw_payload={"n": 2}, books=books(60))
            runtime.store.close()
            restarted = self.make_runtime(root)
            with self.assertRaises(ShadowRuntimeError):
                restarted.start(match())

    def test_horizons_and_final_settlement_are_persisted_for_all_three_actions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            labels = runtime.label_horizons(books=books(60) + books(90) + books(330), as_of=START + timedelta(seconds=335))
            self.assertEqual(len(labels), 9)
            market = KalshiMarket("market-a", "a-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), START + timedelta(seconds=390)), "d" * 64)
            market_b = KalshiMarket("market-b", "b-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), START + timedelta(seconds=390)), "e" * 64)
            settlement = runtime.reconcile_settlement(
                markets=(market, market_b), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            self.assertEqual(len(settlement), 3)
            self.assertEqual(len(tuple(runtime.store.records("derived_settlement_labels"))), 3)
            source = next(runtime.store.records("raw_terminal_evidence"))
            terminal = next(runtime.store.records("derived_terminals"))
            self.assertEqual(source["evidence"]["terminal_record_id"], terminal["record_id"])
            self.assertEqual(source["raw_payload"], completed_match_payload())

    def test_horizon_finalization_refuses_caller_time_after_runtime_clock(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            now = START + timedelta(seconds=100)
            runtime = self.make_runtime(Path(directory), clock=lambda: now)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            with self.assertRaisesRegex(ShadowRuntimeError, "horizon_as_of_after_clock"):
                runtime.label_horizons(
                    books=books(330), as_of=START + timedelta(seconds=335),
                )
            self.assertEqual(tuple(runtime.store.records("derived_horizon_labels")), ())

    def test_contradictory_sibling_settlements_remain_unresolved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            markets = (
                KalshiMarket("market-a", "a-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), START + timedelta(seconds=390)), "d" * 64),
                KalshiMarket("market-b", "b-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), START + timedelta(seconds=390)), "e" * 64),
            )
            labels = runtime.reconcile_settlement(
                markets=markets, terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            self.assertEqual(labels, ())
            self.assertEqual(len(tuple(runtime.store.records("derived_terminals"))), 1)
            self.assertEqual(tuple(runtime.store.records("derived_settlement_labels")), ())
            final_markets = (
                KalshiMarket("market-a-final", "a-yes", "event-1", "finalized", START + timedelta(seconds=401), KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), START + timedelta(seconds=390)), "f" * 64),
                KalshiMarket("market-b-final", "b-yes", "event-1", "finalized", START + timedelta(seconds=401), KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), START + timedelta(seconds=390)), "9" * 64),
            )
            finalized = runtime.reconcile_settlement(
                markets=final_markets, terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=401),
            )
            self.assertEqual(len(finalized), 3)
            self.assertEqual(len(tuple(runtime.store.records("derived_terminals"))), 1)

    def test_impossible_settlement_lifecycle_or_clock_is_not_authoritative(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        cases = (
            (
                "disputed finalized payout",
                "disputed",
                SettlementState.FINALIZED,
                Decimal("1"),
                START + timedelta(seconds=390),
                True,
            ),
            (
                "settled before provider terminal",
                "finalized",
                SettlementState.FINALIZED,
                Decimal("1"),
                START + timedelta(seconds=389),
                False,
            ),
            (
                "void carries payout",
                "finalized",
                SettlementState.VOID,
                Decimal("1"),
                START + timedelta(seconds=390),
                True,
            ),
        )
        for name, lifecycle, state, payout, settled_at, structurally_invalid in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                runtime = self.make_runtime(Path(directory))
                runtime.start(match())
                markets = (
                    KalshiMarket(
                        f"a-{name}", "a-yes", "event-1", lifecycle,
                        START + timedelta(seconds=400),
                        KalshiSettlement(state, payout, settled_at), "d" * 64,
                    ),
                    KalshiMarket(
                        f"b-{name}", "b-yes", "event-1", lifecycle,
                        START + timedelta(seconds=400),
                        KalshiSettlement(
                            state,
                            (Decimal("0") if state is SettlementState.FINALIZED else payout),
                            settled_at,
                        ),
                        "e" * 64,
                    ),
                )
                if structurally_invalid:
                    with self.assertRaisesRegex(
                        ShadowRuntimeError, "settlement_evidence_invalid",
                    ):
                        runtime.reconcile_settlement(
                            markets=markets,
                            terminal_payload=completed_match_payload(),
                            terminal_received_at=START + timedelta(seconds=400),
                        )
                else:
                    self.assertEqual(runtime.reconcile_settlement(
                        markets=markets, terminal_payload=completed_match_payload(),
                        terminal_received_at=START + timedelta(seconds=400),
                    ), ())
                self.assertEqual(
                    tuple(runtime.store.records("derived_reconciliation_intents")),
                    (),
                )
                self.assertEqual(
                    len(tuple(runtime.store.records("derived_terminals"))), 1,
                )
                with self.assertRaisesRegex(
                    ShadowRuntimeError, "match_already_terminal",
                ):
                    runtime.collect_once(
                        snapshot("15", 410), raw_payload={"after": name},
                        books=books(410),
                    )

    def test_terminal_is_retained_when_match_has_no_actionable_opportunity(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            markets = (
                KalshiMarket("market-a", "a-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), START + timedelta(seconds=390)), "d" * 64),
                KalshiMarket("market-b", "b-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), START + timedelta(seconds=390)), "e" * 64),
            )
            self.assertEqual(
                runtime.reconcile_settlement(
                    markets=markets, terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                ),
                (),
            )
            self.assertEqual(len(tuple(runtime.store.records("derived_terminals"))), 1)
            runtime.store.close()
            summary = ReplayVerifier(root).verify()
            self.assertEqual((summary.action_count, summary.settlement_label_count), (0, 0))

    def test_settlement_refuses_caller_authored_terminal(self) -> None:
        """The paper labels must derive the winner from captured provider evidence."""
        from inci_shadow_lab.contracts import Terminal, TerminalStatus
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            with self.assertRaises(TypeError):
                runtime.reconcile_settlement(
                    markets=(),
                    terminal=Terminal("forged", "match-1", START + timedelta(seconds=400), TerminalStatus.COMPLETED, PlayerSide.A),  # type: ignore[call-arg]
                )

    def test_terminal_payload_is_durable_before_winner_derivation(self) -> None:
        from unittest.mock import patch
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError
        from inci_shadow_lab.terminal_evidence import derive_terminal_evidence as real_derive

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            market_a = KalshiMarket("market-a", "a-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), START + timedelta(seconds=390)), "d" * 64)
            market_b = KalshiMarket("market-b", "b-yes", "event-1", "finalized", START + timedelta(seconds=400), KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), START + timedelta(seconds=390)), "e" * 64)

            with self.assertRaisesRegex(ShadowRuntimeError, "terminal_evidence_invalid"):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload={"malformed": True},
                    terminal_received_at=START + timedelta(seconds=399),
                )

            def inspect_before_derivation(*args, **kwargs):
                self.assertEqual(len(tuple(runtime.store.records("raw_terminal_payloads"))), 2)
                self.assertEqual(tuple(runtime.store.records("raw_terminal_evidence")), ())
                self.assertEqual(tuple(runtime.store.records("derived_terminals")), ())
                self.assertEqual(tuple(runtime.store.records("derived_reconciliation_intents")), ())
                return real_derive(*args, **kwargs)

            with patch("inci_shadow_lab.runtime.derive_terminal_evidence", side_effect=inspect_before_derivation):
                runtime.reconcile_settlement(
                    markets=(market_a, market_b), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )

            self.assertEqual(len(tuple(runtime.store.records("raw_terminal_payloads"))), 2)

    def test_terminal_received_after_runtime_clock_is_rejected(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(
                Path(directory), clock=lambda: START + timedelta(seconds=400),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            with self.assertRaisesRegex(ShadowRuntimeError, "terminal_received_after_clock"):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=401),
                )
            self.assertEqual(tuple(runtime.store.records("raw_terminal_payloads")), ())
            self.assertEqual(tuple(runtime.store.records("derived_terminals")), ())

    def test_terminalization_is_single_shot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            self.assertEqual(runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=401),
            ), ())
            self.assertEqual(len(tuple(runtime.store.records("derived_terminals"))), 1)
            self.assertEqual(len(tuple(runtime.store.records("raw_terminal_evidence"))), 1)
            self.assertEqual(tuple(runtime.store.records("derived_reconciliation_intents")), ())

    def test_settlement_retry_must_reuse_exact_provider_terminal_payload(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            changed = dict(completed_match_payload())
            changed["tournament"] = "Changed Synthetic Open"
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_evidence_changed",
            ):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=changed,
                    terminal_received_at=START + timedelta(seconds=401),
                )

    def test_settlement_retry_cannot_backdate_the_provider_receipt(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            finalized = (
                KalshiMarket(
                    "market-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=395),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "market-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=395),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_retry_before_original_receipt",
            ):
                runtime.reconcile_settlement(
                    markets=finalized, terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=395),
                )
            self.assertEqual(tuple(
                row for row in runtime.store.records("derived_reconciliation_intents")
                if row["kind"] == "settlement"
            ), ())

            later = tuple(
                KalshiMarket(
                    market.record_id, market.market_ticker, market.event_ticker,
                    market.lifecycle, START + timedelta(seconds=401),
                    market.settlement, market.source_digest,
                )
                for market in finalized
            )
            self.assertEqual(runtime.reconcile_settlement(
                markets=later, terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=401),
            ), ())
            runtime.store.close()
            self.assertEqual(ReplayVerifier(root).verify().settlement_label_count, 0)

    def test_malformed_market_retry_cannot_poison_later_replay(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            malformed = (
                KalshiMarket(
                    "bad-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=405), None, "d" * 64,  # type: ignore[arg-type]
                ),
                KalshiMarket(
                    "bad-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=405), None, "e" * 64,  # type: ignore[arg-type]
                ),
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "settlement_evidence_invalid",
            ):
                runtime.reconcile_settlement(
                    markets=malformed, terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=405),
                )
            boolean_payouts = (
                KalshiMarket(
                    "bool-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=406),
                    KalshiSettlement(
                        SettlementState.FINALIZED, True,  # type: ignore[arg-type]
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "bool-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=406),
                    KalshiSettlement(
                        SettlementState.FINALIZED, False,  # type: ignore[arg-type]
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "settlement_evidence_invalid",
            ):
                runtime.reconcile_settlement(
                    markets=boolean_payouts,
                    terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=406),
                )
            self.assertEqual(tuple(runtime.store.records("raw_kalshi_markets")), ())

            finalized = (
                KalshiMarket(
                    "market-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=410),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "market-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=410),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            self.assertEqual(runtime.reconcile_settlement(
                markets=finalized, terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=410),
            ), ())
            self.assertEqual(len(tuple(runtime.store.records("raw_kalshi_markets"))), 2)
            runtime.store.close()
            self.assertEqual(ReplayVerifier(root).verify().settlement_label_count, 0)

    def test_replay_validates_unused_raw_market_evidence(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            runtime.store.append("raw_kalshi_markets", KalshiMarket(
                "bad", "a-yes", "event-1", "finalized",
                START + timedelta(seconds=405), None, "d" * 64,  # type: ignore[arg-type]
            ))
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "replay_label_input_invalid"):
                ReplayVerifier(root).verify()

    def test_settlement_refuses_pending_or_poisoned_execution(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory), latency=timedelta(seconds=2))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0},
                decision_books=(), execution_books=(),
            )
            pending = runtime.begin_decision(
                snapshot("15", 30), raw_payload={"n": 1},
                decision_books=priced_books(
                    31, ask_a="0.54", ask_b="0.56", prefix="decision",
                ),
            )
            with self.assertRaisesRegex(ShadowRuntimeError, "execution_incomplete"):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            self.assertEqual(tuple(runtime.store.records("raw_terminal_payloads")), ())

            with self.assertRaises(ShadowRuntimeError):
                runtime.complete_execution(
                    pending,
                    execution_books=priced_books(
                        32, ask_a="0.60", ask_b="0.40", prefix="too-early",
                    ),
                )
            with self.assertRaisesRegex(ShadowRuntimeError, "runtime_poisoned_reopen_required"):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            self.assertEqual(tuple(runtime.store.records("derived_terminals")), ())

    def test_poisoned_runtime_refuses_horizon_mutation(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory), latency=timedelta(seconds=2))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 0), raw_payload={"n": 0},
                decision_books=(), execution_books=(),
            )
            first = runtime.begin_decision(
                snapshot("15", 30), raw_payload={"n": 1},
                decision_books=priced_books(
                    31, ask_a="0.54", ask_b="0.56", prefix="decision-1",
                ),
            )
            runtime.complete_execution(
                first,
                execution_books=priced_books(
                    33, ask_a="0.60", ask_b="0.40", prefix="execution-1",
                ),
            )
            second = runtime.begin_decision(
                snapshot("30", 60), raw_payload={"n": 2},
                decision_books=priced_books(
                    61, ask_a="0.53", ask_b="0.57", prefix="decision-2",
                ),
            )
            with self.assertRaises(ShadowRuntimeError):
                runtime.complete_execution(
                    second,
                    execution_books=priced_books(
                        62, ask_a="0.59", ask_b="0.41", prefix="too-early",
                    ),
                )
            before = tuple(runtime.store.records("raw_market_books"))
            with self.assertRaisesRegex(
                ShadowRuntimeError, "runtime_poisoned_reopen_required",
            ):
                runtime.label_horizons(
                    books=books(90) + books(120) + books(360),
                    as_of=START + timedelta(seconds=365),
                )
            self.assertEqual(tuple(runtime.store.records("raw_market_books")), before)

    def test_horizon_rejects_books_captured_after_as_of(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(
                Path(directory), clock=lambda: START + timedelta(seconds=65),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            before = tuple(runtime.store.records("raw_market_books"))
            with self.assertRaisesRegex(ShadowRuntimeError, "horizon_evidence_after_as_of"):
                runtime.label_horizons(
                    books=books(1000), as_of=START + timedelta(seconds=65),
                )
            self.assertEqual(tuple(runtime.store.records("raw_market_books")), before)
            self.assertEqual(tuple(runtime.store.records("derived_horizon_labels")), ())

    def test_terminal_raw_retry_reuses_first_capture_clock(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        now = [START]
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory), clock=lambda: now[0])
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            now[0] = START + timedelta(seconds=400)
            for observed_clock in (400, 401):
                now[0] = START + timedelta(seconds=observed_clock)
                with self.assertRaisesRegex(ShadowRuntimeError, "terminal_evidence_invalid"):
                    runtime.reconcile_settlement(
                        markets=(), terminal_payload={"malformed": True},
                        terminal_received_at=START + timedelta(seconds=399),
                    )
            rows = tuple(runtime.store.records("raw_terminal_payloads"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                rows[0]["clock_observed_at"], "2026-08-07T12:06:40.000000Z",
            )

    def test_settlement_as_of_cannot_predate_provider_terminal_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            markets = (
                KalshiMarket(
                    "market-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=390),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "market-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=390),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            runtime.reconcile_settlement(
                markets=markets, terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            intent = next(
                row for row in runtime.store.records("derived_reconciliation_intents")
                if row["kind"] == "settlement"
            )
            self.assertEqual(intent["as_of"], "2026-08-07T12:06:40.000000Z")

    def test_terminal_provider_time_is_compared_to_provider_not_receipt_clock(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            delayed = LiveTennisScore(
                match(), Score(0, 0, 0, 0, "0", "0", PlayerSide.A),
                START + timedelta(seconds=380),
                START + timedelta(seconds=395),
            )
            runtime.collect_once(delayed, raw_payload={"delayed": True}, books=())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            runtime.store.close()
            self.assertEqual(ReplayVerifier(root).verify().raw_observation_count, 1)

    def test_stale_valid_terminal_payload_prevents_later_trading(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            runtime.collect_once(
                snapshot("0", 395), raw_payload={"late_score": True}, books=(),
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_before_score_evidence",
            ):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "match_already_terminal",
            ):
                runtime.collect_once(
                    snapshot("15", 405), raw_payload={"after_terminal": True},
                    books=books(405),
                )

    def test_terminal_receipt_must_follow_durable_decision_and_execution(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            previous = LiveTennisScore(
                match(), Score(0, 0, 0, 0, "0", "0", PlayerSide.A),
                START + timedelta(seconds=370),
                START + timedelta(seconds=385),
            )
            current = LiveTennisScore(
                match(), Score(0, 0, 0, 0, "15", "0", PlayerSide.A),
                START + timedelta(seconds=380),
                START + timedelta(seconds=395),
            )
            runtime.collect_once(previous, raw_payload={"n": 0}, books=())
            runtime.collect_once(
                current, raw_payload={"n": 1}, books=books(405),
            )
            markets = (
                KalshiMarket(
                    "market-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=410),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=409),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "market-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=410),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=409),
                    ),
                    "e" * 64,
                ),
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_before_trade_evidence",
            ):
                runtime.reconcile_settlement(
                    markets=markets, terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            self.assertEqual(tuple(runtime.store.records("raw_terminal_payloads")), ())

    def test_terminal_receipt_must_follow_no_fill_source_book(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(
                Path(directory), latency=timedelta(seconds=2),
            )
            runtime.start(match())
            runtime.begin_decision(
                snapshot("0", 0), raw_payload={"n": 0}, decision_books=(),
            )
            pending = runtime.begin_decision(
                snapshot("15", 30), raw_payload={"n": 1},
                decision_books=priced_books(
                    31, ask_a="0.54", ask_b="0.56", prefix="decision",
                ),
            )
            result = runtime.complete_execution(
                pending,
                execution_books=priced_books(
                    450, ask_a="0.60", ask_b="0.40", prefix="late-execution",
                ),
            )
            self.assertEqual(
                {fill.outcome.value for fill in result.opportunity.fills},
                {"book_outside_window"},
            )
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_before_trade_evidence",
            ):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            self.assertEqual(tuple(runtime.store.records("raw_terminal_payloads")), ())

    def test_stale_terminal_provider_state_cannot_finalize_newer_score_evidence(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            latest = LiveTennisScore(
                match(), Score(0, 0, 0, 0, "0", "0", PlayerSide.A),
                START + timedelta(seconds=395),
                START + timedelta(seconds=395),
            )
            runtime.collect_once(latest, raw_payload={"latest": True}, books=())
            with self.assertRaisesRegex(ShadowRuntimeError, "terminal_before_score_evidence"):
                runtime.reconcile_settlement(
                    markets=(), terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
                )
            self.assertEqual(tuple(runtime.store.records("raw_terminal_evidence")), ())
            self.assertEqual(tuple(runtime.store.records("derived_terminals")), ())

    def test_failure_after_terminal_source_blocks_all_later_trading(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        class FailingSettlementLabelStore(JsonlStore):
            def append(self, stream, record):
                if stream == "derived_settlement_labels":
                    raise OSError("settlement label durability failure")
                return super().append(stream, record)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root, store=FailingSettlementLabelStore(root))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            finalized_markets = (
                KalshiMarket(
                    "market-a", "a-yes", "event-1", "finalized",
                    START + timedelta(seconds=400),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "market-b", "b-yes", "event-1", "finalized",
                    START + timedelta(seconds=400),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            with self.assertRaisesRegex(OSError, "settlement label durability failure"):
                runtime.reconcile_settlement(
                    markets=finalized_markets,
                    terminal_payload=completed_match_payload(),
                    terminal_received_at=START + timedelta(seconds=400),
            )
            self.assertEqual(len(tuple(runtime.store.records("raw_terminal_evidence"))), 1)
            self.assertEqual(len(tuple(runtime.store.records("derived_terminals"))), 1)
            with self.assertRaisesRegex(
                ShadowRuntimeError, "runtime_poisoned_reopen_required",
            ):
                runtime.collect_once(
                    snapshot("30", 410), raw_payload={"n": 2}, books=books(410),
                )

    def test_completed_match_reopens_only_for_delayed_horizon_labels(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            runtime.store.close()

            resumed = self.make_runtime(root)
            resumed.start(match())
            with self.assertRaisesRegex(ShadowRuntimeError, "match_already_terminal"):
                resumed.collect_once(
                    snapshot("30", 60), raw_payload={"n": 2}, books=books(60),
                )
            labels = resumed.label_horizons(
                books=books(60) + books(90) + books(330),
                as_of=START + timedelta(seconds=335),
            )
            self.assertEqual(len(labels), 9)

    def test_restart_rejects_raw_nonactionable_transition_without_derived_row(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime._persist_raw_snapshot(
                snapshot("40", 30), {"n": 1}, START + timedelta(seconds=30),
            )
            runtime.store.close()
            restarted = self.make_runtime(root)
            with self.assertRaisesRegex(ShadowRuntimeError, "transition_history_invalid"):
                restarted.start(match())

    def test_restart_refuses_derived_terminal_source_without_terminal_commit(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError
        from inci_shadow_lab.terminal_evidence import derive_terminal_evidence

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            received_at = START + timedelta(seconds=400)
            payload = completed_match_payload()
            runtime._persist_raw_terminal_payload(
                payload, received_at, START + timedelta(days=1),
            )
            derivation = derive_terminal_evidence(
                match(), payload, received_at=received_at,
            )
            runtime.store.append(
                "raw_terminal_evidence",
                {
                    "record_id": derivation.evidence.record_id,
                    "match": match(),
                    "evidence": derivation.evidence,
                    "raw_payload": payload,
                },
            )
            runtime.store.close()
            restarted = self.make_runtime(root)
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_reconciliation_incomplete",
            ):
                restarted.start(match())

    def test_restart_refuses_valid_opaque_terminal_before_derivation(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime._persist_raw_terminal_payload(
                completed_match_payload(), START + timedelta(seconds=400),
                START + timedelta(days=1),
            )
            runtime.store.close()
            restarted = self.make_runtime(root)
            with self.assertRaisesRegex(
                ShadowRuntimeError, "terminal_reconciliation_incomplete",
            ):
                restarted.start(match())
            with self.assertRaisesRegex(ValueError, "terminal_reconciliation_incomplete"):
                ReplayVerifier(root).verify()

    def test_restart_refuses_unbound_forged_paper_opportunity(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            forged = PaperBroker(
                latency=timedelta(0), max_staleness=timedelta(seconds=5),
            ).simulate(
                match_id="match-1", transition_digest="f" * 64,
                decided_at=START + timedelta(seconds=35), binding=binding(),
                requested_quantity=Decimal("1"), books=books(35),
            )
            for action in forged.actions:
                runtime.store.append("derived_actions", action)
            for fill in forged.fills:
                runtime.store.append("derived_fills", fill)
            runtime.store.close()
            restarted = self.make_runtime(root)
            with self.assertRaisesRegex(ShadowRuntimeError, "stored_evidence_invalid"):
                restarted.start(match())
            with self.assertRaisesRegex(
                ShadowRuntimeError, "runtime_poisoned_reopen_required",
            ):
                restarted.start(match())

    def test_binding_mismatch_is_rejected_before_manifest(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError, validate_binding
        bad = LiveTennisMatch("match-1", "atp", "wrong", "Wrong", "b", "B", 3, "live", "hard", START - timedelta(minutes=1))
        with self.assertRaises(RuntimeError):
            validate_binding(binding(), bad)

    def test_late_collector_cannot_use_artifact_cut_after_scheduled_start(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError, ShadowRuntime
        late_cutoff = START - timedelta(seconds=30)
        prematch = bootstrap_artifact(cutoff=late_cutoff, supported_players=(("ATP", "a"), ("ATP", "b")), supported_surfaces=("HARD",))
        adaptive = bootstrap_adaptive_artifact(cutoff=late_cutoff)
        trade_value = bootstrap_trade_value_artifact(cutoff=late_cutoff)
        with tempfile.TemporaryDirectory() as directory:
            runtime = ShadowRuntime(store=JsonlStore(Path(directory)), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: START)
            with self.assertRaises(ShadowRuntimeError):
                runtime.start(match())
            runtime.store.close()

    def test_store_refuses_a_second_match_manifest(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError, ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root)
            runtime.start(match())
            prematch, adaptive, trade_value = artifacts()
            other = LiveTennisMatch("match-2", "atp", "a", "A", "b", "B", 3, "live", "hard", START - timedelta(minutes=1))
            other_binding = Binding.create(provider_id_namespace="livetennisapi:v1", match_id="match-2", player_a_id="a", player_a_name="A", player_b_id="b", player_b_name="B", model_id_namespace="historical-csv-v1", model_player_a_id="a", model_player_b_id="b", tour="ATP", surface="HARD", scheduled_at=START - timedelta(minutes=1), event_ticker="event-2", player_a_ticker="a-yes-2", player_b_ticker="b-yes-2", reviewed_at=START - timedelta(days=2), reviewed_by="reviewer")
            second = ShadowRuntime(store=JsonlStore(root), binding=other_binding, prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: START)
            with self.assertRaises(ShadowRuntimeError):
                second.start(other)
            second.store.close()

    def test_runtime_rejects_tampered_or_non_neutral_bootstrap_artifacts(self) -> None:
        from copy import copy
        from inci_shadow_lab.adaptive import AdaptiveArtifact, AdaptiveError
        from inci_shadow_lab.runtime import RuntimeError, ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            prematch, adaptive, trade_value = artifacts()
            with self.assertRaises(AdaptiveError):
                AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=(), coefficients=tuple(Decimal("1") for _ in adaptive.coefficients), training_kind="bootstrap")
            tampered = copy(prematch)
            object.__setattr__(tampered, "artifact_digest", "0" * 64)
            with self.assertRaises(RuntimeError):
                ShadowRuntime(store=JsonlStore(Path(directory)), binding=binding(), prematch_artifact=tampered, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None)

    def test_transport_collection_uses_monotonic_thirty_second_deadlines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory))
            runtime.start(match())
            snapshots = iter((snapshot("0", 0), snapshot("15", 30)))
            calls: list[str] = []
            sleeps: list[float] = []
            class Transport:
                def get_score(self, match_id):
                    calls.append(match_id)
                    return {"payload": len(calls)}
            runtime.run_transport_polls(count=2, transport=Transport(), normalize=lambda _: next(snapshots), books_for=lambda _: books(30), monotonic=iter((0.0, 0.0, 2.0, 2.0)).__next__, sleep=sleeps.append)
            self.assertEqual(calls, ["match-1", "match-1"])
            self.assertEqual(sleeps, [28.0])

    def test_transport_positive_latency_fetches_execution_only_after_delay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = self.make_runtime(Path(directory), latency=timedelta(seconds=2))
            runtime.start(match())
            snapshots = iter((snapshot("0", 0), snapshot("15", 30)))
            sleeps: list[float] = []
            decision_calls: list[str] = []
            execution_calls: list[str] = []

            class Transport:
                def get_score(self, match_id):
                    return {"match_id": match_id}

            runtime.run_transport_polls(
                count=2,
                transport=Transport(),
                normalize=lambda _: next(snapshots),
                decision_books_for=lambda item: (
                    decision_calls.append(item.match.match_id)
                    or priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision")
                ),
                execution_books_for=lambda item: (
                    self.assertEqual(len(tuple(runtime.store.records("derived_decision_completions"))), 1)
                    or self.assertEqual(tuple(runtime.store.records("derived_fills")), ())
                    or execution_calls.append(item.match.match_id)
                    or priced_books(33, ask_a="0.60", ask_b="0.40", prefix="execution")
                ),
                monotonic=iter((0.0, 0.0, 0.0, 0.0)).__next__,
                sleep=sleeps.append,
            )
            self.assertEqual(decision_calls, ["match-1"])
            self.assertEqual(execution_calls, ["match-1"])
            self.assertEqual(sleeps, [30.0, 2.0])

    def test_execution_callback_failure_leaves_durable_frozen_decision(self) -> None:
        from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = self.make_runtime(root, latency=timedelta(seconds=2))
            runtime.start(match())
            snapshots = iter((snapshot("0", 0), snapshot("15", 30)))

            def fail_after_decision(_item):
                self.assertEqual(len(tuple(runtime.store.records("derived_decision_completions"))), 1)
                self.assertEqual(tuple(runtime.store.records("derived_fills")), ())
                raise OSError("execution transport failed")

            with self.assertRaises(OSError):
                runtime.run_polls(
                    count=2, fetch_snapshot=lambda: next(snapshots), raw_payload=lambda _: {"score": True},
                    decision_books_for=lambda _: priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision"),
                    execution_books_for=fail_after_decision,
                    sleep=lambda _: None,
                )
            self.assertEqual(len(tuple(runtime.store.records("derived_actions"))), 3)
            self.assertEqual(tuple(runtime.store.records("derived_execution_intents")), ())
            runtime.store.close()
            restarted = self.make_runtime(root, latency=timedelta(seconds=2))
            with self.assertRaisesRegex(ShadowRuntimeError, "execution_incomplete"):
                restarted.start(match())


class CliTests(unittest.TestCase):
    def test_runtime_commands_require_only_an_approved_workspace_path(self) -> None:
        """Runtime operation must not retain a second explicit-path activation route."""
        from inci_shadow_lab.cli import _parser

        parser = _parser()
        forbidden = (
            "--store", "--binding", "--prematch-artifact",
            "--adaptive-artifact", "--trade-artifact", "--training-result",
        )
        for command in ("collect", "label-horizons", "reconcile-settlement"):
            with self.subTest(command=command, case="workspace-required"):
                with self.assertRaises(SystemExit):
                    parser.parse_args([command])
            parsed = parser.parse_args([command, "--workspace", "/approved/match"])
            self.assertEqual(parsed.workspace, "/approved/match")
            for flag in forbidden:
                with self.subTest(command=command, flag=flag):
                    with self.assertRaises(SystemExit):
                        parser.parse_args([
                            command, "--workspace", "/approved/match",
                            flag, "/unreviewed/input",
                        ])

    def test_offline_commands_retain_explicit_store_and_artifact_inputs(self) -> None:
        """Removing runtime injection must not remove explicit offline evaluation inputs."""
        from inci_shadow_lab.cli import _parser

        parsed = _parser().parse_args([
            "evaluate", "--store", "/offline/ledger",
            "--training-result", "/offline/training-result.json",
            "--cohort-plan", "/offline/cohort.json",
            "--match-store", "/offline/match",
            "--output", "/offline/report.json",
        ])
        self.assertEqual(parsed.store, "/offline/ledger")
        self.assertEqual(parsed.training_result, "/offline/training-result.json")

    def test_dry_run_requires_real_inputs_and_bootstrap_is_explicit(self) -> None:
        from inci_shadow_lab.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(main(["init-store", "--store", str(root)]), 0)
            self.assertFalse(
                (root / "bootstrap-adaptive.json").exists()
                or (root / "bootstrap-trade.json").exists(),
                "bootstrap artifacts must be requested with an explicit cutoff and output directory",
            )
            for command in (
                "validate-binding", "collect", "label-horizons",
                "reconcile-settlement", "train-prematch", "train-adaptive",
                "train-trade-value", "evaluate",
            ):
                with self.subTest(command=command):
                    with self.assertRaises(SystemExit):
                        main([command, "--store", str(root), "--dry-run"])
            self.assertEqual(main(["report", "--store", str(root), "--dry-run"]), 0)

if __name__ == "__main__":
    unittest.main()
