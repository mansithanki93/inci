from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import unittest

from inci_shadow_lab.adaptive import (
    ADAPTIVE_FEATURE_ORDER,
    POINT_FEATURE_ORDER,
    AdaptiveArtifact,
    AdaptiveError,
    AdaptiveSession,
    bootstrap_adaptive_artifact,
    build_training_rows,
)
from inci_shadow_lab.contracts import PlayerSide, ProviderObservation, Score, Terminal, TerminalStatus, Transition, TransitionKind
from inci_shadow_lab.live_tennis import LiveTennisMatch, LiveTennisScore
from inci_shadow_lab.tennis_transition import classify_transition


UTC = timezone.utc
START = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


def match() -> LiveTennisMatch:
    return LiveTennisMatch("m-1", "atp", "a", "A", "b", "B", 3, "live", "hard", START - timedelta(minutes=1))


def live(score: Score, seconds: int) -> LiveTennisScore:
    return LiveTennisScore(match(), score, START + timedelta(seconds=seconds), START + timedelta(seconds=seconds))


def _other_match(value: LiveTennisScore) -> LiveTennisScore:
    return LiveTennisScore(LiveTennisMatch("m-2", "atp", "c", "C", "d", "D", 3, "live", "hard", START - timedelta(minutes=1)), value.score, value.provider_at, value.received_at)


def observation(value: LiveTennisScore, raw_digest: str) -> ProviderObservation:
    return ProviderObservation(f"obs-{raw_digest[0]}", value.match.match_id, value.provider_at, value.received_at, value.score, raw_digest)


def score(
    *, sets_a: int = 1, sets_b: int = 1, games_a: int = 3, games_b: int = 2,
    points_a: str = "30", points_b: str = "15", server: PlayerSide = PlayerSide.A,
) -> Score:
    return Score(sets_a, sets_b, games_a, games_b, points_a, points_b, server)


def artifact(*, coefficients: tuple[Decimal, ...] | None = None) -> AdaptiveArtifact:
    return AdaptiveArtifact.create(
        cutoff=START - timedelta(days=1), source_digests=("a" * 64,),
        coefficients=tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER) if coefficients is None else coefficients,
    )


