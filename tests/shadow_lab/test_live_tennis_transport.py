from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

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
    inspect_live_tennis_quota,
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
        close_error: Exception | None = None,
        iter_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "application/json; charset=utf-8"}
        self.content = content
        self.close_calls = 0
        self.close_error = close_error
        self.iter_error = iter_error

    def iter_content(self, chunk_size: int) -> list[bytes]:
        if self.iter_error is not None:
            raise self.iter_error
        return [self.content[index:index + chunk_size] for index in range(0, len(self.content), chunk_size)]

    def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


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
    QUOTA_FILE = "live_tennis_quota_attempts.jsonl"

    def test_read_only_quota_inspector_reports_zero_without_creating_state(self) -> None:
        """Creating the ledger from doctor would make a readiness check mutate provider state."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "missing-quota"

            status = inspect_live_tennis_quota(root, clock=FakeClock())

            self.assertEqual(status.ledger_root, root)
            self.assertEqual(status.utc_day, "2026-08-07")
            self.assertEqual(status.used, 0)
            self.assertEqual(status.collection_remaining, 90)
            self.assertFalse(root.exists())

    def test_read_only_quota_inspector_reports_existing_shared_usage(self) -> None:
        """Reading a stale default would make doctor overstate collection capacity."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "quota"
            client = LiveTennisTransport(
                session=FakeSession([FakeResponse(), FakeResponse()]),
                ledger_root=root,
                clock=FakeClock(),
                api_key=KEY,
            )
            self.addCleanup(client.close)
            client.get_match("match-7")
            client.get_score("match-7")
            ledger = root / self.QUOTA_FILE
            before = ledger.read_bytes()

            status = inspect_live_tennis_quota(root, clock=FakeClock())

            self.assertEqual(status.used, 2)
            self.assertEqual(status.collection_remaining, 88)
            self.assertEqual(ledger.read_bytes(), before)

    def test_read_only_quota_inspector_rejects_ledger_replacement_at_lock(self) -> None:
        """A path swap during inspection must not report usage from a detached inode."""
        from inci_shadow_lab import live_tennis_transport as module

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "quota"
            client = LiveTennisTransport(
                session=FakeSession([FakeResponse()]),
                ledger_root=root,
                clock=FakeClock(),
                api_key=KEY,
            )
            self.addCleanup(client.close)
            client.get_match("match-7")
            ledger = root / self.QUOTA_FILE
            detached = root / "detached-ledger"
            real_flock = module.fcntl.flock
            replaced = False

            def replace_then_lock(descriptor: int, operation: int) -> None:
                nonlocal replaced
                if operation & fcntl.LOCK_SH and not replaced:
                    replaced = True
                    ledger.rename(detached)
                    ledger.write_bytes(detached.read_bytes())
                real_flock(descriptor, operation)

            with patch.object(module.fcntl, "flock", side_effect=replace_then_lock):
                with self.assertRaisesRegex(ValueError, "^quota_root_layout_invalid$"):
                    inspect_live_tennis_quota(root, clock=FakeClock())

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
            ledger_root=root.resolve(strict=False),
            clock=clock,
            daily_budget=daily_budget,
            api_key=api_key,
        )
        self.addCleanup(client.close)
        return client

    def test_success_response_rejects_reflected_api_key_without_leaking_it(self) -> None:
        """Removing response credential scanning would persist a reflected bearer secret."""
        for name, key, payload in (
            (
                "raw body",
                "reflected-provider-key",
                {"id": "match-7", "debug": "reflected-provider-key"},
            ),
            (
                "decoded string",
                'reflected-"quoted-key',
                {"id": "match-7", "debug": 'reflected-"quoted-key'},
            ),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                response = FakeResponse(content=json.dumps(payload).encode("utf-8"))
                client = LiveTennisTransport(
                    session=FakeSession([response]),
                    ledger_root=Path(directory).resolve(),
                    clock=FakeClock(),
                    api_key=key,
                )
                self.addCleanup(client.close)

                with self.assertRaisesRegex(
                    LiveTennisResponseError,
                    "^live_tennis_response_contains_credential$",
                ) as caught:
                    client.get_match("match-7")

                self.assertNotIn(key, str(caught.exception))
                self.assertEqual(response.close_calls, 1)
                self.assertEqual(client.quota_used(), 1)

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
                    "X-API-Key": KEY,
                    "User-Agent": "inci-shadow-lab/live-tennis",
                })
                self.assertEqual(timeout, REQUEST_TIMEOUT_S)
                self.assertFalse(allow_redirects)
                self.assertTrue(stream)

    def test_unresolved_standard_temporary_path_is_canonicalized_internally(self) -> None:
        """A standard /var alias must work without callers resolving it first."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "quota"
            session = FakeSession()
            client = LiveTennisTransport(
                session=session, ledger_root=root,
                clock=FakeClock(), daily_budget=1, api_key=KEY,
            )
            self.addCleanup(client.close)

            client.get_match("match-7")

            self.assertEqual(len(session.calls), 1)
            self.assertTrue(root.resolve().joinpath(self.QUOTA_FILE).is_file())

    def test_quota_root_and_ledger_are_restricted_to_owner_access(self) -> None:
        """Permissive provider state could expose durable quota metadata to other users."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "quota"
            root.mkdir(mode=0o777)
            root.chmod(0o777)
            ledger = root / self.QUOTA_FILE
            ledger.write_bytes(b"")
            ledger.chmod(0o666)

            client = self.make_transport(root, FakeSession(), FakeClock())

            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(ledger.stat().st_mode), 0o600)

    def test_pid_drift_rejects_public_methods_and_the_locked_operation(self) -> None:
        """A fork-inherited transport must fail before consulting its copied dependencies."""
        class ExplodingClock:
            def __call__(self) -> datetime:
                raise AssertionError("clock consulted after pid drift")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            session = FakeSession()
            client = LiveTennisTransport(
                session=session, ledger_root=root,
                clock=ExplodingClock(), daily_budget=1, api_key=KEY,
            )
            self.addCleanup(client.close)
            creator_pid = os.getpid()

            with patch(
                "inci_shadow_lab.live_tennis_transport.os.getpid",
                return_value=creator_pid + 1,
            ):
                for method in (
                    client.quota_used,
                    lambda: client.get_match("match-7"),
                    lambda: client.get_score("match-7"),
                ):
                    with self.subTest(method=method), self.assertRaisesRegex(
                        LiveTennisTransportError, "live_tennis_transport_forked",
                    ):
                        method()
                with self.assertRaisesRegex(
                    LiveTennisTransportError, "live_tennis_transport_forked",
                ):
                    with client._locked_ledger():
                        self.fail("pid-drifted transport acquired the ledger lock")

            self.assertEqual(session.calls, [])
            self.assertEqual((root / self.QUOTA_FILE).read_bytes(), b"")

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_forked_child_cannot_use_an_inherited_transport(self) -> None:
        """An inherited open-file description must never bypass quota serialization."""
        class CountingClock:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self) -> datetime:
                self.calls += 1
                return NOW

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            clock = CountingClock()
            session = FakeSession()
            client = LiveTennisTransport(
                session=session, ledger_root=root,
                clock=clock, daily_budget=1, api_key=KEY,
            )
            self.addCleanup(client.close)
            read_fd, write_fd = os.pipe()
            child_pid = os.fork()
            if child_pid == 0:  # pragma: no cover - assertions run in parent
                os.close(read_fd)
                try:
                    client.get_match("match-7")
                    result = f"ok|{clock.calls}|{len(session.calls)}"
                except Exception as error:  # noqa: BLE001 - serialized for parent assertion
                    result = (
                        f"{type(error).__name__}|{error}|"
                        f"{clock.calls}|{len(session.calls)}"
                    )
                os.write(write_fd, result.encode("ascii"))
                os.close(write_fd)
                os._exit(0)

            os.close(write_fd)
            result = os.read(read_fd, 4096).decode("ascii")
            os.close(read_fd)
            waited_pid, wait_status = os.waitpid(child_pid, 0)

            self.assertEqual(waited_pid, child_pid)
            self.assertTrue(os.WIFEXITED(wait_status))
            self.assertEqual(os.WEXITSTATUS(wait_status), 0)
            self.assertEqual(
                result,
                "LiveTennisTransportError|live_tennis_transport_forked|0|0",
            )
            self.assertEqual(session.calls, [])
            self.assertEqual(clock.calls, 0)
            self.assertEqual((root / self.QUOTA_FILE).read_bytes(), b"")

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_child_constructed_transports_share_and_enforce_one_budget(self) -> None:
        """Fresh child transports must retain cross-process quota serialization."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            initializer = self.make_transport(root, FakeSession(), FakeClock())
            initializer.close()
            start_read, start_write = os.pipe()
            children: list[tuple[int, int]] = []

            for _ in range(2):
                result_read, result_write = os.pipe()
                child_pid = os.fork()
                if child_pid == 0:  # pragma: no cover - assertions run in parent
                    os.close(start_write)
                    os.close(result_read)
                    os.read(start_read, 1)
                    session = FakeSession()
                    try:
                        child = LiveTennisTransport(
                            session=session, ledger_root=root,
                            clock=FakeClock(), daily_budget=1, api_key=KEY,
                        )
                        try:
                            child.get_match("match-7")
                            result = f"ok|{len(session.calls)}"
                        except Exception as error:  # noqa: BLE001 - parent checks public result
                            result = f"{type(error).__name__}|{len(session.calls)}"
                        finally:
                            child.close()
                    except Exception as error:  # noqa: BLE001 - parent checks constructor result
                        result = f"construct:{type(error).__name__}|{len(session.calls)}"
                    os.write(result_write, result.encode("ascii"))
                    os.close(result_write)
                    os.close(start_read)
                    os._exit(0)
                os.close(result_write)
                children.append((child_pid, result_read))

            os.close(start_read)
            os.write(start_write, b"12")
            os.close(start_write)
            results: list[str] = []
            for child_pid, result_read in children:
                results.append(os.read(result_read, 4096).decode("ascii"))
                os.close(result_read)
                waited_pid, wait_status = os.waitpid(child_pid, 0)
                self.assertEqual(waited_pid, child_pid)
                self.assertTrue(os.WIFEXITED(wait_status))
                self.assertEqual(os.WEXITSTATUS(wait_status), 0)

            self.assertEqual(
                sorted(results),
                ["LiveTennisQuotaExceeded|0", "ok|1"],
            )
            self.assertEqual(
                len((root / self.QUOTA_FILE).read_bytes().splitlines()),
                1,
            )

    def test_constructed_clients_ignore_quota_root_path_replacement(self) -> None:
        """Pinned descriptors must serialize even after the root pathname is replaced."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "quota"
            first_session, second_session = FakeSession(), FakeSession()
            first = self.make_transport(root, first_session, FakeClock(), daily_budget=1)
            second = self.make_transport(root, second_session, FakeClock(), daily_budget=1)
            detached = base / "detached-quota"
            root.rename(detached)
            root.mkdir()
            (root / self.QUOTA_FILE).write_bytes(b"")
            gate = threading.Barrier(2)
            failures: list[Exception] = []

            def request(client: LiveTennisTransport) -> None:
                try:
                    gate.wait()
                    client.get_match("match-7")
                except Exception as error:  # noqa: BLE001 - assertion inspects public result
                    failures.append(error)

            threads = [threading.Thread(target=request, args=(client,)) for client in (first, second)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(len(first_session.calls) + len(second_session.calls), 1)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], LiveTennisQuotaExceeded)
            self.assertEqual(len((detached / self.QUOTA_FILE).read_bytes().splitlines()), 1)
            self.assertEqual((root / self.QUOTA_FILE).read_bytes(), b"")

    def test_constructed_clients_ignore_quota_file_entry_replacement(self) -> None:
        """Replacing the ledger directory entry cannot split the retained flock inode."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "quota"
            first_session, second_session = FakeSession(), FakeSession()
            first = self.make_transport(root, first_session, FakeClock(), daily_budget=1)
            second = self.make_transport(root, second_session, FakeClock(), daily_budget=1)
            ledger = root / self.QUOTA_FILE
            detached = root / "detached-ledger"
            ledger.rename(detached)
            ledger.write_bytes(b"")
            gate = threading.Barrier(2)
            failures: list[Exception] = []

            def request(client: LiveTennisTransport) -> None:
                try:
                    gate.wait()
                    client.get_score("match-7")
                except Exception as error:  # noqa: BLE001 - assertion inspects public result
                    failures.append(error)

            threads = [threading.Thread(target=request, args=(client,)) for client in (first, second)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(len(first_session.calls) + len(second_session.calls), 1)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], LiveTennisQuotaExceeded)
            self.assertEqual(len(detached.read_bytes().splitlines()), 1)
            self.assertEqual(ledger.read_bytes(), b"")

    def test_rejects_redirects_non_json_and_oversized_responses_without_leaking_authentication(self) -> None:
        """Accepting an unbounded or redirected response could expose credentials or malformed evidence."""
        cases = (
            ("redirect", FakeResponse(302), "live_tennis_redirect_refused"),
            ("unauthorized", FakeResponse(401), "live_tennis_unauthorized"),
            ("forbidden", FakeResponse(403), "live_tennis_unauthorized"),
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

    def test_unwraps_single_object_data_envelope_for_match_and_score(self) -> None:
        """Provider single-resource responses may wrap the object under data."""
        with tempfile.TemporaryDirectory() as directory:
            match_body = {
                "data": {
                    "id": "match-7",
                    "status": "live",
                    "tour": "atp",
                    "format": "BO3",
                    "is_doubles": False,
                    "surface": "hard",
                    "scheduled_time": "2026-08-11T16:30:00Z",
                    "players": {
                        "p1": {"id": 1, "name": "Ada Ace"},
                        "p2": {"id": 2, "name": "Bea Break"},
                    },
                }
            }
            score_body = {
                "data": {
                    "sets": [0, 0],
                    "games": [[0], [0]],
                    "points": ["0", "0"],
                    "server": 1,
                    "is_tiebreak": False,
                    "timestamp": "2026-08-11T16:31:00Z",
                }
            }
            session = FakeSession([
                FakeResponse(content=json.dumps(match_body).encode("utf-8")),
                FakeResponse(content=json.dumps(score_body).encode("utf-8")),
            ])
            client = self.make_transport(Path(directory), session, FakeClock())
            match = client.get_match("match-7")
            score = client.get_score("match-7")
            self.assertEqual(match["id"], "match-7")
            self.assertNotIn("data", match)
            self.assertEqual(score["server"], 1)
            self.assertNotIn("data", score)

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

    def test_closes_streamed_responses_on_success_and_every_rejection_path(self) -> None:
        """Leaving rejected streaming responses open would eventually exhaust the HTTP connection pool."""
        cases = (
            ("success", FakeResponse(), None),
            ("redirect", FakeResponse(302), LiveTennisResponseError),
            ("rate limited", FakeResponse(429), LiveTennisRateLimited),
            ("content type", FakeResponse(headers={"Content-Type": "text/html"}), LiveTennisResponseError),
            ("oversized", FakeResponse(content=b"x" * (MAX_RESPONSE_BYTES + 1)), LiveTennisResponseError),
            ("read failure", FakeResponse(iter_error=RuntimeError("broken body")), LiveTennisResponseError),
        )
        for name, response, expected_error in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                client = self.make_transport(Path(directory), FakeSession([response]), FakeClock())
                if expected_error is None:
                    self.assertEqual(client.get_match("match-7"), {"id": "match-7"})
                else:
                    with self.assertRaises(expected_error):
                        client.get_match("match-7")
                self.assertEqual(response.close_calls, 1)

    def test_response_close_errors_do_not_replace_or_expose_the_transport_result(self) -> None:
        """A close error can carry third-party text and must not replace a safe provider failure."""
        response = FakeResponse(429, close_error=RuntimeError(f"close failed {KEY}"))
        with tempfile.TemporaryDirectory() as directory:
            client = self.make_transport(Path(directory), FakeSession([response]), FakeClock())
            with self.assertRaises(LiveTennisRateLimited) as raised:
                client.get_match("match-7")
            self.assertNotIn(KEY, str(raised.exception))
            self.assertEqual(response.close_calls, 1)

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

    def test_default_hard_limit_stops_the_101st_attempt_before_dispatch(self) -> None:
        """The provider transport owns the 100-call hard stop, including recovery calls."""
        with tempfile.TemporaryDirectory() as directory:
            session = FakeSession()
            client = self.make_transport(Path(directory), session, FakeClock())
            for _ in range(DEFAULT_DAILY_BUDGET):
                client.get_score("match-7")
            with self.assertRaises(LiveTennisQuotaExceeded):
                client.get_score("match-7")
            self.assertEqual(DEFAULT_DAILY_BUDGET, 100)
            self.assertEqual(client.quota_used(), 100)
            self.assertEqual(len(session.calls), 100)
            client.close()

    def test_collection_cap_leaves_calls_91_through_100_for_recovery(self) -> None:
        """A collection client cannot consume the reserve, while the shared hard-limit client can."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collection_session = FakeSession()
            collection = self.make_transport(
                root, collection_session, FakeClock(), daily_budget=90,
            )
            for _ in range(90):
                collection.get_score("match-7")
            with self.assertRaises(LiveTennisQuotaExceeded):
                collection.get_score("match-7")
            self.assertEqual(len(collection_session.calls), 90)

            recovery_session = FakeSession()
            recovery = self.make_transport(root, recovery_session, FakeClock())
            for _ in range(10):
                recovery.get_match("match-7")
            with self.assertRaises(LiveTennisQuotaExceeded):
                recovery.get_match("match-7")
            self.assertEqual(recovery.quota_used(), 100)
            self.assertEqual(len(recovery_session.calls), 10)
            for path in root.rglob("*"):
                if path.is_file():
                    persisted = path.read_text(encoding="ascii")
                    self.assertNotIn(KEY, persisted)
                    self.assertNotIn("Authorization", persisted)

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

    def test_contended_attempt_uses_the_utc_day_after_acquiring_the_shared_lock(self) -> None:
        """A waiter crossing UTC midnight must count toward the new day before dispatch."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clock = FakeClock()
            session = FakeSession()
            client = self.make_transport(root, session, clock)
            lock_path = root / self.QUOTA_FILE
            contending = threading.Event()
            failures: list[Exception] = []
            real_flock = fcntl.flock

            def request() -> None:
                try:
                    client.get_match("match-7")
                except Exception as error:  # noqa: BLE001 - assertion inspects worker result
                    failures.append(error)

            worker = threading.Thread(target=request)

            def observed_flock(descriptor: int, operation: int) -> object:
                if threading.current_thread() is worker and operation == fcntl.LOCK_EX:
                    contending.set()
                return real_flock(descriptor, operation)

            with lock_path.open("a+b") as held_lock:
                real_flock(held_lock.fileno(), fcntl.LOCK_EX)
                try:
                    with patch(
                        "inci_shadow_lab.live_tennis_transport.fcntl.flock",
                        side_effect=observed_flock,
                    ):
                        worker.start()
                        self.assertTrue(contending.wait(timeout=2))
                        clock.value += timedelta(seconds=10)
                        self.assertEqual(clock.value.date().isoformat(), "2026-08-08")
                        real_flock(held_lock.fileno(), fcntl.LOCK_UN)
                        worker.join(timeout=2)
                finally:
                    real_flock(held_lock.fileno(), fcntl.LOCK_UN)

            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            for _ in range(99):
                client.get_score("match-7")
            self.assertEqual(len(session.calls), 100)
            with self.assertRaises(LiveTennisQuotaExceeded):
                client.get_score("match-7")
            self.assertEqual(len(session.calls), 100)
            self.assertEqual(client.quota_used(), 100)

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

    def test_reopen_rejects_noncanonical_tampered_and_incomplete_quota_rows(self) -> None:
        """A pinned ledger still requires exact canonical, digest-valid complete rows."""
        cases = {
            "noncanonical": lambda data: b" " + data,
            "digest mismatch": lambda data: data.replace(
                b'"route":"match"', b'"route":"score"', 1,
            ),
            "incomplete": lambda data: data.rstrip(b"\n"),
        }
        for name, tamper in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                original = self.make_transport(root, FakeSession(), FakeClock())
                original.get_match("match-7")
                original.close()
                ledger = root / self.QUOTA_FILE
                ledger.write_bytes(tamper(ledger.read_bytes()))

                with self.assertRaisesRegex(
                    ValueError, "live_tennis_quota_ledger_invalid",
                ):
                    LiveTennisTransport(
                        session=FakeSession(), ledger_root=root,
                        clock=FakeClock(), api_key=KEY,
                    )

    def test_shared_ledger_reservation_is_atomic_across_clients_and_restart(self) -> None:
        """Stale per-client counters could dispatch twice while persisting only one quota attempt."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first_session, second_session = FakeSession(), FakeSession()
            first = self.make_transport(root, first_session, FakeClock(), daily_budget=1)
            second = self.make_transport(root, second_session, FakeClock(), daily_budget=1)
            gate = threading.Barrier(2)
            failures: list[Exception] = []

            def request(client: LiveTennisTransport) -> None:
                try:
                    gate.wait()
                    client.get_match("match-7")
                except Exception as error:  # noqa: BLE001 - assertions inspect the public result
                    failures.append(error)

            threads = [threading.Thread(target=request, args=(client,)) for client in (first, second)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(len(first_session.calls) + len(second_session.calls), 1)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], LiveTennisQuotaExceeded)
            first.close()
            second.close()
            reopened = self.make_transport(root, FakeSession(), FakeClock(), daily_budget=1)
            self.assertEqual(reopened.quota_used(), 1)
            with self.assertRaises(LiveTennisQuotaExceeded):
                reopened.get_match("match-7")
            reopened.close()

    def test_concurrent_first_use_initializes_the_shared_ledger_under_lock(self) -> None:
        """Two first-use processes must not race ledger creation or validation."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "missing-ledger"
            gate = threading.Barrier(2)
            clients: list[LiveTennisTransport] = []
            failures: list[Exception] = []

            def construct() -> None:
                try:
                    gate.wait()
                    clients.append(LiveTennisTransport(
                        session=FakeSession(), ledger_root=root,
                        clock=FakeClock(), daily_budget=1, api_key=KEY,
                    ))
                except Exception as error:  # noqa: BLE001 - public constructor result
                    failures.append(error)

            threads = [threading.Thread(target=construct) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.addCleanup(lambda: [client.close() for client in clients])
            self.assertEqual(failures, [])
            self.assertEqual(len(clients), 2)

    def test_direct_transport_rejects_a_symlinked_ledger_root_without_mutation(self) -> None:
        """Direct callers cannot redirect quota accounting into a foreign directory."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            target = parent / "foreign"
            target.mkdir()
            ledger_link = parent / "quota-link"
            ledger_link.symlink_to(target, target_is_directory=True)

            with self.assertRaisesRegex(ValueError, "quota_root_symlink_invalid"):
                LiveTennisTransport(
                    session=FakeSession(), ledger_root=ledger_link,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertTrue(ledger_link.is_symlink())
            self.assertEqual(tuple(target.iterdir()), ())

    def test_direct_transport_rejects_a_foreign_ledger_layout_without_mutation(self) -> None:
        """Direct callers cannot adopt a general directory as the quota ledger."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            foreign = root / "unrelated.txt"
            foreign.write_text("foreign", encoding="ascii")

            with self.assertRaisesRegex(ValueError, "quota_root_layout_invalid"):
                LiveTennisTransport(
                    session=FakeSession(), ledger_root=root,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertEqual(tuple(root.iterdir()), (foreign,))
            self.assertEqual(foreign.read_text(encoding="ascii"), "foreign")

    def test_direct_transport_rejects_the_legacy_multi_file_layout_without_mutation(self) -> None:
        """Migration from the retired JsonlStore layout is deliberately out of scope."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "raw").mkdir()
            (root / "derived").mkdir()

            with self.assertRaisesRegex(ValueError, "quota_root_layout_invalid"):
                LiveTennisTransport(
                    session=FakeSession(), ledger_root=root,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertEqual(tuple((root / "raw").iterdir()), ())
            self.assertEqual(tuple((root / "derived").iterdir()), ())
            self.assertFalse((root / self.QUOTA_FILE).exists())

    def test_direct_transport_rejects_a_symlinked_ledger_file_without_mutation(self) -> None:
        """The retained quota file must not follow a link outside its root."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            root = parent / "quota"
            root.mkdir()
            foreign = parent / "foreign.jsonl"
            foreign.write_bytes(b"foreign")
            (root / self.QUOTA_FILE).symlink_to(foreign)

            with self.assertRaisesRegex(ValueError, "quota_root_layout_invalid"):
                LiveTennisTransport(
                    session=FakeSession(), ledger_root=root,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertEqual(foreign.read_bytes(), b"foreign")
            self.assertTrue((root / self.QUOTA_FILE).is_symlink())

    def test_api_key_comes_from_supported_environment_names(self) -> None:
        """Ignoring the documented environment names would silently disable authenticated collection."""
        with tempfile.TemporaryDirectory() as directory:
            prior_primary = os.environ.pop("LIVETENNISAPI_KEY", None)
            prior_secondary = os.environ.get("LIVETENNIS_API_KEY")
            try:
                os.environ["LIVETENNIS_API_KEY"] = KEY
                session = FakeSession()
                client = LiveTennisTransport(
                    session=session, ledger_root=Path(directory).resolve(), clock=FakeClock(),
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

    def test_environment_key_precedence_rejects_empty_and_placeholder_values_without_echoing_them(self) -> None:
        """Falling through a malformed primary key could silently use a stale compatibility secret."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict(os.environ, {
                "LIVETENNISAPI_KEY": "primary-provider-key",
                "LIVETENNIS_API_KEY": "compatibility-provider-key",
            }, clear=True):
                session = FakeSession()
                client = LiveTennisTransport(
                    session=session, ledger_root=root, clock=FakeClock(),
                )
                client.get_match("match-7")
                self.assertEqual(
                    session.calls[0][1]["Authorization"], "Bearer primary-provider-key",
                )
                client.close()

            for invalid in (
                "", "   ", "REPLACE_WITH_LIVE_TENNIS_API_KEY", "<your-api-key>",
                "dummy", "example", "test-key", "not-a-real-key", "null", "none",
                "undefined",
            ):
                with self.subTest(invalid=invalid), patch.dict(os.environ, {
                    "LIVETENNISAPI_KEY": invalid,
                    "LIVETENNIS_API_KEY": "compatibility-provider-key",
                }, clear=True):
                    with self.assertRaises(ValueError) as raised:
                        LiveTennisTransport(
                            session=FakeSession(), ledger_root=root, clock=FakeClock(),
                        )
                    if invalid:
                        self.assertNotIn(invalid, str(raised.exception))
                    self.assertNotIn("compatibility-provider-key", str(raised.exception))


