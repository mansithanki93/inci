"""Fail-closed normalization for Live Tennis match and score snapshots."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re

from .canonical import digest
from .contracts import PlayerSide, Score


_UTC = timezone.utc
_POINTS = frozenset({"0", "15", "30", "40", "AD"})
_ELIGIBLE_TOURS = frozenset({"atp", "wta"})
_RUNTIME_STATUSES = frozenset({"live", "completed"})
_ENROLLMENT_STATUSES = frozenset({"upcoming", "live"})
_MATCH_STATUSES = _RUNTIME_STATUSES | _ENROLLMENT_STATUSES
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _utc_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(_UTC)
    if type(value) is int or type(value) is float:
        if type(value) is float and not math.isfinite(value):
            return None
        try:
            return datetime.fromtimestamp(value, tz=_UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if type(value) is not str or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(_UTC)


def _identifier(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if type(value) not in (str, int):
        return None
    text = str(value).strip()
    return text or None


def _name(value: object) -> str | None:
    if type(value) is not str:
        return None
    text = value.strip()
    return text or None


def _nonnegative_int(value: object) -> int | None:
    if type(value) is not int or value < 0:
        return None
    return value


def _point(value: object) -> str | None:
    if type(value) is not str:
        return None
    text = value.upper()
    return text if text in _POINTS else None


def _tiebreak_point(value: object) -> str | None:
    if type(value) is not str or not value.isascii() or not value.isdecimal():
        return None
    if len(value) > 1 and value.startswith("0"):
        return None
    return f"TB:{value}"


def _qualifying(row: Mapping[str, object]) -> bool:
    if row.get("is_qualifying") is True or row.get("qualifying") is True:
        return True
    if "qualif" in str(row.get("round") or "").casefold():
        return True
    round_code = row.get("round_code")
    if type(round_code) is not str:
        return False
    code = round_code.strip().upper()
    return (
        code in {"Q", "QUALIFYING", "QUALIFICATION", "QUALIFIER"}
        or (code.startswith("Q") and code[1:].isdecimal())
    )


@dataclass(frozen=True, slots=True)
class LiveTennisMatch:
    """The stable identity for one normalized provider match."""

    match_id: str
    tour: str
    player_a_id: str
    player_a_name: str
    player_b_id: str
    player_b_name: str
    best_of: int
    status: str
    surface: str
    scheduled_at: datetime

    def __post_init__(self) -> None:
        if (
            any(type(value) is not str or not value.strip() for value in (self.match_id, self.player_a_id, self.player_a_name, self.player_b_id, self.player_b_name))
            or self.player_a_id == self.player_b_id
            or self.tour not in _ELIGIBLE_TOURS
            or self.status not in _MATCH_STATUSES
            or self.best_of != 3
            or self.surface not in {"hard", "clay", "grass"}
        ):
            raise ValueError("live_tennis_match_invalid")
        scheduled = _utc_datetime(self.scheduled_at)
        if scheduled is None:
            raise ValueError("live_tennis_match_invalid")
        object.__setattr__(self, "scheduled_at", scheduled)

    @property
    def identity(self) -> tuple[str, str, str, str, str, int, datetime]:
        return (self.match_id, self.tour, self.surface, self.player_a_id, self.player_b_id, self.best_of, self.scheduled_at)


@dataclass(frozen=True, slots=True, init=False)
class EnrollmentMatch:
    """A source-bound eligibility proof produced only by provider normalization."""

    match: LiveTennisMatch
    source_digest: str
    main_draw: bool
    singles: bool
    best_of: int
    status: str
    eligibility_digest: str



def _enrollment_payload(
    *, match: LiveTennisMatch, source_digest: str, main_draw: bool, singles: bool,
    best_of: int, status: str,
) -> dict[str, object]:
    return {
        "version": "live-tennis-enrollment-v1", "match": match,
        "source_digest": source_digest, "main_draw": main_draw, "singles": singles,
        "best_of": best_of, "status": status,
    }


def _restore_enrollment_match(
    *, match: object, source_digest: object, main_draw: object, singles: object,
    best_of: object, status: object, eligibility_digest: object,
) -> EnrollmentMatch:
    """Restore only an exact serialized enrollment proof; not a public constructor."""
    if (
        type(match) is not LiveTennisMatch
        or type(source_digest) is not str
        or _SHA256.fullmatch(source_digest) is None
        or main_draw is not True
        or singles is not True
        or type(best_of) is not int
        or best_of != 3
        or type(status) is not str
        or status not in _ENROLLMENT_STATUSES
        or match.status != status
        or match.best_of != best_of
        or type(eligibility_digest) is not str
    ):
        raise ValueError("enrollment_match_invalid")
    payload = _enrollment_payload(
        match=match, source_digest=source_digest, main_draw=True, singles=True,
        best_of=3, status=status,
    )
    if eligibility_digest != digest("live_tennis_enrollment_v1", payload):
        raise ValueError("enrollment_match_proof_invalid")
    enrollment = object.__new__(EnrollmentMatch)
    for name, value in (
        ("match", match), ("source_digest", source_digest), ("main_draw", True),
        ("singles", True), ("best_of", 3), ("status", status),
        ("eligibility_digest", eligibility_digest),
    ):
        object.__setattr__(enrollment, name, value)
    return enrollment


@dataclass(frozen=True, slots=True)
class LiveTennisScore:
    """One received provider snapshot, retaining both source and receipt clocks."""

    match: LiveTennisMatch
    score: Score
    provider_at: datetime | None
    received_at: datetime

    def __post_init__(self) -> None:
        if type(self.match) is not LiveTennisMatch or type(self.score) is not Score:
            raise ValueError("live_tennis_score_invalid")
        received = _utc_datetime(self.received_at)
        if received is None:
            raise ValueError("received_at_invalid")
        provider = None if self.provider_at is None else _utc_datetime(self.provider_at)
        if self.provider_at is not None and provider is None:
            raise ValueError("provider_at_invalid")
        object.__setattr__(self, "provider_at", provider)
        object.__setattr__(self, "received_at", received)


def _normalize_match(
    payload: object,
    *,
    statuses: frozenset[str],
    qualifying_policy: Callable[[Mapping[str, object]], bool] | None = None,
) -> LiveTennisMatch | None:
    """Normalize one explicit ATP/WTA main-draw singles BO3 match subset."""
    if not isinstance(payload, Mapping):
        return None
    row = payload
    match_id = _identifier(row.get("id"))
    tour = row.get("tour")
    surface = row.get("surface")
    scheduled_at = _utc_datetime(row.get("scheduled_time"))
    status = row.get("status")
    if (
        match_id is None
        or type(tour) is not str
        or tour.casefold() not in _ELIGIBLE_TOURS
        or type(surface) is not str
        or surface.casefold() not in {"hard", "clay", "grass"}
        or scheduled_at is None
        or type(status) is not str
        or status.casefold() not in statuses
        or row.get("is_doubles") is not False
        or row.get("format") not in ("BO3", "BEST_OF_3")
    ):
        return None
    if _qualifying(row):
        return None
    if qualifying_policy is not None:
        try:
            if qualifying_policy(row) is not True:
                return None
        except Exception:
            return None
    players = row.get("players")
    if not isinstance(players, Mapping):
        return None
    first = players.get("p1")
    second = players.get("p2")
    if not isinstance(first, Mapping) or not isinstance(second, Mapping):
        return None
    a_id, b_id = _identifier(first.get("id")), _identifier(second.get("id"))
    a_name, b_name = _name(first.get("name")), _name(second.get("name"))
    if None in (a_id, b_id, a_name, b_name) or a_id == b_id:
        return None
    return LiveTennisMatch(
        match_id=match_id,
        tour=tour.casefold(),
        player_a_id=a_id,
        player_a_name=a_name,
        player_b_id=b_id,
        player_b_name=b_name,
        best_of=3,
        status=status.casefold(),
        surface=surface.casefold(),
        scheduled_at=scheduled_at,
    )


def normalize_enrollment_match(
    payload: object,
    *,
    qualifying_policy: Callable[[Mapping[str, object]], bool] | None = None,
) -> EnrollmentMatch | None:
    """Return a source-bound proof for an upcoming/live ATP/WTA main-draw singles BO3 match."""
    match = _normalize_match(payload, statuses=_ENROLLMENT_STATUSES, qualifying_policy=qualifying_policy)
    if match is None:
        return None
    try:
        source_digest = digest("live_tennis_enrollment_source_v1", payload)
        payload = _enrollment_payload(
            match=match, source_digest=source_digest, main_draw=True, singles=True,
            best_of=3, status=match.status,
        )
        return _restore_enrollment_match(
            match=match, source_digest=source_digest, main_draw=True, singles=True,
            best_of=3, status=match.status,
            eligibility_digest=digest("live_tennis_enrollment_v1", payload),
        )
    except (TypeError, ValueError):
        return None


def normalize_match(
    payload: object,
    *,
    qualifying_policy: Callable[[Mapping[str, object]], bool] | None = None,
) -> LiveTennisMatch | None:
    """Normalize only score-runtime ATP/WTA main-draw singles BO3 matches."""
    return _normalize_match(payload, statuses=_RUNTIME_STATUSES, qualifying_policy=qualifying_policy)


def _score_mapping(payload: object) -> Mapping[str, object] | None:
    if not isinstance(payload, Mapping):
        return None
    nested = payload.get("score")
    if nested is None:
        return payload
    return nested if isinstance(nested, Mapping) else None


def normalize_score(
    match: LiveTennisMatch,
    payload: object,
    *,
    received_at: datetime,
) -> LiveTennisScore | None:
    """Normalize one strict ``/matches/{id}/score`` response without defaults."""
    if type(match) is not LiveTennisMatch:
        return None
    received = _utc_datetime(received_at)
    row = _score_mapping(payload)
    if received is None or row is None:
        return None
    provider_at = _utc_datetime(
        row.get("timestamp", row.get("updated_at", row.get("last_updated")))
    )
    sets, games, points = row.get("sets"), row.get("games"), row.get("points")
    server = row.get("server")
    is_tiebreak = row.get("is_tiebreak")
    if (
        provider_at is None
        or not isinstance(sets, (list, tuple))
        or len(sets) != 2
        or not isinstance(games, (list, tuple))
        or len(games) != 2
        or not isinstance(points, (list, tuple))
        or len(points) != 2
        or type(server) is not int
        or server not in (1, 2)
        or type(is_tiebreak) is not bool
    ):
        return None
    parsed_sets = tuple(_nonnegative_int(value) for value in sets)
    if None in parsed_sets or max(parsed_sets) > 2 or parsed_sets[0] == parsed_sets[1] == 2:
        return None
    if not all(isinstance(row, (list, tuple)) and row for row in games):
        return None
    if len(games[0]) != len(games[1]):
        return None
    parsed_games = tuple(_nonnegative_int(row[-1]) for row in games)
    if parsed_games == (6, 6) and is_tiebreak is not True:
        return None
    if parsed_games != (6, 6) and is_tiebreak is not False:
        return None
    parsed_points = tuple(
        (_tiebreak_point(value) if is_tiebreak else _point(value))
        for value in points
    )
    if None in parsed_games or None in parsed_points:
        return None
    try:
        score = Score(
            sets_a=parsed_sets[0], sets_b=parsed_sets[1],
            games_a=parsed_games[0], games_b=parsed_games[1],
            points_a=parsed_points[0], points_b=parsed_points[1],
            server=PlayerSide.A if server == 1 else PlayerSide.B,
        )
        from .tennis_transition import is_legal_score

        if not is_legal_score(score):
            return None
        return LiveTennisScore(match=match, score=score, provider_at=provider_at, received_at=received)
    except ValueError:
        return None
