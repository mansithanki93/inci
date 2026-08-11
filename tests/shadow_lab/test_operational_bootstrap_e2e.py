from __future__ import annotations

from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

from inci_shadow_lab.cli import main
from inci_shadow_lab.contracts import ActionKind
from inci_shadow_lab.operator import OperatorServices
from inci_shadow_lab.store import JsonlStore
from tests.shadow_lab.test_operator_cli import (
    START,
    _Response,
    _StepClock,
    _Time,
    _active_market_payload,
    _book_payload,
    _completed_payload,
    _market_payload,
    _trained_approval_files,
    match_payload,
)


class _InjectedSession:
    def __init__(self, payloads: list[object], trace: list[str]) -> None:
        self._payloads = list(payloads)
        self.trace = trace
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def get(self, url: str, **kwargs: object) -> _Response:
        if not self._payloads:
            raise AssertionError(f"unexpected GET: {url}")
        headers = kwargs.get("headers")
        if type(headers) is not dict:
            raise AssertionError("request headers missing")
        self.urls.append(url)
        self.headers.append(headers)
        self.trace.append(url)
        return _Response(self._payloads.pop(0))

    def assert_consumed(self) -> None:
        if self._payloads:
            raise AssertionError(f"unused injected responses: {len(self._payloads)}")


def _collection_payloads(live_capture_count: int) -> list[object]:
    evidence: list[object] = []
    for capture in range(live_capture_count + 10):
        evidence.extend((
            _book_payload(),
            _book_payload(),
            _active_market_payload("A-YES"),
            _active_market_payload("B-YES"),
        ))
        if capture == 1:
            evidence.extend((_book_payload(), _book_payload()))
    return evidence


def _json_values(value: object, name: str) -> list[object]:
    found: list[object] = []
    if type(value) is dict:
        for key, item in value.items():
            if key == name:
                found.append(item)
            found.extend(_json_values(item, name))
    elif type(value) is list:
        for item in value:
            found.extend(_json_values(item, name))
    return found


