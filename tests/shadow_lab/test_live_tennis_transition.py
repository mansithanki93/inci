from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import unittest

from inci_shadow_lab.contracts import PlayerSide, Score, TransitionKind
from inci_shadow_lab.live_tennis import (
    LiveTennisMatch,
    LiveTennisScore,
    EnrollmentMatch,
    normalize_enrollment_match,
    normalize_match,
    normalize_score,
)
from inci_shadow_lab.tennis_transition import classify_transition, legal_successors


UTC = timezone.utc
RECEIVED = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


def match_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "match-123",
        "tour": "atp",
        "surface": "hard",
        "scheduled_time": "2026-08-07T11:00:00Z",
        "status": "live",
        "is_doubles": False,
        "format": "BO3",
        "players": {
            "p1": {"id": "player-a", "name": "Player A"},
            "p2": {"id": "player-b", "name": "Player B"},
        },
        "round": "Quarterfinal",
        "round_code": "QF",
    }
    payload.update(overrides)
    return payload


def score_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "timestamp": "2026-08-07T11:59:59Z",
        "sets": [0, 0],
        "games": [[2], [1]],
        "points": ["30", "15"],
        "server": 1,
        "is_tiebreak": False,
    }
    payload.update(overrides)
    return payload


def snapshot(
    score: Score,
    *,
    provider_seconds: int = 0,
    received_seconds: int = 0,
    match: object | None = None,
) -> LiveTennisScore:
    metadata = normalize_match(match_payload()) if match is None else match
    assert metadata is not None
    return LiveTennisScore(
        match=metadata,
        score=score,
        provider_at=RECEIVED + timedelta(seconds=provider_seconds),
        received_at=RECEIVED + timedelta(seconds=received_seconds),
    )


def tennis_score(
    sets_a: int = 0,
    sets_b: int = 0,
    games_a: int = 0,
    games_b: int = 0,
    points_a: str = "0",
    points_b: str = "0",
    server: PlayerSide = PlayerSide.A,
) -> Score:
    return Score(sets_a, sets_b, games_a, games_b, points_a, points_b, server)


