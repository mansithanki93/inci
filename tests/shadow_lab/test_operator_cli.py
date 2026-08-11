from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from inci_shadow_lab.adaptive import bootstrap_adaptive_artifact
from inci_shadow_lab.canonical import canonical_json
from inci_shadow_lab.cli import main
from inci_shadow_lab.contracts import Binding
from inci_shadow_lab.prematch import bootstrap_artifact
from inci_shadow_lab.training import bootstrap_trade_value_artifact


UTC = timezone.utc
START = datetime(2026, 8, 7, 12, tzinfo=UTC)


def binding(*, scheduled_at: datetime = START) -> Binding:
    return Binding.create(
        provider_id_namespace="livetennisapi:v1",
        match_id="match-1",
        player_a_id="a",
        player_a_name="Player A",
        player_b_id="b",
        player_b_name="Player B",
        model_id_namespace="historical-csv-v1",
        model_player_a_id="a",
        model_player_b_id="b",
        tour="ATP",
        surface="HARD",
        scheduled_at=scheduled_at,
        event_ticker="EVENT-1",
        player_a_ticker="A-YES",
        player_b_ticker="B-YES",
        reviewed_at=START - timedelta(days=1),
        reviewed_by="operator",
    )


def match_payload(*, status: str = "live") -> dict[str, object]:
    return {
        "id": "match-1",
        "tour": "atp",
        "surface": "hard",
        "scheduled_time": "2026-08-07T12:00:00Z",
        "status": status,
        "is_doubles": False,
        "format": "BO3",
        "players": {
            "p1": {"id": "a", "name": "Player A"},
            "p2": {"id": "b", "name": "Player B"},
        },
        "round": "Quarterfinal",
        "round_code": "QF",
    }


class _Response:
    status_code = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.closed = False

    def iter_content(self, chunk_size: int):
        del chunk_size
        yield self._body

    def close(self) -> None:
        self.closed = True


class _Session:
    def __init__(self) -> None:
        self.trust_env = True
        self.closed = False

    def get(self, *args, **kwargs):
        del args, kwargs
        return _Response({})

    def close(self) -> None:
        self.closed = True


class _RouteSession:
    def __init__(self, payloads: list[object]) -> None:
        self.payloads = list(payloads)
        self.urls: list[str] = []

    def get(self, url: str, **kwargs):
        del kwargs
        self.urls.append(url)
        if not self.payloads:
            raise AssertionError("unexpected GET")
        return _Response(self.payloads.pop(0))


class _Time:
    def __init__(self) -> None:
        self.elapsed = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> datetime:
        return START + timedelta(seconds=60 + self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds


class _TimedRouteSession(_RouteSession):
    def __init__(self, payloads: list[object], timer: _Time, latency: float) -> None:
        super().__init__(payloads)
        self.timer = timer
        self.latency = latency
        self.starts: list[float] = []

    def get(self, url: str, **kwargs):
        self.starts.append(self.timer.elapsed)
        self.timer.elapsed += self.latency
        return super().get(url, **kwargs)


class _StepClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        current = self.value
        self.value += timedelta(microseconds=1)
        return current


def _approval_services(
    value: datetime = START - timedelta(days=1) + timedelta(minutes=1),
):
    from inci_shadow_lab.operator import OperatorServices

    return OperatorServices(clock=_StepClock(value))


def _operator_files(root: Path) -> tuple[Path, Path, Path, Path]:
    from inci_shadow_lab.operator_io import write_operator_json

    paths = (
        root / "binding.json", root / "prematch.json",
        root / "adaptive.json", root / "trade.json",
    )
    values = (
        binding(),
        bootstrap_artifact(
            cutoff=START - timedelta(days=2),
            supported_players=(("ATP", "a"), ("ATP", "b")),
            supported_surfaces=("HARD",),
        ),
        bootstrap_adaptive_artifact(cutoff=START - timedelta(days=2)),
        bootstrap_trade_value_artifact(cutoff=START - timedelta(days=2)),
    )
    for path, value in zip(paths, values, strict=True):
        write_operator_json(path, value)
    return paths


def _prepared_workspace(root: Path) -> tuple[object, _RouteSession, _RouteSession]:
    """Create a real proposal through the callback-free public CLI boundary."""
    from inci_shadow_lab.operator import OperatorServices
    from inci_shadow_lab.operator_io import load_match_proposal

    live = _RouteSession([match_payload(status="upcoming")])
    kalshi = _RouteSession([
        _active_market_payload("A-YES"), _active_market_payload("B-YES"),
    ])
    services = OperatorServices(
        live_session=live,
        kalshi_session=kalshi,
        clock=_StepClock(START - timedelta(days=1)),
        quota_root=(root.parent / "provider-quota").resolve(strict=False),
    )
    with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=True):
        code = main([
            "prepare-match", "--workspace", str(root), "--match-id", "match-1",
            "--model-player-a-id", "a", "--model-player-b-id", "b",
            "--player-a-ticker", "A-YES", "--player-b-ticker", "B-YES",
        ], stdout=StringIO(), services=services)
    if code != 0:
        raise AssertionError("prepare-match failed")
    return load_match_proposal(root / "proposal.json"), live, kalshi


def _approved_workspace(root: Path) -> object:
    proposal, _live, _kalshi = _prepared_workspace(root)
    from inci_shadow_lab.match_setup import load_approved_workspace

    code = main([
        "approve-match", "--workspace", str(root),
        "--proposal-digest", proposal.proposal_digest,  # type: ignore[attr-defined]
        "--reviewed-by", "operator",
    ], stdout=StringIO(), services=_approval_services())
    if code != 0:
        raise AssertionError("approve-match failed")
    return load_approved_workspace(root)


def _trained_approval_files(
    root: Path,
) -> tuple[Path, Path, object, object]:
    from inci_shadow_lab.operator_io import write_operator_json
    from tests.shadow_lab.test_match_setup import trained_prematch, trained_result

    root.mkdir(parents=True, exist_ok=True)
    prematch = trained_prematch(
        cutoff=START - timedelta(days=2),
        player_a_id="a",
        player_b_id="b",
    )
    result = trained_result()
    prematch_path = root / "prematch.json"
    result_path = root / "training-result.json"
    write_operator_json(prematch_path, prematch)
    write_operator_json(result_path, result)
    return prematch_path, result_path, prematch, result


def _book_payload() -> dict[str, object]:
    return {
        "orderbook_fp": {
            "yes_dollars": [["0.4500", "5.00"]],
            "no_dollars": [["0.4500", "5.00"]],
        },
    }


def _collect_fixture(root: Path, timer: _Time) -> tuple[Path, Path]:
    from inci_shadow_lab.operator import OperatorServices

    workspace = root / "workspace"
    approved = _approved_workspace(workspace)
    first_score = {
        "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
        "games": [[0], [0]], "points": ["0", "0"], "server": 1,
        "is_tiebreak": False,
    }
    second_score = {**first_score, "timestamp": "2026-08-07T12:00:30Z", "points": ["15", "0"]}
    kalshi_evidence: list[object] = []
    for index in range(2):
        kalshi_evidence.extend((
            _book_payload(), _book_payload(),
            _active_market_payload("A-YES"), _active_market_payload("B-YES"),
        ))
        if index == 1:
            kalshi_evidence.extend((_book_payload(), _book_payload()))
    services = OperatorServices(
        live_session=_RouteSession([match_payload(), first_score, second_score]),
        kalshi_session=_RouteSession(kalshi_evidence),
        clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
    )
    with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
        main([
            "collect", "--workspace", str(workspace), "--poll-count", "2",
            "--latency-ms", "1000", "--post-roll-seconds", "0",
        ], stdout=StringIO(), services=services)
    return approved.state_root, workspace  # type: ignore[attr-defined]


def _completed_payload() -> dict[str, object]:
    return {
        **match_payload(status="completed"),
        "tournament": "Synthetic Open",
        "tournament_id": "synthetic-open-atp",
        "indoor": False,
        "event_status": None,
        "score": {
            "sets": [2, 0], "games": [[6, 6], [4, 3]],
            "points": [None, None], "server": None, "is_tiebreak": False,
            "timestamp": "2026-08-07T12:01:31Z",
        },
        "winner": 1,
        "withdrew": None,
    }


def _market_payload(ticker: str, *, result: str, value: str) -> dict[str, object]:
    return {
        "market": {
            "ticker": ticker, "event_ticker": "EVENT-1", "market_type": "binary",
            "status": "finalized", "result": result, "settlement_value_dollars": value,
            "settlement_ts": "2026-08-07T12:01:31Z",
        },
    }


def _active_market_payload(ticker: str) -> dict[str, object]:
    return {
        "market": {
            "ticker": ticker, "event_ticker": "EVENT-1",
            "market_type": "binary", "status": "active",
        },
    }