class OperationalBootstrapEndToEndTests(unittest.TestCase):
    def test_injected_workspace_flow_stays_neutral_paper_only_and_trainable(self) -> None:
        """A drift between safe operator stages must fail one complete workspace run."""
        from inci_shadow_lab.dataset_builder import verify_and_build_match
        from inci_shadow_lab.match_setup import load_approved_workspace
        from inci_shadow_lab.operator_io import load_match_proposal
        from inci_shadow_lab.replay import ReplayVerifier

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "match-workspace"
            quota_root = root / "provider-quota"

            placeholder_trace: list[str] = []
            placeholder_live = _InjectedSession([], placeholder_trace)
            placeholder_kalshi = _InjectedSession([], placeholder_trace)
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": "your-api-key",
            }, clear=True):
                with self.assertRaisesRegex(
                    ValueError, "live_tennis_api_key_placeholder",
                ):
                    main([
                        "prepare-match", "--workspace", str(workspace),
                        "--match-id", "match-1",
                        "--model-player-a-id", "a",
                        "--model-player-b-id", "b",
                        "--player-a-ticker", "A-YES",
                        "--player-b-ticker", "B-YES",
                    ], stdout=StringIO(), services=OperatorServices(
                        live_session=placeholder_live,
                        kalshi_session=placeholder_kalshi,
                        clock=_StepClock(START - timedelta(days=1)),
                        quota_root=quota_root,
                    ))
            self.assertEqual(placeholder_trace, [])

            provider_key = "twjp_" + "synthetic_e2e_injected_only_7f3a91"
            all_kalshi_sessions: list[_InjectedSession] = []
            prepare_trace: list[str] = []
            prepare_live = _InjectedSession(
                [match_payload(status="upcoming")], prepare_trace,
            )
            prepare_kalshi = _InjectedSession([
                _active_market_payload("A-YES"),
                _active_market_payload("B-YES"),
            ], prepare_trace)
            all_kalshi_sessions.append(prepare_kalshi)
            prepare_output = StringIO()
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": provider_key,
            }, clear=True):
                self.assertEqual(main([
                    "prepare-match", "--workspace", str(workspace),
                    "--match-id", "match-1",
                    "--model-player-a-id", "a",
                    "--model-player-b-id", "b",
                    "--player-a-ticker", "A-YES",
                    "--player-b-ticker", "B-YES",
                ], stdout=prepare_output, services=OperatorServices(
                    live_session=prepare_live,
                    kalshi_session=prepare_kalshi,
                    clock=_StepClock(START - timedelta(hours=1)),
                    quota_root=quota_root,
                )), 0)
            prepare_live.assert_consumed()
            prepare_kalshi.assert_consumed()
            proposal = load_match_proposal(workspace / "proposal.json")
            self.assertEqual(proposal.claim_status, "NO_EDGE_CLAIM")
            self.assertEqual(proposal.mode, "paper")

            prematch_path, result_path, prematch, result = _trained_approval_files(
                root / "reviewed-model-sources",
            )
            approve_output = StringIO()
            self.assertEqual(main([
                "approve-match", "--workspace", str(workspace),
                "--proposal-digest", proposal.proposal_digest,
                "--reviewed-by", "e2e-operator",
                "--prematch-artifact", str(prematch_path),
                "--training-result", str(result_path),
            ], stdout=approve_output, services=OperatorServices(
                clock=_StepClock(START - timedelta(minutes=30)),
            )), 0)
            approved = load_approved_workspace(workspace)
            self.assertEqual(approved.prematch, prematch)
            self.assertEqual(approved.adaptive, result.artifacts.adaptive)  # type: ignore[attr-defined]
            self.assertEqual(approved.trade_value, result.artifacts.trade_value)  # type: ignore[attr-defined]
            prematch_path.unlink()
            result_path.unlink()
            reloaded = load_approved_workspace(workspace)
            self.assertEqual(reloaded.manifest, approved.manifest)
            self.assertEqual(reloaded.prematch, prematch)

            doctor_output = StringIO()
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": provider_key,
            }, clear=True):
                self.assertEqual(main([
                    "doctor", "--workspace", str(workspace),
                ], stdout=doctor_output), 0)
            self.assertIn("workspace=approved", doctor_output.getvalue())
            self.assertIn("kalshi_public=credential-blind", doctor_output.getvalue())

            timer = _Time()
            first_score = {
                "timestamp": "2026-08-07T12:00:00Z",
                "sets": [0, 0], "games": [[0], [0]],
                "points": ["0", "0"], "server": 1,
                "is_tiebreak": False,
            }
            second_score = {
                **first_score,
                "timestamp": "2026-08-07T12:00:30Z",
                "points": ["15", "0"],
            }
            collection_trace: list[str] = []
            collection_live = _InjectedSession([
                match_payload(), first_score, second_score,
                *([second_score] * 86),
            ], collection_trace)
            collection_kalshi = _InjectedSession(
                _collection_payloads(88), collection_trace,
            )
            all_kalshi_sessions.append(collection_kalshi)
            collect_output = StringIO()
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": provider_key,
            }, clear=True):
                self.assertEqual(main([
                    "collect", "--workspace", str(workspace),
                    "--latency-ms", "1000",
                ], stdout=collect_output, services=OperatorServices(
                    live_session=collection_live,
                    kalshi_session=collection_kalshi,
                    clock=timer.clock,
                    monotonic=timer.monotonic,
                    sleep=timer.sleep,
                    quota_root=quota_root,
                )), 0)
            collection_live.assert_consumed()
            collection_kalshi.assert_consumed()
            self.assertEqual(len((
                quota_root / "live_tennis_quota_attempts.jsonl"
            ).read_bytes().splitlines()), 90)

            settlement_trace: list[str] = []
            settlement_live = _InjectedSession([
                _completed_payload(),
            ], settlement_trace)
            settlement_kalshi = _InjectedSession([
                _market_payload("A-YES", result="yes", value="1.0000"),
                _market_payload("B-YES", result="no", value="0.0000"),
            ], settlement_trace)
            all_kalshi_sessions.append(settlement_kalshi)
            settle_output = StringIO()
            with patch.dict("os.environ", {
                "LIVETENNISAPI_KEY": provider_key,
            }, clear=True):
                self.assertEqual(main([
                    "reconcile-settlement", "--workspace", str(workspace),
                    "--latency-ms", "1000",
                ], stdout=settle_output, services=OperatorServices(
                    live_session=settlement_live,
                    kalshi_session=settlement_kalshi,
                    clock=timer.clock,
                    monotonic=timer.monotonic,
                    sleep=timer.sleep,
                    quota_root=quota_root,
                )), 0)
            settlement_live.assert_consumed()
            settlement_kalshi.assert_consumed()
            self.assertIn("livetennisapi.com", settlement_trace[0])
            self.assertTrue(all(
                "kalshi.com" in url for url in settlement_trace[1:]
            ))

            summary = ReplayVerifier(approved.state_root).verify()
            completed = verify_and_build_match(approved.state_root)
            self.assertEqual(summary.raw_observation_count, 88)
            self.assertEqual(summary.action_count, 3)
            self.assertEqual(summary.horizon_label_count, 9)
            self.assertEqual(summary.settlement_label_count, 3)
            self.assertEqual(len(completed.adaptive_rows), 1)
            self.assertEqual(len(completed.trade_rows), 6)
            self.assertEqual(
                {row.action_kind for row in completed.trade_rows},
                {ActionKind.BUY_A, ActionKind.BUY_B},
            )

            with JsonlStore(approved.state_root) as store:
                actions = tuple(store.records("derived_actions"))
                self.assertEqual(
                    {row["action"] for row in actions},
                    {"buy_a", "buy_b", "wait"},
                )
                self.assertEqual(
                    len(tuple(store.records("derived_decision_contexts"))), 1,
                )
                runtime_artifacts = {
                    row["kind"]: row["artifact_digest"]
                    for row in store.records("derived_artifacts")
                }
                self.assertEqual(runtime_artifacts, {
                    "prematch": prematch.artifact_digest,  # type: ignore[attr-defined]
                    "adaptive": result.artifacts.adaptive.artifact_digest,  # type: ignore[attr-defined]
                    "trade_value": result.artifacts.trade_value.artifact_digest,  # type: ignore[attr-defined]
                })

            kalshi_urls = [
                url for session in all_kalshi_sessions for url in session.urls
            ]
            concrete_routes = {
                re.sub(
                    r"/markets/[^/]+", "/markets/{ticker}",
                    urlparse(url).path,
                )
                for url in kalshi_urls
            }
            self.assertEqual(concrete_routes, {
                "/trade-api/v2/markets/{ticker}",
                "/trade-api/v2/markets/{ticker}/orderbook",
            })
            self.assertEqual({
                match.group(1)
                for url in kalshi_urls
                if (match := re.search(r"/markets/([^/]+)", url))
            }, {"A-YES", "B-YES"})
            self.assertTrue(all(
                "Authorization" not in headers
                for session in all_kalshi_sessions
                for headers in session.headers
            ))

            secret = provider_key.encode("ascii")
            command_outputs = (
                prepare_output.getvalue(), approve_output.getvalue(),
                doctor_output.getvalue(), collect_output.getvalue(),
                settle_output.getvalue(),
            )
            self.assertTrue(all(
                "NO_EDGE_CLAIM" in value and "paper-only" in value
                for value in command_outputs
            ))
            output_bytes = "".join(command_outputs).encode("utf-8")
            self.assertNotIn(secret, output_bytes)
            for path in workspace.rglob("*"):
                if path.is_file():
                    self.assertNotIn(secret, path.read_bytes(), str(path))

            json_values: list[object] = []
            for path in workspace.rglob("*"):
                if not path.is_file() or path.suffix not in {".json", ".jsonl"}:
                    continue
                for line in path.read_text(encoding="ascii").splitlines():
                    json_values.append(json.loads(line))
            claim_statuses = [
                item for value in json_values
                for item in _json_values(value, "claim_status")
            ]
            edge_claims = [
                item for value in json_values
                for item in _json_values(value, "edge_claim")
            ]
            modes = [
                item for value in json_values
                for item in _json_values(value, "mode")
            ]
            self.assertGreaterEqual(len(claim_statuses), 4)
            self.assertEqual(set(claim_statuses), {"NO_EDGE_CLAIM"})
            self.assertGreaterEqual(len(edge_claims), 4)
            self.assertEqual(set(edge_claims), {False})
            self.assertGreaterEqual(len(modes), 2)
            self.assertEqual(set(modes), {"paper"})

            self.assertTrue(all(
                forbidden not in sys.modules
                for forbidden in (
                    "executor", "kalshi_client", "order_journal",
                    "order_resolution", "pnl_ledger", "safety",
                )
            ))


if __name__ == "__main__":
    unittest.main()