class LiveTennisNormalizationTests(unittest.TestCase):
    def test_enrollment_normalization_allows_upcoming_without_relaxing_runtime_match_normalization(self) -> None:
        """Letting an unstarted match into runtime score processing would fabricate live evidence."""
        upcoming = match_payload(status="upcoming")
        enrolled = normalize_enrollment_match(upcoming)
        self.assertIsNotNone(enrolled)
        assert enrolled is not None
        self.assertIsInstance(enrolled, EnrollmentMatch)
        self.assertEqual((enrolled.status, enrolled.main_draw, enrolled.singles, enrolled.best_of), ("upcoming", True, True, 3))
        self.assertEqual(enrolled.match.scheduled_at, datetime(2026, 8, 7, 11, 0, tzinfo=UTC))
        self.assertIsNone(normalize_match(upcoming))
        live_enrollment = normalize_enrollment_match(match_payload(status="live"))
        self.assertIsNotNone(live_enrollment)
        assert live_enrollment is not None
        self.assertEqual(live_enrollment.status, "live")
        for invalid in (
            match_payload(tour="itf", status="upcoming"),
            match_payload(is_doubles=True, status="upcoming"),
            match_payload(format="BO5", status="upcoming"),
            match_payload(round="Qualifying", status="upcoming"),
            match_payload(surface="carpet", status="upcoming"),
            match_payload(scheduled_time=None, status="upcoming"),
        ):
            with self.subTest(payload=invalid):
                self.assertIsNone(normalize_enrollment_match(invalid))

    def test_enrollment_proof_has_no_public_generic_match_wrapper_or_constructor(self) -> None:
        """A caller must not self-assert main-draw/singles eligibility around a generic match."""
        generic = LiveTennisMatch(
            "match-123", "atp", "player-a", "Player A", "player-b", "Player B",
            3, "upcoming", "hard", RECEIVED + timedelta(hours=1),
        )
        self.assertFalse(hasattr(EnrollmentMatch, "create"))
        with self.assertRaises(TypeError):
            EnrollmentMatch(  # type: ignore[call-arg]
                generic, "a" * 64, True, True, 3, "upcoming", "b" * 64,
            )

    def test_match_normalization_accepts_only_atp_wta_singles_explicit_bo3(self) -> None:
        """Relaxing enrolment would admit unsupported tennis into the research set."""
        cases = (
            ("atp", match_payload(tour="atp"), True),
            ("wta", match_payload(tour="wta"), True),
            ("doubles", match_payload(is_doubles=True), False),
            ("itf", match_payload(tour="itf"), False),
            ("challenger", match_payload(tour="challenger"), False),
            ("missing surface", match_payload(surface=None), False),
            ("unsupported surface", match_payload(surface="carpet"), False),
            ("bo5", match_payload(format="BO5"), False),
            ("unknown format", match_payload(format="best of three"), False),
            ("missing player id", match_payload(players={"p1": {"name": "A"}, "p2": {"id": "b", "name": "B"}}), False),
            ("qualifying", match_payload(round="Qualifying"), False),
            ("qualifying round code", match_payload(round="First round", round_code="Q"), False),
            ("qualifying stage code", match_payload(round="First round", round_code="Q2"), False),
            ("qualifying word code", match_payload(round="First round", round_code="QUALIFYING"), False),
            ("not live or completed", match_payload(status="upcoming"), False),
        )
        for name, payload, accepted in cases:
            with self.subTest(name=name):
                normalized = normalize_match(payload)
                self.assertEqual(normalized is not None, accepted)
                if normalized is not None:
                    self.assertEqual(normalized.match_id, "match-123")
                    self.assertEqual(normalized.player_a_id, "player-a")
                    self.assertEqual(normalized.player_b_id, "player-b")
                    self.assertEqual(normalized.best_of, 3)
                    self.assertEqual(normalized.surface, "hard")

    def test_score_normalization_preserves_clocks_and_rejects_bad_schema(self) -> None:
        """A permissive score parser could turn corrupt provider data into decisions."""
        match = normalize_match(match_payload())
        assert match is not None
        accepted = normalize_score(match, score_payload(), received_at=RECEIVED)
        assert accepted is not None
        self.assertEqual(accepted.score, tennis_score(games_a=2, games_b=1, points_a="30", points_b="15"))
        self.assertEqual(accepted.provider_at, RECEIVED - timedelta(seconds=1))
        self.assertEqual(accepted.received_at, RECEIVED)
        tiebreak = normalize_score(
            match,
            score_payload(games=[[6], [6]], points=["6", "5"], server=1, is_tiebreak=True),
            received_at=RECEIVED,
        )
        assert tiebreak is not None
        self.assertEqual(tiebreak.score, tennis_score(games_a=6, games_b=6, points_a="TB:6", points_b="TB:5"))
        bad_cases = (
            ("bad server", score_payload(server=3)),
            ("null server", score_payload(server=None)),
            ("null point", score_payload(points=[None, "15"])),
            ("missing provider clock", score_payload(timestamp=None)),
            ("missing tiebreak flag", {key: value for key, value in score_payload().items() if key != "is_tiebreak"}),
            ("null tiebreak flag", score_payload(is_tiebreak=None)),
            ("integer tiebreak flag", score_payload(is_tiebreak=0)),
            ("unflagged tiebreak", score_payload(games=[[6], [6]], points=["6", "5"], is_tiebreak=False)),
            ("flagged regular game", score_payload(games=[[5], [5]], points=["6", "5"], is_tiebreak=True)),
            ("tiebreak uses regular points", score_payload(games=[[6], [6]], points=["AD", "40"], is_tiebreak=True)),
            ("tiebreak uses non-schema integers", score_payload(games=[[6], [6]], points=[6, 5], is_tiebreak=True)),
            ("nonfinite games", score_payload(games=[[math.nan], [1]])),
            ("fractional games", score_payload(games=[[2.5], [1]])),
            ("bad points", score_payload(points=["50", "15"])),
            ("impossible advantage", score_payload(points=["AD", "0"])),
            ("completed game not rolled", score_payload(games=[[6], [0]], points=["0", "0"])),
            ("terminal match carries game", score_payload(sets=[2, 0], games=[[1], [0]], points=["0", "0"])),
            ("completed tiebreak not rolled", score_payload(games=[[6], [6]], points=["7", "5"], is_tiebreak=True)),
            ("malformed games", score_payload(games=[2, 1])),
        )
        for name, payload in bad_cases:
            with self.subTest(name=name):
                self.assertIsNone(normalize_score(match, payload, received_at=RECEIVED))

    def test_qualifying_policy_can_reject_an_otherwise_eligible_match(self) -> None:
        """Ignoring an operator qualifying policy could enroll an excluded competition."""
        self.assertIsNone(normalize_match(match_payload(), qualifying_policy=lambda _: False))

    def test_direct_match_requires_supported_enrollment_and_surface_is_transition_identity(self) -> None:
        with self.assertRaises(ValueError):
            LiveTennisMatch("m", "atp", "a", "A", "b", "B", 3, "live", "carpet", RECEIVED)
        original = snapshot(tennis_score())
        amended = LiveTennisScore(
            LiveTennisMatch("match-123", "atp", "player-a", "Player A", "player-b", "Player B", 3, "live", "clay", original.match.scheduled_at),
            original.score, original.provider_at + timedelta(seconds=1), original.received_at + timedelta(seconds=1),
        )
        self.assertEqual(classify_transition(original, amended).kind, TransitionKind.INVALID)