def _complete_training_store(root: Path, index: int, model_artifacts: tuple[object, object, object]) -> None:
    from decimal import Decimal
    from inci_shadow_lab.contracts import BookLevel, MarketBook, PlayerSide, Score
    from inci_shadow_lab.kalshi_public import KalshiMarket, KalshiSettlement, SettlementState
    from inci_shadow_lab.labels import HorizonLabeler, SettlementLabeler
    from inci_shadow_lab.live_tennis import LiveTennisMatch, LiveTennisScore
    from inci_shadow_lab.paper_broker import PaperBroker
    from inci_shadow_lab.runtime import ShadowRuntime
    from inci_shadow_lab.store import JsonlStore

    at = START + timedelta(days=index)
    match_id = f"training-{index}"
    live_match = LiveTennisMatch(match_id, "atp", "a", "Player A", "b", "Player B", 3, "live", "hard", at)
    reviewed = Binding.create(
        provider_id_namespace="livetennisapi:v1", match_id=match_id,
        player_a_id="a", player_a_name="Player A", player_b_id="b", player_b_name="Player B",
        model_id_namespace="historical-csv-v1", model_player_a_id="a", model_player_b_id="b",
        tour="ATP", surface="HARD", scheduled_at=at, event_ticker=f"EVENT-{index}",
        player_a_ticker=f"A-{index}", player_b_ticker=f"B-{index}",
        reviewed_at=START - timedelta(days=3), reviewed_by="operator",
    )
    prematch, adaptive, trade = model_artifacts
    runtime = ShadowRuntime(
        store=JsonlStore(root), binding=reviewed,
        prematch_artifact=prematch, adaptive_artifact=adaptive, trade_value_artifact=trade,
        broker=PaperBroker(latency=timedelta(0), max_staleness=timedelta(seconds=5)),
        horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
        settlement_labeler=SettlementLabeler(), sleep=lambda _: None,
        clock=lambda: at + timedelta(seconds=500),
    )
    runtime.start(live_match)

    def books(seconds: int, marker: str) -> tuple[MarketBook, MarketBook]:
        captured = at + timedelta(seconds=seconds)
        return tuple(
            MarketBook(
                f"{marker}-{ticker}", ticker, captured,
                (BookLevel(Decimal("0.45"), Decimal("5")),),
                (BookLevel(Decimal("0.55"), Decimal("5")),), raw * 64,
            )
            for ticker, raw in ((f"A-{index}", "a"), (f"B-{index}", "b"))
        )  # type: ignore[return-value]

    runtime.collect_once(
        LiveTennisScore(live_match, Score(0, 0, 0, 0, "0", "0", PlayerSide.A), at, at),
        raw_payload={"sample": 0}, books=books(0, "base"),
    )
    runtime.collect_once(
        LiveTennisScore(live_match, Score(0, 0, 0, 0, "15", "0", PlayerSide.A), at + timedelta(seconds=30), at + timedelta(seconds=30)),
        raw_payload={"sample": 1}, books=books(30, "decision"),
    )
    runtime.label_horizons(
        books=books(60, "h30") + books(90, "h60") + books(330, "h300"),
        as_of=at + timedelta(seconds=335),
    )
    markets = (
        KalshiMarket(
            f"market-a-{index}", f"A-{index}", f"EVENT-{index}", "finalized",
            at + timedelta(seconds=400),
            KalshiSettlement(SettlementState.FINALIZED, Decimal("1"), at + timedelta(seconds=390)),
            "c" * 64,
        ),
        KalshiMarket(
            f"market-b-{index}", f"B-{index}", f"EVENT-{index}", "finalized",
            at + timedelta(seconds=400),
            KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), at + timedelta(seconds=390)),
            "d" * 64,
        ),
    )
    terminal = {
        "id": match_id, "tournament": "Synthetic Open", "tour": "atp",
        "tournament_id": "synthetic-open-atp", "surface": "hard", "indoor": False,
        "format": "BO3", "round": "Quarterfinal", "round_code": "QF",
        "status": "completed", "event_status": None, "is_doubles": False,
        "scheduled_time": at.isoformat().replace("+00:00", "Z"),
        "players": {"p1": {"id": "a", "name": "Player A"}, "p2": {"id": "b", "name": "Player B"}},
        "score": {
            "sets": [2, 0], "games": [[6, 6], [4, 3]], "points": [None, None],
            "server": None, "is_tiebreak": False,
            "timestamp": (at + timedelta(seconds=390)).isoformat().replace("+00:00", "Z"),
        },
        "winner": 1, "withdrew": None,
    }
    runtime.reconcile_settlement(
        markets=markets, terminal_payload=terminal,
        terminal_received_at=at + timedelta(seconds=400),
    )
    runtime.store.close()


class DefaultTransportLifecycleTests(unittest.TestCase):
    def test_live_transport_owns_and_closes_safe_default_session(self) -> None:
        """Removing the default session would make the real CLI injection-only again."""
        from inci_shadow_lab import live_tennis_transport as module

        fake = _Session()
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(module._requests, "Session", return_value=fake):
                transport = module.LiveTennisTransport(
                    ledger_root=Path(directory).resolve(), api_key="provider-secret",
                )
                self.assertFalse(fake.trust_env)
                transport.close()
        self.assertTrue(fake.closed)

    def test_kalshi_default_session_is_credential_blind_and_context_owned(self) -> None:
        """Ambient netrc credentials must not enter the public GET-only transport."""
        from inci_shadow_lab import kalshi_public as module

        fake = _Session()
        with patch.object(module._requests, "Session", return_value=fake):
            with module.KalshiPublicTransport() as transport:
                self.assertIsInstance(transport, module.KalshiPublicTransport)
                self.assertFalse(fake.trust_env)
        self.assertTrue(fake.closed)


