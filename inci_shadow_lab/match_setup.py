"""Pure, public-evidence-only contracts for reviewed pre-start match setup."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import shutil
import tempfile

from .canonical import digest, record_id
from .contracts import Binding
from .kalshi_public import (
    KalshiMarket,
    KalshiPublicResponseError,
    KalshiSettlement,
    SettlementState,
    validate_market_evidence,
)
from .live_tennis import EnrollmentMatch, LiveTennisMatch, _restore_enrollment_match
from .prematch import PrematchArtifact, bootstrap_artifact
from .adaptive import AdaptiveArtifact, bootstrap_adaptive_artifact
from .training import TradeValueArtifact, bootstrap_trade_value_artifact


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
_WORKSPACE_VERSION = "approved-workspace-v1"
_PROPOSAL_PATH = "proposal.json"
_BINDING_PATH = "binding.json"
_PREMATCH_PATH = "artifacts/bootstrap-prematch.json"
_ADAPTIVE_PATH = "artifacts/bootstrap-adaptive.json"
_TRADE_PATH = "artifacts/bootstrap-trade.json"
_STATE_PATH = "state"
_MANIFEST_PATH = "run-manifest.json"
_POLL_INTERVAL_SECONDS = 30
_WORKSPACE_MANIFEST_FIELDS = frozenset({
    "record_id", "manifest_digest", "proposal_digest", "binding_digest",
    "prematch_digest", "adaptive_digest", "trade_digest", "state_digest",
    "provider_id_namespace", "match_id", "player_a_id", "player_a_name",
    "player_b_id", "player_b_name", "model_id_namespace", "model_player_a_id",
    "model_player_b_id", "tour", "surface", "event_ticker", "player_a_ticker",
    "player_b_ticker", "scheduled_at", "reviewed_at",
    "reviewed_by", "claim_status", "edge_claim", "mode", "poll_interval_seconds",
    "proposal_path", "binding_path", "prematch_path", "adaptive_path", "trade_path",
    "state_path",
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


def _digest_text(value: object, name: str) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name}_invalid")
    return value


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
    event_ticker: str
    player_a_ticker: str
    player_b_ticker: str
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


def _state_digest(proposal_digest: str, binding_digest: str) -> str:
    return digest(
        "approved_workspace_state_v1",
        {"proposal_digest": proposal_digest, "binding_digest": binding_digest},
    )


@dataclass(frozen=True, slots=True)
class WorkspaceManifest:
    """The immutable, local-only record that enables one approved paper run."""

    record_id: str
    manifest_digest: str
    proposal_digest: str
    binding_digest: str
    prematch_digest: str
    adaptive_digest: str
    trade_digest: str
    state_digest: str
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
    event_ticker: str
    player_a_ticker: str
    player_b_ticker: str
    scheduled_at: datetime
    reviewed_at: datetime
    reviewed_by: str
    claim_status: str
    edge_claim: bool
    mode: str
    poll_interval_seconds: int
    proposal_path: str
    binding_path: str
    prematch_path: str
    adaptive_path: str
    trade_path: str
    state_path: str

    @staticmethod
    def _payload(**values: object) -> dict[str, object]:
        return {"version": _WORKSPACE_VERSION, **values}

    @classmethod
    def create(
        cls,
        *,
        proposal: MatchProposal,
        binding: Binding,
        prematch: PrematchArtifact,
        adaptive: AdaptiveArtifact,
        trade_value: TradeValueArtifact,
    ) -> "WorkspaceManifest":
        if (
            type(proposal) is not MatchProposal
            or type(binding) is not Binding
            or type(prematch) is not PrematchArtifact
            or type(adaptive) is not AdaptiveArtifact
            or type(trade_value) is not TradeValueArtifact
        ):
            raise ValueError("workspace_manifest_input_invalid")
        values = dict(
            proposal_digest=proposal.proposal_digest,
            binding_digest=binding.reviewed_digest,
            prematch_digest=prematch.artifact_digest,
            adaptive_digest=adaptive.artifact_digest,
            trade_digest=trade_value.artifact_digest,
            state_digest=_state_digest(proposal.proposal_digest, binding.reviewed_digest),
            provider_id_namespace=proposal.provider_id_namespace,
            match_id=proposal.match_id,
            player_a_id=proposal.player_a_id,
            player_a_name=proposal.player_a_name,
            player_b_id=proposal.player_b_id,
            player_b_name=proposal.player_b_name,
            model_id_namespace=proposal.model_id_namespace,
            model_player_a_id=proposal.model_player_a_id,
            model_player_b_id=proposal.model_player_b_id,
            tour=proposal.tour,
            surface=proposal.surface,
            event_ticker=proposal.event_ticker,
            player_a_ticker=proposal.player_a_ticker,
            player_b_ticker=proposal.player_b_ticker,
            scheduled_at=proposal.scheduled_at,
            reviewed_at=binding.reviewed_at,
            reviewed_by=binding.reviewed_by,
            claim_status=_CLAIM_STATUS,
            edge_claim=False,
            mode=_MODE,
            poll_interval_seconds=_POLL_INTERVAL_SECONDS,
            proposal_path=_PROPOSAL_PATH,
            binding_path=_BINDING_PATH,
            prematch_path=_PREMATCH_PATH,
            adaptive_path=_ADAPTIVE_PATH,
            trade_path=_TRADE_PATH,
            state_path=_STATE_PATH,
        )
        payload = cls._payload(**values)
        return cls(
            record_id=record_id("approved_workspace_v1", payload),
            manifest_digest=digest("approved_workspace_v1", payload),
            **values,
        )

    def __post_init__(self) -> None:
        for name in (
            "record_id", "provider_id_namespace", "match_id", "player_a_id", "player_a_name",
            "player_b_id", "player_b_name", "model_id_namespace", "model_player_a_id",
            "model_player_b_id", "tour", "surface", "event_ticker", "player_a_ticker",
            "player_b_ticker", "reviewed_by", "claim_status", "mode",
            "proposal_path", "binding_path", "prematch_path", "adaptive_path", "trade_path", "state_path",
        ):
            _text(getattr(self, name), name)
        for name in (
            "manifest_digest", "proposal_digest", "binding_digest", "prematch_digest",
            "adaptive_digest", "trade_digest", "state_digest",
        ):
            _digest_text(getattr(self, name), name)
        scheduled_at = _utc(self.scheduled_at, "workspace_scheduled_at")
        reviewed_at = _utc(self.reviewed_at, "workspace_reviewed_at")
        if (
            self.provider_id_namespace != _PROVIDER_ID_NAMESPACE
            or self.model_id_namespace != _MODEL_ID_NAMESPACE
            or self.tour not in {"ATP", "WTA"}
            or self.surface not in {"HARD", "CLAY", "GRASS"}
            or self.player_a_id == self.player_b_id
            or self.model_player_a_id == self.model_player_b_id
            or self.player_a_ticker == self.player_b_ticker
            or self.claim_status != _CLAIM_STATUS
            or self.edge_claim is not False
            or self.mode != _MODE
            or type(self.poll_interval_seconds) is not int
            or self.poll_interval_seconds != _POLL_INTERVAL_SECONDS
            or reviewed_at >= scheduled_at
            or self.proposal_path != _PROPOSAL_PATH
            or self.binding_path != _BINDING_PATH
            or self.prematch_path != _PREMATCH_PATH
            or self.adaptive_path != _ADAPTIVE_PATH
            or self.trade_path != _TRADE_PATH
            or self.state_path != _STATE_PATH
            or self.state_digest != _state_digest(self.proposal_digest, self.binding_digest)
        ):
            raise ValueError("workspace_manifest_invalid")
        object.__setattr__(self, "scheduled_at", scheduled_at)
        object.__setattr__(self, "reviewed_at", reviewed_at)
        values = dict(
            proposal_digest=self.proposal_digest,
            binding_digest=self.binding_digest,
            prematch_digest=self.prematch_digest,
            adaptive_digest=self.adaptive_digest,
            trade_digest=self.trade_digest,
            state_digest=self.state_digest,
            provider_id_namespace=self.provider_id_namespace,
            match_id=self.match_id,
            player_a_id=self.player_a_id,
            player_a_name=self.player_a_name,
            player_b_id=self.player_b_id,
            player_b_name=self.player_b_name,
            model_id_namespace=self.model_id_namespace,
            model_player_a_id=self.model_player_a_id,
            model_player_b_id=self.model_player_b_id,
            tour=self.tour,
            surface=self.surface,
            event_ticker=self.event_ticker,
            player_a_ticker=self.player_a_ticker,
            player_b_ticker=self.player_b_ticker,
            scheduled_at=scheduled_at,
            reviewed_at=reviewed_at,
            reviewed_by=self.reviewed_by,
            claim_status=self.claim_status,
            edge_claim=self.edge_claim,
            mode=self.mode,
            poll_interval_seconds=self.poll_interval_seconds,
            proposal_path=self.proposal_path,
            binding_path=self.binding_path,
            prematch_path=self.prematch_path,
            adaptive_path=self.adaptive_path,
            trade_path=self.trade_path,
            state_path=self.state_path,
        )
        payload = self._payload(**values)
        if (
            self.record_id != record_id("approved_workspace_v1", payload)
            or self.manifest_digest != digest("approved_workspace_v1", payload)
        ):
            raise ValueError("workspace_manifest_digest_invalid")

    @classmethod
    def from_dict(cls, value: object) -> "WorkspaceManifest":
        row = _mapping(value, _WORKSPACE_MANIFEST_FIELDS, "workspace_manifest")
        try:
            return cls(
                record_id=row["record_id"], manifest_digest=row["manifest_digest"],
                proposal_digest=row["proposal_digest"], binding_digest=row["binding_digest"],
                prematch_digest=row["prematch_digest"], adaptive_digest=row["adaptive_digest"],
                trade_digest=row["trade_digest"], state_digest=row["state_digest"],
                provider_id_namespace=row["provider_id_namespace"], match_id=row["match_id"],
                player_a_id=row["player_a_id"], player_a_name=row["player_a_name"],
                player_b_id=row["player_b_id"], player_b_name=row["player_b_name"],
                model_id_namespace=row["model_id_namespace"], model_player_a_id=row["model_player_a_id"],
                model_player_b_id=row["model_player_b_id"], tour=row["tour"], surface=row["surface"],
                event_ticker=row["event_ticker"], player_a_ticker=row["player_a_ticker"],
                player_b_ticker=row["player_b_ticker"],
                scheduled_at=_datetime(row["scheduled_at"], "workspace_scheduled_at"),
                reviewed_at=_datetime(row["reviewed_at"], "workspace_reviewed_at"),
                reviewed_by=row["reviewed_by"], claim_status=row["claim_status"], edge_claim=row["edge_claim"],
                mode=row["mode"], poll_interval_seconds=row["poll_interval_seconds"],
                proposal_path=row["proposal_path"], binding_path=row["binding_path"],
                prematch_path=row["prematch_path"], adaptive_path=row["adaptive_path"],
                trade_path=row["trade_path"], state_path=row["state_path"],
            )
        except (TypeError, ValueError):
            raise ValueError("workspace_manifest_invalid") from None


@dataclass(frozen=True, slots=True)
class ApprovedWorkspace:
    """Fully revalidated local inputs for the existing paper runtime."""

    root: Path
    manifest: WorkspaceManifest
    proposal: MatchProposal
    binding: Binding
    prematch: PrematchArtifact
    adaptive: AdaptiveArtifact
    trade_value: TradeValueArtifact
    state_root: Path


def _workspace_root(workspace: Path | str) -> Path:
    root = Path(workspace)
    if not root.exists() or not root.is_dir() or root.is_symlink():
        raise ValueError("workspace_root_invalid")
    return root


def _confined_path(root: Path, relative: str, name: str) -> Path:
    if type(relative) is not str or not relative or relative.startswith("/") or "\\" in relative:
        raise ValueError(f"{name}_path_invalid")
    candidate = root.joinpath(*relative.split("/"))
    try:
        candidate.relative_to(root)
        resolved_root = root.resolve(strict=True)
        current = root
        for part in Path(relative).parts:
            if part in {"", ".", ".."}:
                raise ValueError(f"{name}_path_invalid")
            current = current / part
            if current.exists() and current.is_symlink():
                raise ValueError(f"{name}_path_invalid")
        candidate.resolve(strict=True).relative_to(resolved_root)
    except (OSError, ValueError):
        raise ValueError(f"{name}_path_invalid") from None
    return candidate


def _workspace_entries(root: Path, *, approved: bool) -> None:
    expected = {"proposal.json"}
    if approved:
        expected.update({"binding.json", "artifacts", "run-manifest.json", "state"})
    try:
        entries = {entry.name: entry for entry in root.iterdir()}
    except OSError as error:
        raise ValueError("workspace_unavailable") from error
    if set(entries) != expected or any(entry.is_symlink() for entry in entries.values()):
        raise ValueError("workspace_layout_invalid")
    required_files = {"proposal.json"}
    if approved:
        required_files.update({"binding.json", "run-manifest.json"})
    if any(not entries[name].is_file() for name in required_files):
        raise ValueError("workspace_layout_invalid")
    if approved:
        artifacts = entries["artifacts"]
        if not artifacts.is_dir() or artifacts.is_symlink():
            raise ValueError("workspace_layout_invalid")
        try:
            artifact_entries = {entry.name: entry for entry in artifacts.iterdir()}
        except OSError as error:
            raise ValueError("workspace_layout_invalid") from error
        if (
            set(artifact_entries) != {
                "bootstrap-prematch.json", "bootstrap-adaptive.json", "bootstrap-trade.json",
            }
            or any(entry.is_symlink() or not entry.is_file() for entry in artifact_entries.values())
        ):
            raise ValueError("workspace_layout_invalid")


def _validate_state_root(state_root: Path) -> None:
    if state_root.is_symlink() or not state_root.is_dir():
        raise ValueError("workspace_state_invalid")
    try:
        entries = {entry.name: entry for entry in state_root.iterdir()}
    except OSError as error:
        raise ValueError("workspace_state_invalid") from error
    if set(entries) != {"raw", "derived"}:
        raise ValueError("workspace_state_invalid")
    for category in entries.values():
        if category.is_symlink() or not category.is_dir():
            raise ValueError("workspace_state_invalid")
        try:
            children = tuple(category.iterdir())
        except OSError as error:
            raise ValueError("workspace_state_invalid") from error
        if any(
            child.is_symlink() or not child.is_file() or child.suffix != ".jsonl"
            for child in children
        ):
            raise ValueError("workspace_state_invalid")
    from .store import JsonlStore

    with JsonlStore(state_root):
        pass


def _validate_approved_workspace(
    manifest: WorkspaceManifest,
    proposal: MatchProposal,
    binding: Binding,
    prematch: PrematchArtifact,
    adaptive: AdaptiveArtifact,
    trade_value: TradeValueArtifact,
) -> None:
    if (
        manifest.proposal_digest != proposal.proposal_digest
        or manifest.binding_digest != binding.reviewed_digest
        or manifest.prematch_digest != prematch.artifact_digest
        or manifest.adaptive_digest != adaptive.artifact_digest
        or manifest.trade_digest != trade_value.artifact_digest
        or manifest.state_digest != _state_digest(proposal.proposal_digest, binding.reviewed_digest)
        or manifest.reviewed_at != binding.reviewed_at
        or manifest.reviewed_by != binding.reviewed_by
    ):
        raise ValueError("workspace_digest_mismatch")
    for name in (
        "provider_id_namespace", "match_id", "player_a_id", "player_a_name",
        "player_b_id", "player_b_name", "model_id_namespace", "model_player_a_id",
        "model_player_b_id", "tour", "surface", "event_ticker", "player_a_ticker",
        "player_b_ticker", "scheduled_at",
    ):
        if getattr(manifest, name) != getattr(proposal, name) or getattr(binding, name) != getattr(proposal, name):
            raise ValueError("workspace_identity_mismatch")
    if binding.reviewed_at >= proposal.scheduled_at:
        raise ValueError("workspace_not_prestart")
    if (
        prematch.training_kind != "bootstrap"
        or adaptive.training_kind != "bootstrap"
        or trade_value.training_kind != "bootstrap"
        or prematch.claim_status != _CLAIM_STATUS
        or adaptive.claim_status != _CLAIM_STATUS
        or trade_value.claim_status != _CLAIM_STATUS
        or prematch.edge_claim is not False
        or adaptive.edge_claim is not False
        or trade_value.edge_claim is not False
        or prematch.cutoff != binding.reviewed_at
        or adaptive.cutoff != binding.reviewed_at
        or trade_value.cutoff != binding.reviewed_at
        or prematch.id_namespace != proposal.model_id_namespace
        or tuple((rating.tour, rating.player_id) for rating in prematch.ratings)
        != tuple(sorted(((proposal.tour, proposal.model_player_a_id), (proposal.tour, proposal.model_player_b_id))))
        or prematch.supported_tour_surfaces != ((proposal.tour, proposal.surface),)
        or tuple(model.tour for model in prematch.tour_models) != (proposal.tour,)
    ):
        raise ValueError("workspace_artifact_scope_invalid")


def load_approved_workspace(workspace: Path | str) -> ApprovedWorkspace:
    """Load a fully canonical approved workspace without provider or market I/O."""
    from .operator_io import (
        load_adaptive_artifact,
        load_binding,
        load_match_proposal,
        load_prematch_artifact,
        load_trade_value_artifact,
        load_workspace_manifest,
    )

    root = _workspace_root(workspace)
    _workspace_entries(root, approved=True)
    manifest_path = _confined_path(root, _MANIFEST_PATH, "manifest")
    manifest = load_workspace_manifest(manifest_path)
    proposal = load_match_proposal(_confined_path(root, manifest.proposal_path, "proposal"))
    binding = load_binding(_confined_path(root, manifest.binding_path, "binding"))
    prematch = load_prematch_artifact(_confined_path(root, manifest.prematch_path, "prematch"))
    adaptive = load_adaptive_artifact(_confined_path(root, manifest.adaptive_path, "adaptive"))
    trade_value = load_trade_value_artifact(_confined_path(root, manifest.trade_path, "trade"))
    state_root = _confined_path(root, manifest.state_path, "state")
    _validate_approved_workspace(manifest, proposal, binding, prematch, adaptive, trade_value)
    _validate_state_root(state_root)
    return ApprovedWorkspace(
        root=root, manifest=manifest, proposal=proposal, binding=binding,
        prematch=prematch, adaptive=adaptive, trade_value=trade_value, state_root=state_root,
    )


def _approval_artifacts(
    proposal: MatchProposal,
    reviewed_by: str,
    reviewed_at: datetime,
) -> tuple[Binding, PrematchArtifact, AdaptiveArtifact, TradeValueArtifact, WorkspaceManifest]:
    binding = Binding.create(
        provider_id_namespace=proposal.provider_id_namespace,
        match_id=proposal.match_id,
        player_a_id=proposal.player_a_id,
        player_a_name=proposal.player_a_name,
        player_b_id=proposal.player_b_id,
        player_b_name=proposal.player_b_name,
        model_id_namespace=proposal.model_id_namespace,
        model_player_a_id=proposal.model_player_a_id,
        model_player_b_id=proposal.model_player_b_id,
        tour=proposal.tour,
        surface=proposal.surface,
        scheduled_at=proposal.scheduled_at,
        event_ticker=proposal.event_ticker,
        player_a_ticker=proposal.player_a_ticker,
        player_b_ticker=proposal.player_b_ticker,
        reviewed_at=reviewed_at,
        reviewed_by=reviewed_by,
    )
    prematch = bootstrap_artifact(
        cutoff=reviewed_at,
        supported_players=(
            (proposal.tour, proposal.model_player_a_id),
            (proposal.tour, proposal.model_player_b_id),
        ),
        supported_surfaces=(proposal.surface,),
    )
    adaptive = bootstrap_adaptive_artifact(cutoff=reviewed_at)
    trade_value = bootstrap_trade_value_artifact(cutoff=reviewed_at)
    return binding, prematch, adaptive, trade_value, WorkspaceManifest.create(
        proposal=proposal,
        binding=binding,
        prematch=prematch,
        adaptive=adaptive,
        trade_value=trade_value,
    )


def _remove_approval_stage(path: Path) -> None:
    try:
        if path.exists():
            shutil.rmtree(path)
    except OSError:
        pass


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def approve_proposal(
    workspace: Path | str,
    proposal_digest: str,
    reviewed_by: str,
    reviewed_at: datetime,
) -> WorkspaceManifest:
    """Atomically publish one digest-bound, neutral paper-only workspace."""
    from .operator_io import load_match_proposal, write_operator_json
    from .store import JsonlStore

    root = _workspace_root(workspace)
    _workspace_entries(root, approved=False) if not (root / _MANIFEST_PATH).exists() else None
    proposal_path = _confined_path(root, _PROPOSAL_PATH, "proposal")
    proposal = load_match_proposal(proposal_path)
    _digest_text(proposal_digest, "proposal_digest")
    if proposal_digest != proposal.proposal_digest:
        raise ValueError("proposal_digest_mismatch")
    _text(reviewed_by, "reviewed_by")
    reviewed_time = _utc(reviewed_at, "reviewed_at")
    if reviewed_time >= proposal.scheduled_at:
        raise ValueError("approval_not_prestart")
    binding, prematch, adaptive, trade_value, manifest = _approval_artifacts(
        proposal, reviewed_by, reviewed_time,
    )
    manifest_path = root / _MANIFEST_PATH
    if manifest_path.exists():
        existing = load_approved_workspace(root)
        if existing.manifest != manifest:
            raise ValueError("approved_workspace_conflict")
        return existing.manifest
    _workspace_entries(root, approved=False)
    proposal_bytes = proposal_path.read_bytes()
    stage = Path(tempfile.mkdtemp(prefix=f".{root.name}.approval-", dir=root.parent))
    backup: Path | None = None
    published = False
    try:
        write_operator_json(stage / _PROPOSAL_PATH, proposal)
        write_operator_json(stage / _BINDING_PATH, binding)
        write_operator_json(stage / _PREMATCH_PATH, prematch)
        write_operator_json(stage / _ADAPTIVE_PATH, adaptive)
        write_operator_json(stage / _TRADE_PATH, trade_value)
        with JsonlStore(stage / _STATE_PATH):
            pass
        write_operator_json(stage / _MANIFEST_PATH, manifest)
        load_approved_workspace(stage)
        if proposal_path.read_bytes() != proposal_bytes:
            raise ValueError("proposal_changed_during_approval")
        backup = Path(tempfile.mkdtemp(prefix=f".{root.name}.rollback-", dir=root.parent))
        backup.rmdir()
        os.replace(root, backup)
        try:
            os.replace(stage, root)
        except BaseException:
            os.replace(backup, root)
            raise
        published = True
        _fsync_directory(root.parent)
        _remove_approval_stage(backup)
        return manifest
    finally:
        if not published:
            _remove_approval_stage(stage)
        if backup is not None and backup.exists() and root.exists():
            _remove_approval_stage(backup)
