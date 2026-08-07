"""Conservative one-point successor enumeration for score snapshots."""

from __future__ import annotations

from dataclasses import dataclass

from .contracts import PlayerSide, Score, TransitionKind
from .live_tennis import LiveTennisScore


_POINT_ORDER = ("0", "15", "30", "40")


@dataclass(frozen=True, slots=True)
class ScoreSuccessor:
    score: Score
    point_winner: PlayerSide


@dataclass(frozen=True, slots=True)
class TransitionClassification:
    kind: TransitionKind
    point_winner: PlayerSide | None = None

    @property
    def actionable(self) -> bool:
        return self.kind in (TransitionKind.ADJACENT_A, TransitionKind.ADJACENT_B)


def _valid_score(score: Score) -> bool:
    if type(score) is not Score:
        return False
    if score.sets_a > 2 or score.sets_b > 2 or (score.sets_a == score.sets_b == 2):
        return False
    if score.games_a > 6 or score.games_b > 6:
        return False
    tiebreak = _tiebreak_points(score)
    if tiebreak is None:
        return not (score.points_a.startswith("TB:") or score.points_b.startswith("TB:"))
    return score.games_a == score.games_b == 6


def _other(side: PlayerSide) -> PlayerSide:
    return PlayerSide.B if side is PlayerSide.A else PlayerSide.A


def _tiebreak_points(score: Score) -> tuple[int, int] | None:
    if not (score.points_a.startswith("TB:") and score.points_b.startswith("TB:")):
        return None
    try:
        return int(score.points_a[3:]), int(score.points_b[3:])
    except ValueError:
        return None


def _replace(score: Score, **values: object) -> Score:
    state = {
        "sets_a": score.sets_a, "sets_b": score.sets_b,
        "games_a": score.games_a, "games_b": score.games_b,
        "points_a": score.points_a, "points_b": score.points_b,
        "server": score.server,
    }
    state.update(values)
    return Score(**state)  # type: ignore[arg-type]


def _game_won(score: Score, winner: PlayerSide) -> Score:
    games_a = score.games_a + (winner is PlayerSide.A)
    games_b = score.games_b + (winner is PlayerSide.B)
    sets_a, sets_b = score.sets_a, score.sets_b
    winner_games = games_a if winner is PlayerSide.A else games_b
    loser_games = games_b if winner is PlayerSide.A else games_a
    if winner_games >= 6 and winner_games - loser_games >= 2:
        sets_a += winner is PlayerSide.A
        sets_b += winner is PlayerSide.B
        games_a = games_b = 0
    return _replace(
        score,
        sets_a=sets_a,
        sets_b=sets_b,
        games_a=games_a,
        games_b=games_b,
        points_a="0",
        points_b="0",
        server=_other(score.server),
    )


def _point_won(score: Score, winner: PlayerSide) -> Score:
    own = score.points_a if winner is PlayerSide.A else score.points_b
    opponent = score.points_b if winner is PlayerSide.A else score.points_a
    if own == "AD":
        return _game_won(score, winner)
    if opponent == "AD":
        return _replace(score, **({"points_b": "40"} if winner is PlayerSide.A else {"points_a": "40"}))
    if own == opponent == "40":
        return _replace(score, **({"points_a": "AD"} if winner is PlayerSide.A else {"points_b": "AD"}))
    if own == "40":
        return _game_won(score, winner)
    advanced = _POINT_ORDER[_POINT_ORDER.index(own) + 1]
    return _replace(score, **({"points_a": advanced} if winner is PlayerSide.A else {"points_b": advanced}))


def _tiebreak_initial_server(score: Score, total_points: int) -> PlayerSide:
    if total_points == 0:
        return score.server
    # After the opening point, service comes in alternating two-point blocks.
    return _other(score.server) if ((total_points - 1) // 2) % 2 == 0 else score.server


def _tiebreak_point_won(score: Score, winner: PlayerSide) -> Score:
    points = _tiebreak_points(score)
    assert points is not None
    a_points, b_points = points
    total = a_points + b_points
    a_points += winner is PlayerSide.A
    b_points += winner is PlayerSide.B
    if max(a_points, b_points) >= 7 and abs(a_points - b_points) >= 2:
        initial_server = _tiebreak_initial_server(score, total)
        return _replace(
            score,
            sets_a=score.sets_a + (winner is PlayerSide.A),
            sets_b=score.sets_b + (winner is PlayerSide.B),
            games_a=0,
            games_b=0,
            points_a="0",
            points_b="0",
            server=_other(initial_server),
        )
    next_server = _other(score.server) if total % 2 == 0 else score.server
    return _replace(
        score,
        points_a=f"TB:{a_points}",
        points_b=f"TB:{b_points}",
        server=next_server,
    )


def legal_successors(score: Score) -> tuple[ScoreSuccessor, ...]:
    """Return exactly the two score states possible after one visible point."""
    if not _valid_score(score) or score.sets_a == 2 or score.sets_b == 2:
        return ()
    tiebreak = _tiebreak_points(score)
    if score.games_a == score.games_b == 6 and tiebreak is None:
        return ()
    point_won = _tiebreak_point_won if tiebreak is not None else _point_won
    return tuple(ScoreSuccessor(point_won(score, side), side) for side in (PlayerSide.A, PlayerSide.B))


def classify_transition(previous: LiveTennisScore, current: LiveTennisScore) -> TransitionClassification:
    """Classify two snapshot scores without fabricating unobserved point events."""
    if type(previous) is not LiveTennisScore or type(current) is not LiveTennisScore:
        return TransitionClassification(TransitionKind.INVALID)
    if previous.match.identity != current.match.identity:
        return TransitionClassification(TransitionKind.INVALID)
    if current.received_at <= previous.received_at:
        return TransitionClassification(TransitionKind.INVALID)
    if (
        previous.provider_at is not None
        and current.provider_at is not None
        and current.provider_at < previous.provider_at
    ):
        return TransitionClassification(TransitionKind.INVALID)
    if not _valid_score(previous.score) or not _valid_score(current.score):
        return TransitionClassification(TransitionKind.INVALID)
    if previous.score == current.score:
        return TransitionClassification(TransitionKind.DUPLICATE)
    for successor in legal_successors(previous.score):
        if successor.score == current.score:
            kind = TransitionKind.ADJACENT_A if successor.point_winner is PlayerSide.A else TransitionKind.ADJACENT_B
            return TransitionClassification(kind, successor.point_winner)
    if any(successor.score == previous.score for successor in legal_successors(current.score)):
        return TransitionClassification(TransitionKind.CORRECTION)
    return TransitionClassification(TransitionKind.GAP)