class TennisTransitionTests(unittest.TestCase):
    def test_legal_successors_cover_regular_points_games_sets_and_deuce(self) -> None:
        """Dropping a legal one-point branch would mislabel an observable point winner."""
        cases = (
            ("love", tennis_score(), tennis_score(points_a="15"), TransitionKind.ADJACENT_A),
            ("fifteen", tennis_score(points_a="15"), tennis_score(points_a="15", points_b="15"), TransitionKind.ADJACENT_B),
            ("thirty", tennis_score(points_a="30", points_b="15"), tennis_score(points_a="40", points_b="15"), TransitionKind.ADJACENT_A),
            ("forty closes game", tennis_score(points_a="40"), tennis_score(games_a=1, server=PlayerSide.B), TransitionKind.ADJACENT_A),
            ("advantage", tennis_score(points_a="40", points_b="40"), tennis_score(points_a="AD", points_b="40"), TransitionKind.ADJACENT_A),
            ("advantage lost", tennis_score(points_a="AD", points_b="40"), tennis_score(points_a="40", points_b="40"), TransitionKind.ADJACENT_B),
            ("set closes", tennis_score(games_a=5, points_a="40"), tennis_score(sets_a=1, server=PlayerSide.B), TransitionKind.ADJACENT_A),
            (
                "game enters tiebreak",
                tennis_score(games_a=6, games_b=5, points_b="40", server=PlayerSide.B),
                tennis_score(games_a=6, games_b=6, points_a="TB:0", points_b="TB:0", server=PlayerSide.A),
                TransitionKind.ADJACENT_B,
            ),
        )
        for name, previous_score, current_score, expected in cases:
            with self.subTest(name=name):
                result = classify_transition(snapshot(previous_score), snapshot(current_score, provider_seconds=1, received_seconds=1))
                self.assertEqual(result.kind, expected)
                self.assertEqual(result.point_winner, PlayerSide.A if expected is TransitionKind.ADJACENT_A else PlayerSide.B)
        deuce = tennis_score(points_a="40", points_b="40")
        successors = legal_successors(deuce)
        self.assertEqual({item.score for item in successors}, {tennis_score(points_a="AD", points_b="40"), tennis_score(points_a="40", points_b="AD")})

    def test_snapshot_pairs_never_invent_hidden_or_skipped_points(self) -> None:
        """Treating polls as a point feed would fabricate training labels."""
        cases = (
            ("duplicate", tennis_score(points_a="15"), tennis_score(points_a="15"), TransitionKind.DUPLICATE),
            ("hidden deuce loop", tennis_score(points_a="40", points_b="40"), tennis_score(points_a="40", points_b="40"), TransitionKind.DUPLICATE),
            ("skipped points", tennis_score(), tennis_score(points_a="30"), TransitionKind.GAP),
            ("multi-point gap", tennis_score(points_a="15"), tennis_score(points_a="40", points_b="30"), TransitionKind.GAP),
            ("unflagged tiebreak state", tennis_score(games_a=6, games_b=6), tennis_score(sets_a=1, server=PlayerSide.B), TransitionKind.INVALID),
            ("correction", tennis_score(points_a="30"), tennis_score(points_a="15"), TransitionKind.CORRECTION),
            ("multi-step correction", tennis_score(points_a="40", points_b="30"), tennis_score(points_a="15"), TransitionKind.CORRECTION),
        )
        for name, previous_score, current_score, expected in cases:
            with self.subTest(name=name):
                result = classify_transition(snapshot(previous_score), snapshot(current_score, provider_seconds=1, received_seconds=1))
                self.assertEqual(result.kind, expected)
                self.assertIsNone(result.point_winner)

    def test_numeric_tiebreak_points_have_single_step_successors_and_rotation(self) -> None:
        """Collapsing a tiebreak into a set result would invent unobserved points."""
        opening = tennis_score(games_a=6, games_b=6, points_a="TB:0", points_b="TB:0")
        first_point = tennis_score(games_a=6, games_b=6, points_a="TB:1", points_b="TB:0", server=PlayerSide.B)
        self.assertEqual(
            classify_transition(snapshot(opening), snapshot(first_point, provider_seconds=1, received_seconds=1)).kind,
            TransitionKind.ADJACENT_A,
        )
        second_point = tennis_score(games_a=6, games_b=6, points_a="TB:1", points_b="TB:1", server=PlayerSide.B)
        self.assertEqual(
            classify_transition(snapshot(first_point), snapshot(second_point, provider_seconds=1, received_seconds=1)).kind,
            TransitionKind.ADJACENT_B,
        )
        close = tennis_score(games_a=6, games_b=6, points_a="TB:6", points_b="TB:5")
        next_set = tennis_score(sets_a=1, server=PlayerSide.B)
        result = classify_transition(snapshot(close), snapshot(next_set, provider_seconds=1, received_seconds=1))
        self.assertEqual(result.kind, TransitionKind.ADJACENT_A)
        self.assertEqual(result.point_winner, PlayerSide.A)

    def test_only_legal_regular_point_pairs_can_have_successors(self) -> None:
        """Syntactically valid but impossible advantage pairs must never be actionable."""
        legal_pairs = (
            ("0", "0"), ("0", "15"), ("0", "30"), ("0", "40"),
            ("15", "0"), ("15", "15"), ("15", "30"), ("15", "40"),
            ("30", "0"), ("30", "15"), ("30", "30"), ("30", "40"),
            ("40", "0"), ("40", "15"), ("40", "30"), ("40", "40"),
            ("AD", "40"), ("40", "AD"),
        )
        for points_a, points_b in legal_pairs:
            with self.subTest(points=(points_a, points_b)):
                self.assertEqual(len(legal_successors(tennis_score(points_a=points_a, points_b=points_b))), 2)
        invalid_pairs = (
            ("AD", "0"), ("AD", "15"), ("AD", "30"), ("AD", "AD"),
            ("0", "AD"), ("15", "AD"), ("30", "AD"),
        )
        for points_a, points_b in invalid_pairs:
            with self.subTest(points=(points_a, points_b)):
                impossible = tennis_score(points_a=points_a, points_b=points_b)
                self.assertEqual(legal_successors(impossible), ())
                result = classify_transition(
                    snapshot(impossible),
                    snapshot(tennis_score(), provider_seconds=1, received_seconds=1),
                )
                self.assertEqual(result.kind, TransitionKind.INVALID)

    def test_terminal_game_set_and_tiebreak_states_are_validated_before_classification(self) -> None:
        """A torn terminal snapshot cannot become the source of an adjacent point label."""
        impossible_states = (
            tennis_score(games_a=6, games_b=0),
            tennis_score(games_a=6, games_b=4),
            tennis_score(games_a=6, games_b=6),
            tennis_score(sets_a=2, games_a=1),
            tennis_score(sets_a=2, points_a="15"),
            tennis_score(games_a=5, games_b=5, points_a="TB:1", points_b="TB:0"),
            tennis_score(games_a=6, games_b=6, points_a="TB:7", points_b="TB:5"),
        )
        for impossible in impossible_states:
            with self.subTest(score=impossible):
                self.assertEqual(legal_successors(impossible), ())
                self.assertEqual(
                    classify_transition(
                        snapshot(impossible),
                        snapshot(tennis_score(), provider_seconds=1, received_seconds=1),
                    ).kind,
                    TransitionKind.INVALID,
                )
        terminal = tennis_score(sets_a=2)
        self.assertEqual(legal_successors(terminal), ())
        self.assertEqual(
            classify_transition(snapshot(terminal), snapshot(terminal, provider_seconds=1, received_seconds=1)).kind,
            TransitionKind.DUPLICATE,
        )

    def test_clock_regression_identity_change_and_impossible_score_are_non_actionable(self) -> None:
        """Ignoring source discontinuity could join score evidence from different realities."""
        previous = snapshot(tennis_score())
        advanced = snapshot(tennis_score(points_a="15"), provider_seconds=-1, received_seconds=1)
        self.assertEqual(classify_transition(previous, advanced).kind, TransitionKind.INVALID)
        other = normalize_match(match_payload(id="other-match"))
        assert other is not None
        self.assertEqual(
            classify_transition(previous, snapshot(tennis_score(points_a="15"), provider_seconds=1, received_seconds=1, match=other)).kind,
            TransitionKind.INVALID,
        )
        impossible = tennis_score(games_a=7)
        self.assertEqual(
            classify_transition(previous, snapshot(impossible, provider_seconds=1, received_seconds=1)).kind,
            TransitionKind.INVALID,
        )


if __name__ == "__main__":
    unittest.main()
