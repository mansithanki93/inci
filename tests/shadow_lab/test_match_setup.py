from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from inci_shadow_lab.canonical import to_primitive
from inci_shadow_lab.contracts import Binding
from inci_shadow_lab.kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
from inci_shadow_lab.live_tennis import LiveTennisMatch, normalize_enrollment_match
from inci_shadow_lab.match_setup import (
    MatchProposal,
    WorkspaceManifest,
    approve_proposal,
    load_approved_workspace,
)
from inci_shadow_lab.operator_io import OperatorJsonError, write_operator_json


UTC = timezone.utc
PREPARED = datetime(2026, 8, 10, 18, 0, tzinfo=UTC)
SCHEDULED = PREPARED + timedelta(hours=2)


def enrollment_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "lt-match-41",
        "tour": "atp",
        "surface": "hard",
        "scheduled_time": SCHEDULED.isoformat().replace("+00:00", "Z"),
        "status": "upcoming",
        "is_doubles": False,
        "format": "BO3",
        "round": "Quarterfinal",
        "round_code": "QF",
        "players": {
            "p1": {"id": "lt-player-a", "name": "Ada Ace"},
            "p2": {"id": "lt-player-b", "name": "Bea Break"},
        },
    }
    payload.update(overrides)
    return payload


def enrolled_match() -> object:
    match = normalize_enrollment_match(enrollment_payload())
    assert match is not None
    return match


def market(
    ticker: str,
    *,
    event_ticker: str = "KXATP-26AUG10-ADA-BEA",
    captured_at: datetime = PREPARED - timedelta(seconds=1),
    lifecycle: str = "active",
    settlement: KalshiSettlement | None = None,
) -> KalshiMarket:
    return KalshiMarket(
        record_id=f"market-{ticker}",
        market_ticker=ticker,
        event_ticker=event_ticker,
        lifecycle=lifecycle,
        captured_at=captured_at,
        settlement=settlement or KalshiSettlement(SettlementState.UNRESOLVED, None, None),
        source_digest="a" * 64 if ticker.endswith("ADA") else "b" * 64,
    )


def proposal(**overrides: object) -> MatchProposal:
    values: dict[str, object] = {
        "enrollment": enrolled_match(),
        "provider_id_namespace": "livetennisapi:v1",
        "model_id_namespace": "historical-csv-v1",
        "model_player_a_id": "historical-ada",
        "model_player_b_id": "historical-bea",
        "player_a_ticker": "KXATP-26AUG10-ADA",
        "player_b_ticker": "KXATP-26AUG10-BEA",
        "player_a_market": market("KXATP-26AUG10-ADA"),
        "player_b_market": market("KXATP-26AUG10-BEA"),
        "prepared_at": PREPARED,
    }
    values.update(overrides)
    return MatchProposal.create(**values)  # type: ignore[arg-type]


