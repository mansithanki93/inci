"""Pure, public-evidence-only contracts for reviewed pre-start match setup."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from .canonical import digest, record_id
from .kalshi_public import (
    KalshiMarket,
    KalshiPublicResponseError,
    KalshiSettlement,
    SettlementState,
    validate_market_evidence,
)
from .live_tennis import EnrollmentMatch, LiveTennisMatch, _restore_enrollment_match


_UTC = timezone.utc
_PROVIDER_ID_NAMESPACE = "livetennisapi:v1"
_MODEL_ID_NAMESPACE = "historical-csv-v1"
_CLAIM_STATUS = "NO_EDGE_CLAIM"
_MODE = "paper"
_PRESTART_LIFECYCLES = frozenset({"initialized", "inactive", "active"})
_PROPOSAL_FIELDS = frozenset({
    "record_id", "proposal_digest", "provider_id_namespace", "match_id",
    "player_a_id", "player_a_name", "player_b_id", "player_b_name",
    "model_id_namespace", "model_player_a_id", "model_player_b_id", "tour",
    "surface", "scheduled_at", "event_ticker", "player_a_ticker",
    "player_b_ticker", "player_a_market", "player_b_market", "prepared_at",
    "claim_status", "edge_claim", "mode", "enrollment",
})
_MARKET_FIELDS = frozenset({
    "record_id", "market_ticker", "event_ticker", "lifecycle", "captured_at",
    "settlement", "source_digest",
})
_SETTLEMENT_FIELDS = frozenset({"state", "yes_payout", "settled_at"})
_ENROLLMENT_FIELDS = frozenset({
    "match", "source_digest", "main_draw", "singles", "best_of", "status",
    "eligibility_digest",
})
_LIVE_MATCH_FIELDS = frozenset({
    "match_id", "tour", "player_a_id", "player_a_name", "player_b_id",
    "player_b_name", "best_of", "status", "surface", "scheduled_at",
})


def _utc(value: object, name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
        or value.utcoffset().total_seconds() != 0
    ):
        raise ValueError(f"{name}_must_be_utc")
    return value.astimezone(_UTC)


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{name}_invalid")
    return value


def _mapping(value: object, fields: frozenset[str], name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or set(value) != fields:
        raise ValueError(f"{name}_invalid")
    return value


def _datetime(value: object, name: str) -> datetime:
    if type(value) is not str or not value.endswith("Z"):
        raise ValueError(f"{name}_invalid")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise ValueError(f"{name}_invalid") from None
    return _utc(parsed, name)


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not str:
        raise ValueError(f"{name}_invalid")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{name}_invalid") from None
    if not parsed.is_finite():
        raise ValueError(f"{name}_invalid")
    return parsed


def _market_from_dict(value: object) -> KalshiMarket:
    row = _mapping(value, _MARKET_FIELDS, "proposal_market")
    settlement_row = _mapping(row["settlement"], _SETTLEMENT_FIELDS, "proposal_settlement")
    try:
        settlement = KalshiSettlement(
            state=SettlementState(settlement_row["state"]),
            yes_payout=None if settlement_row["yes_payout"] is None else _decimal(settlement_row["yes_payout"], "proposal_yes_payout"),
            settled_at=None if settlement_row["settled_at"] is None else _datetime(settlement_row["settled_at"], "proposal_settled_at"),
        )
        return KalshiMarket(
            record_id=row["record_id"], market_ticker=row["market_ticker"], event_ticker=row["event_ticker"],
            lifecycle=row["lifecycle"], captured_at=_datetime(row["captured_at"], "proposal_captured_at"),
            settlement=settlement, source_digest=row["source_digest"],
        )
    except (TypeError, ValueError):
        raise ValueError("proposal_market_invalid") from None


def _enrollment_from_dict(value: object) -> EnrollmentMatch:
    row = _mapping(value, _ENROLLMENT_FIELDS, "proposal_enrollment")
    match_row = _mapping(row["match"], _LIVE_MATCH_FIELDS, "proposal_enrollment_match")
    try:
        match = LiveTennisMatch(
            match_id=match_row["match_id"], tour=match_row["tour"],
            player_a_id=match_row["player_a_id"], player_a_name=match_row["player_a_name"],
            player_b_id=match_row["player_b_id"], player_b_name=match_row["player_b_name"],
            best_of=match_row["best_of"], status=match_row["status"],
            surface=match_row["surface"],
            scheduled_at=_datetime(match_row["scheduled_at"], "proposal_enrollment_scheduled_at"),
        )
        return _restore_enrollment_match(
            match=match, source_digest=row["source_digest"], main_draw=row["main_draw"],
            singles=row["singles"], best_of=row["best_of"], status=row["status"],
            eligibility_digest=row["eligibility_digest"],
        )
    except (TypeError, ValueError):
        raise ValueError("proposal_enrollment_invalid") from None


@dataclass(frozen=True, slots=True)
class MatchProposal:
    """A deterministic, non-secret record for one source-bound upcoming enrollment."""

    record_id: str
    proposal_digest: str
    provider_id_namespace: str
    match_id: str
    player_a_id: str
    player_a_name: str
    player_b_id: str
    player_b_name: str
    model_id_namespace: str
    model_player_a_id: str
    model_player_b_id: str
    tour: str
    surface: str
    scheduled_at: datetime
    event_ticker: str
    player_a_ticker: str
    player_b_ticker: str
    player_a_market: KalshiMarket
    player_b_market: KalshiMarket
    prepared_at: datetime
    claim_status: str
    edge_claim: bool
    mode: str
    enrollment: EnrollmentMatch

    @classmethod
    def create(
        cls,
        *,
        enrollment: EnrollmentMatch,
        provider_id_namespace: str,
        model_id_namespace: str,
        model_player_a_id: str,
        model_player_b_id: str,
        player_a_ticker: str,
        player_b_ticker: str,
        player_a_market: KalshiMarket,
        player_b_market: KalshiMarket,
        prepared_at: datetime,
    ) -> "MatchProposal":
        if (
            type(enrollment) is not EnrollmentMatch
            or type(player_a_market) is not KalshiMarket
            or type(player_b_market) is not KalshiMarket
        ):
            raise ValueError("proposal_match_invalid")
        match = enrollment.match
        values = cls._payload(
            provider_id_namespace=provider_id_namespace, match_id=match.match_id,
            player_a_id=match.player_a_id, player_a_name=match.player_a_name,
            player_b_id=match.player_b_id, player_b_name=match.player_b_name,
            model_id_namespace=model_id_namespace, model_player_a_id=model_player_a_id,
            model_player_b_id=model_player_b_id, tour=match.tour.upper(), surface=match.surface.upper(),
            scheduled_at=match.scheduled_at, event_ticker=player_a_market.event_ticker,
            player_a_ticker=player_a_ticker, player_b_ticker=player_b_ticker,
            player_a_market=player_a_market, player_b_market=player_b_market, prepared_at=prepared_at,
            enrollment=enrollment,
        )
        proposal_digest = digest("match_proposal_v1", values)
        fields = {name: value for name, value in values.items() if name != "version"}
        return cls(
            record_id=record_id("match_proposal_v1", values), proposal_digest=proposal_digest,
            claim_status=_CLAIM_STATUS, edge_claim=False, mode=_MODE, **fields,
        )

    @staticmethod
    def _payload(**values: object) -> dict[str, object]:
        return {"version": "match-proposal-v1", **values}

    def __post_init__(self) -> None:
        for name in (
            "record_id", "proposal_digest", "provider_id_namespace", "match_id", "player_a_id",
            "player_a_name", "player_b_id", "player_b_name", "model_id_namespace",
            "model_player_a_id", "model_player_b_id", "tour", "surface", "event_ticker",
            "player_a_ticker", "player_b_ticker",
        ):
            _text(getattr(self, name), name)
        if self.provider_id_namespace != _PROVIDER_ID_NAMESPACE or self.model_id_namespace != _MODEL_ID_NAMESPACE:
            raise ValueError("proposal_namespace_invalid")
        if type(self.enrollment) is not EnrollmentMatch:
            raise ValueError("proposal_enrollment_invalid")
        match = self.enrollment.match
        if self.enrollment.status != "upcoming" or match.status != "upcoming":
            raise ValueError("proposal_not_upcoming")
        if self.tour not in {"ATP", "WTA"} or self.surface not in {"HARD", "CLAY", "GRASS"}:
            raise ValueError("proposal_scope_invalid")
        if (
            self.match_id != match.match_id
            or self.player_a_id != match.player_a_id
            or self.player_a_name != match.player_a_name
            or self.player_b_id != match.player_b_id
            or self.player_b_name != match.player_b_name
            or self.tour != match.tour.upper()
            or self.surface != match.surface.upper()
            or self.scheduled_at != match.scheduled_at
            or self.player_a_id == self.player_b_id
            or self.model_player_a_id == self.model_player_b_id
            or self.player_a_ticker == self.player_b_ticker
            or self.claim_status != _CLAIM_STATUS
            or self.edge_claim is not False
            or self.mode != _MODE
        ):
            raise ValueError("proposal_identity_invalid")
        scheduled_at = _utc(self.scheduled_at, "scheduled_at")
        prepared_at = _utc(self.prepared_at, "prepared_at")
        if prepared_at >= scheduled_at:
            raise ValueError("proposal_not_prestart")
        for market in (self.player_a_market, self.player_b_market):
            try:
                validate_market_evidence(market)
            except KalshiPublicResponseError:
                raise ValueError("proposal_market_invalid") from None
            if (
                market.lifecycle not in _PRESTART_LIFECYCLES
                or market.settlement.state is not SettlementState.UNRESOLVED
                or market.settlement.yes_payout is not None
                or market.settlement.settled_at is not None
                or market.captured_at > prepared_at
            ):
                raise ValueError("proposal_market_invalid")
        if (
            self.player_a_market.market_ticker != self.player_a_ticker
            or self.player_b_market.market_ticker != self.player_b_ticker
            or self.player_a_market.event_ticker != self.event_ticker
            or self.player_b_market.event_ticker != self.event_ticker
        ):
            raise ValueError("proposal_market_orientation_invalid")
        object.__setattr__(self, "scheduled_at", scheduled_at)
        object.__setattr__(self, "prepared_at", prepared_at)
        payload = self._payload(
            provider_id_namespace=self.provider_id_namespace, match_id=self.match_id,
            player_a_id=self.player_a_id, player_a_name=self.player_a_name,
            player_b_id=self.player_b_id, player_b_name=self.player_b_name,
            model_id_namespace=self.model_id_namespace, model_player_a_id=self.model_player_a_id,
            model_player_b_id=self.model_player_b_id, tour=self.tour, surface=self.surface,
            scheduled_at=scheduled_at, event_ticker=self.event_ticker,
            player_a_ticker=self.player_a_ticker, player_b_ticker=self.player_b_ticker,
            player_a_market=self.player_a_market, player_b_market=self.player_b_market,
            prepared_at=prepared_at, enrollment=self.enrollment,
        )
        if self.proposal_digest != digest("match_proposal_v1", payload) or self.record_id != record_id("match_proposal_v1", payload):
            raise ValueError("proposal_digest_invalid")

    @classmethod
    def from_dict(cls, value: object) -> "MatchProposal":
        row = _mapping(value, _PROPOSAL_FIELDS, "proposal")
        try:
            return cls(
                record_id=row["record_id"], proposal_digest=row["proposal_digest"],
                provider_id_namespace=row["provider_id_namespace"], match_id=row["match_id"],
                player_a_id=row["player_a_id"], player_a_name=row["player_a_name"],
                player_b_id=row["player_b_id"], player_b_name=row["player_b_name"],
                model_id_namespace=row["model_id_namespace"], model_player_a_id=row["model_player_a_id"],
                model_player_b_id=row["model_player_b_id"], tour=row["tour"], surface=row["surface"],
                scheduled_at=_datetime(row["scheduled_at"], "proposal_scheduled_at"), event_ticker=row["event_ticker"],
                player_a_ticker=row["player_a_ticker"], player_b_ticker=row["player_b_ticker"],
                player_a_market=_market_from_dict(row["player_a_market"]),
                player_b_market=_market_from_dict(row["player_b_market"]),
                prepared_at=_datetime(row["prepared_at"], "proposal_prepared_at"),
                claim_status=row["claim_status"], edge_claim=row["edge_claim"], mode=row["mode"],
                enrollment=_enrollment_from_dict(row["enrollment"]),
            )
        except (TypeError, ValueError):
            raise ValueError("proposal_invalid") from None
