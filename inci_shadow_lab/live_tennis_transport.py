"""Narrow, credentialed GET transport for the Live Tennis FREE score API."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import requests as _requests
import stat
import time
from typing import Any, Protocol
from urllib.parse import quote

from .canonical import record_id
from .store import JsonlStore


BASE_URL = "https://api.livetennisapi.com/api/public/v1"
POLL_INTERVAL_S = 30
REQUEST_TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 1_000_000
FREE_DAILY_LIMIT = 100
FREE_DAILY_RESERVE = 10
COLLECTION_DAILY_ALLOWANCE = FREE_DAILY_LIMIT - FREE_DAILY_RESERVE
DEFAULT_DAILY_BUDGET = FREE_DAILY_LIMIT
_QUOTA_STREAM = "raw_live_tennis_quota_attempts"
_QUOTA_STREAM_FILE = f"{_QUOTA_STREAM}.jsonl"
_QUOTA_LOCK_FILE = ".live_tennis_quota.lock"
_QUOTA_LAYOUT_ENTRIES = frozenset({"raw", "derived", _QUOTA_LOCK_FILE})
_UTC = timezone.utc
_PRIMARY_API_KEY_ENV = "LIVETENNISAPI_KEY"
_COMPATIBILITY_API_KEY_ENV = "LIVETENNIS_API_KEY"
_PLACEHOLDER_API_KEYS = frozenset({
    "api_key", "api-key", "changeme", "dummy", "example", "none", "null",
    "test", "test-key", "undefined", "not-a-real-key",
})


class LiveTennisTransportError(RuntimeError):
    """A safe, non-secret-bearing transport failure."""


class LiveTennisResponseError(LiveTennisTransportError):
    """The provider response was not an accepted JSON snapshot."""


class LiveTennisRateLimited(LiveTennisTransportError):
    """The provider rejected an already-accounted request with HTTP 429."""


class LiveTennisQuotaExceeded(LiveTennisTransportError):
    """The local, durable free-tier collection cap is exhausted."""


class _Response(Protocol):
    status_code: int
    headers: Mapping[str, str]

    def iter_content(self, chunk_size: int) -> object: ...

    def close(self) -> None: ...


class _Session(Protocol):
    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: float,
        allow_redirects: bool,
        stream: bool,
    ) -> _Response: ...


def _utc_now() -> datetime:
    return datetime.now(_UTC)


def _validated_api_key(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("live_tennis_api_key_missing")
    key = value.strip()
    lowered = key.casefold()
    if (
        lowered.startswith(("replace", "placeholder", "your_", "your-", "<"))
        or lowered.endswith(">")
        or lowered in _PLACEHOLDER_API_KEYS
    ):
        raise ValueError("live_tennis_api_key_placeholder")
    return key


def live_tennis_api_key_from_environment(
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read one injected provider key without loading files or credential helpers."""
    values: Mapping[str, str] = os.environ if environ is None else environ
    for name in (_PRIMARY_API_KEY_ENV, _COMPATIBILITY_API_KEY_ENV):
        if name in values:
            return _validated_api_key(values[name])
    raise ValueError("live_tennis_api_key_missing")


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("live_tennis_clock_must_be_aware")
    return value.astimezone(_UTC)


def _content_type(headers: Mapping[str, str]) -> str | None:
    for name, value in headers.items():
        if str(name).casefold() == "content-type":
            return str(value).split(";", 1)[0].strip().casefold()
    return None


def _bounded_body(response: _Response) -> bytes:
    """Read a streamed provider response without allowing an unbounded body."""
    content_length = _content_length(response.headers)
    if content_length is not None and content_length > MAX_RESPONSE_BYTES:
        raise LiveTennisResponseError("live_tennis_response_too_large")
    body = bytearray()
    try:
        chunks = response.iter_content(64 * 1024)
        for chunk in chunks:  # type: ignore[union-attr]
            if not isinstance(chunk, bytes):
                raise TypeError
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise LiveTennisResponseError("live_tennis_response_too_large")
    except LiveTennisResponseError:
        raise
    except Exception:
        raise LiveTennisResponseError("live_tennis_response_read_invalid") from None
    return bytes(body)


def _content_length(headers: Mapping[str, str]) -> int | None:
    for name, value in headers.items():
        if str(name).casefold() == "content-length":
            try:
                parsed = int(str(value))
            except ValueError:
                raise LiveTennisResponseError("live_tennis_content_length_invalid") from None
            if parsed < 0:
                raise LiveTennisResponseError("live_tennis_content_length_invalid")
            return parsed
    return None


def _close_response(response: _Response) -> None:
    """Release a streamed response without letting third-party error text escape."""
    try:
        response.close()
    except Exception:
        pass


def _validate_live_tennis_ledger_path(root: Path) -> None:
    """Reject a symlink in any existing component of the lexical root."""
    current = Path(root.anchor)
    for component in root.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as error:
            raise ValueError("quota_root_layout_invalid") from error
        if stat.S_ISLNK(mode):
            raise ValueError("quota_root_symlink_invalid")


