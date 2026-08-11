"""Narrow, credentialed GET transport for the Live Tennis FREE score API."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import requests as _requests
import stat
import threading
import time
from typing import Any, Protocol
from urllib.parse import quote

from .canonical import canonical_json_bytes, digest, record_id


BASE_URL = "https://api.livetennisapi.com/api/public/v1"
POLL_INTERVAL_S = 30
REQUEST_TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 1_000_000
FREE_DAILY_LIMIT = 100
FREE_DAILY_RESERVE = 10
COLLECTION_DAILY_ALLOWANCE = FREE_DAILY_LIMIT - FREE_DAILY_RESERVE
DEFAULT_DAILY_BUDGET = FREE_DAILY_LIMIT
_QUOTA_STREAM = "raw_live_tennis_quota_attempts"
_QUOTA_LEDGER_FILE = "live_tennis_quota_attempts.jsonl"
_QUOTA_RECORD_FIELDS = frozenset({
    "attempted_at", "record_id", "route", "sequence", "utc_day",
})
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


@dataclass(frozen=True, slots=True)
class LiveTennisQuotaStatus:
    ledger_root: Path
    utc_day: str
    used: int
    collection_remaining: int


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


def _contains_credential(value: object, credential: str) -> bool:
    if type(value) is str:
        return credential in value
    if isinstance(value, Mapping):
        return any(
            _contains_credential(key, credential)
            or _contains_credential(item, credential)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_credential(item, credential) for item in value)
    return False


def _close_response(response: _Response) -> None:
    """Release a streamed response without letting third-party error text escape."""
    try:
        response.close()
    except Exception:
        pass


def _validate_live_tennis_ledger_layout(root: Path) -> None:
    """Permit only the single-file layout owned by quota accounting."""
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
    if set(entries) not in (set(), {_QUOTA_LEDGER_FILE}):
        raise ValueError("quota_root_layout_invalid")
    ledger = entries.get(_QUOTA_LEDGER_FILE)
    if ledger is not None and (ledger.is_symlink() or not ledger.is_file()):
        raise ValueError("quota_root_layout_invalid")


def validate_live_tennis_ledger_root(root: Path | str) -> Path:
    """Canonicalize and validate a quota root without mutating it."""
    lexical = Path(os.path.abspath(Path(root)))
    try:
        if lexical.is_symlink():
            raise ValueError("quota_root_symlink_invalid")
        canonical = lexical.resolve(strict=False)
    except ValueError:
        raise
    except OSError as error:
        raise ValueError("quota_root_layout_invalid") from error
    _validate_live_tennis_ledger_layout(canonical)
    return canonical


def inspect_live_tennis_quota(
    root: Path | str,
    *,
    clock: Callable[[], datetime] = _utc_now,
) -> LiveTennisQuotaStatus:
    """Return a non-mutating snapshot of provider-wide UTC-day usage."""
    canonical = validate_live_tennis_ledger_root(root)
    utc_day = _utc(clock()).date().isoformat()
    if not canonical.exists():
        return LiveTennisQuotaStatus(
            canonical, utc_day, 0, COLLECTION_DAILY_ALLOWANCE,
        )
    root_descriptor = -1
    ledger_descriptor = -1
    try:
        root_descriptor = os.open(
            canonical,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened_root = os.fstat(root_descriptor)

        def current_entries() -> set[str]:
            current_root = os.stat(canonical, follow_symlinks=False)
            if (
                not stat.S_ISDIR(opened_root.st_mode)
                or not stat.S_ISDIR(current_root.st_mode)
                or (opened_root.st_dev, opened_root.st_ino)
                != (current_root.st_dev, current_root.st_ino)
            ):
                raise ValueError("quota_root_layout_invalid")
            return set(os.listdir(root_descriptor))

        entries = current_entries()
        if not entries:
            return LiveTennisQuotaStatus(
                canonical, utc_day, 0, COLLECTION_DAILY_ALLOWANCE,
            )
        if entries != {_QUOTA_LEDGER_FILE}:
            raise ValueError("quota_root_layout_invalid")
        ledger_descriptor = os.open(
            _QUOTA_LEDGER_FILE,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_descriptor,
        )
        opened_ledger = os.fstat(ledger_descriptor)

        def assert_current_ledger() -> None:
            if current_entries() != {_QUOTA_LEDGER_FILE}:
                raise ValueError("quota_root_layout_invalid")
            current_ledger = os.stat(
                _QUOTA_LEDGER_FILE,
                dir_fd=root_descriptor,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISREG(opened_ledger.st_mode)
                or not stat.S_ISREG(current_ledger.st_mode)
                or (opened_ledger.st_dev, opened_ledger.st_ino)
                != (current_ledger.st_dev, current_ledger.st_ino)
            ):
                raise ValueError("quota_root_layout_invalid")

        fcntl.flock(ledger_descriptor, fcntl.LOCK_SH)
        try:
            assert_current_ledger()
            records = _read_quota_records(ledger_descriptor)
            assert_current_ledger()
        finally:
            fcntl.flock(ledger_descriptor, fcntl.LOCK_UN)
        used = sum(1 for row in records if row["utc_day"] == utc_day)
        return LiveTennisQuotaStatus(
            canonical,
            utc_day,
            used,
            max(0, COLLECTION_DAILY_ALLOWANCE - used),
        )
    except ValueError:
        raise
    except OSError as error:
        raise ValueError("quota_root_layout_invalid") from error
    finally:
        if ledger_descriptor >= 0:
            os.close(ledger_descriptor)
        if root_descriptor >= 0:
            os.close(root_descriptor)


def _read_quota_records(descriptor: int) -> list[dict[str, object]]:
    """Read and strictly validate the complete canonical ledger through its fd."""
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 64 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError as error:
        raise ValueError("live_tennis_quota_ledger_invalid") from error
    content = b"".join(chunks)
    if content and not content.endswith(b"\n"):
        raise ValueError("live_tennis_quota_ledger_invalid")
    records: list[dict[str, object]] = []
    counts: dict[str, int] = {}
    for line in content.splitlines(keepends=True):
        try:
            row = json.loads(line.decode("ascii"))
            if canonical_json_bytes(row) + b"\n" != line:
                raise ValueError
            if type(row) is not dict or set(row) != {"digest", "record", "record_id"}:
                raise ValueError
            record = row["record"]
            if type(record) is not dict or set(record) != _QUOTA_RECORD_FIELDS:
                raise ValueError
            attempted_at = record["attempted_at"]
            route = record["route"]
            sequence = record["sequence"]
            utc_day = record["utc_day"]
            stored_id = record["record_id"]
            if (
                type(attempted_at) is not str
                or route not in ("match", "score")
                or type(sequence) is not int
                or sequence < 1
                or type(utc_day) is not str
                or type(stored_id) is not str
            ):
                raise ValueError
            parsed_at = datetime.fromisoformat(attempted_at.replace("Z", "+00:00"))
            if (
                parsed_at.tzinfo is None
                or parsed_at.utcoffset() is None
                or parsed_at.astimezone(_UTC).isoformat(timespec="microseconds").replace(
                    "+00:00", "Z",
                ) != attempted_at
                or parsed_at.astimezone(_UTC).date().isoformat() != utc_day
            ):
                raise ValueError
            expected_sequence = counts.get(utc_day, 0) + 1
            identity = {"sequence": sequence, "utc_day": utc_day}
            if (
                sequence != expected_sequence
                or stored_id != record_id("live_tennis_quota_attempt", identity)
                or row["record_id"] != stored_id
                or row["digest"] != digest(f"stream:{_QUOTA_STREAM}", record)
            ):
                raise ValueError
            counts[utc_day] = sequence
            records.append(record)
        except Exception:
            raise ValueError("live_tennis_quota_ledger_invalid") from None
    return records


class LiveTennisTransport:
    """Process-local Live Tennis GET routes with durable attempt accounting.

    Construct a new instance after ``fork``. The retained ledger descriptor
    coordinates cooperative processes, not a child sharing its creator's open
    file description.
    """

    __slots__ = (
        "_api_key", "_clock", "_creator_pid", "_daily_budget", "_ledger_fd",
        "_ledger_root", "_owns_session", "_root_fd", "_session", "_thread_lock",
    )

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
        self._creator_pid = os.getpid()
        self._daily_budget = daily_budget
        self._ledger_root = validate_live_tennis_ledger_root(ledger_root)
        self._ledger_fd = -1
        self._root_fd = -1
        self._thread_lock = threading.Lock()
        self._owns_session = False
        self._session = session
        try:
            self._open_ledger()
            with self._locked_ledger():
                pass
        except Exception:
            self.close()
            raise
        if session is None:
            try:
                owned = _requests.Session()
                self._session = owned
                self._owns_session = True
                # Do not consult netrc or ambient credential helpers.  In
                # particular, the public Kalshi sibling transport must remain
                # credential-blind, and the same safe default is used here.
                owned.trust_env = False
            except Exception:
                self.close()
                raise

    def close(self) -> None:
        """Close retained quota descriptors and an internally-created session."""
        with self._thread_lock:
            if self._ledger_fd >= 0:
                os.close(self._ledger_fd)
                self._ledger_fd = -1
            if self._root_fd >= 0:
                os.close(self._root_fd)
                self._root_fd = -1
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

    def _open_ledger(self) -> None:
        self._ledger_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_descriptor = -1
        ledger_descriptor = -1
        created = False
        try:
            root_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            root_descriptor = os.open(self._ledger_root, root_flags)
            opened_root = os.fstat(root_descriptor)
            current_root = os.stat(self._ledger_root, follow_symlinks=False)
            if (
                not stat.S_ISDIR(opened_root.st_mode)
                or not stat.S_ISDIR(current_root.st_mode)
                or (opened_root.st_dev, opened_root.st_ino)
                != (current_root.st_dev, current_root.st_ino)
            ):
                raise ValueError("quota_root_layout_invalid")
            no_follow = getattr(os, "O_NOFOLLOW", 0)
            try:
                ledger_descriptor = os.open(
                    _QUOTA_LEDGER_FILE,
                    os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL | no_follow,
                    0o600,
                    dir_fd=root_descriptor,
                )
                created = True
            except FileExistsError:
                ledger_descriptor = os.open(
                    _QUOTA_LEDGER_FILE,
                    os.O_RDWR | os.O_APPEND | no_follow,
                    dir_fd=root_descriptor,
                )
            opened_ledger = os.fstat(ledger_descriptor)
            if not stat.S_ISREG(opened_ledger.st_mode):
                raise ValueError("quota_root_layout_invalid")
            entries = os.listdir(root_descriptor)
            if set(entries) != {_QUOTA_LEDGER_FILE}:
                raise ValueError("quota_root_layout_invalid")
            current_ledger = os.stat(
                _QUOTA_LEDGER_FILE,
                dir_fd=root_descriptor,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISREG(current_ledger.st_mode)
                or (opened_ledger.st_dev, opened_ledger.st_ino)
                != (current_ledger.st_dev, current_ledger.st_ino)
            ):
                raise ValueError("quota_root_layout_invalid")
            os.fchmod(root_descriptor, 0o700)
            os.fchmod(ledger_descriptor, 0o600)
            if (
                stat.S_IMODE(os.fstat(root_descriptor).st_mode) != 0o700
                or stat.S_IMODE(os.fstat(ledger_descriptor).st_mode) != 0o600
            ):
                raise ValueError("quota_root_layout_invalid")
            if created:
                os.fsync(root_descriptor)
        except ValueError:
            if ledger_descriptor >= 0:
                os.close(ledger_descriptor)
            if root_descriptor >= 0:
                os.close(root_descriptor)
            raise
        except OSError as error:
            if ledger_descriptor >= 0:
                os.close(ledger_descriptor)
            if root_descriptor >= 0:
                os.close(root_descriptor)
            raise ValueError("quota_root_layout_invalid") from error
        self._ledger_fd = ledger_descriptor
        self._root_fd = root_descriptor

    def _assert_creator_process(self) -> None:
        if os.getpid() != self._creator_pid:
            raise LiveTennisTransportError("live_tennis_transport_forked")

    @contextmanager
    def _locked_ledger(self):
        self._assert_creator_process()
        with self._thread_lock:
            if self._ledger_fd < 0:
                raise ValueError("live_tennis_transport_closed")
            fcntl.flock(self._ledger_fd, fcntl.LOCK_EX)
            try:
                yield _read_quota_records(self._ledger_fd)
            finally:
                fcntl.flock(self._ledger_fd, fcntl.LOCK_UN)

    @staticmethod
    def _used_for_day(records: list[dict[str, object]], utc_day: str) -> int:
        return sum(
            1 for row in records
            if row.get("utc_day") == utc_day
        )

    def quota_used(self) -> int:
        """Return the count already consumed for the clock's UTC provider day."""
        self._assert_creator_process()
        with self._locked_ledger() as records:
            utc_day = _utc(self._clock()).date().isoformat()
            return self._used_for_day(records, utc_day)

    def get_match(self, match_id: str) -> dict[str, Any]:
        """Fetch the current metadata snapshot for one provider match."""
        self._assert_creator_process()
        return self._unwrap_resource(
            self._get_json(self._match_path(match_id), route="match"),
            resource="match",
        )

    def get_score(self, match_id: str) -> dict[str, Any]:
        """Fetch the current score snapshot for one provider match."""
        self._assert_creator_process()
        return self._unwrap_resource(
            self._get_json(f"{self._match_path(match_id)}/score", route="score"),
            resource="score",
        )

    @staticmethod
    def _unwrap_resource(payload: dict[str, Any], *, resource: str) -> dict[str, Any]:
        """Accept either a bare resource object or a single-object ``data`` wrapper."""
        if not isinstance(payload, dict):
            raise LiveTennisResponseError("live_tennis_payload_invalid")
        nested = payload.get("data")
        if isinstance(nested, dict):
            # List envelopes keep top-level metadata keys; single-resource
            # envelopes only carry ``data`` (optionally with paging noise).
            resource_keys = set(payload) - {"data", "meta", "error"}
            if not resource_keys:
                return nested
        return payload

    @staticmethod
    def _match_path(match_id: str) -> str:
        if type(match_id) is not str or not match_id.strip():
            raise ValueError("live_tennis_match_id_invalid")
        return f"/matches/{quote(match_id.strip(), safe='')}"

    def _consume_attempt(self, route: str) -> None:
        with self._locked_ledger() as records:
            attempted_at = _utc(self._clock())
            utc_day = attempted_at.date().isoformat()
            count = self._used_for_day(records, utc_day)
            if count >= self._daily_budget:
                raise LiveTennisQuotaExceeded("live_tennis_quota_exhausted")
            sequence = count + 1
            identity = {"sequence": sequence, "utc_day": utc_day}
            record = {
                "record_id": record_id("live_tennis_quota_attempt", identity),
                "attempted_at": attempted_at,
                "route": route,
                "sequence": sequence,
                "utc_day": utc_day,
            }
            row = {
                "digest": digest(f"stream:{_QUOTA_STREAM}", record),
                "record": record,
                "record_id": record["record_id"],
            }
            data = canonical_json_bytes(row) + b"\n"
            try:
                written = os.write(self._ledger_fd, data)
                if written != len(data):
                    raise OSError("short_quota_write")
                os.fsync(self._ledger_fd)
            except OSError:
                raise LiveTennisTransportError("live_tennis_quota_write_error") from None

    def _get_json(self, path: str, *, route: str) -> dict[str, Any]:
        self._consume_attempt(route)
        try:
            response = self._session.get(
                f"{BASE_URL}{path}",
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {self._api_key}",
                    # Some Live Tennis edge routes accept only one of these;
                    # send both, matching the research bot's working client.
                    "X-API-Key": self._api_key,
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
            if status in (401, 403):
                raise LiveTennisResponseError("live_tennis_unauthorized")
            if status != 200:
                raise LiveTennisResponseError("live_tennis_http_status_invalid")
            headers = getattr(response, "headers", None)
            if not isinstance(headers, Mapping) or _content_type(headers) != "application/json":
                raise LiveTennisResponseError("live_tennis_content_type_invalid")
            body = _bounded_body(response)
            if self._api_key.encode("utf-8") in body:
                raise LiveTennisResponseError(
                    "live_tennis_response_contains_credential",
                )
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise LiveTennisResponseError("live_tennis_payload_invalid")
            if _contains_credential(payload, self._api_key):
                raise LiveTennisResponseError(
                    "live_tennis_response_contains_credential",
                )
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
