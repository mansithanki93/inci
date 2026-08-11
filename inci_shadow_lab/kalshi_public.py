"""Narrow, unauthenticated Kalshi Trade API v2 market-data reader.

Only the public market snapshot and per-market orderbook endpoints are
allowlisted.  This module deliberately exposes no general request primitive,
credentials, authenticated headers, or order/portfolio routes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from hashlib import sha256
import json
import re
import requests as _requests
from typing import Any, Protocol
from urllib.parse import quote

from .canonical import record_id
from .contracts import BookLevel, MarketBook


BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
REQUEST_TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 1_000_000
_UTC = timezone.utc
_ONE = Decimal("1")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LIFECYCLES = frozenset({
    "initialized", "inactive", "active", "closed", "determined",
    "disputed", "amended", "finalized",
})


class KalshiPublicTransportError(RuntimeError):
    """A safe failure while reading an allowlisted public Kalshi route."""


class KalshiPublicResponseError(KalshiPublicTransportError):
    """The public response cannot safely become shadow-lab evidence."""


class KalshiPublicRateLimited(KalshiPublicTransportError):
    """Kalshi returned HTTP 429 for a public collection request."""


class SettlementState(str, Enum):
    """Whether a market response may authoritatively label a paper trade."""

    FINALIZED = "finalized"
    UNRESOLVED = "unresolved"
    VOID = "void"


@dataclass(frozen=True, slots=True)
class KalshiSettlement:
    """Normalized settlement signal; only FINALIZED has a binary payout."""

    state: SettlementState
    yes_payout: Decimal | None
    settled_at: datetime | None


@dataclass(frozen=True, slots=True)
class KalshiMarket:
    """Identity, lifecycle, and exact-byte provenance for one market snapshot."""

    record_id: str
    market_ticker: str
    event_ticker: str
    lifecycle: str
    captured_at: datetime
    settlement: KalshiSettlement
    source_digest: str

    @property
    def raw_digest(self) -> str:
        """Alias that makes raw-evidence provenance explicit to callers."""
        return self.source_digest


def validate_market_evidence(market: object) -> None:
    """Validate a normalized public-market value at every injection boundary."""
    if type(market) is not KalshiMarket:
        raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
    if (
        type(market.record_id) is not str
        or not market.record_id
        or type(market.market_ticker) is not str
        or not market.market_ticker
        or type(market.event_ticker) is not str
        or not market.event_ticker
        or type(market.lifecycle) is not str
        or market.lifecycle not in _LIFECYCLES
        or type(market.source_digest) is not str
        or _SHA256.fullmatch(market.source_digest) is None
        or not isinstance(market.captured_at, datetime)
        or market.captured_at.tzinfo is None
        or market.captured_at.utcoffset() is None
        or market.captured_at.utcoffset().total_seconds() != 0
        or type(market.settlement) is not KalshiSettlement
        or type(market.settlement.state) is not SettlementState
    ):
        raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
    settlement = market.settlement
    if settlement.yes_payout is not None and type(settlement.yes_payout) is not Decimal:
        raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
    if settlement.settled_at is not None and (
        not isinstance(settlement.settled_at, datetime)
        or settlement.settled_at.tzinfo is None
        or settlement.settled_at.utcoffset() is None
        or settlement.settled_at.utcoffset().total_seconds() != 0
        or settlement.settled_at > market.captured_at
    ):
        raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
    if market.lifecycle == "finalized":
        if settlement.settled_at is None:
            raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
        if settlement.state is SettlementState.FINALIZED:
            if (
                type(settlement.yes_payout) is not Decimal
                or not settlement.yes_payout.is_finite()
                or settlement.yes_payout not in {Decimal("0"), _ONE}
            ):
                raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
        elif settlement.state is SettlementState.VOID:
            if settlement.yes_payout is not None:
                raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
        else:
            raise KalshiPublicResponseError("kalshi_market_evidence_invalid")
        return
    if (
        settlement.state is not SettlementState.UNRESOLVED
        or settlement.yes_payout is not None
        or (
            settlement.settled_at is not None
            and market.lifecycle not in {"determined", "disputed", "amended"}
        )
    ):
        raise KalshiPublicResponseError("kalshi_market_evidence_invalid")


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


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("kalshi_public_clock_must_be_aware")
    return value.astimezone(_UTC)


def _content_type(headers: Mapping[str, str]) -> str | None:
    for name, value in headers.items():
        if str(name).casefold() == "content-type":
            return str(value).split(";", 1)[0].strip().casefold()
    return None


def _content_length(headers: Mapping[str, str]) -> int | None:
    for name, value in headers.items():
        if str(name).casefold() == "content-length":
            try:
                parsed = int(str(value))
            except ValueError:
                raise KalshiPublicResponseError("kalshi_public_content_length_invalid") from None
            if parsed < 0:
                raise KalshiPublicResponseError("kalshi_public_content_length_invalid")
            return parsed
    return None


def _bounded_body(response: _Response) -> bytes:
    if (_content_length(response.headers) or 0) > MAX_RESPONSE_BYTES:
        raise KalshiPublicResponseError("kalshi_public_response_too_large")
    body = bytearray()
    try:
        for chunk in response.iter_content(64 * 1024):  # type: ignore[union-attr]
            if not isinstance(chunk, bytes):
                raise TypeError
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise KalshiPublicResponseError("kalshi_public_response_too_large")
    except KalshiPublicResponseError:
        raise
    except Exception:
        raise KalshiPublicResponseError("kalshi_public_response_read_invalid") from None
    return bytes(body)


def _close_response(response: _Response) -> None:
    try:
        response.close()
    except Exception:
        pass


def _ticker(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("kalshi_public_ticker_invalid")
    return value.strip()


def _require_text(value: object, error: str) -> str:
    if type(value) is not str or not value:
        raise KalshiPublicResponseError(error)
    return value


def _fixed_decimal(value: object, *, maximum_places: int, exact_places: bool = False) -> Decimal:
    """Parse a current V2 fixed-point string without coercing its schema."""
    pattern = rf"\d+\.\d{{{maximum_places}}}" if exact_places else r"\d+(?:\.\d+)?"
    if type(value) is not str or re.fullmatch(pattern, value) is None:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid") from None
    if not parsed.is_finite() or -parsed.as_tuple().exponent > maximum_places:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    return parsed


def _fixed_level(raw: object) -> BookLevel:
    if type(raw) not in {list, tuple} or len(raw) != 2:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    price = _fixed_decimal(raw[0], maximum_places=4)
    quantity = _fixed_decimal(raw[1], maximum_places=2, exact_places=True)
    if not Decimal("0") < price < _ONE or quantity <= 0:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    try:
        return BookLevel(price=price, quantity=quantity)
    except ValueError:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid") from None


def _legacy_level(raw: object) -> BookLevel:
    if type(raw) not in {list, tuple} or len(raw) != 2:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    price_cents, quantity = raw
    if type(price_cents) is not int or type(quantity) is not int:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    if not 1 <= price_cents <= 99 or quantity <= 0:
        raise KalshiPublicResponseError("kalshi_public_orderbook_level_invalid")
    return BookLevel(price=Decimal(price_cents) / Decimal("100"), quantity=Decimal(quantity))


def _ladder(raw: object, *, level_parser: Callable[[object], BookLevel]) -> tuple[BookLevel, ...]:
    if type(raw) is not list:
        raise KalshiPublicResponseError("kalshi_public_orderbook_invalid")
    levels = tuple(level_parser(level) for level in raw)
    if len({level.price for level in levels}) != len(levels):
        raise KalshiPublicResponseError("kalshi_public_orderbook_duplicate_level")
    return levels


def _orderbook_ladders(payload: Mapping[str, Any]) -> tuple[tuple[BookLevel, ...], tuple[BookLevel, ...]]:
    fixed: tuple[tuple[BookLevel, ...], tuple[BookLevel, ...]] | None = None
    legacy: tuple[tuple[BookLevel, ...], tuple[BookLevel, ...]] | None = None
    if "orderbook_fp" in payload:
        fixed_raw = payload["orderbook_fp"]
        if not isinstance(fixed_raw, Mapping) or set(fixed_raw) != {"yes_dollars", "no_dollars"}:
            raise KalshiPublicResponseError("kalshi_public_orderbook_invalid")
        fixed = (
            _ladder(fixed_raw["yes_dollars"], level_parser=_fixed_level),
            _ladder(fixed_raw["no_dollars"], level_parser=_fixed_level),
        )
    if "orderbook" in payload:
        legacy_raw = payload["orderbook"]
        if not isinstance(legacy_raw, Mapping) or set(legacy_raw) != {"yes", "no"}:
            raise KalshiPublicResponseError("kalshi_public_orderbook_invalid")
        legacy = (
            _ladder(legacy_raw["yes"], level_parser=_legacy_level),
            _ladder(legacy_raw["no"], level_parser=_legacy_level),
        )
    if fixed is None and legacy is None:
        raise KalshiPublicResponseError("kalshi_public_orderbook_invalid")
    if fixed is not None and legacy is not None:
        normalized_fixed = tuple(tuple(sorted(side, key=lambda level: level.price)) for side in fixed)
        normalized_legacy = tuple(tuple(sorted(side, key=lambda level: level.price)) for side in legacy)
        if normalized_fixed != normalized_legacy:
            raise KalshiPublicResponseError("kalshi_public_orderbook_inconsistent")
    return fixed if fixed is not None else legacy  # type: ignore[return-value]


def _settled_at(value: object) -> datetime | None:
    if value is None:
        return None
    if type(value) is not str:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    return parsed.astimezone(_UTC)


def _settlement_value_dollars(value: object) -> Decimal:
    if type(value) is not str or re.fullmatch(r"\d+(?:\.\d+)?", value) is None:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid") from None
    if not parsed.is_finite() or not Decimal("0") <= parsed <= _ONE or -parsed.as_tuple().exponent > 4:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    return parsed


def _settlement_value_cents(value: object) -> Decimal:
    if type(value) is not int or not 0 <= value <= 100:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    return Decimal(value) / Decimal("100")


def _settlement_values(market: Mapping[str, Any]) -> Decimal | None:
    dollars = (
        _settlement_value_dollars(market["settlement_value_dollars"])
        if "settlement_value_dollars" in market else None
    )
    cents = (
        _settlement_value_cents(market["settlement_value"])
        if "settlement_value" in market else None
    )
    if dollars is not None and cents is not None and dollars != cents:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    return dollars if dollars is not None else cents


def _settlement(market: Mapping[str, Any], lifecycle: str, captured_at: datetime) -> KalshiSettlement:
    result = market.get("result")
    # Kalshi currently emits blank strings for unsettled open markets.
    if isinstance(result, str) and not result.strip():
        result = None
    value = _settlement_values(market)
    settled_at = _settled_at(market.get("settlement_ts"))
    if lifecycle != "finalized":
        if result is not None and result not in {"yes", "no"}:
            raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
        if lifecycle in {"initialized", "inactive", "active", "closed"} and result is not None:
            raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
        if settled_at is not None and lifecycle not in {"determined", "disputed", "amended"}:
            raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
        return KalshiSettlement(SettlementState.UNRESOLVED, None, settled_at)
    if value is None or settled_at is None or settled_at > captured_at:
        raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
    if result in {"void", "cancelled", "canceled"}:
        if value != 0:
            raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
        return KalshiSettlement(SettlementState.VOID, None, settled_at)
    if result == "yes":
        if value != _ONE:
            raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
        return KalshiSettlement(SettlementState.FINALIZED, _ONE, settled_at)
    if result == "no":
        if value != 0:
            raise KalshiPublicResponseError("kalshi_public_settlement_invalid")
        return KalshiSettlement(SettlementState.FINALIZED, Decimal("0"), settled_at)
    raise KalshiPublicResponseError("kalshi_public_settlement_invalid")


class KalshiPublicTransport:
    """The two public, unauthenticated Kalshi Trade API v2 read routes."""

    __slots__ = ("_clock", "_owns_session", "_session")

    def __init__(self, *, session: _Session | None = None, clock: Callable[[], datetime] = _utc_now) -> None:
        if session is None:
            owned = _requests.Session()
            # Public market data must never inherit netrc credentials or other
            # ambient authentication from the operator's machine.
            owned.trust_env = False
            self._session = owned
            self._owns_session = True
        else:
            self._session = session
            self._owns_session = False
        self._clock = clock

    def __enter__(self) -> "KalshiPublicTransport":
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._owns_session:
            self._owns_session = False
            try:
                self._session.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    def get_market(self, ticker: str) -> KalshiMarket:
        """Read and normalize one public market lifecycle/settlement snapshot."""
        requested = _ticker(ticker)
        payload, raw = self._get_json(f"/markets/{quote(requested, safe='')}")
        raw_market = payload.get("market")
        if not isinstance(raw_market, Mapping):
            raise KalshiPublicResponseError("kalshi_public_market_invalid")
        returned = _require_text(raw_market.get("ticker"), "kalshi_public_market_invalid")
        if returned != requested:
            raise KalshiPublicResponseError("kalshi_public_ticker_mismatch")
        event_ticker = _require_text(raw_market.get("event_ticker"), "kalshi_public_market_invalid")
        if raw_market.get("market_type") != "binary":
            raise KalshiPublicResponseError("kalshi_public_market_invalid")
        lifecycle = _require_text(raw_market.get("status"), "kalshi_public_lifecycle_invalid")
        if lifecycle not in _LIFECYCLES:
            raise KalshiPublicResponseError("kalshi_public_lifecycle_invalid")
        captured_at = _utc(self._clock())
        source_digest = sha256(raw).hexdigest()
        settlement = _settlement(raw_market, lifecycle, captured_at)
        identity = {
            "market_ticker": returned,
            "captured_at": captured_at,
            "source_digest": source_digest,
        }
        return KalshiMarket(
            record_id=record_id("kalshi_public_market", identity),
            market_ticker=returned,
            event_ticker=event_ticker,
            lifecycle=lifecycle,
            captured_at=captured_at,
            settlement=settlement,
            source_digest=source_digest,
        )

    def get_orderbook(self, ticker: str) -> MarketBook:
        """Read all YES/NO bids and reconstruct a full normalized YES book."""
        requested = _ticker(ticker)
        payload, raw = self._get_json(f"/markets/{quote(requested, safe='')}/orderbook")
        embedded_ticker = payload.get("ticker")
        if embedded_ticker is not None and embedded_ticker != requested:
            raise KalshiPublicResponseError("kalshi_public_ticker_mismatch")
        yes_bids, no_bids = _orderbook_ladders(payload)
        bids = tuple(sorted(yes_bids, key=lambda level: level.price, reverse=True))
        asks = tuple(sorted(
            (BookLevel(price=_ONE - level.price, quantity=level.quantity) for level in no_bids),
            key=lambda level: level.price,
        ))
        if bids and asks and bids[0].price >= asks[0].price:
            raise KalshiPublicResponseError("kalshi_public_orderbook_crossed")
        captured_at = _utc(self._clock())
        raw_digest = sha256(raw).hexdigest()
        identity = {
            "market_ticker": requested,
            "captured_at": captured_at,
            "raw_digest": raw_digest,
        }
        return MarketBook(
            record_id=record_id("kalshi_public_orderbook", identity),
            market_ticker=requested,
            captured_at=captured_at,
            bids=bids,
            asks=asks,
            raw_digest=raw_digest,
        )

    def _get_json(self, path: str) -> tuple[dict[str, Any], bytes]:
        try:
            response = self._session.get(
                f"{BASE_URL}{path}",
                headers={
                    "Accept": "application/json",
                    "User-Agent": "inci-shadow-lab/kalshi-public",
                },
                timeout=REQUEST_TIMEOUT_S,
                allow_redirects=False,
                stream=True,
            )
        except Exception:
            raise KalshiPublicTransportError("kalshi_public_network_error") from None
        try:
            status = getattr(response, "status_code", None)
            if status == 429:
                raise KalshiPublicRateLimited("kalshi_public_rate_limited")
            if type(status) is not int or 300 <= status < 400:
                raise KalshiPublicResponseError("kalshi_public_redirect_refused")
            if status != 200:
                raise KalshiPublicResponseError("kalshi_public_http_status_invalid")
            headers = getattr(response, "headers", None)
            if not isinstance(headers, Mapping) or _content_type(headers) != "application/json":
                raise KalshiPublicResponseError("kalshi_public_content_type_invalid")
            raw = _bounded_body(response)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise KalshiPublicResponseError("kalshi_public_payload_invalid")
            return payload, raw
        except KalshiPublicTransportError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise KalshiPublicResponseError("kalshi_public_json_invalid") from None
        except Exception:
            raise KalshiPublicResponseError("kalshi_public_response_invalid") from None
        finally:
            _close_response(response)