class MatchProposalTests(unittest.TestCase):
    def test_create_binds_exact_identity_orientation_and_neutral_paper_metadata(self) -> None:
        """Changing any reviewed identity must produce a different fail-closed proposal."""
        value = proposal()
        self.assertEqual(value.provider_id_namespace, "livetennisapi:v1")
        self.assertEqual(value.model_id_namespace, "historical-csv-v1")
        self.assertEqual((value.match_id, value.player_a_id, value.player_b_id), ("lt-match-41", "lt-player-a", "lt-player-b"))
        self.assertEqual((value.model_player_a_id, value.model_player_b_id), ("historical-ada", "historical-bea"))
        self.assertEqual((value.player_a_ticker, value.player_b_ticker), ("KXATP-26AUG10-ADA", "KXATP-26AUG10-BEA"))
        self.assertEqual(value.event_ticker, "KXATP-26AUG10-ADA-BEA")
        self.assertEqual((value.claim_status, value.edge_claim, value.mode), ("NO_EDGE_CLAIM", False, "paper"))
        self.assertEqual(value.scheduled_at, SCHEDULED)
        self.assertLess(value.prepared_at, value.scheduled_at)

    def test_record_and_digest_are_deterministic_and_round_trip_canonically(self) -> None:
        """A noncanonical proposal would make human review and approval non-reproducible."""
        first, second = proposal(), proposal()
        self.assertEqual(first.record_id, second.record_id)
        self.assertEqual(first.proposal_digest, second.proposal_digest)
        serialized = to_primitive(first)
        self.assertEqual(MatchProposal.from_dict(serialized), first)
        self.assertEqual(to_primitive(MatchProposal.from_dict(serialized)), serialized)

    def test_create_rejects_swapped_cross_event_malformed_settled_or_late_evidence(self) -> None:
        """Accepting ambiguous or post-start evidence would defeat reviewed pre-start binding."""
        cases = (
            ("swapped", {"player_a_market": market("KXATP-26AUG10-BEA"), "player_b_market": market("KXATP-26AUG10-ADA")}),
            ("cross event", {"player_b_market": market("KXATP-26AUG10-BEA", event_ticker="OTHER-EVENT")}),
            ("duplicate orientation", {"player_b_ticker": "KXATP-26AUG10-ADA", "player_b_market": market("KXATP-26AUG10-ADA")}),
            ("capture after preparation", {"player_a_market": market("KXATP-26AUG10-ADA", captured_at=PREPARED + timedelta(seconds=1))}),
            ("prepared at start", {"prepared_at": SCHEDULED}),
            ("settled", {"player_a_market": market("KXATP-26AUG10-ADA", lifecycle="finalized", settlement=KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), PREPARED - timedelta(seconds=1))) }),
            ("wrong provider namespace", {"provider_id_namespace": "other:v1"}),
            ("wrong model namespace", {"model_id_namespace": "other:v1"}),
        )
        for name, values in cases:
            with self.subTest(name=name), self.assertRaises(ValueError):
                proposal(**values)
        with self.assertRaises(ValueError):
            MatchProposal.from_dict({"record_id": "bad"})
        completed = LiveTennisMatch(
            "lt-match-41", "atp", "lt-player-a", "Ada Ace", "lt-player-b", "Bea Break",
            3, "completed", "hard", SCHEDULED,
        )
        with self.assertRaises(ValueError):
            proposal(enrollment=completed)

    def test_proposal_requires_upcoming_enrollment_proof_not_a_generic_live_match(self) -> None:
        """A generic/live match object lacks durable proof that setup happened before first serve."""
        enrolled = enrolled_match()
        self.assertNotIsInstance(enrolled, LiveTennisMatch)
        live = LiveTennisMatch(
            "lt-match-41", "atp", "lt-player-a", "Ada Ace", "lt-player-b", "Bea Break",
            3, "live", "hard", SCHEDULED,
        )
        with self.assertRaises(ValueError):
            proposal(enrollment=live)
        live_payload = enrollment_payload(status="live")
        live_enrollment = normalize_enrollment_match(live_payload)
        self.assertIsNotNone(live_enrollment)
        assert live_enrollment is not None
        with self.assertRaises(ValueError):
            proposal(enrollment=live_enrollment)

    def test_round_trip_rejects_missing_false_or_forged_enrollment_eligibility(self) -> None:
        """Removing the provider-bound main-draw/singles proof would admit a generic match shape."""
        serialized = to_primitive(proposal())
        assert isinstance(serialized, dict)
        for name, mutator in (
            ("missing singles", lambda row: row["enrollment"].pop("singles")),
            ("false main draw", lambda row: row["enrollment"].__setitem__("main_draw", False)),
            ("forged proof", lambda row: row["enrollment"].__setitem__("eligibility_digest", "0" * 64)),
        ):
            candidate = deepcopy(serialized)
            with self.subTest(name=name), self.assertRaises(ValueError):
                mutator(candidate)
                MatchProposal.from_dict(candidate)

    def test_proposal_is_frozen_and_has_no_secret_representable_field(self) -> None:
        """A setup record must not retain mutable or credential-bearing state."""
        value = proposal()
        with self.assertRaises(FrozenInstanceError):
            value.mode = "live"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            MatchProposal.create(
                enrollment=enrolled_match(), provider_id_namespace="livetennisapi:v1",
                model_id_namespace="historical-csv-v1", model_player_a_id="historical-ada",
                model_player_b_id="historical-bea", player_a_ticker="KXATP-26AUG10-ADA",
                player_b_ticker="KXATP-26AUG10-BEA", player_a_market=market("KXATP-26AUG10-ADA"),
                player_b_market=market("KXATP-26AUG10-BEA"), prepared_at=PREPARED,
                secret="must-not-fit",  # type: ignore[call-arg]
            )
        self.assertNotIn("secret", asdict(value))
        self.assertNotIn("secret", to_primitive(value))


