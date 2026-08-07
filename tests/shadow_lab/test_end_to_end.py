from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from inci_shadow_lab.canonical import to_primitive
from inci_shadow_lab.canonical import record_id
from inci_shadow_lab.contracts import TransitionKind
from inci_shadow_lab.store import JsonlStore
from tests.shadow_lab.test_runtime_cli import artifacts, binding, books, match, snapshot


class SyntheticEndToEndTests(unittest.TestCase):
    def test_two_matches_can_collect_freeze_replay_and_label_without_network(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"sample": 0}, books=books(0))
            result = runtime.collect_once(snapshot("15", 30), raw_payload={"sample": 1}, books=books(30))
            labels = runtime.label_horizons(books=books(60) + books(90) + books(330))
            self.assertEqual(len(result.opportunity.actions), 3)
            self.assertEqual(len(labels), 9)
            runtime.store.close()
            summary = ReplayVerifier(root).verify()
            self.assertEqual(summary.transition_count, 1)
            self.assertEqual(summary.action_count, 3)

    def test_replay_fails_on_durable_digest_tampering(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.store import JsonlStore
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with JsonlStore(root) as store:
                store.append("raw_evidence", {"record_id": "raw-1", "value": "original"})
            path = root / "raw" / "raw_evidence.jsonl"
            path.write_bytes(path.read_bytes().replace(b"original", b"changed!"))
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_pinned_artifact_digest_not_just_stream_digest(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adaptive = artifacts()[1]
            payload = to_primitive(adaptive)
            payload["coefficients"][0] = "1"  # type: ignore[index]
            with JsonlStore(root) as store:
                store.append("derived_artifacts", {"record_id": "artifact-tampered", "kind": "adaptive", "artifact_digest": adaptive.artifact_digest, "artifact": payload})
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_transition_classification_not_only_transition_id(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            raw = tuple(runtime.store.records("raw_score_observations"))
            payload = {"match_id": "match-1", "previous_observation_digest": raw[0]["observation"]["raw_digest"], "current_observation_digest": raw[1]["observation"]["raw_digest"], "occurred_at": raw[1]["observation"]["received_at"], "kind": TransitionKind.GAP}
            runtime.store.append("derived_transitions", {"record_id": record_id("score_transition", payload), **payload})
            runtime.store.close()
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_fill_economics_against_captured_book_depth(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            fill = next(runtime.store.records("derived_fills"))
            forged = dict(fill)
            forged["fee"] = "0"
            fill_payload = {key: value for key, value in forged.items() if key != "record_id"}
            forged["record_id"] = record_id("paper_fill", fill_payload)
            runtime.store.append("derived_fills", forged)
            runtime.store.close()
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_adaptive_prediction_sequence(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            prediction = next(runtime.store.records("derived_adaptive_predictions"))
            forged = {"record_id": prediction["record_id"], "prediction": dict(prediction["prediction"])}
            forged["prediction"]["probability_a"] = "0.999"
            forged["prediction"]["prediction_id"] = "f" * 64
            forged["record_id"] = "f" * 64
            runtime.store.append("derived_adaptive_predictions", forged)
            runtime.store.close()
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_manifest_prematch_probability_from_binding_v2(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1))
            runtime.start(match())
            forged = dict(next(runtime.store.records("derived_match_manifests")))
            forged["prematch_probability"] = "0.7"
            payload = {key: value for key, value in forged.items() if key != "record_id"}
            forged["record_id"] = record_id("match_manifest", payload)
            runtime.store.append("derived_match_manifests", forged)
            runtime.store.close()
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_horizon_and_final_settlement_labels(self) -> None:
        """A self-consistent forged label must not pass replay verification."""
        from inci_shadow_lab.kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        from tests.shadow_lab.test_runtime_cli import completed_match_payload

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.label_horizons(books=books(60) + books(90) + books(330))
            markets = (
                KalshiMarket("market-a", "a-yes", "event-1", "finalized", snapshot("0", 400).received_at, KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), snapshot("0", 390).received_at), "d" * 64),
                KalshiMarket("market-b", "b-yes", "event-1", "finalized", snapshot("0", 400).received_at, KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), snapshot("0", 390).received_at), "e" * 64),
            )
            runtime.reconcile_settlement(
                markets=markets, terminal_payload=completed_match_payload(),
                terminal_received_at=snapshot("0", 400).received_at,
            )
            runtime.store.close()
            ReplayVerifier(root).verify()

            with JsonlStore(root) as store:
                forged = dict(next(store.records("derived_horizon_labels")))
                forged["net_pnl"] = "999"
                payload = {key: value for key, value in forged.items() if key != "record_id"}
                forged["record_id"] = record_id("horizon_label", payload)
                store.append("derived_horizon_labels", forged)
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_uses_each_reconciliation_run_not_the_final_book_union(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at - timedelta(minutes=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.label_horizons(books=books(60) + books(90) + books(330))
            runtime.label_horizons(books=books(61) + books(91) + books(331))
            runtime.store.close()
            # WAIT labels are evidence-independent and therefore idempotent;
            # both BUY legs receive new causal-book labels on the second run.
            self.assertEqual(ReplayVerifier(root).verify().horizon_label_count, 15)

    def test_completed_training_freezes_new_artifacts_before_unseen_evaluation(self) -> None:
        """Synthetic history trains before the untouched held-out match report."""
        from inci_shadow_lab.report import EvaluationLedger, evaluate_test_once
        from inci_shadow_lab.training import train_models
        from tests.shadow_lab.test_training import CONFIG, dataset

        history = dataset()
        trained = train_models(history, CONFIG)
        self.assertTrue(set(trained.partitions.train_match_ids).isdisjoint(trained.partitions.test_match_ids))
        self.assertTrue(set(trained.partitions.validation_match_ids).isdisjoint(trained.partitions.test_match_ids))
        with tempfile.TemporaryDirectory() as directory:
            report = evaluate_test_once(
                trained, history, EvaluationLedger(Path(directory)),
                generated_at=history.matches[-1].terminal.ended_at + timedelta(days=1), bootstrap_iterations=20,
            )
        self.assertEqual(report.artifact_digest, trained.artifacts.artifact_digest)

    def test_two_live_matches_train_between_and_pin_learned_artifacts_for_unseen_match(self) -> None:
        from inci_shadow_lab.contracts import Binding, BookLevel, MarketBook, PlayerSide, Score
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.live_tennis import LiveTennisMatch, LiveTennisScore
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.prematch import bootstrap_artifact
        from inci_shadow_lab.runtime import ShadowRuntime
        from inci_shadow_lab.training import train_models
        from tests.shadow_lab.test_training import CONFIG, dataset

        learned = train_models(dataset(), CONFIG).artifacts
        start = datetime(2026, 8, 8, tzinfo=timezone.utc)
        live_match = LiveTennisMatch("unseen-match", "atp", "unseen-a", "A", "unseen-b", "B", 3, "live", "hard", start - timedelta(minutes=1))
        live_binding = Binding.create(provider_id_namespace="livetennisapi:v1", match_id="unseen-match", player_a_id="unseen-a", player_a_name="A", player_b_id="unseen-b", player_b_name="B", model_id_namespace="historical-csv-v1", model_player_a_id="unseen-a", model_player_b_id="unseen-b", tour="ATP", surface="HARD", scheduled_at=start - timedelta(minutes=1), event_ticker="unseen-event", player_a_ticker="unseen-a-yes", player_b_ticker="unseen-b-yes", reviewed_at=start - timedelta(days=2), reviewed_by="reviewer")
        prematch = bootstrap_artifact(cutoff=start - timedelta(days=1), supported_players=(("ATP", "unseen-a"), ("ATP", "unseen-b")), supported_surfaces=("HARD",))

        def live_snapshot(points: str, seconds: int) -> LiveTennisScore:
            at = start + timedelta(seconds=seconds)
            return LiveTennisScore(live_match, Score(0, 0, 0, 0, points, "0", PlayerSide.A), at, at)

        def live_books(seconds: int) -> tuple[MarketBook, ...]:
            at = start + timedelta(seconds=seconds)
            return tuple(MarketBook(f"{ticker}-{seconds}", ticker, at, (BookLevel(Decimal("0.5"), Decimal("2")),), (BookLevel(Decimal("0.55"), Decimal("2")),), digest * 64) for ticker, digest in (("unseen-a-yes", "a"), ("unseen-b-yes", "b")))

        with tempfile.TemporaryDirectory() as directory:
            runtime = ShadowRuntime(
                store=JsonlStore(Path(directory)), binding=live_binding, prematch_artifact=prematch,
                adaptive_artifact=learned.adaptive, trade_value_artifact=learned.trade_value,
                broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(),
                sleep=lambda _: None, clock=lambda: start - timedelta(minutes=1),
            )
            manifest = runtime.start(live_match)
            self.assertEqual(dict(manifest.artifact_digests), {"adaptive": learned.adaptive.artifact_digest, "prematch": prematch.artifact_digest, "trade_value": learned.trade_value.artifact_digest})
            runtime.collect_once(live_snapshot("0", 0), raw_payload={"point": 0}, books=live_books(0))
            unseen = runtime.collect_once(live_snapshot("15", 30), raw_payload={"point": 1}, books=live_books(30))
            self.assertIsNotNone(unseen.opportunity)
            runtime.store.close()


if __name__ == "__main__":
    unittest.main()
