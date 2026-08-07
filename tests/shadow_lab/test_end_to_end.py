from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from inci_shadow_lab.canonical import to_primitive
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
            runtime.start(match(), prematch_probability=Decimal("0.5"))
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


if __name__ == "__main__":
    unittest.main()