class ProposalApprovalTests(unittest.TestCase):
    def test_approval_publishes_one_scoped_neutral_paper_workspace(self) -> None:
        """A changed proposal identity must never become a partially configured paper run."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            write_operator_json(workspace / "proposal.json", proposal())

            manifest = approve_proposal(
                workspace, proposal().proposal_digest, "reviewer-17", reviewed_at,
            )
            approved = load_approved_workspace(workspace)

            self.assertEqual(manifest, approved.manifest)
            self.assertEqual(
                {path.relative_to(workspace).as_posix() for path in workspace.rglob("*") if path.is_file()},
                {
                    "proposal.json",
                    "binding.json",
                    "artifacts/bootstrap-prematch.json",
                    "artifacts/bootstrap-adaptive.json",
                    "artifacts/bootstrap-trade.json",
                    "run-manifest.json",
                },
            )
            self.assertEqual(approved.binding.reviewed_by, "reviewer-17")
            self.assertEqual(approved.binding.reviewed_at, reviewed_at)
            self.assertEqual(approved.binding.scheduled_at, SCHEDULED)
            self.assertEqual(
                (approved.binding.provider_id_namespace, approved.binding.match_id),
                ("livetennisapi:v1", "lt-match-41"),
            )
            self.assertEqual(
                (manifest.event_ticker, manifest.player_a_ticker, manifest.player_b_ticker),
                ("KXATP-26AUG10-ADA-BEA", "KXATP-26AUG10-ADA", "KXATP-26AUG10-BEA"),
            )
            self.assertEqual(
                (approved.binding.model_id_namespace, approved.binding.model_player_a_id, approved.binding.model_player_b_id),
                ("historical-csv-v1", "historical-ada", "historical-bea"),
            )
            self.assertEqual(
                (approved.prematch.cutoff, approved.adaptive.cutoff, approved.trade_value.cutoff),
                (reviewed_at, reviewed_at, reviewed_at),
            )
            self.assertEqual(
                (approved.prematch.training_kind, approved.adaptive.training_kind, approved.trade_value.training_kind),
                ("bootstrap", "bootstrap", "bootstrap"),
            )
            self.assertEqual(
                (approved.prematch.claim_status, approved.adaptive.claim_status, approved.trade_value.claim_status),
                ("NO_EDGE_CLAIM", "NO_EDGE_CLAIM", "NO_EDGE_CLAIM"),
            )
            self.assertEqual(
                (approved.prematch.edge_claim, approved.adaptive.edge_claim, approved.trade_value.edge_claim),
                (False, False, False),
            )
            self.assertEqual(
                tuple(rating.player_id for rating in approved.prematch.ratings),
                ("historical-ada", "historical-bea"),
            )
            self.assertEqual(approved.prematch.supported_tour_surfaces, (("ATP", "HARD"),))
            self.assertTrue((workspace / "state" / "raw").is_dir())
            self.assertTrue((workspace / "state" / "derived").is_dir())

    def test_approval_requires_exact_prestart_digest_and_is_idempotent_only_for_the_same_review(self) -> None:
        """Changing the digest, cutoff, or reviewer must not silently replace an approved run."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            with self.assertRaises(ValueError):
                approve_proposal(workspace, "0" * 64, "reviewer-17", reviewed_at)
            with self.assertRaises(ValueError):
                approve_proposal(workspace, value.proposal_digest, "reviewer-17", SCHEDULED)

            first = approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            self.assertEqual(
                approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at),
                first,
            )
            with self.assertRaises(ValueError):
                approve_proposal(workspace, value.proposal_digest, "other-reviewer", reviewed_at)

    def test_workspace_loader_refuses_noncanonical_tampered_or_escaped_artifact_paths(self) -> None:
        """A manifest must not redirect local paper execution outside its approved workspace."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            manifest_path = workspace / "run-manifest.json"
            data = manifest_path.read_bytes()
            manifest_path.write_bytes(data.replace(b"bootstrap-trade.json", b"../outside-trade.json"))
            with self.assertRaises(OperatorJsonError):
                load_approved_workspace(workspace)

    def test_workspace_loader_refuses_extra_artifacts_outside_the_canonical_manifest(self) -> None:
        """An unpinned file could otherwise be mistaken for a runnable model by a later command."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            (workspace / "artifacts" / "unreviewed.json").write_text("{}", encoding="ascii")
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_workspace_loader_rechecks_binding_market_orientation_against_the_proposal(self) -> None:
        """A re-signed binding with another market must not reuse the proposal's player identity."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            forged_binding = Binding.create(
                provider_id_namespace=value.provider_id_namespace,
                match_id=value.match_id,
                player_a_id=value.player_a_id,
                player_a_name=value.player_a_name,
                player_b_id=value.player_b_id,
                player_b_name=value.player_b_name,
                model_id_namespace=value.model_id_namespace,
                model_player_a_id=value.model_player_a_id,
                model_player_b_id=value.model_player_b_id,
                tour=value.tour,
                surface=value.surface,
                scheduled_at=value.scheduled_at,
                event_ticker=value.event_ticker,
                player_a_ticker="KXATP-26AUG10-OTHER",
                player_b_ticker=value.player_b_ticker,
                reviewed_at=reviewed_at,
                reviewed_by="reviewer-17",
            )
            forged_manifest = WorkspaceManifest.create(
                proposal=value,
                binding=forged_binding,
                prematch=approved.prematch,
                adaptive=approved.adaptive,
                trade_value=approved.trade_value,
            )
            write_operator_json(workspace / "binding.json", forged_binding)
            write_operator_json(workspace / "run-manifest.json", forged_manifest)
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_approval_failure_leaves_no_approved_files(self) -> None:
        """A publication failure must not leave a binding or model artifact that could be run later."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            with patch(
                "inci_shadow_lab.operator_io.write_operator_json",
                side_effect=OSError("injected publication failure"),
            ):
                with self.assertRaisesRegex(OSError, "injected publication failure"):
                    approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            self.assertEqual({path.name for path in workspace.iterdir()}, {"proposal.json"})


if __name__ == "__main__":
    unittest.main()
