from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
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
            lock_path = root / ".live_tennis_quota.lock"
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
        """Two first-use processes must not race quota directories or crash-tail loading."""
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

    def test_direct_transport_rejects_a_symlinked_ledger_ancestor_without_mutation(self) -> None:
        """A missing final root must not hide a redirect in an existing parent."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            target = parent / "foreign"
            target.mkdir()
            ledger_parent = parent / "quota-parent"
            ledger_parent.symlink_to(target, target_is_directory=True)
            ledger_root = ledger_parent / "quota"
            session = FakeSession()

            with self.assertRaisesRegex(ValueError, "quota_root_symlink_invalid"):
                LiveTennisTransport(
                    session=session, ledger_root=ledger_root,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertEqual(tuple(target.iterdir()), ())
            self.assertEqual(session.calls, [])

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

    def test_direct_transport_rejects_a_non_quota_stream_without_mutation(self) -> None:
        """Only the single provider-attempt stream belongs in this ledger."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "raw").mkdir()
            (root / "derived").mkdir()
            foreign = root / "raw" / "raw_unrelated.jsonl"
            foreign.write_bytes(b"not provider quota data\n")

            with self.assertRaisesRegex(ValueError, "quota_root_layout_invalid"):
                LiveTennisTransport(
                    session=FakeSession(), ledger_root=root,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertEqual(foreign.read_bytes(), b"not provider quota data\n")
            self.assertFalse((root / ".live_tennis_quota.lock").exists())

    def test_direct_transport_rejects_a_symlinked_ledger_lock_without_mutation(self) -> None:
        """The process lock must not follow a link outside the quota root."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            root = parent / "quota"
            (root / "raw").mkdir(parents=True)
            (root / "derived").mkdir()
            foreign_lock = parent / "foreign.lock"
            foreign_lock.write_bytes(b"foreign")
            (root / ".live_tennis_quota.lock").symlink_to(foreign_lock)

            with self.assertRaisesRegex(ValueError, "quota_root_layout_invalid"):
                LiveTennisTransport(
                    session=FakeSession(), ledger_root=root,
                    clock=FakeClock(), api_key=KEY,
                )

            self.assertEqual(foreign_lock.read_bytes(), b"foreign")
            self.assertEqual(tuple((root / "raw").iterdir()), ())
            self.assertEqual(tuple((root / "derived").iterdir()), ())

    def test_replaced_lock_entry_cannot_split_quota_reservation(self) -> None:
        """A replaced lock inode must abort before stale counting can dispatch twice."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first_session, second_session = FakeSession(), FakeSession()
            first = self.make_transport(root, first_session, FakeClock(), daily_budget=1)
            second = self.make_transport(root, second_session, FakeClock(), daily_budget=1)
            lock_path = root / ".live_tennis_quota.lock"
            reached_root_probe = threading.Event()
            continue_from_root_probe = threading.Event()
            continue_after_count = threading.Event()
            condition = threading.Condition()
            state = {"counted": False, "done": False}
            failures: list[Exception] = []
            real_stat = os.stat
            real_used_for_day = LiveTennisTransport._used_for_day

            def request_first() -> None:
                try:
                    first.get_match("match-7")
                except Exception as error:  # noqa: BLE001 - assertion inspects public result
                    failures.append(error)
                finally:
                    with condition:
                        state["done"] = True
                        condition.notify_all()

            worker = threading.Thread(target=request_first)

            def observed_stat(path: object, *args: object, **kwargs: object) -> object:
                if (
                    threading.current_thread() is worker
                    and os.fspath(path) == os.fspath(root)
                    and kwargs.get("follow_symlinks") is False
                    and not reached_root_probe.is_set()
                ):
                    reached_root_probe.set()
                    continue_from_root_probe.wait()
                return real_stat(path, *args, **kwargs)

            def observed_used_for_day(ledger: object, utc_day: str) -> int:
                count = real_used_for_day(ledger, utc_day)  # type: ignore[arg-type]
                if threading.current_thread() is worker:
                    with condition:
                        state["counted"] = True
                        condition.notify_all()
                    continue_after_count.wait()
                return count

            try:
                with (
                    patch(
                        "inci_shadow_lab.live_tennis_transport.os.stat",
                        side_effect=observed_stat,
                    ),
                    patch.object(
                        LiveTennisTransport,
                        "_used_for_day",
                        side_effect=observed_used_for_day,
                    ),
                ):
                    worker.start()
                    self.assertTrue(reached_root_probe.wait(timeout=2))
                    lock_path.unlink()
                    lock_path.write_bytes(b"")
                    continue_from_root_probe.set()
                    with condition:
                        self.assertTrue(condition.wait_for(
                            lambda: state["counted"] or state["done"],
                            timeout=2,
                        ))
                    second.get_match("match-7")
                    continue_after_count.set()
                    worker.join(timeout=2)
            finally:
                continue_from_root_probe.set()
                continue_after_count.set()
                worker.join(timeout=2)

            self.assertFalse(worker.is_alive())
            self.assertEqual(len(first_session.calls) + len(second_session.calls), 1)
            self.assertEqual(len(failures), 1)
            self.assertRegex(str(failures[0]), "quota_root_layout_invalid")
            stream = root / "raw" / "raw_live_tennis_quota_attempts.jsonl"
            rows = stream.read_bytes().splitlines()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0])["record"]["sequence"], 1)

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
