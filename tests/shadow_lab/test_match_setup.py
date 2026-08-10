from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from inci_shadow_lab.canonical import canonical_json_bytes, digest, to_primitive
from inci_shadow_lab.contracts import Binding, MarketBook
from inci_shadow_lab.kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
from inci_shadow_lab.live_tennis import LiveTennisMatch, normalize_enrollment_match
from inci_shadow_lab.match_setup import (
    MatchProposal,
    WorkspaceManifest,
    approve_proposal,
    load_approved_workspace,
)
from inci_shadow_lab.operator_io import (
    OperatorJsonError,
    load_match_proposal,
    load_workspace_manifest,
    write_operator_json,
)
from inci_shadow_lab.store import JsonlStore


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


def approved_generation_root(approved: object) -> Path:
    return approved.state_root.parent  # type: ignore[union-attr]


def canonical_envelope_with_payload(path: Path, payload: dict[str, object]) -> None:
    envelope = json.loads(path.read_text(encoding="ascii"))
    assert isinstance(envelope, dict)
    envelope["payload"] = payload
    envelope["payload_digest"] = digest(
        "operator_json_payload", {"kind": envelope["kind"], "payload": payload},
    )
    path.write_bytes(canonical_json_bytes(envelope) + b"\n")


def populate_runtime_journal(approved: object) -> None:
    """Persist one replayable runtime start using the approved immutable inputs."""
    from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
    from inci_shadow_lab.paper_broker import PaperBroker
    from inci_shadow_lab.runtime import ShadowRuntime

    binding = approved.binding  # type: ignore[union-attr]
    proposal_value = approved.proposal  # type: ignore[union-attr]
    state_root = approved.state_root  # type: ignore[union-attr]
    runtime = ShadowRuntime(
        store=JsonlStore(state_root),
        binding=binding,
        prematch_artifact=approved.prematch,  # type: ignore[union-attr]
        adaptive_artifact=approved.adaptive,  # type: ignore[union-attr]
        trade_value_artifact=approved.trade_value,  # type: ignore[union-attr]
        broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)),
        horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
        settlement_labeler=SettlementLabeler(),
        sleep=lambda _seconds: None,
        clock=lambda: binding.scheduled_at + timedelta(seconds=1),
    )
    runtime.start(LiveTennisMatch(
        binding.match_id,
        proposal_value.tour.lower(),
        binding.player_a_id,
        binding.player_a_name,
        binding.player_b_id,
        binding.player_b_name,
        3,
        "live",
        proposal_value.surface.lower(),
        binding.scheduled_at,
    ))
    runtime.store.close()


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
                    "current-approval.json",
                    f"approvals/{manifest.manifest_digest}/binding.json",
                    f"approvals/{manifest.manifest_digest}/artifacts/bootstrap-prematch.json",
                    f"approvals/{manifest.manifest_digest}/artifacts/bootstrap-adaptive.json",
                    f"approvals/{manifest.manifest_digest}/artifacts/bootstrap-trade.json",
                    f"approvals/{manifest.manifest_digest}/run-manifest.json",
                    f"approvals/{manifest.manifest_digest}/state/identity.json",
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
            self.assertTrue((approved.state_root / "raw").is_dir())
            self.assertTrue((approved.state_root / "derived").is_dir())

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
            manifest_path = approved_generation_root(load_approved_workspace(workspace)) / "run-manifest.json"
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
            (approved_generation_root(load_approved_workspace(workspace)) / "artifacts" / "unreviewed.json").write_text("{}", encoding="ascii")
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
            generation = approved_generation_root(approved)
            write_operator_json(generation / "binding.json", forged_binding)
            write_operator_json(generation / "run-manifest.json", forged_manifest)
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

    def test_approval_never_renames_away_the_canonical_workspace_root(self) -> None:
        """A crash must leave the old pointer-visible workspace in place, never an absent root."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            real_replace = os.replace

            def refuse_root_move(source: Path | str, target: Path | str) -> None:
                if Path(source) == workspace:
                    raise OSError("workspace root must remain visible")
                real_replace(source, target)

            with patch("inci_shadow_lab.match_setup.os.replace", side_effect=refuse_root_move):
                approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            self.assertTrue(workspace.is_dir())
            self.assertEqual(load_approved_workspace(workspace).manifest.reviewed_by, "reviewer-17")

    def test_pointer_write_failure_leaves_only_an_ignored_generation_until_retry(self) -> None:
        """A durable orphan must not become approval until the one pointer commit succeeds."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            original = write_operator_json

            def fail_pointer(path: Path | str, typed_value: object, **_kwargs: object) -> None:
                if Path(path).name == "current-approval.json":
                    raise OSError("injected pointer failure")
                original(path, typed_value)

            with patch("inci_shadow_lab.operator_io.write_operator_json", side_effect=fail_pointer):
                with self.assertRaisesRegex(OSError, "injected pointer failure"):
                    approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            self.assertFalse((workspace / "current-approval.json").exists())
            self.assertTrue(any((workspace / "approvals").iterdir()))
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)
            self.assertEqual(
                approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at).reviewed_by,
                "reviewer-17",
            )

    def test_pointer_temp_crash_does_not_pollute_the_workspace_root_or_block_retry(self) -> None:
        """A pre-rename pointer temp must be internal and an identical retry must commit it."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            original_mkstemp = tempfile.mkstemp
            original_replace = os.replace
            original_unlink = Path.unlink
            staged: list[Path] = []

            def capture_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
                descriptor, name = original_mkstemp(*args, **kwargs)
                staged.append(Path(name))
                return descriptor, name

            def fail_pointer_commit(source: Path | str, target: Path | str) -> None:
                if Path(target) == workspace / "current-approval.json":
                    raise OSError("injected pointer pre-rename crash")
                original_replace(source, target)

            def preserve_pointer_temp(path: Path, *args: object, **kwargs: object) -> None:
                if staged and path == staged[-1]:
                    raise OSError("injected crash cleanup loss")
                original_unlink(path, *args, **kwargs)

            with (
                patch("inci_shadow_lab.operator_io.tempfile.mkstemp", side_effect=capture_mkstemp),
                patch("inci_shadow_lab.operator_io.os.replace", side_effect=fail_pointer_commit),
                patch("pathlib.Path.unlink", new=preserve_pointer_temp),
            ):
                with self.assertRaisesRegex(OSError, "injected pointer pre-rename crash"):
                    approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            self.assertTrue(staged[-1].exists())
            self.assertNotEqual(staged[-1].parent, workspace)
            self.assertEqual(
                approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at).reviewed_by,
                "reviewer-17",
            )

    def test_approval_holds_one_workspace_lock_across_check_and_publication(self) -> None:
        """A competing reviewer must wait until the first reviewer has committed its pointer."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        entered = threading.Event()
        release = threading.Event()
        result: list[BaseException | object] = []
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            from inci_shadow_lab import match_setup

            original = match_setup._approval_artifacts

            def paused(*args: object, **kwargs: object) -> object:
                entered.set()
                self.assertTrue(release.wait(timeout=5))
                return original(*args, **kwargs)

            def approve_first() -> None:
                try:
                    result.append(approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at))
                except BaseException as error:
                    result.append(error)

            with patch("inci_shadow_lab.match_setup._approval_artifacts", side_effect=paused):
                worker = threading.Thread(target=approve_first)
                worker.start()
                self.assertTrue(entered.wait(timeout=5))
                lock_path = workspace.parent / ".match-41.approval.lock"
                descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(descriptor)
                release.set()
                worker.join(timeout=5)
            self.assertEqual(len(result), 1)
            self.assertNotIsInstance(result[0], BaseException)
            with self.assertRaises(ValueError):
                approve_proposal(workspace, value.proposal_digest, "other-reviewer", reviewed_at)

    def test_workspace_loader_rejects_a_foreign_valid_state_tree(self) -> None:
        """A state journal from another approval must not inherit this approval's models or binding."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first_workspace = root / "match-41-a"
            second_workspace = root / "match-41-b"
            value = proposal()
            write_operator_json(first_workspace / "proposal.json", value)
            write_operator_json(second_workspace / "proposal.json", value)
            approve_proposal(first_workspace, value.proposal_digest, "reviewer-a", reviewed_at)
            approve_proposal(second_workspace, value.proposal_digest, "reviewer-b", reviewed_at)
            first = load_approved_workspace(first_workspace)
            second = load_approved_workspace(second_workspace)
            shutil.rmtree(first.state_root)
            shutil.copytree(second.state_root, first.state_root)
            with self.assertRaises(ValueError):
                load_approved_workspace(first_workspace)

    def test_state_identity_stays_valid_when_replayable_runtime_evidence_grows(self) -> None:
        """Replayable runtime evidence must not change the immutable approval identity."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            manifest = approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            populate_runtime_journal(approved)
            self.assertEqual(load_approved_workspace(workspace).manifest.state_digest, manifest.state_digest)

    def test_workspace_loader_rejects_mixed_local_and_foreign_runtime_evidence(self) -> None:
        """The local sentinel cannot make another approval's derived evidence admissible."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first_workspace = root / "match-41-a"
            second_workspace = root / "match-41-b"
            value = proposal()
            write_operator_json(first_workspace / "proposal.json", value)
            write_operator_json(second_workspace / "proposal.json", value)
            approve_proposal(first_workspace, value.proposal_digest, "reviewer-a", reviewed_at)
            approve_proposal(second_workspace, value.proposal_digest, "reviewer-b", reviewed_at)
            first = load_approved_workspace(first_workspace)
            second = load_approved_workspace(second_workspace)
            populate_runtime_journal(first)
            populate_runtime_journal(second)
            shutil.rmtree(first.state_root / "derived")
            shutil.copytree(second.state_root / "derived", first.state_root / "derived")
            with self.assertRaises(ValueError):
                load_approved_workspace(first_workspace)

    def test_workspace_loader_rejects_runtime_evidence_without_its_binding(self) -> None:
        """Any nonempty runtime journal must retain the replay verifier's binding root."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            populate_runtime_journal(approved)
            (approved.state_root / "derived" / "derived_bindings.jsonl").unlink()
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_workspace_loader_rejects_unknown_runtime_evidence_streams(self) -> None:
        """The approval boundary must not silently admit an unreplayed journal stream."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            with JsonlStore(approved.state_root) as store:
                self.assertTrue(store.append("derived_unknown", {"record_id": "unknown-1"}))
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_workspace_loader_rejects_unreferenced_foreign_market_books(self) -> None:
        """Replay-valid unused books must still belong to one reviewed paper market."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            populate_runtime_journal(approved)
            with JsonlStore(approved.state_root) as store:
                self.assertTrue(store.append("raw_market_books", MarketBook(
                    record_id="foreign-book",
                    market_ticker="KXATP-26AUG10-OTHER",
                    captured_at=SCHEDULED + timedelta(minutes=1),
                    bids=(),
                    asks=(),
                    raw_digest="f" * 64,
                )))
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_workspace_loader_rejects_unreferenced_foreign_market_events(self) -> None:
        """Replay-valid unused Kalshi market rows must retain reviewed ticker and event identity."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            populate_runtime_journal(approved)
            with JsonlStore(approved.state_root) as store:
                self.assertTrue(store.append("raw_kalshi_markets", market(
                    "KXATP-26AUG10-OTHER",
                    event_ticker="KXATP-26AUG10-OTHER-EVENT",
                    captured_at=SCHEDULED + timedelta(minutes=1),
                )))
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_workspace_loader_rejects_unreferenced_market_rows_with_wrong_event(self) -> None:
        """An approved ticker cannot be reused as evidence for another Kalshi event."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            approved = load_approved_workspace(workspace)
            populate_runtime_journal(approved)
            with JsonlStore(approved.state_root) as store:
                self.assertTrue(store.append("raw_kalshi_markets", market(
                    value.player_a_ticker,
                    event_ticker="KXATP-26AUG10-OTHER-EVENT",
                    captured_at=SCHEDULED + timedelta(minutes=1),
                )))
            with self.assertRaises(ValueError):
                load_approved_workspace(workspace)

    def test_typed_proposal_loader_rejects_semantic_but_noncanonical_timestamps(self) -> None:
        """A digest-valid timestamp spelling must still be the one canonical spelling on disk."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proposal.json"
            write_operator_json(path, proposal())
            envelope = json.loads(path.read_text(encoding="ascii"))
            assert isinstance(envelope, dict) and isinstance(envelope["payload"], dict)
            payload = deepcopy(envelope["payload"])
            payload["prepared_at"] = "2026-08-10T18:00:00Z"
            canonical_envelope_with_payload(path, payload)
            with self.assertRaises(OperatorJsonError):
                load_match_proposal(path)

    def test_typed_manifest_loader_rejects_semantic_but_noncanonical_timestamps(self) -> None:
        """Manifest time spellings must be canonical before they become a local approval boundary."""
        reviewed_at = PREPARED + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "match-41"
            value = proposal()
            write_operator_json(workspace / "proposal.json", value)
            approve_proposal(workspace, value.proposal_digest, "reviewer-17", reviewed_at)
            path = approved_generation_root(load_approved_workspace(workspace)) / "run-manifest.json"
            envelope = json.loads(path.read_text(encoding="ascii"))
            assert isinstance(envelope, dict) and isinstance(envelope["payload"], dict)
            payload = deepcopy(envelope["payload"])
            payload["reviewed_at"] = "2026-08-10T18:01:00Z"
            canonical_envelope_with_payload(path, payload)
            with self.assertRaises(OperatorJsonError):
                load_workspace_manifest(path)


if __name__ == "__main__":
    unittest.main()
