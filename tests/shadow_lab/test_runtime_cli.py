from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from io import StringIO
import tempfile
import unittest

from inci_shadow_lab.adaptive import bootstrap_adaptive_artifact
from inci_shadow_lab.contracts import Binding, BookLevel, PlayerSide, Score
from inci_shadow_lab.kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
from inci_shadow_lab.live_tennis import LiveTennisMatch, LiveTennisScore
from inci_shadow_lab.paper_broker import PaperBroker
from inci_shadow_lab.prematch import bootstrap_artifact
from inci_shadow_lab.store import JsonlStore
from inci_shadow_lab.training import bootstrap_trade_value_artifact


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
    def make_runtime(self, root: Path, *, store=None):
        from inci_shadow_lab.runtime import ShadowRuntime
        prematch, adaptive, trade_value = artifacts()
        runtime = ShadowRuntime(
            store=JsonlStore(root) if store is None else store, binding=binding(), prematch_artifact=prematch,
            adaptive_artifact=adaptive, trade_value_artifact=trade_value,
            broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)),
            horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
            settlement_labeler=SettlementLabeler(), sleep=lambda _: None, clock=lambda: START - timedelta(minutes=1),
        )
        self.addCleanup(runtime.store.close)
        return runtime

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
            changed = AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=("f" * 64,), coefficients=tuple(Decimal("1") for _ in artifacts()[1].coefficients))
            with self.assertRaises(ValueError):
                restarted.require_artifacts(artifacts()[0], changed, artifacts()[2])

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
            self.assertEqual(len(restarted.label_horizons(books=books(60) + books(90) + books(330))), 9)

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
                runtime.label_horizons(books=books(60) + books(90) + books(330))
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
            labels = runtime.label_horizons(books=books(60) + books(90) + books(330))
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
            self.assertEqual(tuple(label.status.value for label in labels), ("unresolved", "unresolved", "available"))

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
        from dataclasses import replace
        from inci_shadow_lab.adaptive import AdaptiveArtifact, AdaptiveError
        from inci_shadow_lab.runtime import RuntimeError, ShadowRuntime
        with tempfile.TemporaryDirectory() as directory:
            prematch, adaptive, trade_value = artifacts()
            with self.assertRaises(AdaptiveError):
                AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=(), coefficients=tuple(Decimal("1") for _ in adaptive.coefficients), training_kind="bootstrap")
            with self.assertRaises(RuntimeError):
                ShadowRuntime(store=JsonlStore(Path(directory)), binding=binding(), prematch_artifact=replace(prematch, artifact_digest="0" * 64), adaptive_artifact=adaptive, trade_value_artifact=trade_value, broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)), horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)), settlement_labeler=SettlementLabeler(), sleep=lambda _: None)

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


class CliTests(unittest.TestCase):
    def test_every_command_is_paper_only_and_bootstrap_is_explicit(self) -> None:
        from inci_shadow_lab.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(main(["init-store", "--store", str(root)]), 0)
            for command in ("validate-binding", "collect", "label-horizons", "reconcile-settlement", "train-prematch", "train-adaptive", "train-trade-value", "evaluate", "report"):
                with self.subTest(command=command):
                    self.assertEqual(main([command, "--store", str(root), "--dry-run"]), 0)

    def test_non_dry_commands_require_and_execute_injected_effect_handlers(self) -> None:
        from inci_shadow_lab.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main(["init-store", "--store", str(root)])
            seen: list[tuple[str, Path]] = []
            handlers = {
                command: (lambda command: lambda store: seen.append((command, store)))(command)
                for command in ("validate-binding", "collect", "label-horizons", "reconcile-settlement", "train-prematch", "train-adaptive", "train-trade-value", "evaluate")
            }
            for command in handlers:
                self.assertEqual(main([command, "--store", str(root)], handlers=handlers, stdout=StringIO()), 0)
            self.assertEqual(tuple(command for command, _ in seen), tuple(handlers))


if __name__ == "__main__":
    unittest.main()