class AdaptiveSessionTests(unittest.TestCase):
    def test_artifact_is_immutable_digest_verified_and_bootstrap_has_no_edge_claim(self) -> None:
        value = artifact()
        bootstrap = bootstrap_adaptive_artifact(cutoff=START - timedelta(days=1))

        self.assertEqual(value.feature_order, ADAPTIVE_FEATURE_ORDER)
        self.assertEqual((bootstrap.training_kind, bootstrap.claim_status, bootstrap.edge_claim), ("bootstrap", "NO_EDGE_CLAIM", False))
        with self.assertRaises(AdaptiveError):
            AdaptiveSession(replace(value, artifact_digest="0" * 64), prematch_probability=Decimal("0.5"), started_at=START)

    def test_artifact_rejects_non_neutral_bootstrap_and_source_less_training(self) -> None:
        with self.assertRaises(AdaptiveError):
            AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=(), coefficients=(Decimal("1"),) + tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER[1:]), training_kind="bootstrap")
        with self.assertRaises(AdaptiveError):
            AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=(), coefficients=tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER), training_kind="trained")

    def test_prediction_is_anchored_at_prematch_and_updates_accumulators_only_after_current_prediction(self) -> None:
        coefficients = [Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER]
        coefficients[ADAPTIVE_FEATURE_ORDER.index("point_winner_a")] = Decimal("1")
        session = AdaptiveSession(artifact(coefficients=tuple(coefficients)), prematch_probability=Decimal("0.5"), started_at=START)
        previous = live(score(points_a="30", points_b="15"), 0)
        current = live(score(points_a="40", points_b="15"), 30)

        prediction = session.predict(previous, current)
        follow_up = session.predict(current, live(score(points_a="40", points_b="30"), 60))

        self.assertGreater(prediction.probability_a, Decimal("0.5"))
        self.assertEqual(prediction.feature("recent_server_residual_a"), Decimal("0"))
        self.assertNotEqual(follow_up.feature("recent_server_residual_a"), Decimal("0"))
        self.assertGreater(prediction.point_weight, Decimal("1"))

    def test_signed_features_swap_symmetrically_and_conservation_is_a_learned_interaction(self) -> None:
        coefficients = [Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER]
        conservation = ADAPTIVE_FEATURE_ORDER.index("conservation_context_x_point_outcome_a")
        coefficients[conservation] = Decimal("2")
        break_before = live(score(sets_a=1, sets_b=1, games_a=3, games_b=2, points_a="40", points_b="30", server=PlayerSide.B), 0)
        break_after = live(score(sets_a=1, sets_b=1, games_a=4, games_b=2, points_a="0", points_b="0", server=PlayerSide.A), 30)
        session = AdaptiveSession(artifact(coefficients=tuple(coefficients)), prematch_probability=Decimal("0.5"), started_at=START)
        session.predict(break_before, break_after)
        sequence = (
            (live(score(games_a=4, games_b=2, points_a="0", points_b="0", server=PlayerSide.A), 30), live(score(games_a=4, games_b=2, points_a="15", points_b="0", server=PlayerSide.A), 60)),
            (live(score(games_a=4, games_b=2, points_a="15", points_b="0", server=PlayerSide.A), 60), live(score(games_a=4, games_b=2, points_a="30", points_b="0", server=PlayerSide.A), 90)),
            (live(score(games_a=4, games_b=2, points_a="30", points_b="0", server=PlayerSide.A), 90), live(score(games_a=4, games_b=2, points_a="40", points_b="0", server=PlayerSide.A), 120)),
            (live(score(games_a=4, games_b=2, points_a="40", points_b="0", server=PlayerSide.A), 120), live(score(games_a=5, games_b=2, points_a="0", points_b="0", server=PlayerSide.B), 150)),
        )
        for before, after in sequence:
            session.predict(before, after)
        previous = live(score(games_a=5, games_b=2, points_a="0", points_b="0", server=PlayerSide.B), 150)
        current = live(score(games_a=5, games_b=2, points_a="0", points_b="15", server=PlayerSide.B), 180)

        prediction = session.predict(previous, current)
        mirrored = session.mirrored_prediction(previous, current)

        self.assertEqual(prediction.feature("conservation_context_x_point_outcome_a"), Decimal("-1"))
        self.assertEqual(prediction.probability_a + mirrored.probability_a, Decimal("1"))
        self.assertEqual((prediction.artifact_digest, mirrored.artifact_digest), (session._artifact.artifact_digest, session._artifact.artifact_digest))
        self.assertEqual(tuple(value for _, value in mirrored.features), tuple(-value for _, value in prediction.features))
        self.assertEqual(session.mirrored_prediction(previous, current), mirrored)
        negative_artifact = artifact(coefficients=tuple(-value for value in coefficients))
        self.assertEqual(negative_artifact.coefficients[conservation], Decimal("-2"))

    def test_pressure_tiebreak_break_tracking_and_freeze_refusal_are_explicit(self) -> None:
        session = AdaptiveSession(artifact(), prematch_probability=Decimal("0.6"), started_at=START)
        before_break = live(score(games_a=3, games_b=2, points_a="40", points_b="30", server=PlayerSide.B), 0)
        after_break = live(score(games_a=4, games_b=2, points_a="0", points_b="0", server=PlayerSide.A), 30)
        prediction = session.predict(before_break, after_break)
        after_state = session.predict(after_break, live(score(games_a=4, games_b=2, points_a="15", points_b="0", server=PlayerSide.A), 60))
        tiebreak_session = AdaptiveSession(artifact(), prematch_probability=Decimal("0.6"), started_at=START)
        tiebreak = tiebreak_session.predict(live(score(games_a=6, games_b=6, points_a="TB:2", points_b="TB:2"), 90), live(score(games_a=6, games_b=6, points_a="TB:3", points_b="TB:2", server=PlayerSide.B), 120))

        self.assertEqual(prediction.feature("break_advantage_a"), Decimal("0"))
        self.assertEqual(prediction.feature("break_point_a"), Decimal("1"))
        self.assertEqual(prediction.feature("game_point_a"), Decimal("1"))
        self.assertEqual(after_state.feature("break_advantage_a"), Decimal("1"))
        self.assertEqual(tiebreak.feature("tiebreak"), Decimal("1"))
        self.assertIsNone(session.require_artifact(artifact()))
        changed = AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=("a" * 64,), coefficients=(Decimal("1"),) + tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER[1:]))
        with self.assertRaises(AdaptiveError):
            session.require_artifact(changed)

    def test_probability_and_ids_are_independent_of_ambient_decimal_context(self) -> None:
        values = []
        coefficients = [Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER]
        coefficients[ADAPTIVE_FEATURE_ORDER.index("games_advantage_a")] = Decimal("0.12345678901234567890")
        point_coefficients = tuple(
            Decimal("0") if name in {"recent_server_residual_a", "recent_return_residual_a"}
            else Decimal("0.12345678901234567890")
            for name in POINT_FEATURE_ORDER
        )
        for precision in (8, 28, 50):
            with localcontext() as context:
                context.prec = precision
                value = AdaptiveArtifact.create(cutoff=START - timedelta(days=1), source_digests=("a" * 64,), coefficients=tuple(coefficients), point_coefficients=point_coefficients)
                session = AdaptiveSession(value, prematch_probability=Decimal("0.612345678901234567890123456789"), started_at=START)
                first = session.predict(live(score(), 0), live(score(points_a="40"), 30))
                item = session.predict(live(score(points_a="40"), 30), live(score(points_a="40", points_b="30"), 60))
                values.append((first, item))
        self.assertEqual(values[0], values[1])
        self.assertEqual(values[1], values[2])

    def test_rejected_replay_cross_match_and_discontinuity_leave_next_valid_prediction_unchanged(self) -> None:
        before, current = live(score(), 0), live(score(points_a="40"), 30)
        next_score = live(score(points_a="40", points_b="30"), 60)
        clean = AdaptiveSession(artifact(), prematch_probability=Decimal("0.6"), started_at=START)
        clean.predict(before, current)
        wanted = clean.predict(current, next_score)
        guarded = AdaptiveSession(artifact(), prematch_probability=Decimal("0.6"), started_at=START)
        guarded.predict(before, current)
        for rejected in ((before, current), (before, next_score), (_other_match(before), _other_match(current))):
            with self.assertRaises(AdaptiveError):
                guarded.predict(*rejected)
        self.assertEqual(guarded.predict(current, next_score), wanted)

    def test_rebase_preserves_accumulators_and_accepts_next_adjacent_transition(self) -> None:
        session = AdaptiveSession(artifact(), prematch_probability=Decimal("0.6"), started_at=START)
        before, current = live(score(), 0), live(score(points_a="40"), 30)
        session.predict(before, current)
        state = session._state()
        duplicate = live(score(points_a="40"), 60)
        session.rebase(duplicate)
        self.assertEqual(session._state(), state)
        prediction = session.predict(duplicate, live(score(points_a="40", points_b="30"), 90))
        self.assertEqual(prediction.feature("recent_server_residual_a"), state[1] + state[2])

    def test_rebase_reconstructs_break_balance_instead_of_preserving_stale_state(self) -> None:
        session = AdaptiveSession(artifact(), prematch_probability=Decimal("0.6"), started_at=START)
        before_break = live(score(games_a=3, games_b=2, points_a="40", points_b="30", server=PlayerSide.B), 0)
        after_break = live(score(games_a=4, games_b=2, points_a="0", points_b="0", server=PlayerSide.A), 30)
        session.predict(before_break, after_break)
        self.assertEqual(
            session.predict(after_break, live(score(games_a=4, games_b=2, points_a="15", points_b="0", server=PlayerSide.A), 60)).feature("break_advantage_a"),
            Decimal("1"),
        )

        tied_after_gap = live(score(games_a=5, games_b=5, points_a="0", points_b="0", server=PlayerSide.A), 90)
        session.rebase(tied_after_gap)
        after_gap = session.predict(
            tied_after_gap,
            live(score(games_a=5, games_b=5, points_a="15", points_b="0", server=PlayerSide.A), 120),
        )

        self.assertEqual(after_gap.feature("break_advantage_a"), Decimal("0"))
        self.assertEqual(after_gap.feature("conservation_context_x_point_outcome_a"), Decimal("0"))

    def test_rebase_and_first_midset_prediction_derive_negative_break_balance(self) -> None:
        previous = live(score(games_a=2, games_b=5, points_a="0", points_b="0", server=PlayerSide.A), 30)
        current = live(score(games_a=2, games_b=5, points_a="15", points_b="0", server=PlayerSide.A), 60)

        joined = AdaptiveSession(artifact(), prematch_probability=Decimal("0.5"), started_at=START)
        first = joined.predict(previous, current)
        rebased = AdaptiveSession(artifact(), prematch_probability=Decimal("0.5"), started_at=START)
        rebased.rebase(previous)
        replayed = rebased.predict(previous, current)

        self.assertEqual(first.feature("break_advantage_a"), Decimal("-1"))
        self.assertEqual(replayed.feature("break_advantage_a"), Decimal("-1"))
        self.assertEqual(first.features, replayed.features)

    def test_conservation_interaction_is_odd_point_outcome_only_inside_exact_context(self) -> None:
        cases = (
            # A leads by a break and returns: the feature follows A-oriented point outcome.
            (score(games_a=5, games_b=2, points_a="0", points_b="0", server=PlayerSide.B), PlayerSide.A, Decimal("1")),
            (score(games_a=5, games_b=2, points_a="0", points_b="0", server=PlayerSide.B), PlayerSide.B, Decimal("-1")),
            # B leads by a break and returns: the same A orientation remains odd under a swap.
            (score(games_a=2, games_b=5, points_a="0", points_b="0", server=PlayerSide.A), PlayerSide.A, Decimal("1")),
            (score(games_a=2, games_b=5, points_a="0", points_b="0", server=PlayerSide.A), PlayerSide.B, Decimal("-1")),
        )
        for index, (before_score, winner, expected) in enumerate(cases):
            before = live(before_score, 10 * index)
            if winner is PlayerSide.A:
                after_score = replace(before_score, points_a="15")
            else:
                after_score = replace(before_score, points_b="15")
            after = live(after_score, 10 * index + 5)
            session = AdaptiveSession(artifact(), prematch_probability=Decimal("0.5"), started_at=START)
            session.rebase(before)

            prediction = session.predict(before, after)

            self.assertEqual(prediction.feature("conservation_context_x_point_outcome_a"), expected)

        outside = (
            score(sets_a=0, sets_b=0, games_a=5, games_b=2, points_a="0", points_b="0", server=PlayerSide.B),
            score(games_a=4, games_b=2, points_a="40", points_b="30", server=PlayerSide.B),
            score(games_a=5, games_b=2, points_a="0", points_b="0", server=PlayerSide.A),
            score(games_a=5, games_b=4, points_a="0", points_b="0", server=PlayerSide.B),
        )
        for index, before_score in enumerate(outside, start=10):
            before = live(before_score, index * 10)
            after_score = (
                replace(before_score, games_a=5, points_a="0", points_b="0", server=PlayerSide.A)
                if before_score.points_a == "40"
                else replace(before_score, points_a="15")
            )
            after = live(after_score, index * 10 + 5)
            session = AdaptiveSession(artifact(), prematch_probability=Decimal("0.5"), started_at=START)
            session.rebase(before)
            self.assertEqual(
                session.predict(before, after).feature("conservation_context_x_point_outcome_a"),
                Decimal("0"),
            )

    def test_leverage_and_point_surprise_are_prepoint_and_not_match_win_baseline(self) -> None:
        neutral = AdaptiveSession(artifact(), prematch_probability=Decimal("0.2"), started_at=START).predict(live(score(points_a="15", points_b="15"), 0), live(score(points_a="30", points_b="15"), 30))
        pressure = AdaptiveSession(artifact(), prematch_probability=Decimal("0.9"), started_at=START).predict(live(score(points_a="40", points_b="30", server=PlayerSide.B), 0), live(score(games_a=4, games_b=2, points_a="0", points_b="0", server=PlayerSide.A), 30))
        self.assertLess(neutral.point_weight, pressure.point_weight)
        self.assertEqual(neutral.point_probability_a, pressure.point_probability_a)


