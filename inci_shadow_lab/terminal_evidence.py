"""Pure, fail-closed derivation of Live Tennis terminal result evidence.

The live transport returns a parsed mapping.  This module snapshots that mapping
through the shadow lab's canonical JSON, validates only documented match-detail
fields, and creates immutable evidence without performing network or settlement
work.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
import json
import re

from .canonical import CanonicalError, canonical_json_bytes, digest, record_id
from .contracts import PlayerSide, Terminal, TerminalStatus
from .live_tennis import LiveTennisMatch


_UTC = timezone.utc
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_NON_QUALIFYING_ROUNDS = frozenset({"F", "SF", "QF", "R16", "R32", "R64", "R128", "RR", "BR", "ER"})
_TERMINAL_POINTS = frozenset({"0", "15", "30", "40", "AD"})
_CANONICALIZATION = "inci-shadow-lab/canonical-json-v1"


class TerminalEvidenceError(ValueError):
    """The provider payload cannot prove an eligible terminal result."""


class TerminalEventStatus(str, Enum):
    NORMAL = "normal"
    RETIRED = "retired"
    WALK_OVER = "walk_over"


def _int(value: object, *, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise TerminalEvidenceError("terminal_integer_invalid")
    return value


def _utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise TerminalEvidenceError(f"{name}_must_be_aware")
    return value.astimezone(_UTC)


def _timestamp(value: object, name: str) -> datetime:
    if type(value) is not str or not value:
        raise TerminalEvidenceError(f"{name}_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise TerminalEvidenceError(f"{name}_invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TerminalEvidenceError(f"{name}_must_be_aware")
    return parsed.astimezone(_UTC)


def _identifier(value: object) -> str:
    if isinstance(value, bool) or type(value) not in (str, int):
        raise TerminalEvidenceError("terminal_identifier_invalid")
    text = str(value).strip()
    if not text:
        raise TerminalEvidenceError("terminal_identifier_invalid")
    return text


def _side(value: object, name: str) -> PlayerSide:
    if type(value) is not int or value not in (1, 2):
        raise TerminalEvidenceError(f"{name}_invalid")
    return PlayerSide.A if value == 1 else PlayerSide.B


def _completed_set_winner(games_a: int, games_b: int) -> PlayerSide | None:
    if games_a == 6 and games_b <= 4:
        return PlayerSide.A
    if games_b == 6 and games_a <= 4:
        return PlayerSide.B
    if games_a == 7 and games_b in (5, 6):
        return PlayerSide.A
    if games_b == 7 and games_a in (5, 6):
        return PlayerSide.B
    return None


@dataclass(frozen=True, slots=True)
class FinalSetScore:
    """One provider final-set row, including an explicit incomplete marker."""

    games_a: int
    games_b: int
    winner: PlayerSide | None

    def __post_init__(self) -> None:
        _int(self.games_a, maximum=7)
        _int(self.games_b, maximum=7)
        derived = _completed_set_winner(self.games_a, self.games_b)
        if self.winner is not None and not isinstance(self.winner, PlayerSide):
            raise TerminalEvidenceError("final_set_winner_invalid")
        if self.winner is not derived:
            raise TerminalEvidenceError("final_set_winner_invalid")
        if derived is None and max(self.games_a, self.games_b) == 7:
            raise TerminalEvidenceError("final_set_score_invalid")


def _evidence_identity(value: "LiveTennisTerminalSource") -> dict[str, object]:
    return {
        "match_id": value.match_id,
        "tour": value.tour,
        "surface": value.surface,
        "scheduled_at": value.scheduled_at,
        "player_a_id": value.player_a_id,
        "player_a_name": value.player_a_name,
        "player_b_id": value.player_b_id,
        "player_b_name": value.player_b_name,
        "provider_at": value.provider_at,
        "received_at": value.received_at,
        "event_status": value.event_status,
        "winner": value.winner,
        "withdrew": value.withdrew,
        "sets_a": value.sets_a,
        "sets_b": value.sets_b,
        "final_sets": value.final_sets,
        "raw_payload_digest": value.raw_payload_digest,
        "canonical_payload_sha256": value.canonical_payload_sha256,
        "canonicalization": value.canonicalization,
    }


def _terminal_id(source_evidence_id: str, match_id: str, ended_at: datetime, winner: PlayerSide) -> str:
    return record_id("live_tennis_terminal", {
        "source_evidence_id": source_evidence_id,
        "match_id": match_id,
        "ended_at": ended_at,
        "status": TerminalStatus.COMPLETED,
        "result": winner,
    })


@dataclass(frozen=True, slots=True)
class LiveTennisTerminalSource:
    """Provider-proven source record from which one ``Terminal`` was derived."""

    record_id: str
    terminal_record_id: str
    match_id: str
    tour: str
    surface: str
    scheduled_at: datetime
    player_a_id: str
    player_a_name: str
    player_b_id: str
    player_b_name: str
    provider_at: datetime
    received_at: datetime
    event_status: TerminalEventStatus
    winner: PlayerSide
    withdrew: PlayerSide | None
    sets_a: int
    sets_b: int
    final_sets: tuple[FinalSetScore, ...]
    raw_payload_digest: str
    canonical_payload_sha256: str
    canonicalization: str = _CANONICALIZATION

    def __post_init__(self) -> None:
        for value in (
            self.record_id, self.terminal_record_id, self.match_id, self.tour,
            self.surface, self.player_a_id, self.player_a_name, self.player_b_id,
            self.player_b_name,
        ):
            if type(value) is not str or not value:
                raise TerminalEvidenceError("terminal_evidence_text_invalid")
        if self.tour not in {"atp", "wta"} or self.surface not in {"hard", "clay", "grass"}:
            raise TerminalEvidenceError("terminal_evidence_identity_invalid")
        if self.player_a_id == self.player_b_id:
            raise TerminalEvidenceError("terminal_evidence_identity_invalid")
        for name in ("raw_payload_digest", "canonical_payload_sha256"):
            if _SHA256.fullmatch(getattr(self, name)) is None:
                raise TerminalEvidenceError(f"{name}_invalid")
        if self.canonicalization != _CANONICALIZATION:
            raise TerminalEvidenceError("terminal_canonicalization_invalid")
        if not isinstance(self.event_status, TerminalEventStatus) or not isinstance(self.winner, PlayerSide):
            raise TerminalEvidenceError("terminal_outcome_invalid")
        if self.withdrew is not None and not isinstance(self.withdrew, PlayerSide):
            raise TerminalEvidenceError("terminal_withdrew_invalid")
        scheduled = _utc(self.scheduled_at, "scheduled_at")
        provider = _utc(self.provider_at, "provider_at")
        received = _utc(self.received_at, "received_at")
        if not scheduled <= provider <= received:
            raise TerminalEvidenceError("terminal_timestamps_not_causal")
        object.__setattr__(self, "scheduled_at", scheduled)
        object.__setattr__(self, "provider_at", provider)
        object.__setattr__(self, "received_at", received)
        sets_a = _int(self.sets_a, maximum=2)
        sets_b = _int(self.sets_b, maximum=2)
        if sets_a == sets_b == 2 or type(self.final_sets) is not tuple or any(type(item) is not FinalSetScore for item in self.final_sets):
            raise TerminalEvidenceError("terminal_final_sets_invalid")
        counted_a = sum(item.winner is PlayerSide.A for item in self.final_sets)
        counted_b = sum(item.winner is PlayerSide.B for item in self.final_sets)
        if (sets_a, sets_b) != (counted_a, counted_b):
            raise TerminalEvidenceError("terminal_set_count_mismatch")
        incomplete = tuple(index for index, item in enumerate(self.final_sets) if item.winner is None)
        if self.event_status is TerminalEventStatus.NORMAL:
            if self.withdrew is not None or incomplete or len(self.final_sets) not in (2, 3):
                raise TerminalEvidenceError("normal_completion_invalid")
            if (sets_a if self.winner is PlayerSide.A else sets_b) != 2:
                raise TerminalEvidenceError("normal_winner_score_mismatch")
        elif self.event_status is TerminalEventStatus.RETIRED:
            if self.withdrew is None or self.withdrew is self.winner or not self.final_sets:
                raise TerminalEvidenceError("retirement_evidence_invalid")
            if incomplete and incomplete != (len(self.final_sets) - 1,):
                raise TerminalEvidenceError("retirement_score_invalid")
            if len(self.final_sets) > 3:
                raise TerminalEvidenceError("retirement_score_invalid")
        elif self.event_status is TerminalEventStatus.WALK_OVER:
            if self.withdrew is None or self.withdrew is self.winner or self.final_sets or sets_a != 0 or sets_b != 0:
                raise TerminalEvidenceError("walkover_evidence_invalid")
        expected_record_id = record_id("live_tennis_terminal_evidence", _evidence_identity(self))
        if self.record_id != expected_record_id:
            raise TerminalEvidenceError("terminal_evidence_record_id_invalid")
        expected_terminal_id = _terminal_id(self.record_id, self.match_id, provider, self.winner)
        if self.terminal_record_id != expected_terminal_id:
            raise TerminalEvidenceError("terminal_record_id_invalid")


@dataclass(frozen=True, slots=True)
class TerminalDerivation:
    terminal: Terminal
    evidence: LiveTennisTerminalSource

    def __post_init__(self) -> None:
        if type(self.terminal) is not Terminal or type(self.evidence) is not LiveTennisTerminalSource:
            raise TerminalEvidenceError("terminal_derivation_invalid")
        if (
            self.terminal.record_id != self.evidence.terminal_record_id
            or self.terminal.match_id != self.evidence.match_id
            or self.terminal.ended_at != self.evidence.provider_at
            or self.terminal.status is not TerminalStatus.COMPLETED
            or self.terminal.result is not self.evidence.winner
        ):
            raise TerminalEvidenceError("terminal_derivation_link_invalid")


def _snapshot_payload(payload: object) -> tuple[dict[str, object], bytes]:
    if not isinstance(payload, Mapping):
        raise TerminalEvidenceError("terminal_payload_invalid")
    try:
        canonical = canonical_json_bytes(payload)
        row = json.loads(canonical.decode("ascii"))
    except (CanonicalError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise TerminalEvidenceError("terminal_payload_not_canonical") from None
    if type(row) is not dict:
        raise TerminalEvidenceError("terminal_payload_invalid")
    return row, canonical


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TerminalEvidenceError(f"{name}_invalid")
    return value


def _validate_identity(match: LiveTennisMatch, row: Mapping[str, object]) -> None:
    if type(match) is not LiveTennisMatch:
        raise TerminalEvidenceError("enrolled_match_invalid")
    if (
        _identifier(row.get("id")) != match.match_id
        or row.get("tour") != match.tour
        or row.get("surface") != match.surface
        or row.get("format") != "BO3"
        or row.get("is_doubles") is not False
        or _timestamp(row.get("scheduled_time"), "scheduled_time") != match.scheduled_at
        or type(row.get("tournament")) is not str
        or not row["tournament"]
        or type(row.get("indoor")) is not bool
    ):
        raise TerminalEvidenceError("terminal_match_identity_mismatch")
    round_code = row.get("round_code")
    round_name = row.get("round")
    if round_code not in _NON_QUALIFYING_ROUNDS or (
        round_name is not None and (type(round_name) is not str or "qualif" in round_name.casefold())
    ):
        raise TerminalEvidenceError("terminal_qualifying_or_unproven_round")
    players = _mapping(row.get("players"), "terminal_players")
    player_a = _mapping(players.get("p1"), "terminal_player_a")
    player_b = _mapping(players.get("p2"), "terminal_player_b")
    if (
        _identifier(player_a.get("id")) != match.player_a_id
        or player_a.get("name") != match.player_a_name
        or _identifier(player_b.get("id")) != match.player_b_id
        or player_b.get("name") != match.player_b_name
    ):
        raise TerminalEvidenceError("terminal_player_identity_mismatch")


def _score_rows(score: Mapping[str, object]) -> tuple[int, int, tuple[FinalSetScore, ...], datetime]:
    sets = score.get("sets")
    games = score.get("games")
    points = score.get("points")
    server = score.get("server")
    if (
        type(sets) is not list or len(sets) != 2
        or type(games) is not list or len(games) != 2
        or any(type(side) is not list for side in games)
        or len(games[0]) != len(games[1])  # type: ignore[arg-type]
        or len(games[0]) > 3  # type: ignore[arg-type]
        or type(points) is not list or len(points) != 2
        or any(point is not None and point not in _TERMINAL_POINTS for point in points)
        or (server is not None and (type(server) is not int or server not in (1, 2)))
        or type(score.get("is_tiebreak")) is not bool
    ):
        raise TerminalEvidenceError("terminal_score_shape_invalid")
    sets_a, sets_b = (_int(value, maximum=2) for value in sets)
    final_sets: list[FinalSetScore] = []
    for games_a_raw, games_b_raw in zip(games[0], games[1], strict=True):  # type: ignore[arg-type]
        games_a = _int(games_a_raw, maximum=7)
        games_b = _int(games_b_raw, maximum=7)
        final_sets.append(FinalSetScore(games_a, games_b, _completed_set_winner(games_a, games_b)))
    provider_at = _timestamp(score.get("timestamp"), "provider_at")
    return sets_a, sets_b, tuple(final_sets), provider_at


def derive_terminal_evidence(
    match: LiveTennisMatch,
    payload: object,
    *,
    received_at: datetime,
) -> TerminalDerivation:
    """Derive terminal evidence from one official completed match-detail mapping."""
    received = _utc(received_at, "received_at")
    row, canonical = _snapshot_payload(payload)
    _validate_identity(match, row)
    if row.get("status") != "completed":
        raise TerminalEvidenceError("terminal_status_not_completed")
    winner = _side(row.get("winner"), "terminal_winner")
    raw_event = row.get("event_status")
    if raw_event is None:
        event_status = TerminalEventStatus.NORMAL
    elif raw_event == "Retired":
        event_status = TerminalEventStatus.RETIRED
    elif raw_event == "Walk Over":
        event_status = TerminalEventStatus.WALK_OVER
    else:
        raise TerminalEvidenceError("terminal_event_status_not_final")
    withdrew = None if row.get("withdrew") is None else _side(row.get("withdrew"), "terminal_withdrew")
    score = _mapping(row.get("score"), "terminal_score")
    sets_a, sets_b, final_sets, provider_at = _score_rows(score)
    if not match.scheduled_at <= provider_at <= received:
        raise TerminalEvidenceError("terminal_timestamps_not_causal")
    raw_payload_digest = digest("live_tennis_raw_payload", row)
    canonical_payload_sha256 = sha256(canonical).hexdigest()
    evidence_fields = {
        "match_id": match.match_id,
        "tour": match.tour,
        "surface": match.surface,
        "scheduled_at": match.scheduled_at,
        "player_a_id": match.player_a_id,
        "player_a_name": match.player_a_name,
        "player_b_id": match.player_b_id,
        "player_b_name": match.player_b_name,
        "provider_at": provider_at,
        "received_at": received,
        "event_status": event_status,
        "winner": winner,
        "withdrew": withdrew,
        "sets_a": sets_a,
        "sets_b": sets_b,
        "final_sets": final_sets,
        "raw_payload_digest": raw_payload_digest,
        "canonical_payload_sha256": canonical_payload_sha256,
        "canonicalization": _CANONICALIZATION,
    }
    evidence_id = record_id("live_tennis_terminal_evidence", evidence_fields)
    terminal_id = _terminal_id(evidence_id, match.match_id, provider_at, winner)
    evidence = LiveTennisTerminalSource(
        record_id=evidence_id,
        terminal_record_id=terminal_id,
        **evidence_fields,
    )
    terminal = Terminal(
        record_id=terminal_id,
        match_id=match.match_id,
        ended_at=provider_at,
        status=TerminalStatus.COMPLETED,
        result=winner,
    )
    return TerminalDerivation(terminal=terminal, evidence=evidence)