class LiveTennisPollerTests(unittest.TestCase):
    def test_poller_sleeps_only_to_the_next_thirty_second_deadline(self) -> None:
        """Sleeping thirty seconds after each request would drift poll starts by request duration."""
        class MonotonicClock:
            def __init__(self) -> None:
                self.value = 0.0

            def __call__(self) -> float:
                return self.value

        class Transport:
            def __init__(self, clock: MonotonicClock) -> None:
                self.clock = clock
                self.match_ids: list[str] = []
                self.starts: list[float] = []
                self.durations = [10.0, 5.0]

            def get_score(self, match_id: str) -> dict[str, str]:
                self.match_ids.append(match_id)
                self.starts.append(self.clock())
                self.clock.value += self.durations.pop(0)
                return {"id": match_id}

        clock = MonotonicClock()
        sleeps: list[float] = []
        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.value += seconds

        transport = Transport(clock)
        remaining = [False, False, True]
        poller = LiveTennisPoller(
            transport=transport,
            match_id="match-7",
            sleep=sleep,
            monotonic=clock,
        )
        poller.run(should_stop=lambda: remaining.pop(0))
        self.assertEqual(POLL_INTERVAL_S, 30)
        self.assertEqual(transport.match_ids, ["match-7", "match-7"])
        self.assertEqual(transport.starts, [0.0, 30.0])
        self.assertEqual(sleeps, [20.0, 25.0])


if __name__ == "__main__":
    unittest.main()
