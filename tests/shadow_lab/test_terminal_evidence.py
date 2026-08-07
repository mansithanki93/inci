from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import unittest

from inci_shadow_lab.canonical import canonical_json_bytes
from inci_shadow_lab.contracts import PlayerSide, TerminalStatus
from inci_shadow_lab.live_tennis import LiveTennisMatch
from inci_shadow_lab.terminal_evidence import (
    FinalSetScore,
    TerminalEventStatus,
    TerminalEvidenceError,
    derive_terminal_evidence,
)


UTC = timezone.utc
SCHEDULED = datetime(2026, 8, 7, 11, 0, tzinfo=UTC)
PROVIDER_AT = datetime(2026, 8, 7, 13, 30, tzinfo=UTC)
RECEIVED_AT = PROVIDER_AT + timedelta(seconds=2)


def enrolled() -> LiveTennisMatch:
    return LiveTennisMatch(
        "123", "atp", "player-a", "Player A", "player-b", "Player B",
        3, "live", "hard", SCHEDULED,
    )


def completed_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": 123,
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
        "scheduled_time": "2026-08-07T11:00:00Z",
        "players": {
            "p1": {"id": "player-a", "name": "Player A"},
            "p2": {"id": "player-b", "name": "Player B"},
        },
        "score": {
            "sets": [2, 1],
            "games": [[6, 3, 7], [4, 6, 5]],
            "points": [None, None],
            "server": None,
            "is_tiebreak": False,
            "timestamp": "2026-08-07T13:30:00Z",
        },
        "winner": 1,
        "withdrew": None,
    }
    payload.update(overrides)
    return payload


def changed(payload: dict[str, object], path: tuple[str, ...], value: object) -> dict[str, object]:
    clone: dict[str, object] = dict(payload)
    cursor = clone
    for key in path[:-1]:
        nested = dict(cursor[key])  # type: ignore[arg-type]
        cursor[key] = nested
        cursor = nested
    cursor[path[-1]] = value
    return clone