class AdaptiveTrainingTests(unittest.TestCase):
    def test_training_row_requires_exact_conservation_context_outcome_interaction(self) -> None:
        from inci_shadow_lab.adaptive import AdaptiveTrainingRow

        features = [Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER]
        for name, value in (
            ("point_winner_a", Decimal("1")),
            ("server_a", Decimal("-1")),
            ("games_advantage_a", Decimal("2")),
            ("break_advantage_a", Decimal("1")),
            ("deciding_set", Decimal("1")),
            ("surprise_a", Decimal("0.5")),
            ("conservation_context_x_point_outcome_a", Decimal("1")),
        ):
            features[ADAPTIVE_FEATURE_ORDER.index(name)] = value
        values = dict(
            match_id="m-1",
            artifact_digest="a" * 64,
            prematch_probability=Decimal("0.5"),
            transition_id="transition-conservation",
            features=tuple(features),
            label=1,
            point_winner=PlayerSide.A,
            point_weight=Decimal("1"),
            point_probability_a=Decimal("0.5"),
        )

        AdaptiveTrainingRow(**values)
        features[ADAPTIVE_FEATURE_ORDER.index("conservation_context_x_point_outcome_a")] = Decimal("0")
        with self.assertRaises(AdaptiveError):
            AdaptiveTrainingRow(**{**values, "features": tuple(features)})

    def test_training_row_rejects_zero_weight_and_wrong_feature_width(self) -> None:
        valid = dict(
            match_id="m-1", artifact_digest="a" * 64, prematch_probability=Decimal("0.5"),
            transition_id="transition-direct", features=tuple(Decimal("0") for _ in ADAPTIVE_FEATURE_ORDER),
            label=1, point_winner=PlayerSide.A, point_weight=Decimal("1"), point_probability_a=Decimal("0.5"),
        )
        from inci_shadow_lab.adaptive import AdaptiveTrainingRow
        for values in ({**valid, "point_weight": Decimal("0")}, {**valid, "features": valid["features"][:-1]}):
            with self.subTest(values=values), self.assertRaises(AdaptiveError):
                AdaptiveTrainingRow(**values)

    def test_training_rows_accept_only_completed_adjacent_ordered_single_artifact_evidence(self) -> None:
        previous = live(score(points_a="30", points_b="15"), 0)
        current = live(score(points_a="40", points_b="15"), 30)
        transition = Transition("transition-1", "m-1", "b" * 64, "c" * 64, START + timedelta(seconds=30), TransitionKind.ADJACENT_A)
        before_observation, current_observation = observation(previous, "b" * 64), observation(current, "c" * 64)
        terminal = Terminal("terminal-1", "m-1", START + timedelta(hours=1), TerminalStatus.COMPLETED, PlayerSide.A)
        rows = build_training_rows(
            artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START,
            evidence=((previous, current, before_observation, current_observation, transition),), terminal=terminal,
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].label, rows[0].point_winner), (1, PlayerSide.A))
        self.assertEqual(rows[0].prematch_probability, Decimal("0.5"))
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, observation(previous, "d" * 64), current_observation, transition),), terminal=terminal)
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, replace(before_observation, observed_at=START - timedelta(seconds=1)), current_observation, transition),), terminal=terminal)

    def test_training_row_persists_exact_frozen_prematch_probability_and_rejects_invalid_values(self) -> None:
        previous, current = live(score(points_a="30", points_b="15"), 0), live(score(points_a="40", points_b="15"), 30)
        transition = Transition("transition-exact", "m-1", "b" * 64, "c" * 64, START + timedelta(seconds=30), TransitionKind.ADJACENT_A)
        terminal = Terminal("terminal-exact", "m-1", START + timedelta(hours=1), TerminalStatus.COMPLETED, PlayerSide.A)
        evidence = ((previous, current, observation(previous, "b" * 64), observation(current, "c" * 64), transition),)
        expected = Decimal("0.612345678901234567890123456789")
        values = []
        for precision in (8, 28, 50):
            with localcontext() as context:
                context.prec = precision
                values.append(build_training_rows(artifact=artifact(), prematch_probability=expected, started_at=START, evidence=evidence, terminal=terminal)[0].prematch_probability)
        self.assertEqual(values, [expected, expected, expected])
        for invalid in (Decimal("0"), Decimal("1"), Decimal("NaN")):
            with self.subTest(invalid=invalid), self.assertRaises(AdaptiveError):
                build_training_rows(artifact=artifact(), prematch_probability=invalid, started_at=START, evidence=evidence, terminal=terminal)
        bad = Transition("gap", "m-1", "b" * 64, "c" * 64, START + timedelta(seconds=30), TransitionKind.GAP)
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, bad),), terminal=terminal)
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, transition),), terminal=replace(terminal, status=TerminalStatus.HALTED))
        wrong_kind = replace(transition, kind=TransitionKind.ADJACENT_B)
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, wrong_kind),), terminal=terminal)
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, transition),), terminal=replace(terminal, ended_at=START + timedelta(seconds=20)))
        with self.assertRaises(AdaptiveError):
            build_training_rows(artifact=artifact(), prematch_probability=Decimal("0.5"), started_at=START, evidence=((previous, current, transition), (previous, current, transition)), terminal=terminal)


if __name__ == "__main__":
    unittest.main()
