from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest

from inci_shadow_lab.live_tennis_transport import (
    BASE_URL,
    DEFAULT_DAILY_BUDGET,
    MAX_RESPONSE_BYTES,
    POLL_INTERVAL_S,
    REQUEST_TIMEOUT_S,
    LiveTennisPoller,
    LiveTennisQuotaExceeded,
    LiveTennisRateLimited,
    LiveTennisResponseError,
    LiveTennisTransport,
    LiveTennisTransportError,
)


UTC = timezone.utc
KEY = "the-secret-live-tennis-key"
NOW = datetime(2026, 8, 7, 23, 59, 50, tzinfo=UTC)


class FakeClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        headers: dict[str, str] | None = None,
        content: bytes = b'{"id":"match-7"}',
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "application/json; charset=utf-8"}
        self.content = content

    def iter_content(self, chunk_size: int) -> list[bytes]:
        return [self.content[index:index + chunk_size] for index in range(0, len(self.content), chunk_size)]


class FakeSession:
    def __init__(self, responses: list[FakeResponse | Exception] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, str], float, bool, bool]] = []
        self.before_get: Callable[[], None] | None = None

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str],
        timeout: float,
        allow_redirects: bool,
        stream: bool,
    ) -> FakeResponse:
        self.calls.append((url, headers, timeout, allow_redirects, stream))
        if self.before_get is not None:
            self.before_get()
        if not self.responses:
            return FakeResponse()
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class LiveTennisTransportTests(unittest.TestCase):
    def make_transport(
        self,
        root: Path,
        session: FakeSession,
        clock: FakeClock,
        *,
        daily_budget: int = DEFAULT_DAILY_BUDGET,
        api_key: str = KEY,
    ) -> LiveTennisTransport:
        client = LiveTennisTransport(
            session=session,
            ledger_root=root,
            clock=clock,
            daily_budget=daily_budget,
            api_key=api_key,
        )
        self.addCleanup(client.close)
        return client

    def test_allowlisted_get_routes_send_bearer_header_without_a_public_request_escape_hatch(self) -> None:
        """A route/method expansion could turn the score credential into a general HTTP capability."""
        with tempfile.TemporaryDirectory() as directory:
            session = FakeSession()
            client = self.make_transport(Path(directory), session, FakeClock())
            self.assertEqual(client.get_match("match 7"), {"id": "match-7"})
            self.assertEqual(client.get_score("match 7"), {"id": "match-7"})
            self.assertFalse(hasattr(client, "request"))
            self.assertEqual(
                [call[0] for call in session.calls],
                [
                    f"{BASE_URL}/matches/match%207",
                    f"{BASE_URL}/matches/match%207/score",
                ],
            )
            for _url, headers, timeout, allow_redirects, stream in session.calls:
                self.assertEqual(headers, {
                    "Accept": "application/json",
                    "Authorization": f"Bearer {KEY}",
                    "User-Agent": "inci-shadow-lab/live-tennis",
                })
                self.assertEqual(timeout, REQUEST_TIMEOUT_S)
                self.assertFalse(allow_redirects)
                self.assertTrue(stream)

    def test_rejects_redirects_non_json_and_oversized_responses_without_leaking_authentication(self) -> None:
        """Accepting an unbounded or redirected response could expose credentials or malformed evidence."""
        cases = (
            ("redirect", FakeResponse(302), "live_tennis_redirect_refused"),
            ("html", FakeResponse(headers={"Content-Type": "text/html"}), "live_tennis_content_type_invalid"),
            (
                "oversized",
                FakeResponse(content=b"x" * (MAX_RESPONSE_BYTES + 1)),
                "live_tennis_response_too_large",
            ),
        )
        for name, response, expected in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                client = self.make_transport(Path(directory), FakeSession([response]), FakeClock())
                with self.assertRaisesRegex(LiveTennisResponseError, expected) as raised:
                    client.get_match("match-7")
                self.assertNotIn(KEY, str(raised.exception))
                self.assertNotIn("Authorization", str(raised.exception))

    def test_timeout_and_429_have_safe_errors_and_each_consumes_an_attempt(self) -> None:
        """Retrying failures without accounting would exceed the provider's daily free allowance."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = FakeSession([
                TimeoutError(f"timeout with {KEY}"),
                FakeResponse(429),
            ])
            client = self.make_transport(root, session, FakeClock(), daily_budget=3)
            with self.assertRaisesRegex(LiveTennisTransportError, "live_tennis_network_error") as timeout:
                client.get_match("match-7")
            self.assertNotIn(KEY, str(timeout.exception))
            self.assertEqual(client.quota_used(), 1)
            with self.assertRaises(LiveTennisRateLimited) as limited:
                client.get_score("match-7")
            self.assertNotIn(KEY, str(limited.exception))
            self.assertEqual(client.quota_used(), 2)
            self.assertEqual(len(session.calls), 2)

    def test_response_access_failures_cannot_echo_the_key(self) -> None:
        """Letting a third-party response object's error escape could log the bearer credential."""
        class ExplodingResponse:
            @property
            def status_code(self) -> int:
                raise RuntimeError(f"response failure {KEY}")

        with tempfile.TemporaryDirectory() as directory:
            client = self.make_transport(
                Path(directory), FakeSession([ExplodingResponse()]), FakeClock(),
            )
            with self.assertRaisesRegex(LiveTennisResponseError, "live_tennis_response_invalid") as raised:
                client.get_match("match-7")
            self.assertNotIn(KEY, str(raised.exception))

    def test_records_the_attempt_before_network_dispatch(self) -> None:
        """Appending after the HTTP call would lose attempts when a process crashes in flight."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = FakeSession([TimeoutError("network lost")])
            client = self.make_transport(root, session, FakeClock(), daily_budget=2)
            observed: list[int] = []
            session.before_get = lambda: observed.append(client.quota_used())
            with self.assertRaises(LiveTennisTransportError):
                client.get_match("match-7")
            self.assertEqual(observed, [1])
            client.close()
            reopened = self.make_transport(root, FakeSession(), FakeClock(), daily_budget=2)
            self.assertEqual(reopened.quota_used(), 1)
            reopened.close()

    def test_default_budget_stops_the_901st_attempt(self) -> None:
        """A default above 900 would consume the 100-request operational reserve."""
        with tempfile.TemporaryDirectory() as directory:
            session = FakeSession()
            client = self.make_transport(Path(directory), session, FakeClock())
            for _ in range(DEFAULT_DAILY_BUDGET):
                client.get_score("match-7")
            with self.assertRaises(LiveTennisQuotaExceeded):
                client.get_score("match-7")
            self.assertEqual(client.quota_used(), 900)
            self.assertEqual(len(session.calls), 900)
            client.close()

    def test_utc_rollover_resets_only_the_current_days_budget(self) -> None:
        """Using local calendar days could reject valid UTC-day collection or overrun a provider day."""
        with tempfile.TemporaryDirectory() as directory:
            clock = FakeClock()
            session = FakeSession()
            client = self.make_transport(Path(directory), session, clock, daily_budget=1)
            client.get_match("match-7")
            with self.assertRaises(LiveTennisQuotaExceeded):
                client.get_match("match-7")
            clock.value += timedelta(seconds=10)
            self.assertEqual(clock.value.date().isoformat(), "2026-08-08")
            client.get_match("match-7")
            self.assertEqual(client.quota_used(), 1)
            self.assertEqual(len(session.calls), 2)
            client.close()

    def test_reopened_ledger_enforces_remaining_budget_and_never_persists_key_or_headers(self) -> None:
        """Dropping durable attempts on restart would permit quota bypass and could expose credentials on disk."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = self.make_transport(root, FakeSession(), FakeClock(), daily_budget=2)
            original.get_match("match-7")
            original.close()
            restored_session = FakeSession()
            restored = self.make_transport(root, restored_session, FakeClock(), daily_budget=2)
            self.assertEqual(restored.quota_used(), 1)
            restored.get_score("match-7")
            with self.assertRaises(LiveTennisQuotaExceeded):
                restored.get_score("match-7")
            for path in root.rglob("*"):
                if path.is_file():
                    text = path.read_text(encoding="ascii")
                    self.assertNotIn(KEY, text)
                    self.assertNotIn("Authorization", text)
            restored.close()

    def test_api_key_comes_from_supported_environment_names(self) -> None:
        """Ignoring the documented environment names would silently disable authenticated collection."""
        with tempfile.TemporaryDirectory() as directory:
            prior_primary = os.environ.pop("LIVETENNISAPI_KEY", None)
            prior_secondary = os.environ.get("LIVETENNIS_API_KEY")
            try:
                os.environ["LIVETENNIS_API_KEY"] = KEY
                session = FakeSession()
                client = LiveTennisTransport(
                    session=session, ledger_root=Path(directory), clock=FakeClock(),
                )
                client.get_match("match-7")
                self.assertEqual(session.calls[0][1]["Authorization"], f"Bearer {KEY}")
                client.close()
            finally:
                if prior_primary is not None:
                    os.environ["LIVETENNISAPI_KEY"] = prior_primary
                if prior_secondary is None:
                    os.environ.pop("LIVETENNIS_API_KEY", None)
                else:
                    os.environ["LIVETENNIS_API_KEY"] = prior_secondary


class LiveTennisPollerTests(unittest.TestCase):
    def test_poller_uses_exactly_thirty_seconds_between_score_polls(self) -> None:
        """A caller-configurable or shortened cadence could exhaust the reserved free-tier budget."""
        class Transport:
            def __init__(self) -> None:
                self.match_ids: list[str] = []

            def get_score(self, match_id: str) -> dict[str, str]:
                self.match_ids.append(match_id)
                return {"id": match_id}

        transport = Transport()
        sleeps: list[float] = []
        remaining = [False, False, True]
        poller = LiveTennisPoller(
            transport=transport,
            match_id="match-7",
            sleep=sleeps.append,
        )
        poller.run(should_stop=lambda: remaining.pop(0))
        self.assertEqual(POLL_INTERVAL_S, 30)
        self.assertEqual(transport.match_ids, ["match-7", "match-7"])
        self.assertEqual(sleeps, [30, 30])


if __name__ == "__main__":
    unittest.main()