class TerminalEvidenceTests(unittest.TestCase):
    def test_normal_completion_produces_immutable_linked_provenance_and_terminal(self) -> None:
        """Dropping final-score or source linkage would admit an unprovable winner."""
        payload = completed_payload()

        first = derive_terminal_evidence(enrolled(), payload, received_at=RECEIVED_AT)
        second = derive_terminal_evidence(enrolled(), payload, received_at=RECEIVED_AT)

        self.assertEqual(first, second)
        self.assertEqual(
            first.evidence.final_sets,
            (
                FinalSetScore(6, 4, PlayerSide.A),
                FinalSetScore(3, 6, PlayerSide.B),
                FinalSetScore(7, 5, PlayerSide.A),
            ),
        )
        self.assertEqual(
            (first.evidence.event_status, first.evidence.winner, first.evidence.withdrew),
            (TerminalEventStatus.NORMAL, PlayerSide.A, None),
        )
        self.assertEqual(
            (first.terminal.match_id, first.terminal.ended_at, first.terminal.status, first.terminal.result),
            ("123", PROVIDER_AT, TerminalStatus.COMPLETED, PlayerSide.A),
        )
        self.assertEqual(first.evidence.terminal_record_id, first.terminal.record_id)
        self.assertEqual(
            first.evidence.raw_payload_digest,
            "9b23774fc49f69c1f57930bf5092fb1c8fd6991da7b6f3930eab85ef64b8dd25",
        )
        self.assertEqual(
            first.evidence.canonical_payload_sha256,
            sha256(canonical_json_bytes(payload)).hexdigest(),
        )
        self.assertEqual(first.evidence.canonicalization, "inci-shadow-lab/canonical-json-v1")
        with self.assertRaises(FrozenInstanceError):
            first.evidence.match_id = "changed"  # type: ignore[misc]

    def test_semantically_equal_mappings_share_canonical_source_provenance(self) -> None:
        """Depending on mapping insertion order would make replay provenance unstable."""
        original = completed_payload()
        reordered = dict(reversed(tuple(original.items())))

        first = derive_terminal_evidence(enrolled(), original, received_at=RECEIVED_AT)
        second = derive_terminal_evidence(enrolled(), reordered, received_at=RECEIVED_AT)

        self.assertEqual(first.evidence.raw_payload_digest, second.evidence.raw_payload_digest)
        self.assertEqual(first.evidence.canonical_payload_sha256, second.evidence.canonical_payload_sha256)
        self.assertEqual(first, second)

    def test_full_enrolled_identity_must_match_without_name_inference(self) -> None:
        """Weakening any identity field could attach another match's winner to this match."""
        base = completed_payload()
        cases = (
            ("match", ("id",), 124),
            ("tour", ("tour",), "wta"),
            ("surface", ("surface",), "clay"),
            ("scheduled", ("scheduled_time",), "2026-08-07T11:00:01Z"),
            ("format", ("format",), "BO5"),
            ("doubles", ("is_doubles",), True),
            ("player a id", ("players", "p1"), {"id": "other", "name": "Player A"}),
            ("player a name", ("players", "p1"), {"id": "player-a", "name": "Player B"}),
            ("swapped players", ("players",), {
                "p1": {"id": "player-b", "name": "Player B"},
                "p2": {"id": "player-a", "name": "Player A"},
            }),
            ("qualifying code", ("round_code",), "Q2"),
            ("qualifying text", ("round",), "Qualifying"),
        )
        for label, path, value in cases:
            with self.subTest(label=label), self.assertRaises(TerminalEvidenceError):
                derive_terminal_evidence(enrolled(), changed(base, path, value), received_at=RECEIVED_AT)

    def test_completed_status_winner_and_normal_score_must_all_agree(self) -> None:
        """A lifecycle flag or winner alone must not override contradictory final sets."""
        base = completed_payload()
        cases = (
            ("not completed", changed(base, ("status",), "live")),
            ("winner missing", changed(base, ("winner",), None)),
            ("winner bool", changed(base, ("winner",), True)),
            ("winner invalid", changed(base, ("winner",), 3)),
            ("winner contradicts score", changed(base, ("winner",), 2)),
            ("sets contradict games", changed(base, ("score", "sets"), [2, 0])),
            ("illegal final set", changed(base, ("score", "games"), [[6, 3, 8], [4, 6, 6]])),
            ("unfinished normal set", changed(base, ("score", "games"), [[6, 3, 5], [4, 6, 5]])),
            ("normal withdrawal", changed(base, ("withdrew",), 2)),
        )
        for label, payload in cases:
            with self.subTest(label=label), self.assertRaises(TerminalEvidenceError):
                derive_terminal_evidence(enrolled(), payload, received_at=RECEIVED_AT)

    def test_retirement_requires_opposite_withdrawer_and_allows_one_partial_final_set(self) -> None:
        """Retirement must use provider withdrawal evidence, not infer a winner from an incomplete score."""
        payload = completed_payload(
            event_status="Retired",
            winner=2,
            withdrew=1,
            score={
                "sets": [1, 0],
                "games": [[6, 2], [4, 1]],
                "points": ["30", "15"],
                "server": 1,
                "is_tiebreak": False,
                "timestamp": "2026-08-07T13:30:00Z",
            },
        )

        result = derive_terminal_evidence(enrolled(), payload, received_at=RECEIVED_AT)

        self.assertEqual(
            result.evidence.final_sets,
            (FinalSetScore(6, 4, PlayerSide.A), FinalSetScore(2, 1, None)),
        )
        self.assertEqual(
            (result.evidence.event_status, result.evidence.winner, result.evidence.withdrew),
            (TerminalEventStatus.RETIRED, PlayerSide.B, PlayerSide.A),
        )
        for label, bad in (
            ("missing withdrawer", changed(payload, ("withdrew",), None)),
            ("winner withdrew", changed(payload, ("withdrew",), 2)),
            ("partial set before completed set", changed(payload, ("score", "games"), [[2, 6], [1, 4]])),
        ):
            with self.subTest(label=label), self.assertRaises(TerminalEvidenceError):
                derive_terminal_evidence(enrolled(), bad, received_at=RECEIVED_AT)

    def test_walkover_requires_no_play_and_an_explicit_opposite_withdrawer(self) -> None:
        """A walkover with played games or no withdrawer is ambiguous terminal evidence."""
        payload = completed_payload(
            event_status="Walk Over",
            winner=2,
            withdrew=1,
            score={
                "sets": [0, 0], "games": [[], []], "points": [None, None],
                "server": None, "is_tiebreak": False,
                "timestamp": "2026-08-07T13:30:00Z",
            },
        )

        result = derive_terminal_evidence(enrolled(), payload, received_at=RECEIVED_AT)

        self.assertEqual(result.evidence.final_sets, ())
        self.assertEqual(result.evidence.event_status, TerminalEventStatus.WALK_OVER)
        for label, bad in (
            ("played score", changed(payload, ("score", "games"), [[1], [0]])),
            ("nonzero sets", changed(payload, ("score", "sets"), [1, 0])),
            ("missing withdrawer", changed(payload, ("withdrew",), None)),
        ):
            with self.subTest(label=label), self.assertRaises(TerminalEvidenceError):
                derive_terminal_evidence(enrolled(), bad, received_at=RECEIVED_AT)

    def test_cancelled_postponed_interrupted_and_unknown_endings_are_rejected(self) -> None:
        """Paused, void, and unknown states must never become a completed winner label."""
        for event_status in ("Cancelled", "Postponed", "Interrupted", "retired", "Unknown"):
            with self.subTest(event_status=event_status), self.assertRaises(TerminalEvidenceError):
                derive_terminal_evidence(
                    enrolled(), completed_payload(event_status=event_status), received_at=RECEIVED_AT,
                )

    def test_provider_and_receipt_clocks_must_be_aware_and_causal(self) -> None:
        """Naive or future provider clocks would make terminal ordering non-replayable."""
        naive_score = dict(completed_payload()["score"])  # type: ignore[arg-type]
        naive_score["timestamp"] = "2026-08-07T13:30:00"
        with self.assertRaises(TerminalEvidenceError):
            derive_terminal_evidence(enrolled(), completed_payload(score=naive_score), received_at=RECEIVED_AT)
        with self.assertRaises(TerminalEvidenceError):
            derive_terminal_evidence(enrolled(), completed_payload(), received_at=RECEIVED_AT.replace(tzinfo=None))
        with self.assertRaises(TerminalEvidenceError):
            derive_terminal_evidence(enrolled(), completed_payload(), received_at=PROVIDER_AT - timedelta(seconds=1))

    def test_malformed_payloads_and_noncanonical_values_fail_closed(self) -> None:
        """Malformed provider data must fail before creating either evidence record."""
        cases: tuple[object, ...] = (
            None,
            [],
            {"id": 123},
            completed_payload(score=None),
            changed(completed_payload(), ("score", "points"), [None]),
            changed(completed_payload(), ("score", "server"), True),
            {**completed_payload(), "untrusted": float("nan")},
            {1: "non-string key", **completed_payload()},
        )
        for payload in cases:
            with self.subTest(payload_type=type(payload).__name__), self.assertRaises(TerminalEvidenceError):
                derive_terminal_evidence(enrolled(), payload, received_at=RECEIVED_AT)

    def test_evidence_contract_rejects_post_derivation_tampering(self) -> None:
        """Changing a derived winner or digest while retaining its IDs must invalidate the record."""
        evidence = derive_terminal_evidence(enrolled(), completed_payload(), received_at=RECEIVED_AT).evidence
        with self.assertRaises(TerminalEvidenceError):
            replace(evidence, winner=PlayerSide.B)
        with self.assertRaises(TerminalEvidenceError):
            replace(evidence, raw_payload_digest="f" * 64)


if __name__ == "__main__":
    unittest.main()
