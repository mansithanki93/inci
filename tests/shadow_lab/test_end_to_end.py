from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from inci_shadow_lab.canonical import digest, to_primitive
from inci_shadow_lab.canonical import record_id
from inci_shadow_lab.contracts import TransitionKind
from inci_shadow_lab.store import JsonlStore
from tests.shadow_lab.test_runtime_cli import START, artifacts, binding, books, match, snapshot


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
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"sample": 0}, books=books(0))
            result = runtime.collect_once(snapshot("15", 30), raw_payload={"sample": 1}, books=books(30))
            labels = runtime.label_horizons(books=books(60) + books(90) + books(330), as_of=snapshot("0", 335).received_at)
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

    def test_replay_recomputes_raw_score_identity_from_literal_payload(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = snapshot("0", 0)
            with JsonlStore(root) as store:
                store.append("raw_score_observations", {
                    "record_id": "forged-observation",
                    "match": current.match,
                    "observation": {
                        "record_id": "forged-observation",
                        "match_id": current.match.match_id,
                        "observed_at": current.provider_at,
                        "received_at": current.received_at,
                        "score": current.score,
                        "raw_digest": "a" * 64,
                    },
                    "raw_payload": {"does": "not hash to a"},
                })
            with self.assertRaisesRegex(ValueError, "raw_observation_identity_invalid"):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_untrusted_score_gap_identity(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
            from inci_shadow_lab.paper_broker import PaperBroker
            from inci_shadow_lab.runtime import ShadowRuntime

            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(),
                prematch_artifact=prematch, adaptive_artifact=adaptive,
                trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(
                    max_lateness=timedelta(seconds=5),
                ),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            payload = {
                "match_id": "match-1",
                "received_at": START + timedelta(seconds=30),
                "clock_observed_at": START + timedelta(seconds=30),
                "raw_digest": "a" * 64,
                "reason": "provider_timestamp_missing",
            }
            runtime.store.append(
                "raw_score_gaps",
                {
                    "record_id": record_id("raw_score_gap", payload),
                    **payload,
                    "raw_payload": {"does": "not hash to a"},
                },
            )
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "score_gap_identity_invalid"):
                ReplayVerifier(root).verify()

    def test_replay_rejects_score_gap_before_enrolled_match_start(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(),
                prematch_artifact=prematch, adaptive_artifact=adaptive,
                trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(
                    max_lateness=timedelta(seconds=5),
                ),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            manifest = runtime.start(match())
            received_at = manifest.started_at - timedelta(seconds=1)
            raw_payload = {"score": {"timestamp": None}}
            payload = {
                "match_id": match().match_id,
                "received_at": received_at,
                "clock_observed_at": START,
                "raw_digest": digest("live_tennis_raw_payload", raw_payload),
                "reason": "provider_timestamp_missing",
            }
            runtime.store.append("raw_score_gaps", {
                "record_id": record_id("raw_score_gap", payload),
                **to_primitive(payload),
                "raw_payload": raw_payload,
            })
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "score_gap_identity_invalid"):
                ReplayVerifier(root).verify()

    def test_replay_rejects_provider_clock_after_receipt(self) -> None:
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw_payload = {"score": "future-provider-clock"}
            current = snapshot("0", 0)
            identity = to_primitive({
                "match_id": current.match.match_id,
                "observed_at": current.received_at + timedelta(seconds=10),
                "received_at": current.received_at,
                "score": current.score,
                "raw_digest": digest("live_tennis_raw_payload", raw_payload),
            })
            observation_id = record_id("provider_observation", identity)
            with JsonlStore(root) as store:
                store.append("raw_score_observations", {
                    "record_id": observation_id,
                    "match": current.match,
                    "observation": {"record_id": observation_id, **identity},
                    "raw_payload": raw_payload,
                })
            with self.assertRaisesRegex(ValueError, "raw_observation_identity_invalid"):
                ReplayVerifier(root).verify()

    def test_runtime_rejects_changed_payload_at_same_score_receipt(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            same = snapshot("0", 0)
            runtime.start(match())
            runtime.collect_once(same, raw_payload={"poll": 1}, books=books(0))
            from inci_shadow_lab.runtime import RuntimeError as ShadowRuntimeError
            with self.assertRaisesRegex(
                ShadowRuntimeError, "snapshot_clock_invalid",
            ):
                runtime.collect_once(same, raw_payload={"poll": 2}, books=books(0))
            self.assertEqual(len(tuple(runtime.store.records("raw_score_observations"))), 1)
            self.assertEqual(tuple(runtime.store.records("derived_transitions")), ())
            runtime.store.close()
            self.assertEqual(ReplayVerifier(root).verify().transition_count, 0)

    def test_replay_rejects_a_second_match_in_one_match_store(self) -> None:
        from inci_shadow_lab.contracts import PlayerSide, Score
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.live_tennis import LiveTennisMatch, LiveTennisScore
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        from inci_shadow_lab.tennis_transition import classify_transition

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            first = snapshot("0", 0)
            runtime.start(match())
            runtime.collect_once(first, raw_payload={"match": 1}, books=books(0))

            second_match = LiveTennisMatch(
                "match-2", "atp", "c", "C", "d", "D", 3, "live", "hard",
                START - timedelta(minutes=1),
            )
            second = LiveTennisScore(
                second_match,
                Score(0, 0, 0, 0, "15", "0", PlayerSide.A),
                START + timedelta(seconds=30), START + timedelta(seconds=30),
            )
            raw_payload = {"match": 2}
            raw_digest = digest("live_tennis_raw_payload", raw_payload)
            identity = to_primitive({
                "match_id": second.match.match_id,
                "observed_at": second.provider_at,
                "received_at": second.received_at,
                "score": second.score,
                "raw_digest": raw_digest,
            })
            observation_id = record_id("provider_observation", identity)
            runtime.store.append("raw_score_observations", {
                "record_id": observation_id,
                "match": second.match,
                "observation": {"record_id": observation_id, **identity},
                "clock_observed_at": START + timedelta(days=1),
                "raw_payload": raw_payload,
            })
            first_row = next(runtime.store.records("raw_score_observations"))
            classification = classify_transition(first, second)
            transition_payload = {
                "match_id": second.match.match_id,
                "previous_observation_digest": first_row["observation"]["raw_digest"],
                "current_observation_digest": raw_digest,
                "occurred_at": second.received_at,
                "kind": classification.kind,
            }
            runtime.store.append("derived_transitions", {
                "record_id": record_id("score_transition", transition_payload),
                **transition_payload,
            })
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "store_match_identity_invalid"):
                ReplayVerifier(root).verify()
            restarted = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            self.addCleanup(restarted.store.close)
            with self.assertRaisesRegex(ValueError, "stored_observation_invalid"):
                restarted.start(match())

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

    def test_replay_requires_every_manifest_pinned_artifact_without_decisions(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            missing = Path(directory) / "missing"
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(source), binding=binding(),
                prematch_artifact=prematch, adaptive_artifact=adaptive,
                trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(
                    max_lateness=timedelta(seconds=5),
                ),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            runtime.store.close()

            with JsonlStore(source) as existing, JsonlStore(missing) as copied:
                for category in ("raw", "derived"):
                    for path in sorted((source / category).glob("*.jsonl")):
                        stream = path.stem
                        for row in existing.records(stream):
                            if (
                                stream == "derived_artifacts"
                                and row.get("kind") == "trade_value"
                            ):
                                continue
                            copied.append(stream, row)

            with self.assertRaisesRegex(ValueError, "artifact_evidence_pin_mismatch"):
                ReplayVerifier(missing).verify()

    def test_replay_recomputes_transition_classification_not_only_transition_id(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            raw = tuple(runtime.store.records("raw_score_observations"))
            payload = {"match_id": "match-1", "previous_observation_digest": raw[0]["observation"]["raw_digest"], "current_observation_digest": raw[1]["observation"]["raw_digest"], "occurred_at": raw[1]["observation"]["received_at"], "kind": TransitionKind.GAP}
            runtime.store.append("derived_transitions", {"record_id": record_id("score_transition", payload), **payload})
            runtime.store.close()
            with self.assertRaises(ValueError):
                ReplayVerifier(root).verify()

    def test_replay_requires_the_exact_consecutive_transition_chain(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: snapshot("0", 0).received_at + timedelta(days=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            raw = tuple(runtime.store.records("raw_score_observations"))
            forged_payload = {
                "match_id": "match-1",
                "previous_observation_digest": raw[0]["observation"]["raw_digest"],
                "current_observation_digest": raw[1]["observation"]["raw_digest"],
                "occurred_at": snapshot("15", 31).received_at,
                "kind": TransitionKind.ADJACENT_A,
            }
            runtime.store.append(
                "derived_transitions",
                {
                    "record_id": record_id("score_transition", forged_payload),
                    **forged_payload,
                },
            )
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "transition_chain_invalid"):
                ReplayVerifier(root).verify()

    def test_replay_recomputes_fill_economics_against_captured_book_depth(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1))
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

    def test_runtime_no_fill_outcomes_are_replayable(self) -> None:
        from inci_shadow_lab.contracts import BookLevel, MarketBook
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        cases = (
            ("book_outside_window", 450, (("0.55", "3"),)),
            ("empty_depth", 33, ()),
        )
        for expected_outcome, captured_seconds, asks in cases:
            with self.subTest(outcome=expected_outcome), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                prematch, adaptive, trade_value = artifacts()
                runtime = ShadowRuntime(
                    store=JsonlStore(root), binding=binding(),
                    prematch_artifact=prematch, adaptive_artifact=adaptive,
                    trade_value_artifact=trade_value,
                    broker=PaperBroker(
                        latency=timedelta(seconds=2),
                        max_staleness=timedelta(seconds=5),
                    ),
                    horizon_labeler=HorizonLabeler(
                        max_lateness=timedelta(seconds=5),
                    ),
                    settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                    clock=lambda: START + timedelta(days=1),
                )
                runtime.start(match())
                runtime.begin_decision(
                    snapshot("0", 0), raw_payload={"n": 0}, decision_books=(),
                )
                pending = runtime.begin_decision(
                    snapshot("15", 30), raw_payload={"n": 1},
                    decision_books=books(31),
                )
                execution_at = START + timedelta(seconds=captured_seconds)
                execution_books = tuple(
                    MarketBook(
                        f"{ticker}-{expected_outcome}", ticker, execution_at,
                        (BookLevel(Decimal("0.45"), Decimal("3")),),
                        tuple(
                            BookLevel(Decimal(price), Decimal(quantity))
                            for price, quantity in asks
                        ),
                        raw * 64,
                    )
                    for ticker, raw in (("a-yes", "d"), ("b-yes", "e"))
                )
                result = runtime.complete_execution(
                    pending, execution_books=execution_books,
                )
                self.assertEqual(
                    {fill.outcome.value for fill in result.opportunity.fills},
                    {expected_outcome},
                )
                runtime.store.close()
                self.assertEqual(ReplayVerifier(root).verify().fill_count, 2)

    def test_replay_recomputes_adaptive_prediction_sequence(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1))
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

    def test_replay_rejects_genuine_prediction_from_a_different_transition(self) -> None:
        """A valid later/earlier model row cannot be rebound to another point."""
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayError, ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: snapshot("0", 0).received_at + timedelta(days=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.collect_once(snapshot("30", 60), raw_payload={"n": 2}, books=books(60))
            self.assertEqual(ReplayVerifier(root).verify().action_count, 6)

            store = runtime.store
            verifier = ReplayVerifier(root)
            raw = tuple(store.records("raw_score_observations"))
            manifests = tuple(store.records("derived_match_manifests"))
            artifact_rows = tuple(store.records("derived_artifacts"))
            predictions = tuple(store.records("derived_adaptive_predictions"))
            contexts = list(store.records("derived_decision_contexts"))
            forged = dict(contexts[1])
            forged["prediction_id"] = contexts[0]["prediction_id"]
            forged_payload = {key: value for key, value in forged.items() if key != "record_id"}
            forged["record_id"] = record_id("decision_context", forged_payload)
            contexts[1] = forged
            links = verifier._recompute_predictions(
                raw, tuple(), manifests, artifact_rows, predictions,
            )
            with self.assertRaisesRegex(ReplayError, "decision_context_source_invalid"):
                verifier._verify_decision_contexts(
                    tuple(contexts), tuple(store.records("derived_transitions")), predictions,
                    tuple(store.records("derived_actions")), tuple(store.records("derived_fills")),
                    tuple(store.records("raw_market_books")), manifests,
                    tuple(store.records("derived_trade_predictors")),
                    tuple(store.records("derived_trade_predictions")), links,
                )
            runtime.store.close()

    def test_replay_recomputes_manifest_prematch_probability_from_binding_v2(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1))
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
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.label_horizons(books=books(60) + books(90) + books(330), as_of=snapshot("0", 335).received_at)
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

    def test_replay_rejects_settlement_labels_without_provider_terminal(self) -> None:
        from inci_shadow_lab.kalshi_public import (
            KalshiMarket, KalshiSettlement, SettlementState,
        )
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            result = runtime.collect_once(
                snapshot("15", 30), raw_payload={"n": 1}, books=books(30),
            )
            assert result.opportunity is not None
            markets = (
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
            for market in markets:
                runtime.store.append("raw_kalshi_markets", market)
            labels = SettlementLabeler().reconcile(
                actions=result.opportunity.actions,
                fills=result.opportunity.fills,
                markets=markets,
            )
            payload = {
                "match_id": "match-1",
                "kind": "settlement",
                "action_ids": tuple(item.record_id for item in result.opportunity.actions),
                "fill_ids": tuple(item.record_id for item in result.opportunity.fills),
                "book_ids": (),
                "market_ids": tuple(item.record_id for item in markets),
                "label_ids": tuple(item.record_id for item in labels),
                "terminal_id": None,
                "as_of": START + timedelta(seconds=400),
                "clock_observed_at": START + timedelta(days=1),
            }
            intent_id = record_id("label_reconciliation_intent", payload)
            runtime.store.append(
                "derived_reconciliation_intents",
                {"record_id": intent_id, **payload},
            )
            for label in labels:
                runtime.store.append("derived_settlement_labels", label)
            completion_payload = {"intent_id": intent_id}
            runtime.store.append(
                "derived_reconciliation_completions",
                {
                    "record_id": record_id(
                        "label_reconciliation_completion", completion_payload,
                    ),
                    **completion_payload,
                },
            )
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "settlement_terminal_evidence_invalid"):
                ReplayVerifier(root).verify()

    def test_replay_rejects_empty_market_settlement_intent(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        from tests.shadow_lab.test_runtime_cli import completed_match_payload

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(),
                prematch_artifact=prematch, adaptive_artifact=adaptive,
                trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(
                    max_lateness=timedelta(seconds=5),
                ),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            terminal = next(runtime.store.records("derived_terminals"))
            intent_payload = {
                "match_id": "match-1",
                "kind": "settlement",
                "action_ids": (),
                "fill_ids": (),
                "book_ids": (),
                "market_ids": (),
                "label_ids": (),
                "terminal_id": terminal["record_id"],
                "as_of": START + timedelta(seconds=400),
                "clock_observed_at": START + timedelta(days=1),
            }
            intent_id = record_id(
                "label_reconciliation_intent", intent_payload,
            )
            runtime.store.append("derived_reconciliation_intents", {
                "record_id": intent_id,
                **to_primitive(intent_payload),
            })
            completion_payload = {"intent_id": intent_id}
            runtime.store.append("derived_reconciliation_completions", {
                "record_id": record_id(
                    "label_reconciliation_completion", completion_payload,
                ),
                **completion_payload,
            })
            runtime.store.close()
            with self.assertRaisesRegex(
                ValueError, "settlement_terminal_evidence_invalid",
            ):
                ReplayVerifier(root).verify()

    def test_replay_rejects_disputed_market_with_finalized_payout(self) -> None:
        from inci_shadow_lab.kalshi_public import (
            KalshiMarket, KalshiSettlement, SettlementState,
        )
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        from tests.shadow_lab.test_runtime_cli import completed_match_payload

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(),
                prematch_artifact=prematch, adaptive_artifact=adaptive,
                trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(
                    max_lateness=timedelta(seconds=5),
                ),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            runtime.reconcile_settlement(
                markets=(), terminal_payload=completed_match_payload(),
                terminal_received_at=START + timedelta(seconds=400),
            )
            terminal = next(runtime.store.records("derived_terminals"))
            markets = (
                KalshiMarket(
                    "disputed-a", "a-yes", "event-1", "disputed",
                    START + timedelta(seconds=400),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "disputed-b", "b-yes", "event-1", "disputed",
                    START + timedelta(seconds=400),
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            for market in markets:
                runtime.store.append("raw_kalshi_markets", market)
            intent_payload = {
                "match_id": "match-1", "kind": "settlement",
                "action_ids": (), "fill_ids": (), "book_ids": (),
                "market_ids": tuple(market.record_id for market in markets),
                "label_ids": (), "terminal_id": terminal["record_id"],
                "as_of": START + timedelta(seconds=400),
                "clock_observed_at": START + timedelta(days=1),
            }
            intent_id = record_id(
                "label_reconciliation_intent", intent_payload,
            )
            runtime.store.append("derived_reconciliation_intents", {
                "record_id": intent_id, **to_primitive(intent_payload),
            })
            completion_payload = {"intent_id": intent_id}
            runtime.store.append("derived_reconciliation_completions", {
                "record_id": record_id(
                    "label_reconciliation_completion", completion_payload,
                ),
                **completion_payload,
            })
            runtime.store.close()
            with self.assertRaisesRegex(
                ValueError, "replay_label_input_invalid",
            ):
                ReplayVerifier(root).verify()

    def test_replay_rejects_swapped_provider_terminal_orientation(self) -> None:
        from inci_shadow_lab.kalshi_public import (
            KalshiMarket, KalshiSettlement, SettlementState,
        )
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.live_tennis import LiveTennisMatch
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime
        from inci_shadow_lab.terminal_evidence import derive_terminal_evidence
        from tests.shadow_lab.test_runtime_cli import completed_match_payload

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            result = runtime.collect_once(
                snapshot("15", 30), raw_payload={"n": 1}, books=books(30),
            )
            assert result.opportunity is not None

            swapped_match = LiveTennisMatch(
                "match-1", "atp", "b", "B", "a", "A", 3, "completed",
                "hard", START - timedelta(minutes=1),
            )
            terminal_payload = completed_match_payload()
            terminal_payload["players"] = {
                "p1": {"id": "b", "name": "B"},
                "p2": {"id": "a", "name": "A"},
            }
            received_at = START + timedelta(seconds=400)
            derivation = derive_terminal_evidence(
                swapped_match, terminal_payload, received_at=received_at,
            )
            raw_terminal_payload = {
                "match_id": "match-1",
                "received_at": received_at,
                "clock_observed_at": START + timedelta(days=1),
                "raw_digest": digest(
                    "live_tennis_raw_payload", terminal_payload,
                ),
            }
            runtime.store.append("raw_terminal_payloads", {
                "record_id": record_id(
                    "raw_terminal_payload", raw_terminal_payload,
                ),
                **raw_terminal_payload,
                "raw_payload": terminal_payload,
            })
            runtime.store.append("raw_terminal_evidence", {
                "record_id": derivation.evidence.record_id,
                "match": swapped_match,
                "evidence": derivation.evidence,
                "raw_payload": terminal_payload,
            })
            runtime.store.append("derived_terminals", derivation.terminal)
            markets = (
                KalshiMarket(
                    "market-a", "a-yes", "event-1", "finalized", received_at,
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("1"),
                        START + timedelta(seconds=390),
                    ),
                    "d" * 64,
                ),
                KalshiMarket(
                    "market-b", "b-yes", "event-1", "finalized", received_at,
                    KalshiSettlement(
                        SettlementState.FINALIZED, Decimal("0"),
                        START + timedelta(seconds=390),
                    ),
                    "e" * 64,
                ),
            )
            for market in markets:
                runtime.store.append("raw_kalshi_markets", market)
            labels = SettlementLabeler().reconcile(
                actions=result.opportunity.actions,
                fills=result.opportunity.fills,
                markets=markets,
            )
            payload = {
                "match_id": "match-1", "kind": "settlement",
                "action_ids": tuple(item.record_id for item in result.opportunity.actions),
                "fill_ids": tuple(item.record_id for item in result.opportunity.fills),
                "book_ids": (),
                "market_ids": tuple(item.record_id for item in markets),
                "label_ids": tuple(item.record_id for item in labels),
                "terminal_id": derivation.terminal.record_id,
                "as_of": received_at,
                "clock_observed_at": START + timedelta(days=1),
            }
            intent_id = record_id("label_reconciliation_intent", payload)
            runtime.store.append(
                "derived_reconciliation_intents",
                {"record_id": intent_id, **payload},
            )
            for label in labels:
                runtime.store.append("derived_settlement_labels", label)
            completion_payload = {"intent_id": intent_id}
            runtime.store.append("derived_reconciliation_completions", {
                "record_id": record_id(
                    "label_reconciliation_completion", completion_payload,
                ),
                **completion_payload,
            })
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "store_match_identity_invalid"):
                ReplayVerifier(root).verify()
            restarted = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
                settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
                clock=lambda: START + timedelta(days=1),
            )
            self.addCleanup(restarted.store.close)
            with self.assertRaisesRegex(ValueError, "stored_terminal_invalid"):
                restarted.start(match())

    def test_replay_rejects_horizon_evidence_captured_after_as_of(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            labeler = HorizonLabeler(max_lateness=timedelta(seconds=5))
            runtime = ShadowRuntime(
                store=JsonlStore(root), binding=binding(), prematch_artifact=prematch,
                adaptive_artifact=adaptive, trade_value_artifact=trade_value,
                broker=PaperBroker(
                    latency=timedelta(0), max_staleness=timedelta(seconds=5),
                ),
                horizon_labeler=labeler, settlement_labeler=SettlementLabeler(),
                sleep=lambda _: None, clock=lambda: START + timedelta(days=1),
            )
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            result = runtime.collect_once(
                snapshot("15", 30), raw_payload={"n": 1}, books=books(30),
            )
            assert result.opportunity is not None
            future_books = books(1000)
            for book in future_books:
                runtime.store.append("raw_market_books", book)
            as_of = START + timedelta(seconds=65)
            labels = labeler.label(
                actions=result.opportunity.actions,
                fills=result.opportunity.fills,
                books=future_books,
                as_of=as_of,
            )
            payload = {
                "match_id": "match-1",
                "kind": "horizon",
                "action_ids": tuple(item.record_id for item in result.opportunity.actions),
                "fill_ids": tuple(item.record_id for item in result.opportunity.fills),
                "book_ids": tuple(item.record_id for item in future_books),
                "market_ids": (),
                "label_ids": tuple(item.record_id for item in labels),
                "terminal_id": None,
                "as_of": as_of,
                "clock_observed_at": START + timedelta(days=1),
            }
            intent_id = record_id("label_reconciliation_intent", payload)
            runtime.store.append(
                "derived_reconciliation_intents",
                {"record_id": intent_id, **payload},
            )
            for label in labels:
                runtime.store.append("derived_horizon_labels", label)
            completion_payload = {"intent_id": intent_id}
            runtime.store.append(
                "derived_reconciliation_completions",
                {
                    "record_id": record_id(
                        "label_reconciliation_completion", completion_payload,
                    ),
                    **completion_payload,
                },
            )
            runtime.store.close()
            with self.assertRaisesRegex(ValueError, "horizon_evidence_after_as_of"):
                ReplayVerifier(root).verify()

    def test_replay_uses_each_reconciliation_run_not_the_final_book_union(self) -> None:
        from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
        from inci_shadow_lab.paper_broker import PaperBroker
        from inci_shadow_lab.replay import ReplayVerifier
        from inci_shadow_lab.runtime import ShadowRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prematch, adaptive, trade_value = artifacts()
            runtime = ShadowRuntime(store=JsonlStore(root), binding=binding(), prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: snapshot("0", 0).received_at + timedelta(days=1))
            runtime.start(match())
            runtime.collect_once(snapshot("0", 0), raw_payload={"n": 0}, books=books(0))
            runtime.collect_once(snapshot("15", 30), raw_payload={"n": 1}, books=books(30))
            runtime.label_horizons(books=books(60) + books(90) + books(330), as_of=snapshot("0", 335).received_at)
            with self.assertRaises(ValueError):
                runtime.label_horizons(books=books(61) + books(91) + books(331), as_of=snapshot("0", 336).received_at)
            runtime.store.close()
            self.assertEqual(ReplayVerifier(root).verify().horizon_label_count, 9)

    def test_completed_training_freezes_new_artifacts_before_unseen_evaluation(self) -> None:
        """Synthetic history trains before the untouched held-out match report."""
        from inci_shadow_lab.report import EvaluationLedger, evaluate_test_once
        from inci_shadow_lab.training import train_models
        from tests.shadow_lab.test_report import future_evidence
        from tests.shadow_lab.test_training import CONFIG, dataset

        history = dataset()
        trained = train_models(history, CONFIG)
        self.assertTrue(set(trained.partitions.train_match_ids).isdisjoint(trained.partitions.test_match_ids))
        self.assertTrue(set(trained.partitions.validation_match_ids).isdisjoint(trained.partitions.test_match_ids))
        with tempfile.TemporaryDirectory() as directory:
            ledger = EvaluationLedger(Path(directory))
            evidence = future_evidence(trained, ledger)
            report = evaluate_test_once(
                trained, evidence, ledger,
                generated_at=evidence.sealed_at + timedelta(days=1), bootstrap_iterations=20,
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
                sleep=lambda _: None, clock=lambda: start + timedelta(days=1),
            )
            manifest = runtime.start(live_match)
            self.assertEqual(dict(manifest.artifact_digests), {"adaptive": learned.adaptive.artifact_digest, "prematch": prematch.artifact_digest, "trade_value": learned.trade_value.artifact_digest})
            runtime.collect_once(live_snapshot("0", 0), raw_payload={"point": 0}, books=live_books(0))
            unseen = runtime.collect_once(live_snapshot("15", 30), raw_payload={"point": 1}, books=live_books(30))
            self.assertIsNotNone(unseen.opportunity)
            runtime.store.close()


if __name__ == "__main__":
    unittest.main()