def _validate_live_tennis_ledger_layout(root: Path) -> None:
    """Permit only the static JsonlStore layout owned by quota accounting."""
    _validate_live_tennis_ledger_path(root)
    if not root.exists():
        ancestor = root.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            raise ValueError("quota_root_layout_invalid")
        return
    if not root.is_dir():
        raise ValueError("quota_root_layout_invalid")
    try:
        entries = {entry.name: entry for entry in root.iterdir()}
    except OSError as error:
        raise ValueError("quota_root_layout_invalid") from error
    # Lock-owned partial roots are safe transients while a concurrent
    # first-use constructor creates the two empty store directories.
    allowed = (
        set(),
        {_QUOTA_LOCK_FILE},
        {_QUOTA_LOCK_FILE, "raw"},
        {_QUOTA_LOCK_FILE, "derived"},
        {"raw", "derived"},
        _QUOTA_LAYOUT_ENTRIES,
    )
    if set(entries) not in allowed:
        raise ValueError("quota_root_layout_invalid")
    for name in ("raw", "derived"):
        if name not in entries:
            continue
        directory = entries[name]
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("quota_root_layout_invalid")
        try:
            children = tuple(directory.iterdir())
        except OSError as error:
            raise ValueError("quota_root_layout_invalid") from error
        child_names = {child.name for child in children}
        expected = (set(), {_QUOTA_STREAM_FILE}) if name == "raw" else (set(),)
        if child_names not in expected or any(
            child.is_symlink() or not child.is_file()
            for child in children
        ):
            raise ValueError("quota_root_layout_invalid")
    lock = entries.get(_QUOTA_LOCK_FILE)
    if lock is not None and (lock.is_symlink() or not lock.is_file()):
        raise ValueError("quota_root_layout_invalid")


def validate_live_tennis_ledger_root(root: Path | str) -> None:
    """Validate a quota root without creating, locking, or loading it."""
    _validate_live_tennis_ledger_layout(Path(os.path.abspath(Path(root))))