class StrictOperatorJsonTests(unittest.TestCase):
    def test_binding_and_artifacts_round_trip_with_digest_revalidation(self) -> None:
        """A loader that trusts JSON fields could silently accept a changed model or binding."""
        from inci_shadow_lab.operator_io import (
            load_adaptive_artifact,
            load_binding,
            load_prematch_artifact,
            load_trade_value_artifact,
            write_operator_json,
        )

        prematch = bootstrap_artifact(
            cutoff=START - timedelta(days=2),
            supported_players=(("ATP", "a"), ("ATP", "b")),
            supported_surfaces=("HARD",),
        )
        adaptive = bootstrap_adaptive_artifact(cutoff=START - timedelta(days=2))
        trade = bootstrap_trade_value_artifact(cutoff=START - timedelta(days=2))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = tuple(root / name for name in ("binding.json", "prematch.json", "adaptive.json", "trade.json"))
            for path, value in zip(paths, (binding(), prematch, adaptive, trade), strict=True):
                write_operator_json(path, value)
            self.assertEqual(load_binding(paths[0]), binding())
            self.assertEqual(load_prematch_artifact(paths[1]), prematch)
            self.assertEqual(load_adaptive_artifact(paths[2]), adaptive)
            self.assertEqual(load_trade_value_artifact(paths[3]), trade)

            tampered = json.loads(paths[2].read_text(encoding="utf-8"))
            tampered["payload"]["coefficients"][0] = "1"
            # Recompute the outer envelope hash: the model's own canonical
            # artifact digest must still reject the modified coefficient.
            from inci_shadow_lab.canonical import digest
            tampered["payload_digest"] = digest(
                "operator_json_payload",
                {"kind": tampered["kind"], "payload": tampered["payload"]},
            )
            paths[2].write_text(canonical_json(tampered) + "\n", encoding="ascii")
            with self.assertRaises(ValueError):
                load_adaptive_artifact(paths[2])

            ignored = json.loads(paths[1].read_text(encoding="ascii"))
            ignored["payload"]["supported_tour_surfaces"].append(["ignored"])
            ignored["payload_digest"] = digest(
                "operator_json_payload",
                {"kind": ignored["kind"], "payload": ignored["payload"]},
            )
            paths[1].write_text(canonical_json(ignored) + "\n", encoding="ascii")
            with self.assertRaises(ValueError):
                load_prematch_artifact(paths[1])

    def test_strict_loader_rejects_unknown_and_duplicate_json_fields(self) -> None:
        """Unknown or duplicated keys must not be interpreted differently by two readers."""
        from inci_shadow_lab.operator_io import load_binding, write_operator_json

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "binding.json"
            write_operator_json(path, binding())
            value = json.loads(path.read_text(encoding="utf-8"))
            value["unexpected"] = True
            path.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_binding(path)
            path.write_text('{"kind":"binding","kind":"binding","payload":{},"payload_digest":"' + "a" * 64 + '"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_binding(path)


class RealOperatorCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._shadow_state_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._shadow_state_directory.cleanup)
        self._shadow_state_root = Path(self._shadow_state_directory.name).resolve()
        state_environment = patch.dict(
            "os.environ",
            {"INCI_SHADOW_STATE_ROOT": str(self._shadow_state_root)},
            clear=False,
        )
        state_environment.start()
        self.addCleanup(state_environment.stop)

    def test_prepare_match_fetches_one_exact_provider_match_and_two_public_markets_then_writes_only_proposal(self) -> None:
        """A setup command must not publish approval/runtime state before human review."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.operator_io import load_match_proposal

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve() / "workspace"
            live = _RouteSession([match_payload(status="upcoming")])
            kalshi = _RouteSession([
                _active_market_payload("A-YES"), _active_market_payload("B-YES"),
            ])
            services = OperatorServices(
                live_session=live,
                kalshi_session=kalshi,
                clock=_StepClock(START - timedelta(days=1)),
                quota_root=(workspace.parent / "provider-quota").resolve(strict=False),
            )
            output = StringIO()
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=True):
                code = main([
                    "prepare-match", "--workspace", str(workspace), "--match-id", "match-1",
                    "--model-player-a-id", "a", "--model-player-b-id", "b",
                    "--player-a-ticker", "A-YES", "--player-b-ticker", "B-YES",
                ], stdout=output, services=services)
            self.assertEqual(code, 0)
            proposal = load_match_proposal(workspace / "proposal.json")
            self.assertEqual(proposal.match_id, "match-1")
            self.assertEqual(
                live.urls,
                ["https://api.livetennisapi.com/api/public/v1/matches/match-1"],
            )
            self.assertEqual(
                kalshi.urls,
                [
                    "https://external-api.kalshi.com/trade-api/v2/markets/A-YES",
                    "https://external-api.kalshi.com/trade-api/v2/markets/B-YES",
                ],
            )
            self.assertEqual({entry.name for entry in workspace.iterdir()}, {"proposal.json"})
            quota_root = workspace.parent / "provider-quota"
            quota_file = quota_root / "live_tennis_quota_attempts.jsonl"
            self.assertEqual(len(quota_file.read_bytes().splitlines()), 1)
            self.assertEqual({entry.name for entry in quota_root.iterdir()}, {
                "live_tennis_quota_attempts.jsonl",
            })
            for path in quota_root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(
                        "test-provider-key", path.read_text(encoding="ascii"),
                    )
            self.assertIn(proposal.proposal_digest, output.getvalue())

    def test_approve_match_publishes_an_existing_proposal_without_provider_or_market_calls(self) -> None:
        """Approval must be a local two-person step, never a second provider collection."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            proposal, live, kalshi = _prepared_workspace(workspace)
            before_calls = (list(live.urls), list(kalshi.urls))
            output = StringIO()
            code = main([
                "approve-match", "--workspace", str(workspace),
                "--proposal-digest", proposal.proposal_digest,  # type: ignore[attr-defined]
                "--reviewed-by", "operator",
            ], stdout=output, services=OperatorServices(
                clock=_StepClock(START - timedelta(days=1) + timedelta(minutes=1)),
            ))
            self.assertEqual(code, 0)
            approved = load_approved_workspace(workspace)
            self.assertEqual(approved.manifest.proposal_digest, proposal.proposal_digest)  # type: ignore[attr-defined]
            self.assertEqual((live.urls, kalshi.urls), before_calls)
            self.assertIn(approved.manifest.manifest_digest, output.getvalue())

    def test_approve_match_uses_one_actual_clock_and_has_no_backdatable_timestamp_flag(self) -> None:
        """The operator may identify the reviewer but cannot author the approval time."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            proposal, _live, _kalshi = _prepared_workspace(workspace)
            reviewed_at = START - timedelta(days=1) + timedelta(minutes=1)
            argv = [
                "approve-match", "--workspace", str(workspace),
                "--proposal-digest", proposal.proposal_digest,  # type: ignore[attr-defined]
                "--reviewed-by", "operator",
            ]

            self.assertEqual(main(
                argv,
                stdout=StringIO(),
                services=OperatorServices(clock=_StepClock(reviewed_at)),
            ), 0)
            approved = load_approved_workspace(workspace)
            self.assertEqual(approved.manifest.reviewed_at, reviewed_at)

            with self.assertRaises(SystemExit):
                main(argv + [
                    "--reviewed-at", "2020-01-01T00:00:00Z",
                ], stdout=StringIO())

    def test_approve_match_dry_run_and_real_share_clock_conflict_and_retry_rules(self) -> None:
        """Preview must predict the exact locked publication without creating another approval."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            late_workspace = root / "late"
            late_proposal, _live, _kalshi = _prepared_workspace(late_workspace)
            late_argv = [
                "approve-match", "--workspace", str(late_workspace),
                "--proposal-digest", late_proposal.proposal_digest,  # type: ignore[attr-defined]
                "--reviewed-by", "operator",
            ]
            for attempted_at, expected_error in (
                (
                    late_proposal.prepared_at - timedelta(microseconds=1),  # type: ignore[attr-defined]
                    "approval_before_preparation",
                ),
                (START, "approval_not_prestart"),
            ):
                for dry_run in (True, False):
                    with self.subTest(
                        attempted_at=attempted_at,
                        dry_run=dry_run,
                    ), self.assertRaisesRegex(ValueError, expected_error):
                        main(
                            late_argv + (["--dry-run"] if dry_run else []),
                            stdout=StringIO(),
                            services=OperatorServices(clock=_StepClock(attempted_at)),
                        )
                    self.assertEqual(
                        {path.name for path in late_workspace.iterdir()},
                        {"proposal.json"},
                    )

            workspace = root / "approved"
            proposal, _live, _kalshi = _prepared_workspace(workspace)
            argv = [
                "approve-match", "--workspace", str(workspace),
                "--proposal-digest", proposal.proposal_digest,  # type: ignore[attr-defined]
                "--reviewed-by", "operator",
            ]
            first_time = START - timedelta(days=1) + timedelta(minutes=1)
            self.assertEqual(main(
                argv,
                stdout=StringIO(),
                services=OperatorServices(clock=_StepClock(first_time)),
            ), 0)
            first = load_approved_workspace(workspace).manifest

            for dry_run in (True, False):
                self.assertEqual(main(
                    argv + (["--dry-run"] if dry_run else []),
                    stdout=StringIO(),
                    services=OperatorServices(clock=_StepClock(first_time + timedelta(minutes=1))),
                ), 0)
                self.assertEqual(load_approved_workspace(workspace).manifest, first)

            conflicting = list(argv)
            conflicting[conflicting.index("operator")] = "other-reviewer"
            for dry_run in (True, False):
                with self.subTest(conflict_dry_run=dry_run), self.assertRaisesRegex(
                    ValueError, "approved_workspace_conflict",
                ):
                    main(
                        conflicting + (["--dry-run"] if dry_run else []),
                        stdout=StringIO(),
                        services=OperatorServices(clock=_StepClock(first_time + timedelta(minutes=2))),
                    )

    def test_approve_match_promotes_one_strict_trained_pair_into_the_workspace(self) -> None:
        """Ignoring either reviewed source would leave runtime pinned to the neutral bootstrap."""
        from inci_shadow_lab.match_setup import load_approved_workspace

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            proposal, live, kalshi = _prepared_workspace(workspace)
            prematch_path, result_path, prematch, result = _trained_approval_files(
                root / "reviewed-sources",
            )
            before_calls = (list(live.urls), list(kalshi.urls))

            self.assertEqual(main([
                "approve-match", "--workspace", str(workspace),
                "--proposal-digest", proposal.proposal_digest,  # type: ignore[attr-defined]
                "--reviewed-by", "operator",
                "--prematch-artifact", str(prematch_path),
                "--training-result", str(result_path),
            ], stdout=StringIO(), services=_approval_services()), 0)

            approved = load_approved_workspace(workspace)
            self.assertEqual(approved.prematch, prematch)
            self.assertEqual(approved.adaptive, result.artifacts.adaptive)  # type: ignore[attr-defined]
            self.assertEqual(approved.trade_value, result.artifacts.trade_value)  # type: ignore[attr-defined]
            self.assertEqual(
                (
                    approved.manifest.prematch_path,
                    approved.manifest.adaptive_path,
                    approved.manifest.trade_path,
                ),
                ("artifacts/prematch.json", "artifacts/adaptive.json", "artifacts/trade.json"),
            )
            self.assertEqual((live.urls, kalshi.urls), before_calls)

    def test_approve_match_pair_validation_and_dry_run_precede_workspace_writes(self) -> None:
        """A partial, corrupt, or out-of-scope model pair must leave only the reviewed proposal."""
        from inci_shadow_lab.operator import approve_match
        from inci_shadow_lab.operator_io import write_operator_json
        from tests.shadow_lab.test_match_setup import trained_prematch

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            proposal, _live, _kalshi = _prepared_workspace(workspace)
            prematch_path, result_path, _prematch, _result = _trained_approval_files(
                root / "reviewed-sources",
            )
            common = [
                "approve-match", "--workspace", str(workspace),
                "--proposal-digest", proposal.proposal_digest,  # type: ignore[attr-defined]
                "--reviewed-by", "operator",
            ]
            proposal_bytes = (workspace / "proposal.json").read_bytes()

            for name, lone_flag, lone_path in (
                ("prematch only", "--prematch-artifact", prematch_path),
                ("result only", "--training-result", result_path),
            ):
                with self.subTest(name=name), self.assertRaisesRegex(
                    ValueError, "approval_artifact_pair_required",
                ):
                    main(
                        common + [lone_flag, str(lone_path)],
                        stdout=StringIO(),
                        services=_approval_services(),
                    )
                self.assertEqual({path.name for path in workspace.iterdir()}, {"proposal.json"})
                self.assertEqual((workspace / "proposal.json").read_bytes(), proposal_bytes)

            dry_output = StringIO()
            self.assertEqual(main(common + [
                "--prematch-artifact", str(prematch_path),
                "--training-result", str(result_path),
                "--dry-run",
            ], stdout=dry_output, services=_approval_services()), 0)
            self.assertIn("proposal approval inputs valid", dry_output.getvalue())
            self.assertEqual({path.name for path in workspace.iterdir()}, {"proposal.json"})

            for reviewed_at in (
                START,
                START + timedelta(seconds=1),
            ):
                with self.subTest(reviewed_at=reviewed_at), self.assertRaisesRegex(
                    ValueError, "approval_not_prestart",
                ):
                    main(common + [
                        "--prematch-artifact", str(prematch_path),
                        "--training-result", str(result_path),
                        "--dry-run",
                    ], stdout=StringIO(), services=_approval_services(reviewed_at))
                self.assertEqual({path.name for path in workspace.iterdir()}, {"proposal.json"})

            write_operator_json(
                prematch_path,
                trained_prematch(
                    cutoff=START - timedelta(days=2),
                    player_a_id="a",
                    player_b_id="other-player",
                ),
            )
            with self.assertRaisesRegex(ValueError, "workspace_artifact_scope_invalid"):
                main(common + [
                    "--prematch-artifact", str(prematch_path),
                    "--training-result", str(result_path),
                    "--dry-run",
                ], stdout=StringIO(), services=_approval_services())
            self.assertEqual({path.name for path in workspace.iterdir()}, {"proposal.json"})

            descriptor = os.open(
                workspace,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, "workspace_busy"):
                    approve_match(
                        workspace=workspace,
                        proposal_digest=proposal.proposal_digest,  # type: ignore[attr-defined]
                        reviewed_by="operator",
                        prematch_path=root / "missing-prematch.json",
                        training_result_path=root / "missing-result.json",
                        services=_approval_services(),
                    )
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)
            self.assertEqual({path.name for path in workspace.iterdir()}, {"proposal.json"})

    def test_doctor_is_local_and_redacts_the_configured_provider_key(self) -> None:
        """Diagnostic output must show readiness without opening transports or echoing credentials."""
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            _approved_workspace(workspace)
            before = {
                path.relative_to(workspace): path.read_bytes()
                for path in workspace.rglob("*") if path.is_file()
            }
            output = StringIO()
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "doctor-secret-value"}, clear=True):
                code = main(["doctor", "--workspace", str(workspace)], stdout=output)
            after = {
                path.relative_to(workspace): path.read_bytes()
                for path in workspace.rglob("*") if path.is_file()
            }
            self.assertEqual(code, 0)
            self.assertEqual(after, before)
            self.assertIn("configured", output.getvalue())
            self.assertNotIn("doctor-secret-value", output.getvalue())

    def test_doctor_reports_complete_local_workspace_and_quota_readiness(self) -> None:
        """Omitting shared quota facts would call an exhausted workspace ready."""
        from inci_shadow_lab.live_tennis_transport import LiveTennisTransport
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            quota_root = root / "doctor-quota"
            timer = _Time()
            with LiveTennisTransport(
                session=_RouteSession([{}, {}, {}]),
                ledger_root=quota_root,
                api_key="quota-probe-key",
                clock=timer.clock,
            ) as client:
                for index in range(3):
                    client.get_match(f"quota-probe-{index}")
            quota_before = (quota_root / "live_tennis_quota_attempts.jsonl").read_bytes()
            output = StringIO()

            with patch.dict(
                "os.environ",
                {"LIVETENNISAPI_KEY": "doctor-secret-value"},
                clear=True,
            ):
                self.assertEqual(
                    main(
                        ["doctor", "--workspace", str(workspace)],
                        stdout=output,
                        services=OperatorServices(
                            clock=timer.clock,
                            quota_root=quota_root,
                        ),
                    ),
                    0,
                )

            rendered = output.getvalue()
            for fact in (
                "live_tennis_api_key=configured",
                "kalshi_public=credential-blind",
                "kalshi_key_required=false",
                "paper_only=enabled",
                "workspace=approved",
                "workspace_digests=valid",
                "workspace_replay=valid",
                f"quota_root={quota_root}",
                "quota_utc_day=2026-08-07",
                "quota_used=3",
                "collection_remaining=87",
            ):
                self.assertIn(fact, rendered)
            self.assertNotIn("doctor-secret-value", rendered)
            self.assertEqual(
                (quota_root / "live_tennis_quota_attempts.jsonl").read_bytes(),
                quota_before,
            )

    def test_doctor_distinguishes_missing_and_placeholder_keys_without_writes(self) -> None:
        """A placeholder must not be reported as either configured or merely absent."""
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            quota_root = Path(directory) / "missing-quota"
            services = OperatorServices(quota_root=quota_root)
            cases = (
                ({}, "live_tennis_api_key=missing"),
                ({"LIVETENNISAPI_KEY": "<replace-me>"}, "live_tennis_api_key=placeholder"),
            )
            for environment, expected in cases:
                with self.subTest(expected=expected):
                    output = StringIO()
                    with patch.dict("os.environ", environment, clear=True):
                        self.assertEqual(
                            main(["doctor"], stdout=output, services=services),
                            0,
                        )
                    self.assertIn(expected, output.getvalue())
                    self.assertFalse(quota_root.exists())

    def test_doctor_and_runtime_dry_run_lock_and_preserve_a_torn_journal(self) -> None:
        """A diagnostic must report/reject a crash tail without recovering it in place."""
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            approved = _approved_workspace(workspace)
            torn_path = approved.state_root / "raw" / "raw_score_observations.jsonl"  # type: ignore[attr-defined]
            torn = b'{"record_id":"torn"'
            torn_path.write_bytes(torn)
            quota_root = root / "missing-quota"
            services = OperatorServices(
                live_session=_RouteSession([]),
                kalshi_session=_RouteSession([]),
                quota_root=quota_root,
            )

            with patch.dict(
                "os.environ",
                {"LIVETENNISAPI_KEY": "dry-run-provider-key"},
                clear=True,
            ):
                output = StringIO()
                self.assertEqual(
                    main(
                        ["doctor", "--workspace", str(workspace)],
                        stdout=output,
                        services=services,
                    ),
                    0,
                )
                self.assertIn("workspace=invalid", output.getvalue())
                with self.assertRaisesRegex(ValueError, "^uncommitted_tail_present$"):
                    main(
                        ["collect", "--workspace", str(workspace), "--dry-run"],
                        stdout=StringIO(),
                        services=services,
                    )

            self.assertEqual(torn_path.read_bytes(), torn)
            self.assertFalse(quota_root.exists())
            self.assertEqual(
                (services.live_session.urls, services.kalshi_session.urls),  # type: ignore[union-attr]
                ([], []),
            )

    def test_doctor_marks_a_noncanonical_proposal_workspace_invalid_without_opening_a_transport(self) -> None:
        """Doctor must not call a workspace ready when approval would reject its extra file."""
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            _proposal, live, kalshi = _prepared_workspace(workspace)
            (workspace / "unexpected.txt").write_text("unexpected", encoding="ascii")
            before_calls = (list(live.urls), list(kalshi.urls))
            output = StringIO()
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "doctor-secret-value"}, clear=True):
                self.assertEqual(
                    main(["doctor", "--workspace", str(workspace)], stdout=output), 0,
                )
            self.assertEqual((live.urls, kalshi.urls), before_calls)
            self.assertIn("workspace=invalid", output.getvalue())

    def test_doctor_rejects_a_symlinked_prepared_workspace_without_opening_a_transport(self) -> None:
        """A symlinked workspace must not be reported ready when approval would refuse it."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            prepared = parent / "prepared"
            _proposal, live, kalshi = _prepared_workspace(prepared)
            alias = parent / "prepared-alias"
            alias.symlink_to(prepared, target_is_directory=True)
            before_calls = (list(live.urls), list(kalshi.urls))
            output = StringIO()
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "doctor-secret-value"}, clear=True):
                self.assertEqual(main(["doctor", "--workspace", str(alias)], stdout=output), 0)
            self.assertEqual((live.urls, kalshi.urls), before_calls)
            self.assertIn("workspace=invalid", output.getvalue())

    def test_prepare_match_dry_run_normalizes_identifiers_like_the_real_command(self) -> None:
        """A dry-run success must guarantee the same duplicate-ID rejection before provider I/O."""
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=True):
                with self.assertRaisesRegex(ValueError, "proposal_identifiers_not_distinct"):
                    main([
                        "prepare-match", "--workspace", str(Path(directory) / "workspace"),
                        "--match-id", "match-1", "--model-player-a-id", "a",
                        "--model-player-b-id", " a ", "--player-a-ticker", "A-YES",
                        "--player-b-ticker", "B-YES", "--dry-run",
                    ], stdout=StringIO())

    def test_tampered_workspace_fails_each_runtime_operation_before_quota_or_network(self) -> None:
        """Approval revalidation must precede every provider ledger or GET side effect."""
        from inci_shadow_lab.operator import (
            OperatorServices,
            collect,
            label_horizons,
            reconcile_settlement,
        )

        operations = (
            (collect, {"poll_count": 1}),
            (label_horizons, {}),
            (reconcile_settlement, {}),
        )
        for operation, extra in operations:
            with self.subTest(operation=operation.__name__), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace = root / "workspace"
                approved = _approved_workspace(workspace)
                binding_path = approved.generation_root / approved.manifest.binding_path  # type: ignore[attr-defined]
                binding_path.write_text("{}\n", encoding="ascii")
                quota_root = root / "provider-state" / "live-tennis-quota"
                live, kalshi = _RouteSession([]), _RouteSession([])
                with self.assertRaises(ValueError):
                    operation(
                        workspace=workspace,
                        latency_ms=500,
                        max_staleness_ms=5_000,
                        services=OperatorServices(
                            live_session=live,
                            kalshi_session=kalshi,
                            quota_root=quota_root,
                        ),
                        **extra,
                    )
                self.assertFalse(quota_root.exists())
                self.assertEqual((live.urls, kalshi.urls), ([], []))

    def test_second_workspace_mutator_fails_nonblocking_with_workspace_busy(self) -> None:
        """A competing process must never reach the workspace journal or provider boundary."""
        from inci_shadow_lab.operator import OperatorServices, collect

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            _approved_workspace(workspace)
            live, kalshi = _RouteSession([]), _RouteSession([])
            descriptor = os.open(
                workspace,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, "workspace_busy"):
                    collect(
                        workspace=workspace,
                        poll_count=1,
                        latency_ms=0,
                        max_staleness_ms=5_000,
                        services=OperatorServices(
                            live_session=live,
                            kalshi_session=kalshi,
                            quota_root=Path(directory) / "quota",
                        ),
                        post_roll_seconds=0,
                    )
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)
            self.assertEqual((live.urls, kalshi.urls), ([], []))

    def test_doctor_and_runtime_dry_runs_honor_the_workspace_lock(self) -> None:
        """Read-only validation still needs one coherent workspace generation."""
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            live, kalshi = _RouteSession([]), _RouteSession([])
            services = OperatorServices(
                live_session=live,
                kalshi_session=kalshi,
                quota_root=root / "quota",
            )
            descriptor = os.open(
                workspace,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            commands = (
                ["doctor", "--workspace", str(workspace)],
                ["collect", "--workspace", str(workspace), "--dry-run"],
                ["label-horizons", "--workspace", str(workspace), "--dry-run"],
                ["reconcile-settlement", "--workspace", str(workspace), "--dry-run"],
            )
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.dict(
                    "os.environ",
                    {"LIVETENNISAPI_KEY": "dry-run-provider-key"},
                    clear=True,
                ):
                    for argv in commands:
                        with self.subTest(command=argv[0]):
                            with self.assertRaisesRegex(RuntimeError, "^workspace_busy$"):
                                main(argv, stdout=StringIO(), services=services)
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

            self.assertEqual((live.urls, kalshi.urls), ([], []))
            self.assertFalse((root / "quota").exists())

    def test_workspace_lock_ignores_replaced_legacy_lock_file(self) -> None:
        """Anchoring exclusion to a replaceable sibling file permits concurrent writers."""
        from inci_shadow_lab.operator import _workspace_lock

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            legacy = root / ".workspace.operator.lock"
            legacy.touch()

            with _workspace_lock(workspace):
                legacy.rename(root / "detached-operator.lock")
                legacy.touch()
                with self.assertRaisesRegex(RuntimeError, "^workspace_busy$"):
                    with _workspace_lock(workspace):
                        self.fail("replacement lock admitted a second owner")

    def test_workspace_lock_rejects_root_replacement_during_acquisition(self) -> None:
        """The locked descriptor must still name the canonical workspace before use."""
        from inci_shadow_lab import operator as module

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            detached = root / "detached-workspace"
            real_flock = module.fcntl.flock
            replaced = False

            def replace_then_lock(descriptor: int, operation: int) -> None:
                nonlocal replaced
                if operation & fcntl.LOCK_EX and not replaced:
                    replaced = True
                    workspace.rename(detached)
                    workspace.mkdir()
                real_flock(descriptor, operation)

            with patch.object(module.fcntl, "flock", side_effect=replace_then_lock):
                with self.assertRaisesRegex(ValueError, "^workspace_lock_replaced$"):
                    with module._workspace_lock(workspace):
                        self.fail("a replaced workspace reached the protected section")

    def test_two_approved_workspaces_share_one_safe_provider_quota_root(self) -> None:
        """Provider budget state is global and cannot be inferred from either match workspace."""
        from inci_shadow_lab.operator import OperatorServices, collect
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspaces = (root / "match-a", root / "match-b")
            for workspace in workspaces:
                _approved_workspace(workspace)
            provider_base = root / "provider-state"
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": "test-provider-key",
                "INCI_SHADOW_STATE_ROOT": str(provider_base),
            }, clear=True):
                for workspace in workspaces:
                    timer = _Time()
                    collect(
                        workspace=workspace,
                        poll_count=1,
                        latency_ms=500,
                        max_staleness_ms=5_000,
                        services=OperatorServices(
                            live_session=_RouteSession([
                                match_payload(),
                                {
                                    "timestamp": "2026-08-07T12:00:00Z",
                                    "sets": [0, 0], "games": [[0], [0]],
                                    "points": ["0", "0"], "server": 1,
                                    "is_tiebreak": False,
                                },
                            ]),
                            kalshi_session=_RouteSession([
                                _book_payload(), _book_payload(),
                                _active_market_payload("A-YES"),
                                _active_market_payload("B-YES"),
                            ]),
                            clock=timer.clock,
                            monotonic=timer.monotonic,
                            sleep=timer.sleep,
                        ),
                        post_roll_seconds=0,
                    )
            quota_root = provider_base / "live-tennis-quota"
            resolved_quota = quota_root.resolve()
            self.assertTrue(quota_root.is_dir())
            self.assertTrue(all(
                resolved_quota != workspace.resolve()
                and workspace.resolve() not in resolved_quota.parents
                and resolved_quota not in workspace.resolve().parents
                for workspace in workspaces
            ))
            quota_file = quota_root / "live_tennis_quota_attempts.jsonl"
            self.assertEqual(len(quota_file.read_bytes().splitlines()), 4)
            self.assertEqual({entry.name for entry in quota_root.iterdir()}, {
                "live_tennis_quota_attempts.jsonl",
            })

    def test_workspace_runtime_paths_are_resolved_locally_and_cannot_mix_with_legacy_inputs(self) -> None:
        """An approved workspace must pin one coherent runtime instead of accepting path mixtures."""
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            approved = _approved_workspace(workspace)
            live = _RouteSession([
                match_payload(),
                {
                    "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
                    "games": [[0], [0]], "points": ["0", "0"], "server": 1,
                    "is_tiebreak": False,
                },
            ])
            kalshi = _RouteSession([
                _book_payload(), _book_payload(),
                _active_market_payload("A-YES"), _active_market_payload("B-YES"),
            ])
            services = OperatorServices(
                live_session=live, kalshi_session=kalshi,
                clock=_Time().clock,
            )
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": "test-provider-key",
                "INCI_SHADOW_STATE_ROOT": str(self._shadow_state_root),
            }, clear=True):
                self.assertEqual(main([
                    "collect", "--workspace", str(workspace), "--poll-count", "1",
                    "--post-roll-seconds", "0",
                ], stdout=StringIO(), services=services), 0)
            self.assertEqual(len(live.urls), 2)
            self.assertEqual(len(kalshi.urls), 4)

            with self.assertRaises(SystemExit):
                main([
                    "collect", "--workspace", str(workspace),
                    "--store", str(approved.state_root),  # type: ignore[attr-defined]
                    "--poll-count", "1",
                ], stdout=StringIO(), services=OperatorServices(
                    live_session=_RouteSession([]), kalshi_session=_RouteSession([]),
                ))

    def test_workspace_collection_keeps_approved_generation_canonical_and_uses_global_quota_ledger(self) -> None:
        """Quota accounting inside an approval generation would make its own manifest unloadable."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            _approved_workspace(workspace)
            timer = _Time()
            collection = OperatorServices(
                live_session=_RouteSession([
                    match_payload(),
                    {
                        "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
                        "games": [[0], [0]], "points": ["0", "0"], "server": 1,
                        "is_tiebreak": False,
                    },
                    {
                        "timestamp": "2026-08-07T12:00:30Z", "sets": [0, 0],
                        "games": [[0], [0]], "points": ["15", "0"], "server": 1,
                        "is_tiebreak": False,
                    },
                ]),
                kalshi_session=_RouteSession([
                    _book_payload(), _book_payload(),
                    _active_market_payload("A-YES"), _active_market_payload("B-YES"),
                    _book_payload(), _book_payload(),
                    _active_market_payload("A-YES"), _active_market_payload("B-YES"),
                    _book_payload(), _book_payload(),
                ]),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": "test-provider-key",
                "INCI_SHADOW_STATE_ROOT": str(self._shadow_state_root),
            }, clear=True):
                self.assertEqual(main([
                    "collect", "--workspace", str(workspace), "--poll-count", "2",
                    "--latency-ms", "1000", "--post-roll-seconds", "0",
                ], stdout=StringIO(), services=collection), 0)

            approved = load_approved_workspace(workspace)
            self.assertFalse((approved.generation_root / "quota").exists())
            self.assertFalse((approved.state_root / "quota").exists())
            self.assertFalse((workspace.parent / ".inci-shadow-live-tennis-quota").exists())
            self.assertTrue((self._shadow_state_root / "live-tennis-quota").is_dir())
            doctor = StringIO()
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": "test-provider-key",
                "INCI_SHADOW_STATE_ROOT": str(self._shadow_state_root),
            }, clear=True):
                self.assertEqual(main(["doctor", "--workspace", str(workspace)], stdout=doctor), 0)
            self.assertIn("workspace=approved", doctor.getvalue())

            label = OperatorServices(
                live_session=_RouteSession([]),
                kalshi_session=_RouteSession([
                    _book_payload(), _book_payload(),
                    _active_market_payload("A-YES"), _active_market_payload("B-YES"),
                ]),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            self.assertEqual(main([
                "label-horizons", "--workspace", str(workspace), "--latency-ms", "1000",
            ], stdout=StringIO(), services=label), 0)
            settlement = OperatorServices(
                live_session=_RouteSession([_completed_payload()]),
                kalshi_session=_RouteSession([
                    _market_payload("A-YES", result="yes", value="1.0000"),
                    _market_payload("B-YES", result="no", value="0.0000"),
                ]),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": "test-provider-key",
                "INCI_SHADOW_STATE_ROOT": str(self._shadow_state_root),
            }, clear=True):
                self.assertEqual(main([
                    "reconcile-settlement", "--workspace", str(workspace), "--latency-ms", "1000",
                ], stdout=StringIO(), services=settlement), 0)
            self.assertEqual(load_approved_workspace(workspace).root, workspace)

    def test_workspace_quota_overlap_is_rejected_before_network_and_keeps_it_canonical(self) -> None:
        """An explicitly injected ledger must remain disjoint from the workspace."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            _approved_workspace(workspace)
            live, kalshi = _RouteSession([]), _RouteSession([])
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=True):
                with self.assertRaisesRegex(ValueError, "quota_root_"):
                    main([
                        "collect", "--workspace", str(workspace), "--poll-count", "1",
                    ], stdout=StringIO(), services=OperatorServices(
                        live_session=live, kalshi_session=kalshi, quota_root=workspace,
                    ))
            self.assertEqual((live.urls, kalshi.urls), ([], []))
            self.assertEqual(load_approved_workspace(workspace).root, workspace)

    def test_workspace_quota_overlap_dry_run_uses_the_real_preflight(self) -> None:
        """Dry-run must reject the same unsafe injected ledger without provider I/O."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            _approved_workspace(workspace)
            live, kalshi = _RouteSession([]), _RouteSession([])
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=True):
                with self.assertRaisesRegex(ValueError, "quota_root_"):
                    main([
                        "collect", "--workspace", str(workspace), "--dry-run",
                    ], stdout=StringIO(), services=OperatorServices(
                        live_session=live, kalshi_session=kalshi, quota_root=workspace,
                    ))
            self.assertEqual((live.urls, kalshi.urls), ([], []))
            self.assertEqual(load_approved_workspace(workspace).root, workspace)

    def test_workspace_api_rejects_symlinked_quota_root_before_network(self) -> None:
        """A quota symlink must not redirect the provider ledger into foreign state."""
        from inci_shadow_lab.operator import OperatorServices, collect

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            target = root / "foreign-state"
            target.mkdir()
            quota_link = root / "quota-link"
            quota_link.symlink_to(target, target_is_directory=True)
            live, kalshi = _RouteSession([]), _RouteSession([])
            with self.assertRaisesRegex(ValueError, "quota_root_symlink_invalid"):
                collect(
                    workspace=workspace,
                    poll_count=1,
                    latency_ms=0,
                    max_staleness_ms=5_000,
                    services=OperatorServices(
                        live_session=live,
                        kalshi_session=kalshi,
                        quota_root=quota_link,
                    ),
                    post_roll_seconds=0,
                )
            self.assertEqual((live.urls, kalshi.urls), ([], []))

    def test_workspace_api_rejects_foreign_quota_layout_before_network(self) -> None:
        """An existing general directory cannot be adopted as provider accounting state."""
        from inci_shadow_lab.operator import OperatorServices, collect

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            quota_root = root / "foreign-layout"
            quota_root.mkdir()
            (quota_root / "unrelated.txt").write_text("foreign", encoding="ascii")
            live, kalshi = _RouteSession([]), _RouteSession([])
            with self.assertRaisesRegex(ValueError, "quota_root_layout_invalid"):
                collect(
                    workspace=workspace,
                    poll_count=1,
                    latency_ms=0,
                    max_staleness_ms=5_000,
                    services=OperatorServices(
                        live_session=live,
                        kalshi_session=kalshi,
                        quota_root=quota_root,
                    ),
                    post_roll_seconds=0,
                )
            self.assertEqual((live.urls, kalshi.urls), ([], []))

    def test_environment_state_root_cannot_be_the_workspace_or_generation(self) -> None:
        """The provider-state base itself must stay outside the approved boundary."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        for protected_base in ("workspace", "generation"):
            with self.subTest(protected_base=protected_base), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory) / "workspace"
                approved = _approved_workspace(workspace)
                state_root = (
                    workspace
                    if protected_base == "workspace"
                    else approved.generation_root  # type: ignore[attr-defined]
                )
                live, kalshi = _RouteSession([{}]), _RouteSession([])
                with patch.dict("os.environ", {
                    "LIVETENNISAPI_KEY": "test-provider-key",
                    "INCI_SHADOW_STATE_ROOT": str(state_root),
                }, clear=True):
                    with self.assertRaisesRegex(ValueError, "quota_root_overlaps_runtime_input"):
                        main([
                            "collect", "--workspace", str(workspace), "--poll-count", "1",
                        ], stdout=StringIO(), services=OperatorServices(
                            live_session=live, kalshi_session=kalshi,
                        ))
                self.assertFalse((state_root / "live-tennis-quota").exists())
                self.assertEqual((live.urls, kalshi.urls), ([], []))
                self.assertEqual(load_approved_workspace(workspace).root, workspace)

    def test_environment_state_root_overlap_dry_run_uses_the_real_preflight(self) -> None:
        """Dry-run must reject each unsafe provider-state base without writes or GETs."""
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator import OperatorServices

        for protected_base in ("workspace", "generation"):
            with self.subTest(protected_base=protected_base), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory) / "workspace"
                approved = _approved_workspace(workspace)
                state_root = (
                    workspace
                    if protected_base == "workspace"
                    else approved.generation_root  # type: ignore[attr-defined]
                )
                live, kalshi = _RouteSession([]), _RouteSession([])
                with patch.dict("os.environ", {
                    "LIVETENNISAPI_KEY": "test-provider-key",
                    "INCI_SHADOW_STATE_ROOT": str(state_root),
                }, clear=True):
                    with self.assertRaisesRegex(ValueError, "quota_root_overlaps_runtime_input"):
                        main([
                            "collect", "--workspace", str(workspace), "--dry-run",
                        ], stdout=StringIO(), services=OperatorServices(
                            live_session=live, kalshi_session=kalshi,
                        ))
                self.assertFalse((state_root / "live-tennis-quota").exists())
                self.assertEqual((live.urls, kalshi.urls), ([], []))
                self.assertEqual(load_approved_workspace(workspace).root, workspace)

    def test_init_store_can_publish_the_first_bootstrap_model_pair(self) -> None:
        """A fresh CLI installation must be able to collect before trained rows exist."""
        from inci_shadow_lab.operator_io import (
            load_adaptive_artifact,
            load_trade_value_artifact,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact_dir = root / "artifacts"
            self.assertEqual(main([
                "init-store", "--store", str(root / "state"),
                "--bootstrap-cutoff", "2026-08-01T00:00:00Z",
                "--artifact-dir", str(artifact_dir),
            ], stdout=StringIO()), 0)
            adaptive = load_adaptive_artifact(artifact_dir / "bootstrap-adaptive.json")
            trade = load_trade_value_artifact(artifact_dir / "bootstrap-trade.json")
            self.assertEqual(adaptive.training_kind, "bootstrap")
            self.assertEqual(trade.training_kind, "bootstrap")
            self.assertEqual(adaptive.cutoff, trade.cutoff)

    def test_free_plan_collection_reserves_ten_of_one_hundred_daily_calls(self) -> None:
        """Metadata plus score polls must fit the current FREE provider allowance."""
        from inci_shadow_lab.live_tennis_transport import (
            COLLECTION_DAILY_ALLOWANCE,
            DEFAULT_DAILY_BUDGET,
            FREE_DAILY_LIMIT,
            FREE_DAILY_RESERVE,
        )
        from inci_shadow_lab.operator import OperatorServices, collect

        self.assertEqual(FREE_DAILY_LIMIT, 100)
        self.assertEqual(FREE_DAILY_RESERVE, 10)
        self.assertEqual(COLLECTION_DAILY_ALLOWANCE, 90)
        self.assertEqual(DEFAULT_DAILY_BUDGET, 100)
        with self.assertRaisesRegex(ValueError, "collect_config_invalid"):
            collect(
                workspace=Path("unused"),
                poll_count=90,
                latency_ms=0,
                max_staleness_ms=1,
                services=OperatorServices(),
            )

    def test_operator_collection_stops_at_90_but_settlement_uses_call_91(self) -> None:
        """The reserve is inaccessible to collect and remains available to terminal recovery."""
        from inci_shadow_lab.live_tennis_transport import LiveTennisTransport
        from inci_shadow_lab.operator import OperatorServices, collect, reconcile_settlement

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            quota_root = root / "quota"
            timer = _Time()
            with LiveTennisTransport(
                session=_RouteSession([match_payload()] * 90),
                ledger_root=quota_root,
                api_key="test-provider-key",
                clock=timer.clock,
            ) as transport:
                for _ in range(90):
                    transport.get_match("match-1")

            blocked_live, blocked_kalshi = _RouteSession([]), _RouteSession([])
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                with self.assertRaisesRegex(
                    ValueError, "collect_quota_remaining_insufficient",
                ):
                    collect(
                        workspace=workspace,
                        poll_count=1,
                        latency_ms=0,
                        max_staleness_ms=5_000,
                        services=OperatorServices(
                            live_session=blocked_live,
                            kalshi_session=blocked_kalshi,
                            clock=timer.clock,
                            monotonic=timer.monotonic,
                            sleep=timer.sleep,
                            quota_root=quota_root,
                        ),
                        post_roll_seconds=0,
                    )
            self.assertEqual((blocked_live.urls, blocked_kalshi.urls), ([], []))

            timer.elapsed = 31.0
            settlement_live = _RouteSession([_completed_payload()])
            settlement_kalshi = _RouteSession([
                _market_payload("A-YES", result="yes", value="1.0000"),
                _market_payload("B-YES", result="no", value="0.0000"),
            ])
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                reconcile_settlement(
                    workspace=workspace,
                    latency_ms=0,
                    max_staleness_ms=5_000,
                    services=OperatorServices(
                        live_session=settlement_live,
                        kalshi_session=settlement_kalshi,
                        clock=timer.clock,
                        monotonic=timer.monotonic,
                        sleep=timer.sleep,
                        quota_root=quota_root,
                    ),
                )
            self.assertEqual(len(settlement_live.urls), 1)
            self.assertEqual(len(settlement_kalshi.urls), 2)
            with LiveTennisTransport(
                session=_RouteSession([]), ledger_root=quota_root,
                api_key="test-provider-key", clock=timer.clock,
            ) as transport:
                self.assertEqual(transport.quota_used(), 91)

    def test_validate_binding_uses_strict_local_json_without_network(self) -> None:
        """Validation must check the reviewed digest and exact provider identity locally."""
        from inci_shadow_lab.canonical import to_primitive
        from inci_shadow_lab.operator_io import load_binding, write_operator_json

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binding_path = root / "binding.json"
            match_path = root / "match.json"
            write_operator_json(binding_path, binding())
            match_path.write_text(json.dumps(match_payload()), encoding="utf-8")
            output = StringIO()
            code = main([
                "validate-binding", "--store", str(root / "state"),
                "--binding", str(binding_path), "--match-json", str(match_path),
            ], stdout=output)
            self.assertEqual(code, 0)
            self.assertIn(binding().reviewed_digest, output.getvalue())

            proposed = to_primitive(binding())
            assert isinstance(proposed, dict)
            proposed.pop("record_id")
            proposed.pop("reviewed_digest")
            proposal_path = root / "binding-spec.json"
            created_path = root / "created-binding.json"
            proposal_path.write_text(canonical_json(proposed) + "\n", encoding="ascii")
            self.assertEqual(main([
                "validate-binding", "--store", str(root / "state"),
                "--binding", str(created_path), "--binding-spec", str(proposal_path),
                "--match-json", str(match_path),
            ], stdout=StringIO()), 0)
            self.assertEqual(load_binding(created_path), binding())

            wrong = match_payload()
            wrong["surface"] = "clay"
            match_path.write_text(json.dumps(wrong), encoding="utf-8")
            with self.assertRaises(ValueError):
                main([
                    "validate-binding", "--store", str(root / "state"),
                    "--binding", str(binding_path), "--match-json", str(match_path),
                ], stdout=StringIO())

    def test_train_prematch_reads_exact_csv_and_publishes_reloadable_json(self) -> None:
        """The operator command must emit a self-validating artifact, not a pickle."""
        from inci_shadow_lab.operator_io import load_prematch_artifact

        raw = (
            "match_id,start_time_utc,tour,surface,is_doubles,best_of,player_a_id,player_b_id,winner_id\n"
            "old-1,2026-01-01T12:00:00Z,ATP,HARD,false,3,a,b,a\n"
            "old-2,2026-02-01T12:00:00Z,ATP,HARD,false,3,b,a,a\n"
        ).encode("ascii")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "history.csv"
            target = root / "prematch.json"
            source.write_bytes(raw)
            output = StringIO()
            code = main([
                "train-prematch", "--store", str(root / "state"),
                "--csv", str(source), "--cutoff", "2026-08-01T00:00:00Z",
                "--output", str(target),
            ], stdout=output)
            self.assertEqual(code, 0)
            artifact = load_prematch_artifact(target)
            self.assertEqual(artifact.match_count, 2)
            self.assertEqual(artifact.training_match_ids, ("old-1", "old-2"))
            self.assertIn(artifact.artifact_digest, output.getvalue())
            self.assertIn("NO_EDGE_CLAIM", output.getvalue())

    def test_collect_is_callback_free_and_uses_fixed_thirty_second_polling(self) -> None:
        """A real operator run must capture score/books and never shorten the provider cadence."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        first_score = {
            "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
            "games": [[0], [0]], "points": ["0", "0"], "server": 1,
            "is_tiebreak": False,
        }
        second_score = {**first_score, "timestamp": "2026-08-07T12:00:30Z", "points": ["15", "0"]}
        book = {
            "orderbook_fp": {
                "yes_dollars": [["0.4500", "5.00"]],
                "no_dollars": [["0.4500", "5.00"]],
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            approved = _approved_workspace(workspace)
            state = approved.state_root  # type: ignore[attr-defined]
            live = _RouteSession([match_payload(), first_score, second_score])
            kalshi = _RouteSession([
                book, book, _active_market_payload("A-YES"), _active_market_payload("B-YES"),
                book, book, _active_market_payload("A-YES"), _active_market_payload("B-YES"),
                book, book,
            ])
            timer = _Time()
            services = OperatorServices(
                live_session=live,
                kalshi_session=kalshi,
                clock=timer.clock,
                monotonic=timer.monotonic,
                sleep=timer.sleep,
            )
            output = StringIO()
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                code = main([
                    "collect", "--workspace", str(workspace),
                    "--poll-count", "2", "--latency-ms", "1000",
                    "--post-roll-seconds", "0",
                ], stdout=output, services=services)
            self.assertEqual(code, 0)
            self.assertEqual(timer.sleeps, [30.0, 1.0])
            self.assertEqual(len(live.urls), 3)
            self.assertEqual(len(kalshi.urls), 10)
            self.assertEqual(sum("/orderbook" in url for url in kalshi.urls), 6)
            with JsonlStore(state) as store:
                self.assertEqual(len(tuple(store.records("derived_actions"))), 3)
                self.assertEqual(len(tuple(store.records("derived_fills"))), 2)
                self.assertEqual(len(tuple(store.records("derived_trade_predictions"))), 9)
            self.assertIn("observations=2", output.getvalue())
            self.assertIn("opportunities=1", output.getvalue())

    def test_collect_dry_run_validates_local_inputs_without_network(self) -> None:
        """Dry-run must reject corrupt artifacts before spending provider quota."""
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            approved = _approved_workspace(workspace)
            live = _RouteSession([])
            kalshi = _RouteSession([])
            services = OperatorServices(live_session=live, kalshi_session=kalshi)
            argv = [
                "collect", "--workspace", str(workspace), "--dry-run",
                "--poll-count", "2",
            ]
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                self.assertEqual(main(argv, stdout=StringIO(), services=services), 0)
            self.assertEqual((live.urls, kalshi.urls), ([], []))

            settlement_argv = [
                "reconcile-settlement", "--workspace", str(workspace), "--dry-run",
            ]
            with patch.dict("os.environ", {
                "INCI_SHADOW_STATE_ROOT": str(self._shadow_state_root),
            }, clear=True):
                with self.assertRaisesRegex(ValueError, "live_tennis_api_key_missing"):
                    main(settlement_argv, stdout=StringIO(), services=services)

            adaptive_path = (
                approved.generation_root / approved.manifest.adaptive_path  # type: ignore[attr-defined]
            )
            tampered = json.loads(adaptive_path.read_text(encoding="ascii"))
            tampered["payload_digest"] = "0" * 64
            adaptive_path.write_text(canonical_json(tampered) + "\n", encoding="ascii")
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                with self.assertRaisesRegex(ValueError, "operator_json_digest_invalid"):
                    main(argv, stdout=StringIO(), services=services)

    def test_collect_dry_run_reports_shared_remaining_and_auto_poll_count(self) -> None:
        """Ignoring the shared ledger would overstate the score polls an automatic run can make."""
        from inci_shadow_lab.live_tennis_transport import LiveTennisTransport
        from inci_shadow_lab.operator import OperatorServices

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            quota_root = root / "dry-run-quota"
            timer = _Time()
            with LiveTennisTransport(
                session=_RouteSession([{}, {}, {}, {}]),
                ledger_root=quota_root,
                api_key="quota-probe-key",
                clock=timer.clock,
            ) as client:
                for index in range(4):
                    client.get_match(f"quota-probe-{index}")
            ledger = quota_root / "live_tennis_quota_attempts.jsonl"
            quota_before = ledger.read_bytes()
            workspace_before = {
                path.relative_to(workspace): path.read_bytes()
                for path in workspace.rglob("*")
                if path.is_file()
            }
            live, kalshi = _RouteSession([]), _RouteSession([])
            output = StringIO()

            with patch.dict(
                "os.environ",
                {"LIVETENNISAPI_KEY": "dry-run-provider-key"},
                clear=True,
            ):
                self.assertEqual(
                    main(
                        ["collect", "--workspace", str(workspace), "--dry-run"],
                        stdout=output,
                        services=OperatorServices(
                            live_session=live,
                            kalshi_session=kalshi,
                            clock=timer.clock,
                            quota_root=quota_root,
                        ),
                    ),
                    0,
                )

            rendered = output.getvalue()
            self.assertIn("quota_used=4", rendered)
            self.assertIn("collection_remaining=86", rendered)
            self.assertIn("effective_poll_count=85", rendered)
            self.assertEqual((live.urls, kalshi.urls), ([], []))
            self.assertEqual(ledger.read_bytes(), quota_before)
            self.assertEqual(
                {
                    path.relative_to(workspace): path.read_bytes()
                    for path in workspace.rglob("*")
                    if path.is_file()
                },
                workspace_before,
            )

    def test_default_post_roll_captures_exact_public_evidence_without_new_decisions(self) -> None:
        """The last decision receives +30 through +300 evidence without another score request."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        first = {
            "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
            "games": [[0], [0]], "points": ["0", "0"], "server": 1,
            "is_tiebreak": False,
        }
        second = {**first, "timestamp": "2026-08-07T12:00:30Z", "points": ["15", "0"]}
        evidence: list[object] = []
        # Two live-score captures and ten post-roll captures.  The second live
        # transition also opens one delayed public execution-book pair.
        for index in range(12):
            evidence.extend((
                _book_payload(), _book_payload(),
                _active_market_payload("A-YES"), _active_market_payload("B-YES"),
            ))
            if index == 1:
                evidence.extend((_book_payload(), _book_payload()))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            approved = _approved_workspace(workspace)
            timer = _Time()
            live = _TimedRouteSession(
                [match_payload(), first, second], timer, 0.25,
            )
            kalshi = _TimedRouteSession(evidence, timer, 0.25)
            services = OperatorServices(
                live_session=live,
                kalshi_session=kalshi,
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            state = approved.state_root  # type: ignore[attr-defined]
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                self.assertEqual(main([
                    "collect", "--workspace", str(workspace), "--poll-count", "2",
                    "--latency-ms", "1000",
                ], stdout=StringIO(), services=services), 0)
            with JsonlStore(state) as store:
                labels = tuple(store.records("derived_horizon_labels"))
                actions = tuple(store.records("derived_actions"))
                decisions = tuple(store.records("derived_decision_contexts"))
                books = tuple(store.records("raw_market_books"))
                markets = tuple(store.records("raw_kalshi_markets"))
            self.assertEqual(len(live.urls), 3)
            self.assertEqual(len(kalshi.urls), 50)
            self.assertEqual(len(decisions), 1)
            self.assertEqual(len(actions), 3)
            self.assertEqual(len(labels), 9)
            self.assertEqual({row["horizon_seconds"] for row in labels}, {30, 60, 300})
            self.assertEqual({row["status"] for row in labels}, {"available"})
            decided_at = datetime.fromisoformat(actions[0]["decided_at"].replace("Z", "+00:00"))
            exact_deadlines = {
                decided_at + timedelta(seconds=seconds)
                for seconds in range(30, 301, 30)
            }
            book_times = {
                datetime.fromisoformat(row["captured_at"].replace("Z", "+00:00"))
                for row in books
            }
            market_times = {
                datetime.fromisoformat(row["captured_at"].replace("Z", "+00:00"))
                for row in markets
            }
            for deadline in exact_deadlines:
                self.assertTrue(any(
                    deadline <= captured <= deadline + timedelta(seconds=5)
                    for captured in book_times
                ))
                self.assertTrue(any(
                    deadline <= captured <= deadline + timedelta(seconds=5)
                    for captured in market_times
                ))
            decided_elapsed = (
                decided_at - (START + timedelta(seconds=60))
            ).total_seconds()
            self.assertEqual(
                kalshi.starts[10::4],
                [decided_elapsed + seconds for seconds in range(30, 301, 30)],
            )
            self.assertEqual(timer.sleeps[-1], 5.0)

    def test_collect_rejects_invalid_post_roll_intervals_before_workspace_or_network(self) -> None:
        """Fractional, negative, boolean, and off-cadence windows fail closed."""
        from inci_shadow_lab.operator import OperatorServices, collect

        live, kalshi = _RouteSession([]), _RouteSession([])
        for invalid in (-30, 1, 31, True, 300.0):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, "collect_config_invalid",
            ):
                collect(
                    workspace=Path("unused"),
                    poll_count=1,
                    latency_ms=0,
                    max_staleness_ms=5_000,
                    services=OperatorServices(
                        live_session=live, kalshi_session=kalshi,
                    ),
                    post_roll_seconds=invalid,  # type: ignore[arg-type]
                )
        self.assertEqual((live.urls, kalshi.urls), ([], []))

    def test_collect_persists_timestamp_null_as_nonactionable_gap_and_continues(self) -> None:
        """A documented null provider clock must not invent a point or stop later polls."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        first = {
            "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
            "games": [[0], [0]], "points": ["0", "0"], "server": 1,
            "is_tiebreak": False,
        }
        missing_time = {**first, "timestamp": None, "points": ["15", "0"]}
        third = {**first, "timestamp": "2026-08-07T12:01:00Z", "points": ["15", "0"]}
        evidence = [
            item
            for _ in range(3)
            for item in (
                _book_payload(), _book_payload(),
                _active_market_payload("A-YES"), _active_market_payload("B-YES"),
            )
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            approved = _approved_workspace(workspace)
            timer = _Time()
            services = OperatorServices(
                live_session=_RouteSession([match_payload(), first, missing_time, third]),
                kalshi_session=_RouteSession(evidence),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            state = approved.state_root  # type: ignore[attr-defined]
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                self.assertEqual(main([
                    "collect", "--workspace", str(workspace), "--poll-count", "3",
                    "--latency-ms", "1000", "--post-roll-seconds", "0",
                ], stdout=StringIO(), services=services), 0)
            with JsonlStore(state) as store:
                gaps = tuple(store.records("raw_score_gaps"))
                transitions = tuple(store.records("derived_transitions"))
                actions = tuple(store.records("derived_actions"))
            self.assertEqual(len(gaps), 1)
            self.assertEqual(gaps[0]["reason"], "provider_timestamp_missing")
            self.assertEqual(tuple(row["kind"] for row in transitions), ("gap",))
            self.assertEqual(actions, ())

    def test_real_collect_defaults_to_quota_aware_auto(self) -> None:
        """Omitting the count must resolve against today's retained allowance."""
        from inci_shadow_lab.cli import _parser

        args = _parser().parse_args(["collect", "--workspace", "unused"])
        self.assertIsNone(args.poll_count)
        self.assertEqual(args.post_roll_seconds, 300)

    def test_auto_poll_count_uses_remaining_allowance_before_any_get(self) -> None:
        """Prior same-day attempts shrink auto; an explicit excess fails pre-network."""
        from inci_shadow_lab.live_tennis_transport import LiveTennisTransport
        from inci_shadow_lab.operator import OperatorServices, collect

        first_score = {
            "timestamp": "2026-08-07T12:00:00Z", "sets": [0, 0],
            "games": [[0], [0]], "points": ["0", "0"], "server": 1,
            "is_tiebreak": False,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            _approved_workspace(workspace)
            quota_root = root / "quota"
            timer = _Time()
            with LiveTennisTransport(
                session=_RouteSession([match_payload()] * 88),
                ledger_root=quota_root,
                api_key="test-provider-key",
                clock=timer.clock,
                daily_budget=90,
            ) as transport:
                for _ in range(88):
                    transport.get_match("match-1")

            blocked_live = _RouteSession([])
            with patch.dict(
                "os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"},
                clear=False,
            ):
                with self.assertRaisesRegex(
                    ValueError, "collect_quota_remaining_insufficient",
                ):
                    collect(
                        workspace=workspace,
                        poll_count=2,
                        latency_ms=0,
                        max_staleness_ms=5_000,
                        services=OperatorServices(
                            live_session=blocked_live,
                            kalshi_session=_RouteSession([]),
                            clock=timer.clock,
                            monotonic=timer.monotonic,
                            sleep=timer.sleep,
                            quota_root=quota_root,
                        ),
                        post_roll_seconds=0,
                    )
            self.assertEqual(blocked_live.urls, [])

            live = _RouteSession([match_payload(), first_score])
            kalshi = _RouteSession([
                _book_payload(), _book_payload(),
                _active_market_payload("A-YES"),
                _active_market_payload("B-YES"),
            ])
            with patch.dict(
                "os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"},
                clear=False,
            ):
                self.assertEqual(collect(
                    workspace=workspace,
                    poll_count=None,
                    latency_ms=0,
                    max_staleness_ms=5_000,
                    services=OperatorServices(
                        live_session=live,
                        kalshi_session=kalshi,
                        clock=timer.clock,
                        monotonic=timer.monotonic,
                        sleep=timer.sleep,
                        quota_root=quota_root,
                    ),
                    post_roll_seconds=0,
                ), (1, 0))
            self.assertEqual(len(live.urls), 2)

    def test_label_horizons_fetches_public_books_and_persists_due_labels(self) -> None:
        """A target-time book remains usable when finalization happens after its 5s window."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timer = _Time()
            state, workspace = _collect_fixture(root, timer)
            timer.sleep(29.0)  # Exactly the first decision's 30-second target.
            target_kalshi = _RouteSession([
                _book_payload(), _book_payload(),
                _active_market_payload("A-YES"), _active_market_payload("B-YES"),
            ])
            target_services = OperatorServices(
                live_session=_RouteSession([]), kalshi_session=target_kalshi,
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            argv = [
                "label-horizons", "--workspace", str(workspace),
                "--latency-ms", "1000",
            ]
            self.assertEqual(main(argv, stdout=StringIO(), services=target_services), 0)
            timer.sleep(10.0)
            late_kalshi = _RouteSession([
                _book_payload(), _book_payload(),
                _active_market_payload("A-YES"), _active_market_payload("B-YES"),
            ])
            late_services = OperatorServices(
                live_session=_RouteSession([]), kalshi_session=late_kalshi,
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            output = StringIO()
            code = main(argv, stdout=output, services=late_services)
            self.assertEqual(code, 0)
            self.assertEqual(len(target_kalshi.urls), 4)
            self.assertEqual(len(late_kalshi.urls), 4)
            with JsonlStore(state) as store:
                labels = tuple(store.records("derived_horizon_labels"))
            self.assertEqual(len(labels), 3)
            self.assertEqual({item["horizon_seconds"] for item in labels}, {30})
            self.assertEqual({item["status"] for item in labels}, {"available"})
            self.assertIn("labels=3", output.getvalue())

    def test_reconcile_settlement_fetches_provider_terminal_and_two_public_markets(self) -> None:
        """Settlement must bind provider winner evidence to both finalized sibling markets."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timer = _Time()
            state, workspace = _collect_fixture(root, timer)
            live = _RouteSession([_completed_payload()])
            kalshi = _RouteSession([
                _market_payload("A-YES", result="yes", value="1.0000"),
                _market_payload("B-YES", result="no", value="0.0000"),
            ])
            services = OperatorServices(
                live_session=live, kalshi_session=kalshi,
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            output = StringIO()
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                code = main([
                    "reconcile-settlement", "--workspace", str(workspace),
                    "--latency-ms", "1000",
                ], stdout=output, services=services)
            self.assertEqual(code, 0)
            self.assertEqual(len(live.urls), 1)
            self.assertEqual(len(kalshi.urls), 2)
            self.assertTrue(all("/orderbook" not in url for url in kalshi.urls))
            with JsonlStore(state) as store:
                self.assertEqual(len(tuple(store.records("derived_terminals"))), 1)
                self.assertEqual(len(tuple(store.records("derived_settlement_labels"))), 3)
            self.assertIn("labels=3", output.getvalue())

    def test_pending_pair_persists_terminal_and_remains_retryable(self) -> None:
        """Provider completion is durable without consuming the later authoritative payout."""
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timer = _Time()
            state, workspace = _collect_fixture(root, timer)
            pending_a = _market_payload("A-YES", result="yes", value="1.0000")
            pending_b = _market_payload("B-YES", result="no", value="0.0000")
            pending_a["market"]["status"] = "disputed"  # type: ignore[index]
            pending_b["market"]["status"] = "disputed"  # type: ignore[index]
            services = OperatorServices(
                live_session=_RouteSession([_completed_payload()]),
                kalshi_session=_RouteSession([pending_a, pending_b]),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                self.assertEqual(main([
                    "reconcile-settlement", "--workspace", str(workspace),
                    "--latency-ms", "1000",
                ], stdout=StringIO(), services=services), 0)
            with JsonlStore(state) as store:
                self.assertEqual(len(tuple(store.records("derived_terminals"))), 1)
                self.assertEqual(tuple(store.records("derived_settlement_labels")), ())
                self.assertEqual(len(tuple(store.records("raw_kalshi_markets"))), 2)

            timer.sleep(1.0)
            finalized = OperatorServices(
                live_session=_RouteSession([_completed_payload()]),
                kalshi_session=_RouteSession([
                    _market_payload("A-YES", result="yes", value="1.0000"),
                    _market_payload("B-YES", result="no", value="0.0000"),
                ]),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            with patch.dict("os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"}, clear=False):
                self.assertEqual(main([
                    "reconcile-settlement", "--workspace", str(workspace),
                    "--latency-ms", "1000",
                ], stdout=StringIO(), services=finalized), 0)
            with JsonlStore(state) as store:
                self.assertEqual(len(tuple(store.records("derived_terminals"))), 1)
                self.assertEqual(len(tuple(store.records("derived_settlement_labels"))), 3)

    def test_terminal_is_durable_before_kalshi_transport_failure(self) -> None:
        from inci_shadow_lab.kalshi_public import KalshiPublicTransportError
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.store import JsonlStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timer = _Time()
            state, workspace = _collect_fixture(root, timer)
            services = OperatorServices(
                live_session=_RouteSession([_completed_payload()]),
                kalshi_session=_RouteSession([]),
                clock=timer.clock, monotonic=timer.monotonic, sleep=timer.sleep,
            )
            with patch.dict(
                "os.environ", {"LIVETENNISAPI_KEY": "test-provider-key"},
                clear=False,
            ):
                with self.assertRaisesRegex(
                    KalshiPublicTransportError, "kalshi_public_network_error",
                ):
                    main([
                        "reconcile-settlement", "--workspace", str(workspace),
                        "--latency-ms", "1000",
                    ], stdout=StringIO(), services=services)
            with JsonlStore(state) as store:
                self.assertEqual(len(tuple(store.records("derived_terminals"))), 1)
                self.assertEqual(
                    tuple(store.records("derived_reconciliation_intents")), (),
                )
                self.assertEqual(tuple(store.records("raw_kalshi_markets")), ())

    def test_training_commands_build_one_verified_coherent_adaptive_trade_bundle(self) -> None:
        """Either model command must train the coupled bundle from replay-verified match stores."""
        from inci_shadow_lab.operator_io import load_training_result

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            common = (
                bootstrap_artifact(
                    cutoff=START - timedelta(days=2),
                    supported_players=(("ATP", "a"), ("ATP", "b")),
                    supported_surfaces=("HARD",),
                ),
                bootstrap_adaptive_artifact(cutoff=START - timedelta(days=2)),
                bootstrap_trade_value_artifact(cutoff=START - timedelta(days=2)),
            )
            match_roots = tuple(root / f"match-{index}" for index in range(3))
            for index, match_root in enumerate(match_roots):
                _complete_training_store(match_root, index, common)
            outputs = []
            for command in ("train-adaptive", "train-trade-value"):
                result_path = root / f"{command}.json"
                argv = [
                    command, "--store", str(root / f"models-{command}"),
                    "--output", str(result_path), "--min-train-matches", "1",
                    "--validation-matches", "1", "--test-matches", "1",
                    "--iterations", "5", "--l2", "0",
                ]
                for match_root in match_roots:
                    argv.extend(("--match-store", str(match_root)))
                output = StringIO()
                self.assertEqual(main(argv, stdout=output), 0)
                result = load_training_result(result_path)
                from inci_shadow_lab.operator_io import load_adaptive_artifact, load_trade_value_artifact
                adaptive_path = result_path.with_name(f"{result_path.stem}.adaptive.json")
                trade_path = result_path.with_name(f"{result_path.stem}.trade.json")
                self.assertEqual(load_adaptive_artifact(adaptive_path), result.artifacts.adaptive)
                self.assertEqual(load_trade_value_artifact(trade_path), result.artifacts.trade_value)
                self.assertEqual(result.artifacts.adaptive.cutoff, result.artifacts.trade_value.cutoff)
                self.assertEqual(result.artifacts.trade_value.source_digest, result.artifacts.input_digest)
                self.assertEqual(result.artifacts.adaptive.source_digests, (result.artifacts.input_digest,))
                self.assertTrue((root / f"models-{command}" / "current-model-artifacts.json").is_file())
                self.assertIn(result.artifacts.artifact_digest, output.getvalue())
                self.assertIn("coupled_adaptive_trade_bundle=true", output.getvalue())
                outputs.append(result.artifacts.artifact_digest)
            self.assertEqual(outputs[0], outputs[1])

    def test_prospective_raw_tape_change_after_seal_is_rejected(self) -> None:
        """The digest printed in a report must describe the bytes actually evaluated."""
        from inci_shadow_lab.operator import (
            _raw_evidence_digest,
            _require_unchanged_raw_evidence,
        )

        with tempfile.TemporaryDirectory() as directory:
            match_root = Path(directory) / "match"
            raw = match_root / "raw"
            raw.mkdir(parents=True)
            tape = raw / "raw_score_observations.jsonl"
            tape.write_bytes(b"first\n")
            sealed = _raw_evidence_digest((match_root,))
            tape.write_bytes(b"second\n")
            with self.assertRaisesRegex(ValueError, "raw_evidence_changed_after_seal"):
                _require_unchanged_raw_evidence((match_root,), sealed)

    def test_prospective_evaluate_enrolls_before_match_and_consumes_labels_once(self) -> None:
        """An unseen report must be predeclared and irreversibly single-use before labels are read."""
        from decimal import Decimal, localcontext
        from inci_shadow_lab.dataset_builder import build_training_dataset
        from inci_shadow_lab.operator import OperatorServices
        from inci_shadow_lab.operator_io import (
            load_evaluation_report,
            write_operator_json,
        )
        from inci_shadow_lab.report import ReportError
        from inci_shadow_lab.training import TrainingConfig, train_models

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            common = (
                bootstrap_artifact(
                    cutoff=START - timedelta(days=2),
                    supported_players=(("ATP", "a"), ("ATP", "b")),
                    supported_surfaces=("HARD",),
                ),
                bootstrap_adaptive_artifact(cutoff=START - timedelta(days=2)),
                bootstrap_trade_value_artifact(cutoff=START - timedelta(days=2)),
            )
            development = tuple(root / f"development-{index}" for index in range(3))
            for index, match_root in enumerate(development):
                _complete_training_store(match_root, index, common)
            result = train_models(
                build_training_dataset(development),
                TrainingConfig(
                    min_train_matches=1, validation_matches=1, test_matches=1,
                    l2_candidates=(Decimal("0"),), iterations=5,
                ),
            )
            result_path = root / "training-result.json"
            prematch_path = root / "prematch.json"
            plan_path = root / "future-plan.json"
            future_json = root / "future.json"
            write_operator_json(result_path, result)
            write_operator_json(prematch_path, common[0])
            future_json.write_text(json.dumps([
                {"match_id": "training-3", "started_at": "2026-08-10T12:00:00Z"},
            ]), encoding="ascii")
            enroll_services = OperatorServices(clock=_StepClock(START + timedelta(days=2)))
            enroll_output = StringIO()
            self.assertEqual(main([
                "evaluate", "--store", str(root / "ledger"), "--enroll",
                "--training-result", str(result_path), "--prematch-artifact", str(prematch_path),
                "--future-matches-json", str(future_json), "--cohort-plan", str(plan_path),
            ], stdout=enroll_output, services=enroll_services), 0)
            self.assertTrue(plan_path.is_file())

            future_root = root / "future-match"
            _complete_training_store(
                future_root, 3,
                (common[0], result.artifacts.adaptive, result.artifacts.trade_value),
            )
            report_path = root / "evaluation.json"
            evaluation_clock = _StepClock(START + timedelta(days=4))
            evaluation_services = OperatorServices(clock=evaluation_clock)
            argv = [
                "evaluate", "--store", str(root / "ledger"),
                "--training-result", str(result_path), "--cohort-plan", str(plan_path),
                "--match-store", str(future_root), "--output", str(report_path),
                "--bootstrap-iterations", "10",
            ]
            with patch(
                "inci_shadow_lab.operator_io.write_operator_json",
                side_effect=OSError("simulated report-output crash"),
            ):
                with self.assertRaises(OSError):
                    with localcontext() as hostile_context:
                        hostile_context.prec = 8
                        main(argv, stdout=StringIO(), services=evaluation_services)
            self.assertFalse(report_path.exists())
            # The durable ledger report is recoverable without reading or
            # scoring the unseen labels a second time.
            self.assertEqual(main(argv, stdout=StringIO(), services=evaluation_services), 0)
            report = load_evaluation_report(report_path)
            self.assertEqual(report.cohort_match_count, 1)
            self.assertEqual(report.artifact_digest, result.artifacts.artifact_digest)
            with self.assertRaises(ReportError):
                main(argv, stdout=StringIO(), services=evaluation_services)

            displayed = StringIO()
            self.assertEqual(main([
                "report", "--store", str(root / "ledger"),
                "--evaluation-report", str(report_path),
            ], stdout=displayed), 0)
            self.assertIn(report.report_digest, displayed.getvalue())
            self.assertIn("trade_30", displayed.getvalue())
            self.assertIn(f"cohort_matches={report.cohort_match_count}", displayed.getvalue())
            self.assertEqual(displayed.getvalue().count("adaptive_samples="), 1)
            metric_name, metric_value = report.metrics[0]
            self.assertIn(f"{metric_name}={metric_value}", displayed.getvalue())


if __name__ == "__main__":
    unittest.main()
