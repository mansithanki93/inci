"""Strict immutable records shared by the shadow-learning lab."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import re
from typing import Any

from .canonical import digest, record_id


_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_NAMESPACE = re.compile(r"[a-z][a-z0-9-]*(?::v[1-9][0-9]*)?\Z")
_POINTS = frozenset({"0", "15", "30", "40", "AD"})
_TIEBREAK_POINT = re.compile(r"TB:(?:0|[1-9][0-9]*)\Z")


class ContractError(ValueError):
    """Raised when a public record violates a shadow-lab invariant."""


class PlayerSide(str, Enum):
    A = "a"
    B = "b"


class TransitionKind(str, Enum):
    ADJACENT_A = "adjacent_a"
    ADJACENT_B = "adjacent_b"
    DUPLICATE = "duplicate"
    GAP = "gap"
    CORRECTION = "correction"
    INVALID = "invalid"


class ActionKind(str, Enum):
    BUY_A = "buy_a"
    BUY_B = "buy_b"
    WAIT = "wait"


class FillOutcome(str, Enum):
    """Explicit delayed-IOC result for one paper BUY action."""

    FILLED = "filled"
    PARTIAL = "partial"
    NO_LATER_BOOK = "no_later_book"
    BOOK_OUTSIDE_WINDOW = "book_outside_window"
    EMPTY_DEPTH = "empty_depth"


class LabelStatus(str, Enum):
    AVAILABLE = "available"
    NO_FILL = "no_fill"
    PARTIAL = "partial"
    CENSORED = "censored"
    UNRESOLVED = "unresolved"
    VOID = "void"


class LabelReason(str, Enum):
    """Why a horizon or settlement label has its explicit status."""

    WAIT = "wait"
    FILLED = "filled"
    PARTIAL_LIQUIDATION = "partial_liquidation"
    NO_LATER_BOOK = "no_later_book"
    BOOK_OUTSIDE_WINDOW = "book_outside_window"
    EMPTY_DEPTH = "empty_depth"
    EMPTY_BID_DEPTH = "empty_bid_depth"
    CAPTURE_GAP = "capture_gap"
    MARKET_CLOSED = "market_closed"
    SETTLEMENT_FINALIZED = "settlement_finalized"
    SETTLEMENT_UNRESOLVED = "settlement_unresolved"
    SETTLEMENT_VOID = "settlement_void"


class TerminalStatus(str, Enum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    HALTED = "halted"


def _require_text(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise ContractError(f"{name}_invalid")
    return value


def _require_digest(value: object, name: str) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ContractError(f"{name}_invalid")
    return value


def _require_int(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ContractError(f"{name}_invalid")
    return value


def _require_utc(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None or value.utcoffset().total_seconds() != 0:
        raise ContractError(f"{name}_must_be_utc")
    return value.astimezone(timezone.utc)


def _require_decimal(
    value: object,
    name: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
    inclusive_minimum: bool = True,
) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ContractError(f"{name}_invalid")
    if minimum is not None and (value < minimum or (value == minimum and not inclusive_minimum)):
        raise ContractError(f"{name}_invalid")
    if maximum is not None and value > maximum:
        raise ContractError(f"{name}_invalid")
    return value


def _require_tuple(value: object, name: str) -> tuple[Any, ...]:
    if type(value) is not tuple:
        raise ContractError(f"{name}_must_be_tuple")
    return value


@dataclass(frozen=True, slots=True)
class Score:
    sets_a: int
    sets_b: int
    games_a: int
    games_b: int
    points_a: str
    points_b: str
    server: PlayerSide

    def __post_init__(self) -> None:
        for name in ("sets_a", "sets_b", "games_a", "games_b"):
            _require_int(getattr(self, name), name)
        if not _score_point(self.points_a) or not _score_point(self.points_b):
            raise ContractError("score_points_invalid")
        if not isinstance(self.server, PlayerSide):
            raise ContractError("server_invalid")


def _score_point(value: object) -> bool:
    return type(value) is str and (value in _POINTS or _TIEBREAK_POINT.fullmatch(value) is not None)


@dataclass(frozen=True, slots=True)
class ProviderObservation:
    record_id: str
    match_id: str
    observed_at: datetime
    received_at: datetime
    score: Score
    raw_digest: str

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.match_id, "match_id")
        observed = _require_utc(self.observed_at, "observed_at")
        received = _require_utc(self.received_at, "received_at")
        if received < observed:
            raise ContractError("received_at_before_observed_at")
        if not isinstance(self.score, Score):
            raise ContractError("score_invalid")
        _require_digest(self.raw_digest, "raw_digest")
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "received_at", received)


@dataclass(frozen=True, slots=True)
class Transition:
    record_id: str
    match_id: str
    previous_observation_digest: str
    current_observation_digest: str
    occurred_at: datetime
    kind: TransitionKind

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.match_id, "match_id")
        _require_digest(self.previous_observation_digest, "previous_observation_digest")
        _require_digest(self.current_observation_digest, "current_observation_digest")
        object.__setattr__(self, "occurred_at", _require_utc(self.occurred_at, "occurred_at"))
        if not isinstance(self.kind, TransitionKind):
            raise ContractError("transition_kind_invalid")


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    quantity: Decimal

    def __post_init__(self) -> None:
        _require_decimal(self.price, "price", minimum=Decimal("0"), maximum=Decimal("1"), inclusive_minimum=False)
        _require_decimal(self.quantity, "quantity", minimum=Decimal("0"), inclusive_minimum=False)


@dataclass(frozen=True, slots=True)
class MarketBook:
    record_id: str
    market_ticker: str
    captured_at: datetime
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    raw_digest: str

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.market_ticker, "market_ticker")
        object.__setattr__(self, "captured_at", _require_utc(self.captured_at, "captured_at"))
        for name in ("bids", "asks"):
            levels = _require_tuple(getattr(self, name), name)
            if any(not isinstance(level, BookLevel) for level in levels):
                raise ContractError(f"{name}_invalid")
        if any(self.bids[index].price < self.bids[index + 1].price for index in range(len(self.bids) - 1)):
            raise ContractError("bids_not_descending")
        if any(self.asks[index].price > self.asks[index + 1].price for index in range(len(self.asks) - 1)):
            raise ContractError("asks_not_ascending")
        _require_digest(self.raw_digest, "raw_digest")


@dataclass(frozen=True, slots=True)
class Binding:
    record_id: str
    provider_id_namespace: str
    match_id: str
    player_a_name: str
    event_ticker: str
    player_a_ticker: str
    player_b_ticker: str
    player_a_id: str
    player_b_name: str
    player_b_id: str
    model_id_namespace: str
    model_player_a_id: str
    model_player_b_id: str
    tour: str
    surface: str
    scheduled_at: datetime
    reviewed_at: datetime
    reviewed_by: str
    reviewed_digest: str

    @classmethod
    def create(
        cls, *, provider_id_namespace: str, match_id: str, player_a_id: str, player_a_name: str,
        player_b_id: str, player_b_name: str, model_id_namespace: str, model_player_a_id: str,
        model_player_b_id: str, tour: str, surface: str, scheduled_at: datetime, event_ticker: str,
        player_a_ticker: str, player_b_ticker: str, reviewed_at: datetime, reviewed_by: str,
    ) -> "Binding":
        payload = cls._review_payload(
            provider_id_namespace, match_id, player_a_id, player_a_name, player_b_id, player_b_name,
            model_id_namespace, model_player_a_id, model_player_b_id, tour, surface, scheduled_at,
            event_ticker, player_a_ticker, player_b_ticker, reviewed_at, reviewed_by,
        )
        reviewed_digest = digest("binding_review_v2", payload)
        return cls(
            record_id=record_id("binding_v2", payload), provider_id_namespace=provider_id_namespace,
            match_id=match_id, player_a_id=player_a_id, player_a_name=player_a_name,
            player_b_id=player_b_id, player_b_name=player_b_name, model_id_namespace=model_id_namespace,
            model_player_a_id=model_player_a_id, model_player_b_id=model_player_b_id, tour=tour,
            surface=surface, scheduled_at=scheduled_at, event_ticker=event_ticker,
            player_a_ticker=player_a_ticker, player_b_ticker=player_b_ticker,
            reviewed_at=reviewed_at, reviewed_by=reviewed_by, reviewed_digest=reviewed_digest,
        )

    @staticmethod
    def _review_payload(
        provider_id_namespace: object, match_id: object, player_a_id: object, player_a_name: object,
        player_b_id: object, player_b_name: object, model_id_namespace: object, model_player_a_id: object,
        model_player_b_id: object, tour: object, surface: object, scheduled_at: object, event_ticker: object,
        player_a_ticker: object, player_b_ticker: object, reviewed_at: object, reviewed_by: object,
    ) -> dict[str, object]:
        return {
            "version": "binding-v2", "provider_id_namespace": provider_id_namespace, "match_id": match_id,
            "player_a_id": player_a_id, "player_a_name": player_a_name, "player_b_id": player_b_id,
            "player_b_name": player_b_name, "model_id_namespace": model_id_namespace,
            "model_player_a_id": model_player_a_id, "model_player_b_id": model_player_b_id,
            "tour": tour, "surface": surface, "scheduled_at": scheduled_at, "event_ticker": event_ticker,
            "player_a_ticker": player_a_ticker, "player_b_ticker": player_b_ticker,
            "reviewed_at": reviewed_at, "reviewed_by": reviewed_by,
        }

    def __post_init__(self) -> None:
        for name in ("record_id", "provider_id_namespace", "match_id", "event_ticker", "player_a_ticker", "player_b_ticker", "player_a_id", "player_a_name", "player_b_id", "player_b_name", "model_id_namespace", "model_player_a_id", "model_player_b_id", "reviewed_by"):
            _require_text(getattr(self, name), name)
        if self.player_a_id == self.player_b_id or self.player_a_ticker == self.player_b_ticker or self.model_player_a_id == self.model_player_b_id:
            raise ContractError("binding_sides_not_distinct")
        if self.tour not in {"ATP", "WTA"} or self.surface not in {"HARD", "CLAY", "GRASS"}:
            raise ContractError("binding_scope_invalid")
        object.__setattr__(self, "scheduled_at", _require_utc(self.scheduled_at, "scheduled_at"))
        object.__setattr__(self, "reviewed_at", _require_utc(self.reviewed_at, "reviewed_at"))
        if _NAMESPACE.fullmatch(self.provider_id_namespace) is None or _NAMESPACE.fullmatch(self.model_id_namespace) is None:
            raise ContractError("binding_namespace_invalid")
        if self.reviewed_at > self.scheduled_at:
            raise ContractError("binding_review_after_scheduled_start")
        _require_digest(self.reviewed_digest, "reviewed_digest")
        payload = self._review_payload(
            self.provider_id_namespace, self.match_id, self.player_a_id, self.player_a_name,
            self.player_b_id, self.player_b_name, self.model_id_namespace, self.model_player_a_id,
            self.model_player_b_id, self.tour, self.surface, self.scheduled_at, self.event_ticker,
            self.player_a_ticker, self.player_b_ticker, self.reviewed_at, self.reviewed_by,
        )
        if self.reviewed_digest != digest("binding_review_v2", payload) or self.record_id != record_id("binding_v2", payload):
            raise ContractError("binding_review_invalid")


@dataclass(frozen=True, slots=True)
class Action:
    record_id: str
    opportunity_id: str
    action: ActionKind
    decided_at: datetime
    requested_quantity: Decimal

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.opportunity_id, "opportunity_id")
        if not isinstance(self.action, ActionKind):
            raise ContractError("action_invalid")
        object.__setattr__(self, "decided_at", _require_utc(self.decided_at, "decided_at"))
        _require_decimal(self.requested_quantity, "requested_quantity", minimum=Decimal("0"))
        if self.action is ActionKind.WAIT and self.requested_quantity != 0:
            raise ContractError("wait_quantity_invalid")
        if self.action is not ActionKind.WAIT and self.requested_quantity == 0:
            raise ContractError("buy_quantity_invalid")


@dataclass(frozen=True, slots=True)
class Fill:
    record_id: str
    action_id: str
    market_ticker: str
    source_book_id: str | None
    source_book_raw_digest: str | None
    causal_target_at: datetime
    simulated_latency_ms: int
    staleness_window_ms: int
    outcome: FillOutcome
    filled_at: datetime
    quantity: Decimal
    vwap: Decimal | None
    fee: Decimal
    depth_walk: tuple[BookLevel, ...]

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.action_id, "action_id")
        _require_text(self.market_ticker, "market_ticker")
        if self.source_book_id is None:
            if self.source_book_raw_digest is not None:
                raise ContractError("source_book_invalid")
        else:
            _require_text(self.source_book_id, "source_book_id")
            _require_digest(self.source_book_raw_digest, "source_book_raw_digest")
        object.__setattr__(self, "causal_target_at", _require_utc(self.causal_target_at, "causal_target_at"))
        _require_int(self.simulated_latency_ms, "simulated_latency_ms")
        _require_int(self.staleness_window_ms, "staleness_window_ms")
        if not isinstance(self.outcome, FillOutcome):
            raise ContractError("fill_outcome_invalid")
        object.__setattr__(self, "filled_at", _require_utc(self.filled_at, "filled_at"))
        _require_decimal(self.quantity, "quantity", minimum=Decimal("0"))
        _require_decimal(self.fee, "fee", minimum=Decimal("0"))
        levels = _require_tuple(self.depth_walk, "depth_walk")
        if any(not isinstance(level, BookLevel) for level in levels):
            raise ContractError("depth_walk_invalid")
        if self.quantity == 0 and (self.vwap is not None or levels):
            raise ContractError("no_fill_details_invalid")
        if self.quantity == 0 and self.fee != 0:
            raise ContractError("no_fill_fee_invalid")
        if self.quantity > 0:
            if self.vwap is None:
                raise ContractError("fill_vwap_missing")
            _require_decimal(self.vwap, "vwap", minimum=Decimal("0"), maximum=Decimal("1"), inclusive_minimum=False)
        if self.outcome is FillOutcome.NO_LATER_BOOK:
            if self.source_book_id is not None or self.quantity != 0:
                raise ContractError("fill_outcome_mismatch")
        elif self.outcome in {FillOutcome.BOOK_OUTSIDE_WINDOW, FillOutcome.EMPTY_DEPTH}:
            if self.source_book_id is None or self.quantity != 0:
                raise ContractError("fill_outcome_mismatch")
        elif self.outcome is FillOutcome.FILLED:
            if self.source_book_id is None or self.quantity == 0:
                raise ContractError("fill_outcome_mismatch")
        elif self.outcome is FillOutcome.PARTIAL:
            if self.source_book_id is None or self.quantity == 0:
                raise ContractError("fill_outcome_mismatch")


@dataclass(frozen=True, slots=True)
class Labels:
    record_id: str
    action_id: str
    horizon_seconds: int
    status: LabelStatus
    net_pnl: Decimal | None
    labeled_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.action_id, "action_id")
        _require_int(self.horizon_seconds, "horizon_seconds", minimum=0)
        if not isinstance(self.status, LabelStatus):
            raise ContractError("label_status_invalid")
        if self.net_pnl is not None:
            _require_decimal(self.net_pnl, "net_pnl")
        object.__setattr__(self, "labeled_at", _require_utc(self.labeled_at, "labeled_at"))


@dataclass(frozen=True, slots=True)
class HorizonLabel:
    """One replayable liquidation label for a filled action at one horizon."""

    record_id: str
    action_id: str
    market_ticker: str | None
    horizon_seconds: int
    status: LabelStatus
    reason: LabelReason
    target_at: datetime
    max_lateness_ms: int
    source_book_id: str | None
    source_book_raw_digest: str | None
    closure_market_id: str | None
    closure_market_raw_digest: str | None
    closure_market_lifecycle: str | None
    closure_market_captured_at: datetime | None
    buy_quantity: Decimal
    buy_vwap: Decimal | None
    buy_fee: Decimal
    quantity: Decimal
    residual_quantity: Decimal
    sell_vwap: Decimal | None
    sell_fee: Decimal | None
    sell_depth_walk: tuple[BookLevel, ...]
    realized_pnl: Decimal | None
    net_pnl: Decimal | None
    labeled_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.action_id, "action_id")
        if self.market_ticker is not None:
            _require_text(self.market_ticker, "market_ticker")
        _require_int(self.horizon_seconds, "horizon_seconds", minimum=0)
        if not isinstance(self.status, LabelStatus) or not isinstance(self.reason, LabelReason):
            raise ContractError("horizon_label_status_invalid")
        object.__setattr__(self, "target_at", _require_utc(self.target_at, "target_at"))
        _require_int(self.max_lateness_ms, "max_lateness_ms")
        if self.source_book_id is None:
            if self.source_book_raw_digest is not None:
                raise ContractError("horizon_source_book_invalid")
        else:
            _require_text(self.source_book_id, "source_book_id")
            _require_digest(self.source_book_raw_digest, "source_book_raw_digest")
        closure_values = (
            self.closure_market_id, self.closure_market_raw_digest,
            self.closure_market_lifecycle, self.closure_market_captured_at,
        )
        if self.closure_market_id is None:
            if any(value is not None for value in closure_values[1:]):
                raise ContractError("closure_market_invalid")
        else:
            _require_text(self.closure_market_id, "closure_market_id")
            _require_digest(self.closure_market_raw_digest, "closure_market_raw_digest")
            _require_text(self.closure_market_lifecycle, "closure_market_lifecycle")
            object.__setattr__(self, "closure_market_captured_at", _require_utc(self.closure_market_captured_at, "closure_market_captured_at"))
        _require_decimal(self.buy_quantity, "buy_quantity", minimum=Decimal("0"))
        if self.buy_vwap is not None:
            _require_decimal(self.buy_vwap, "buy_vwap", minimum=Decimal("0"), maximum=Decimal("1"), inclusive_minimum=False)
        _require_decimal(self.buy_fee, "buy_fee", minimum=Decimal("0"))
        _require_decimal(self.quantity, "liquidation_quantity", minimum=Decimal("0"))
        _require_decimal(self.residual_quantity, "residual_quantity", minimum=Decimal("0"))
        if self.quantity + self.residual_quantity != self.buy_quantity:
            raise ContractError("horizon_quantity_invalid")
        if self.sell_vwap is not None:
            _require_decimal(self.sell_vwap, "sell_vwap", minimum=Decimal("0"), maximum=Decimal("1"), inclusive_minimum=False)
        if self.sell_fee is not None:
            _require_decimal(self.sell_fee, "sell_fee", minimum=Decimal("0"))
        levels = _require_tuple(self.sell_depth_walk, "sell_depth_walk")
        if any(not isinstance(level, BookLevel) for level in levels):
            raise ContractError("sell_depth_walk_invalid")
        for name in ("realized_pnl", "net_pnl"):
            value = getattr(self, name)
            if value is not None:
                _require_decimal(value, name)
        if self.quantity == 0 and (self.sell_vwap is not None or self.sell_fee is not None or levels):
            raise ContractError("horizon_sell_details_invalid")
        if self.quantity > 0 and (self.sell_vwap is None or self.sell_fee is None or not levels):
            raise ContractError("horizon_sell_details_missing")
        if self.reason is LabelReason.MARKET_CLOSED:
            if self.status is not LabelStatus.CENSORED or self.closure_market_id is None:
                raise ContractError("market_closed_label_invalid")
        elif self.closure_market_id is not None:
            raise ContractError("closure_market_unexpected")
        if self.status is LabelStatus.PARTIAL and (self.reason is not LabelReason.PARTIAL_LIQUIDATION or self.net_pnl is not None or self.realized_pnl is None):
            raise ContractError("partial_label_invalid")
        if self.status is LabelStatus.CENSORED and (self.net_pnl is not None or self.realized_pnl is not None):
            raise ContractError("censored_label_invalid")
        if self.status is LabelStatus.NO_FILL and (self.net_pnl is not None or self.buy_quantity != 0):
            raise ContractError("no_fill_label_invalid")
        object.__setattr__(self, "labeled_at", _require_utc(self.labeled_at, "labeled_at"))


@dataclass(frozen=True, slots=True)
class SettlementLabel:
    """One replayable authoritative settlement label for an action."""

    record_id: str
    action_id: str
    market_ticker: str | None
    status: LabelStatus
    reason: LabelReason
    source_market_id: str | None
    source_market_raw_digest: str | None
    settled_at: datetime | None
    buy_quantity: Decimal
    buy_vwap: Decimal | None
    buy_fee: Decimal
    payout: Decimal | None
    net_pnl: Decimal | None
    labeled_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.action_id, "action_id")
        if self.market_ticker is not None:
            _require_text(self.market_ticker, "market_ticker")
        if not isinstance(self.status, LabelStatus) or not isinstance(self.reason, LabelReason):
            raise ContractError("settlement_label_status_invalid")
        if self.source_market_id is None:
            if self.source_market_raw_digest is not None or self.settled_at is not None:
                raise ContractError("settlement_source_invalid")
        else:
            _require_text(self.source_market_id, "source_market_id")
            _require_digest(self.source_market_raw_digest, "source_market_raw_digest")
            if self.settled_at is not None:
                object.__setattr__(self, "settled_at", _require_utc(self.settled_at, "settled_at"))
        _require_decimal(self.buy_quantity, "buy_quantity", minimum=Decimal("0"))
        if self.buy_vwap is not None:
            _require_decimal(self.buy_vwap, "buy_vwap", minimum=Decimal("0"), maximum=Decimal("1"), inclusive_minimum=False)
        _require_decimal(self.buy_fee, "buy_fee", minimum=Decimal("0"))
        if self.payout is not None:
            _require_decimal(self.payout, "payout", minimum=Decimal("0"), maximum=Decimal("1"))
        if self.net_pnl is not None:
            _require_decimal(self.net_pnl, "net_pnl")
        if self.status is LabelStatus.AVAILABLE and self.reason is LabelReason.SETTLEMENT_FINALIZED:
            if self.source_market_id is None or self.settled_at is None or self.payout is None or self.net_pnl is None:
                raise ContractError("finalized_settlement_label_invalid")
        if self.status is LabelStatus.VOID and (self.source_market_id is None or self.settled_at is None or self.payout is not None or self.net_pnl is not None):
            raise ContractError("void_settlement_label_invalid")
        if self.status is LabelStatus.UNRESOLVED and (self.payout is not None or self.net_pnl is not None):
            raise ContractError("unresolved_settlement_label_invalid")
        if self.status is LabelStatus.NO_FILL and (self.buy_quantity != 0 or self.net_pnl is not None):
            raise ContractError("no_fill_settlement_label_invalid")
        object.__setattr__(self, "labeled_at", _require_utc(self.labeled_at, "labeled_at"))


@dataclass(frozen=True, slots=True)
class MatchManifest:
    record_id: str
    match_id: str
    started_at: datetime
    collector_started_at: datetime
    binding_digest: str
    prematch_probability: Decimal
    artifact_digests: tuple[tuple[str, str], ...]
    surface: str

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.match_id, "match_id")
        object.__setattr__(self, "started_at", _require_utc(self.started_at, "started_at"))
        object.__setattr__(self, "collector_started_at", _require_utc(self.collector_started_at, "collector_started_at"))
        _require_digest(self.binding_digest, "binding_digest")
        _require_decimal(self.prematch_probability, "prematch_probability", minimum=Decimal("0"), maximum=Decimal("1"), inclusive_minimum=False)
        if self.prematch_probability == Decimal("1"):
            raise ContractError("prematch_probability_invalid")
        pairs = _require_tuple(self.artifact_digests, "artifact_digests")
        for pair in pairs:
            if type(pair) is not tuple or len(pair) != 2:
                raise ContractError("artifact_digests_invalid")
            _require_text(pair[0], "artifact_name")
            _require_digest(pair[1], "artifact_digest")
        if pairs != tuple(sorted(pairs)) or tuple(pair[0] for pair in pairs) != ("adaptive", "prematch", "trade_value"):
            raise ContractError("artifact_digests_invalid")
        if self.surface not in {"HARD", "CLAY", "GRASS"}:
            raise ContractError("manifest_surface_invalid")


@dataclass(frozen=True, slots=True)
class Terminal:
    record_id: str
    match_id: str
    ended_at: datetime
    status: TerminalStatus
    result: PlayerSide | None

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.match_id, "match_id")
        object.__setattr__(self, "ended_at", _require_utc(self.ended_at, "ended_at"))
        if not isinstance(self.status, TerminalStatus):
            raise ContractError("terminal_status_invalid")
        if self.result is not None and not isinstance(self.result, PlayerSide):
            raise ContractError("terminal_result_invalid")


@dataclass(frozen=True, slots=True)
class ArtifactPin:
    record_id: str
    artifact_kind: str
    artifact_digest: str
    created_at: datetime
    cutoff_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_text(self.artifact_kind, "artifact_kind")
        _require_digest(self.artifact_digest, "artifact_digest")
        object.__setattr__(self, "created_at", _require_utc(self.created_at, "created_at"))
        object.__setattr__(self, "cutoff_at", _require_utc(self.cutoff_at, "cutoff_at"))


@dataclass(frozen=True, slots=True)
class Partition:
    record_id: str
    artifact_digest: str
    name: str
    match_ids: tuple[str, ...]
    created_at: datetime

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_digest(self.artifact_digest, "artifact_digest")
        _require_text(self.name, "name")
        match_ids = _require_tuple(self.match_ids, "match_ids")
        if not match_ids or len(set(match_ids)) != len(match_ids) or any(type(item) is not str or not item for item in match_ids):
            raise ContractError("match_ids_invalid")
        object.__setattr__(self, "created_at", _require_utc(self.created_at, "created_at"))


@dataclass(frozen=True, slots=True)
class TrainingReport:
    record_id: str
    artifact_digest: str
    partition_digest: str
    sample_count: int
    match_count: int
    generated_at: datetime
    metrics: tuple[tuple[str, Decimal], ...]

    def __post_init__(self) -> None:
        _require_text(self.record_id, "record_id")
        _require_digest(self.artifact_digest, "artifact_digest")
        _require_digest(self.partition_digest, "partition_digest")
        _require_int(self.sample_count, "sample_count")
        _require_int(self.match_count, "match_count")
        object.__setattr__(self, "generated_at", _require_utc(self.generated_at, "generated_at"))
        metrics = _require_tuple(self.metrics, "metrics")
        for metric in metrics:
            if type(metric) is not tuple or len(metric) != 2:
                raise ContractError("metrics_invalid")
            _require_text(metric[0], "metric_name")
            _require_decimal(metric[1], "metric_value")