class LiveTennisTransport:
    """The two allowlisted Live Tennis GET routes with durable attempt accounting."""

    __slots__ = ("_api_key", "_clock", "_daily_budget", "_ledger_root", "_owns_session", "_session")

    def __init__(
        self,
        *,
        session: _Session | None = None,
        ledger_root: Path | str,
        api_key: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
        daily_budget: int = DEFAULT_DAILY_BUDGET,
    ) -> None:
        resolved_key = (
            _validated_api_key(api_key)
            if api_key is not None
            else live_tennis_api_key_from_environment()
        )
        if type(daily_budget) is not int or not 1 <= daily_budget <= FREE_DAILY_LIMIT:
            raise ValueError("live_tennis_daily_budget_invalid")
        self._api_key = resolved_key
        self._clock = clock
        self._daily_budget = daily_budget
        self._ledger_root = Path(os.path.abspath(Path(ledger_root)))
        validate_live_tennis_ledger_root(self._ledger_root)
        if session is None:
            owned = _requests.Session()
            # Do not consult netrc or ambient credential helpers.  In
            # particular, the public Kalshi sibling transport must remain
            # credential-blind, and the same safe default is used here.
            owned.trust_env = False
            self._session = owned
            self._owns_session = True
        else:
            self._session = session
            self._owns_session = False
        self._ledger_root.mkdir(parents=True, exist_ok=True)
        with self._locked_ledger():
            pass

    def close(self) -> None:
        """Close only an internally-created HTTP session."""
        if self._owns_session:
            self._owns_session = False
            try:
                self._session.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    def __enter__(self) -> "LiveTennisTransport":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def _locked_ledger(self):
        root_descriptor = -1
        descriptor = -1
        try:
            root_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            root_descriptor = os.open(self._ledger_root, root_flags)
            if not stat.S_ISDIR(os.fstat(root_descriptor).st_mode):
                raise ValueError("quota_root_layout_invalid")
            no_follow = getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(
                    _QUOTA_LOCK_FILE,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | no_follow,
                    0o600,
                    dir_fd=root_descriptor,
                )
            except FileExistsError:
                descriptor = os.open(
                    _QUOTA_LOCK_FILE,
                    os.O_RDWR | no_follow,
                    dir_fd=root_descriptor,
                )
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("quota_root_layout_invalid")
        except ValueError:
            if descriptor >= 0:
                os.close(descriptor)
            if root_descriptor >= 0:
                os.close(root_descriptor)
            raise
        except OSError as error:
            if descriptor >= 0:
                os.close(descriptor)
            if root_descriptor >= 0:
                os.close(root_descriptor)
            raise ValueError("quota_root_layout_invalid") from error
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                opened_root = os.fstat(root_descriptor)
                current_root = os.stat(self._ledger_root, follow_symlinks=False)
            except OSError as error:
                raise ValueError("quota_root_layout_invalid") from error
            if (
                not stat.S_ISDIR(current_root.st_mode)
                or (opened_root.st_dev, opened_root.st_ino)
                != (current_root.st_dev, current_root.st_ino)
            ):
                raise ValueError("quota_root_layout_invalid")
            try:
                current_lock = os.stat(
                    _QUOTA_LOCK_FILE,
                    dir_fd=root_descriptor,
                    follow_symlinks=False,
                )
            except OSError as error:
                raise ValueError("quota_root_layout_invalid") from error
            opened_lock = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened_lock.st_mode)
                or not stat.S_ISREG(current_lock.st_mode)
                or (opened_lock.st_dev, opened_lock.st_ino)
                != (current_lock.st_dev, current_lock.st_ino)
            ):
                raise ValueError("quota_root_layout_invalid")
            _validate_live_tennis_ledger_layout(self._ledger_root)
            with JsonlStore(self._ledger_root) as ledger:
                yield ledger
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
                os.close(root_descriptor)

    @staticmethod
    def _used_for_day(ledger: JsonlStore, utc_day: str) -> int:
        return sum(
            1 for row in ledger.records(_QUOTA_STREAM)
            if row.get("utc_day") == utc_day
        )

    def quota_used(self) -> int:
        """Return the count already consumed for the clock's UTC provider day."""
        with self._locked_ledger() as ledger:
            utc_day = _utc(self._clock()).date().isoformat()
            return self._used_for_day(ledger, utc_day)

    def get_match(self, match_id: str) -> dict[str, Any]:
        """Fetch the current metadata snapshot for one provider match."""
        return self._get_json(self._match_path(match_id), route="match")

    def get_score(self, match_id: str) -> dict[str, Any]:
        """Fetch the current score snapshot for one provider match."""
        return self._get_json(f"{self._match_path(match_id)}/score", route="score")

    @staticmethod
    def _match_path(match_id: str) -> str:
        if type(match_id) is not str or not match_id.strip():
            raise ValueError("live_tennis_match_id_invalid")
        return f"/matches/{quote(match_id.strip(), safe='')}"

    def _consume_attempt(self, route: str) -> None:
        with self._locked_ledger() as ledger:
            attempted_at = _utc(self._clock())
            utc_day = attempted_at.date().isoformat()
            count = self._used_for_day(ledger, utc_day)
            if count >= self._daily_budget:
                raise LiveTennisQuotaExceeded("live_tennis_quota_exhausted")
            sequence = count + 1
            identity = {"sequence": sequence, "utc_day": utc_day}
            ledger.append(_QUOTA_STREAM, {
                "record_id": record_id("live_tennis_quota_attempt", identity),
                "attempted_at": attempted_at,
                "route": route,
                "sequence": sequence,
                "utc_day": utc_day,
            })

    def _get_json(self, path: str, *, route: str) -> dict[str, Any]:
        self._consume_attempt(route)
        try:
            response = self._session.get(
                f"{BASE_URL}{path}",
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "inci-shadow-lab/live-tennis",
                },
                timeout=REQUEST_TIMEOUT_S,
                allow_redirects=False,
                stream=True,
            )
        except Exception:
            raise LiveTennisTransportError("live_tennis_network_error") from None
        try:
            status = getattr(response, "status_code", None)
            if status == 429:
                raise LiveTennisRateLimited("live_tennis_rate_limited")
            if type(status) is not int or 300 <= status < 400:
                raise LiveTennisResponseError("live_tennis_redirect_refused")
            if status != 200:
                raise LiveTennisResponseError("live_tennis_http_status_invalid")
            headers = getattr(response, "headers", None)
            if not isinstance(headers, Mapping) or _content_type(headers) != "application/json":
                raise LiveTennisResponseError("live_tennis_content_type_invalid")
            body = _bounded_body(response)
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise LiveTennisResponseError("live_tennis_payload_invalid")
        except LiveTennisTransportError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise LiveTennisResponseError("live_tennis_json_invalid") from None
        except Exception:
            raise LiveTennisResponseError("live_tennis_response_invalid") from None
        finally:
            _close_response(response)
        return payload


class LiveTennisPoller:
    """Poll one score endpoint at the fixed FREE-tier cadence."""

    __slots__ = ("_match_id", "_monotonic", "_sleep", "_transport")

    def __init__(
        self,
        *,
        transport: LiveTennisTransport,
        match_id: str,
        sleep: Callable[[float], None],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._match_id = match_id
        self._sleep = sleep
        self._monotonic = monotonic

    def poll_once(self) -> dict[str, Any]:
        return self._transport.get_score(self._match_id)

    def run(self, *, should_stop: Callable[[], bool]) -> None:
        deadline = self._monotonic()
        while not should_stop():
            now = self._monotonic()
            if now < deadline:
                self._sleep(deadline - now)
                continue
            self.poll_once()
            deadline += POLL_INTERVAL_S
            completed_at = self._monotonic()
            while deadline <= completed_at:
                deadline += POLL_INTERVAL_S
            self._sleep(deadline - completed_at)
