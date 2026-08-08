from __future__ import annotations

from datetime import timedelta
from decimal import Context, Decimal, localcontext
import unittest

from fees import fee_usd
from inci_shadow_lab.adaptive import ADAPTIVE_FEATURE_ORDER, AdaptivePrediction
from inci_shadow_lab.canonical import digest
from inci_shadow_lab.contracts import ActionKind, PlayerSide, Transition, TransitionKind
from inci_shadow_lab.paper_broker import PaperBroker, PaperDecision, PaperOpportunity
from inci_shadow_lab.trade_features import build_trade_predictors, predict_trade_horizons
from inci_shadow_lab.training import TRADE_FEATURE_ORDER
from tests.shadow_lab.test_runtime_cli import START, binding, priced_books


class TradeFeatureTests(unittest.TestCase):
    def test_predictor_identity_is_independent_of_ambient_decimal_precision(self) -> None:
        decision_books = priced_books(
            31, ask_a="0.54", ask_b="0.56", prefix="decision",
        )
        transition = Transition(
            "transition-1", "match-1", "b" * 64, "c" * 64,
            START + timedelta(seconds=30), TransitionKind.ADJACENT_A,
        )
        paper_decision = PaperBroker(
            latency=timedelta(0), max_staleness=timedelta(seconds=5),
        ).decide(
            match_id="match-1",
            transition_digest=digest("derived_transition", transition),
            decided_at=START + timedelta(seconds=31), binding=binding(),
            requested_quantity=Decimal("1"),
        )
        adaptive = AdaptivePrediction(
            "p" * 64, "a" * 64,
            Decimal("0.123456789012345678901234567890123456789"),
            Decimal("0"), Decimal("1"), Decimal("0.5"), "match-1",
            Decimal("0.5"), PlayerSide.A,
            tuple((name, Decimal("0")) for name in ADAPTIVE_FEATURE_ORDER),
        )
        pins = (
            ("adaptive", "a" * 64), ("prematch", "b" * 64),
            ("trade_value", "c" * 64),
        )

        outputs = []
        for precision in (8, 50):
            with localcontext(Context(prec=precision)):
                outputs.append(build_trade_predictors(
                    binding=binding(), transition=transition,
                    adaptive_prediction=adaptive, decision=paper_decision,
                    decision_books=decision_books, prior_decision_books=(),
                    artifact_digests=pins, latency=timedelta(0),
                ))

        self.assertEqual(outputs[0], outputs[1])

    def test_decision_features_are_side_oriented_and_use_no_execution_values(self) -> None:
        decision = priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision")
        prior = priced_books(1, ask_a="0.50", ask_b="0.50", prefix="prior")
        execution = priced_books(33, ask_a="0.90", ask_b="0.10", prefix="execution")
        transition = Transition(
            "transition-1", "match-1", "b" * 64, "c" * 64,
            START + timedelta(seconds=30), TransitionKind.ADJACENT_A,
        )
        broker = PaperBroker(
            latency=timedelta(seconds=2), max_staleness=timedelta(seconds=5),
        )
        decision_evidence = broker.decide(
            match_id="match-1", transition_digest=digest("derived_transition", transition),
            decided_at=START + timedelta(seconds=31), binding=binding(),
            requested_quantity=Decimal("1"),
        )
        # Execution is intentionally available in this test process, but the
        # feature API cannot receive it or any Fill-bearing opportunity.
        self.assertIsInstance(broker.execute(decision=decision_evidence, binding=binding(), books=execution), PaperOpportunity)
        adaptive_features = tuple(
            (name, Decimal("1") if name == "conservation_context_x_point_outcome_a" else Decimal("0"))
            for name in ADAPTIVE_FEATURE_ORDER
        )
        adaptive = AdaptivePrediction(
            prediction_id="p" * 64, artifact_digest="a" * 64,
            probability_a=Decimal("0.60"), delta=Decimal("0.10"), point_weight=Decimal("1"),
            point_probability_a=Decimal("0.55"), match_id="match-1",
            prematch_probability=Decimal("0.50"), point_winner=PlayerSide.A,
            features=adaptive_features,
        )
        pins = (("adaptive", "a" * 64), ("prematch", "b" * 64), ("trade_value", "c" * 64))

        predictors = build_trade_predictors(
            binding=binding(), transition=transition, adaptive_prediction=adaptive,
            decision=decision_evidence, decision_books=decision, prior_decision_books=prior,
            artifact_digests=pins, latency=timedelta(seconds=2),
        )

        by_kind = {item.action_kind: item for item in predictors}
        a = dict(zip(TRADE_FEATURE_ORDER, by_kind[ActionKind.BUY_A].features, strict=True))
        b = dict(zip(TRADE_FEATURE_ORDER, by_kind[ActionKind.BUY_B].features, strict=True))
        wait = dict(zip(TRADE_FEATURE_ORDER, by_kind[ActionKind.WAIT].features, strict=True))
        self.assertEqual(a["ask_price"], Decimal("0.54"))
        self.assertEqual(b["ask_price"], Decimal("0.56"))
        self.assertNotIn(Decimal("0.90"), a.values())
        self.assertNotIn(Decimal("0.10"), b.values())
        self.assertEqual((a["fair_value_edge"], b["fair_value_edge"]), (Decimal("0.06"), Decimal("-0.16")))
        self.assertEqual((a["recent_book_move"], b["recent_book_move"]), (Decimal("0.02"), Decimal("0.03")))
        self.assertEqual((a["transition_age_seconds"], a["capture_staleness_seconds"]), (Decimal("1.0"), Decimal("0.0")))
        self.assertEqual(a["fee"], fee_usd(Decimal("54"), Decimal("1"), side="BUY"))
        self.assertEqual(
            (a["conservation_context_x_point_outcome_for_action"], b["conservation_context_x_point_outcome_for_action"], wait["conservation_context_x_point_outcome_for_action"]),
            (Decimal("1"), Decimal("-1"), Decimal("0")),
        )

    def test_prior_decision_books_must_strictly_precede_current_decision_books(self) -> None:
        decision_books = priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision")
        future_prior = priced_books(32, ask_a="0.50", ask_b="0.50", prefix="future-prior")
        transition = Transition("transition-1", "match-1", "b" * 64, "c" * 64, START + timedelta(seconds=30), TransitionKind.ADJACENT_A)
        paper_decision = PaperBroker(
            latency=timedelta(seconds=2), max_staleness=timedelta(seconds=5),
        ).decide(
            match_id="match-1", transition_digest=digest("derived_transition", transition),
            decided_at=START + timedelta(seconds=31), binding=binding(),
            requested_quantity=Decimal("1"),
        )
        adaptive = AdaptivePrediction(
            "p" * 64, "a" * 64, Decimal("0.5"), Decimal("0"), Decimal("1"),
            Decimal("0.5"), "match-1", Decimal("0.5"), PlayerSide.A,
            tuple((name, Decimal("0")) for name in ADAPTIVE_FEATURE_ORDER),
        )
        with self.assertRaisesRegex(ValueError, "prior_decision_book_not_prior"):
            build_trade_predictors(
                binding=binding(),
                transition=transition,
                adaptive_prediction=adaptive, decision=paper_decision,
                decision_books=decision_books, prior_decision_books=future_prior,
                artifact_digests=(("adaptive", "a" * 64), ("prematch", "b" * 64), ("trade_value", "c" * 64)),
                latency=timedelta(seconds=2),
            )

    def test_bootstrap_predictions_include_all_actions_and_horizons_with_wait_zero(self) -> None:
        from inci_shadow_lab.training import bootstrap_trade_value_artifact
        decision = priced_books(31, ask_a="0.54", ask_b="0.56", prefix="decision")
        transition = Transition("transition-1", "match-1", "b" * 64, "c" * 64, START + timedelta(seconds=30), TransitionKind.ADJACENT_A)
        decision_evidence = PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)).decide(
            match_id="match-1", transition_digest=digest("derived_transition", transition),
            decided_at=START + timedelta(seconds=31), binding=binding(),
            requested_quantity=Decimal("1"),
        )
        adaptive = AdaptivePrediction(
            "p" * 64, "a" * 64, Decimal("0.5"), Decimal("0"), Decimal("1"),
            Decimal("0.5"), "match-1", Decimal("0.5"), PlayerSide.A,
            tuple((name, Decimal("0")) for name in ADAPTIVE_FEATURE_ORDER),
        )
        artifact = bootstrap_trade_value_artifact(cutoff=START - timedelta(days=1))
        predictors = build_trade_predictors(
            binding=binding(),
            transition=transition,
            adaptive_prediction=adaptive, decision=decision_evidence, decision_books=decision,
            prior_decision_books=(), artifact_digests=(("adaptive", "a" * 64), ("prematch", "b" * 64), ("trade_value", artifact.artifact_digest)),
            latency=timedelta(0),
        )
        evidence = predict_trade_horizons(artifact, predictors)
        self.assertEqual(len(evidence), 9)
        wait = tuple(item for item in evidence if item.action_kind is ActionKind.WAIT)
        self.assertEqual(tuple(item.horizon_seconds for item in wait), (30, 60, 300))
        self.assertTrue(all(item.prediction.expected_net_pnl == 0 for item in wait))
        self.assertTrue(all(item.prediction.probability_profit == 0 for item in wait))


if __name__ == "__main__":
    unittest.main()
