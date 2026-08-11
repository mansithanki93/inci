"""Pure, public-evidence-only contracts for reviewed pre-start match setup."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import os
from pathlib import Path
import shutil
import stat
import tempfile

from .canonical import digest, record_id, to_primitive
from .contracts import Binding, BookLevel, MarketBook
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
from .training import TrainingResult, TradeValueArtifact, bootstrap_trade_value_artifact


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
_WORKSPACE_VERSION = "approved-workspace-v2"
_PROPOSAL_PATH = "proposal.json"
_BINDING_PATH = "binding.json"
_PREMATCH_PATH = "artifacts/prematch.json"
_ADAPTIVE_PATH = "artifacts/adaptive.json"
_TRADE_PATH = "artifacts/trade.json"
_TRAINING_RESULT_PATH = "artifacts/training-result.json"
_STATE_PATH = "state"
_MANIFEST_PATH = "run-manifest.json"
_APPROVALS_PATH = "approvals"
_CURRENT_APPROVAL_PATH = "current-approval.json"
_STATE_IDENTITY_PATH = "identity.json"
_POINTER_STAGE_PATH = ".stage-pointer"
_POLL_INTERVAL_SECONDS = 30
_WORKSPACE_MANIFEST_FIELDS = frozenset({
    "record_id", "manifest_digest", "proposal_digest", "binding_digest",
    "prematch_digest", "adaptive_digest", "trade_digest",
    "training_result_digest", "state_digest",
    "provider_id_namespace", "match_id", "player_a_id", "player_a_name",
    "player_b_id", "player_b_name", "model_id_namespace", "model_player_a_id",
    "model_player_b_id", "tour", "surface", "event_ticker", "player_a_ticker",
    "player_b_ticker", "scheduled_at", "reviewed_at",
    "reviewed_by", "claim_status", "edge_claim", "mode", "poll_interval_seconds",
    "proposal_path", "binding_path", "prematch_path", "adaptive_path", "trade_path",
    "training_result_path", "state_path",
})
_APPROVAL_POINTER_FIELDS = frozenset({
    "record_id", "pointer_digest", "generation", "manifest_digest",
    "proposal_digest", "state_digest",
})
_STATE_IDENTITY_FIELDS = frozenset({
    "record_id", "identity_digest", "manifest_digest", "proposal_digest",
    "binding_digest", "prematch_digest", "adaptive_digest", "trade_digest",
    "training_result_digest", "state_digest",
})
_RUNTIME_JOURNAL_STREAMS = frozenset({
    "raw_score_observations", "raw_score_gaps", "raw_market_books",
    "raw_kalshi_markets", "raw_terminal_evidence", "raw_terminal_payloads",
    "derived_transitions", "derived_actions", "derived_fills",
    "derived_horizon_labels", "derived_settlement_labels", "derived_artifacts",
    "derived_adaptive_predictions", "derived_bindings", "derived_runtime_configs",
    "derived_broker_runs", "derived_terminals", "derived_reconciliation_intents",
    "derived_reconciliation_completions", "derived_match_manifests",
    "derived_decision_contexts", "derived_decision_intents",
    "derived_decision_completions", "derived_execution_intents",
    "derived_execution_completions", "derived_trade_predictors",
    "derived_trade_predictions",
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


def _state_digest(
    proposal_digest: str,
    binding_digest: str,
    prematch_digest: str,
    adaptive_digest: str,
    trade_digest: str,
    training_result_digest: str | None,
) -> str:
    return digest(
        "approved_workspace_state_v3",
        {
            "proposal_digest": proposal_digest,
            "binding_digest": binding_digest,
            "prematch_digest": prematch_digest,
            "adaptive_digest": adaptive_digest,
            "trade_digest": trade_digest,
            "training_result_digest": training_result_digest,
        },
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
    training_result_digest: str | None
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
    training_result_path: str | None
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
        training_result: TrainingResult | None = None,
    ) -> "WorkspaceManifest":
        if (
            type(proposal) is not MatchProposal
            or type(binding) is not Binding
            or type(prematch) is not PrematchArtifact
            or type(adaptive) is not AdaptiveArtifact
            or type(trade_value) is not TradeValueArtifact
            or (
                training_result is not None
                and type(training_result) is not TrainingResult
            )
        ):
            raise ValueError("workspace_manifest_input_invalid")
        training_result_digest = (
            None
            if training_result is None
            else training_result.artifacts.artifact_digest
        )
        values = dict(
            proposal_digest=proposal.proposal_digest,
            binding_digest=binding.reviewed_digest,
            prematch_digest=prematch.artifact_digest,
            adaptive_digest=adaptive.artifact_digest,
            trade_digest=trade_value.artifact_digest,
            training_result_digest=training_result_digest,
            state_digest=_state_digest(
                proposal.proposal_digest, binding.reviewed_digest, prematch.artifact_digest,
                adaptive.artifact_digest, trade_value.artifact_digest,
                training_result_digest,
            ),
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
            training_result_path=(
                None if training_result is None else _TRAINING_RESULT_PATH
            ),
            state_path=_STATE_PATH,
        )
        payload = cls._payload(**values)
        return cls(
            record_id=record_id("approved_workspace_v2", payload),
            manifest_digest=digest("approved_workspace_v2", payload),
            **values,
        )

    def __post_init__(self) -> None:
        for name in (
            "record_id", "provider_id_namespace", "match_id", "player_a_id", "player_a_name",
            "player_b_id", "player_b_name", "model_id_namespace", "model_player_a_id",
            "model_player_b_id", "tour", "surface", "event_ticker", "player_a_ticker",
            "player_b_ticker", "reviewed_by", "claim_status", "mode", "proposal_path",
            "binding_path", "prematch_path", "adaptive_path", "trade_path", "state_path",
        ):
            _text(getattr(self, name), name)
        for name in (
            "manifest_digest", "proposal_digest", "binding_digest", "prematch_digest",
            "adaptive_digest", "trade_digest", "state_digest",
        ):
            _digest_text(getattr(self, name), name)
        if self.training_result_digest is not None:
            _digest_text(self.training_result_digest, "training_result_digest")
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
            or (
                (self.training_result_digest is None)
                != (self.training_result_path is None)
            )
            or (
                self.training_result_path is not None
                and self.training_result_path != _TRAINING_RESULT_PATH
            )
            or self.state_path != _STATE_PATH
            or self.state_digest != _state_digest(
                self.proposal_digest, self.binding_digest, self.prematch_digest,
                self.adaptive_digest, self.trade_digest,
                self.training_result_digest,
            )
        ):
            raise ValueError("workspace_manifest_invalid")
        object.__setattr__(self, "scheduled_at", scheduled_at)
        object.__setattr__(self, "reviewed_at", reviewed_at)
        values = {
            name: getattr(self, name)
            for name in _WORKSPACE_MANIFEST_FIELDS
            if name not in {"record_id", "manifest_digest"}
        }
        payload = self._payload(**values)
        if (
            self.record_id != record_id("approved_workspace_v2", payload)
            or self.manifest_digest != digest("approved_workspace_v2", payload)
        ):
            raise ValueError("workspace_manifest_digest_invalid")

    @classmethod
    def from_dict(cls, value: object) -> "WorkspaceManifest":
        row = _mapping(value, _WORKSPACE_MANIFEST_FIELDS, "workspace_manifest")
        try:
            values = dict(row)
            values["scheduled_at"] = _datetime(values["scheduled_at"], "workspace_scheduled_at")
            values["reviewed_at"] = _datetime(values["reviewed_at"], "workspace_reviewed_at")
            return cls(**values)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ValueError("workspace_manifest_invalid") from None


@dataclass(frozen=True, slots=True)
class ApprovalPointer:
    """The sole atomic commit marker selecting an immutable approval generation."""

    record_id: str
    pointer_digest: str
    generation: str
    manifest_digest: str
    proposal_digest: str
    state_digest: str

    @classmethod
    def create(cls, manifest: WorkspaceManifest) -> "ApprovalPointer":
        if type(manifest) is not WorkspaceManifest:
            raise ValueError("approval_pointer_manifest_invalid")
        values = {
            "generation": manifest.manifest_digest,
            "manifest_digest": manifest.manifest_digest,
            "proposal_digest": manifest.proposal_digest,
            "state_digest": manifest.state_digest,
        }
        payload = {"version": "approval-pointer-v1", **values}
        return cls(
            record_id=record_id("approval_pointer_v1", payload),
            pointer_digest=digest("approval_pointer_v1", payload),
            **values,
        )

    def __post_init__(self) -> None:
        _text(self.record_id, "pointer_record_id")
        for name in ("pointer_digest", "generation", "manifest_digest", "proposal_digest", "state_digest"):
            _digest_text(getattr(self, name), name)
        if self.generation != self.manifest_digest:
            raise ValueError("approval_pointer_generation_invalid")
        values = {
            "generation": self.generation,
            "manifest_digest": self.manifest_digest,
            "proposal_digest": self.proposal_digest,
            "state_digest": self.state_digest,
        }
        payload = {"version": "approval-pointer-v1", **values}
        if (
            self.record_id != record_id("approval_pointer_v1", payload)
            or self.pointer_digest != digest("approval_pointer_v1", payload)
        ):
            raise ValueError("approval_pointer_digest_invalid")

    @classmethod
    def from_dict(cls, value: object) -> "ApprovalPointer":
        row = _mapping(value, _APPROVAL_POINTER_FIELDS, "approval_pointer")
        try:
            return cls(**row)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ValueError("approval_pointer_invalid") from None


@dataclass(frozen=True, slots=True)
class StateIdentity:
    """Immutable state-store identity; raw and derived JSONL evidence may append around it."""

    record_id: str
    identity_digest: str
    manifest_digest: str
    proposal_digest: str
    binding_digest: str
    prematch_digest: str
    adaptive_digest: str
    trade_digest: str
    training_result_digest: str | None
    state_digest: str

    @classmethod
    def create(cls, manifest: WorkspaceManifest) -> "StateIdentity":
        if type(manifest) is not WorkspaceManifest:
            raise ValueError("state_identity_manifest_invalid")
        values = {
            "manifest_digest": manifest.manifest_digest,
            "proposal_digest": manifest.proposal_digest,
            "binding_digest": manifest.binding_digest,
            "prematch_digest": manifest.prematch_digest,
            "adaptive_digest": manifest.adaptive_digest,
            "trade_digest": manifest.trade_digest,
            "training_result_digest": manifest.training_result_digest,
            "state_digest": manifest.state_digest,
        }
        payload = {"version": "workspace-state-identity-v2", **values}
        return cls(
            record_id=record_id("workspace_state_identity_v2", payload),
            identity_digest=digest("workspace_state_identity_v2", payload),
            **values,
        )

    def __post_init__(self) -> None:
        _text(self.record_id, "state_identity_record_id")
        for name in _STATE_IDENTITY_FIELDS - {"record_id", "training_result_digest"}:
            _digest_text(getattr(self, name), name)
        if self.training_result_digest is not None:
            _digest_text(self.training_result_digest, "training_result_digest")
        if self.state_digest != _state_digest(
            self.proposal_digest, self.binding_digest, self.prematch_digest,
            self.adaptive_digest, self.trade_digest,
            self.training_result_digest,
        ):
            raise ValueError("state_identity_scope_invalid")
        values = {
            name: getattr(self, name)
            for name in _STATE_IDENTITY_FIELDS
            if name not in {"record_id", "identity_digest"}
        }
        payload = {"version": "workspace-state-identity-v2", **values}
        if (
            self.record_id != record_id("workspace_state_identity_v2", payload)
            or self.identity_digest != digest("workspace_state_identity_v2", payload)
        ):
            raise ValueError("state_identity_digest_invalid")

    @classmethod
    def from_dict(cls, value: object) -> "StateIdentity":
        row = _mapping(value, _STATE_IDENTITY_FIELDS, "state_identity")
        try:
            return cls(**row)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ValueError("state_identity_invalid") from None


@dataclass(frozen=True, slots=True)
class ApprovedWorkspace:
    """Fully revalidated local inputs for the existing paper runtime."""

    root: Path
    generation_root: Path
    manifest: WorkspaceManifest
    proposal: MatchProposal
    binding: Binding
    prematch: PrematchArtifact
    adaptive: AdaptiveArtifact
    trade_value: TradeValueArtifact
    training_result: TrainingResult | None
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


def _approval_directory(root: Path) -> Path:
    return _confined_path(root, _APPROVALS_PATH, "approvals")


def _generation_root(root: Path, generation: str) -> Path:
    _digest_text(generation, "approval_generation")
    return _confined_path(_approval_directory(root), generation, "approval_generation")


def _validate_generation_entries(generation_root: Path) -> None:
    expected = {"binding.json", "artifacts", "run-manifest.json", "state"}
    try:
        entries = {entry.name: entry for entry in generation_root.iterdir()}
    except OSError as error:
        raise ValueError("approval_generation_unavailable") from error
    if set(entries) != expected or any(entry.is_symlink() for entry in entries.values()):
        raise ValueError("approval_generation_layout_invalid")
    if any(not entries[name].is_file() for name in {"binding.json", "run-manifest.json"}):
        raise ValueError("approval_generation_layout_invalid")
    artifacts = entries["artifacts"]
    if artifacts.is_symlink() or not artifacts.is_dir():
        raise ValueError("approval_generation_layout_invalid")
    artifact_names = {entry.name: entry for entry in artifacts.iterdir()}
    artifact_sets = (
        {"prematch.json", "adaptive.json", "trade.json"},
        {
            "prematch.json", "adaptive.json", "trade.json",
            "training-result.json",
        },
    )
    if (
        set(artifact_names) not in artifact_sets
        or any(entry.is_symlink() or not entry.is_file() for entry in artifact_names.values())
    ):
        raise ValueError("approval_generation_layout_invalid")


def _workspace_entries(root: Path, *, approved: bool) -> None:
    try:
        entries = {entry.name: entry for entry in root.iterdir()}
    except OSError as error:
        raise ValueError("workspace_unavailable") from error
    expected = {"proposal.json"}
    if _APPROVALS_PATH in entries:
        expected.add(_APPROVALS_PATH)
    if approved:
        expected.add(_CURRENT_APPROVAL_PATH)
    if set(entries) != expected or any(entry.is_symlink() for entry in entries.values()):
        raise ValueError("workspace_layout_invalid")
    if not entries["proposal.json"].is_file():
        raise ValueError("workspace_layout_invalid")
    if approved and not entries[_CURRENT_APPROVAL_PATH].is_file():
        raise ValueError("workspace_layout_invalid")
    if _APPROVALS_PATH not in entries:
        if approved:
            raise ValueError("workspace_layout_invalid")
        return
    approvals = entries[_APPROVALS_PATH]
    if approvals.is_symlink() or not approvals.is_dir():
        raise ValueError("workspace_layout_invalid")
    for entry in approvals.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError("workspace_layout_invalid")
        if entry.name.startswith(".stage-"):
            continue
        _digest_text(entry.name, "approval_generation")


def _validate_runtime_journal(
    state_root: Path,
    binding: Binding,
    prematch: PrematchArtifact,
    adaptive: AdaptiveArtifact,
    trade_value: TradeValueArtifact,
    *,
    read_only: bool = False,
) -> None:
    from .replay import ReplayVerifier
    from .store import JsonlStore

    try:
        ReplayVerifier(state_root, read_only=read_only).verify()
    except ValueError as error:
        raise ValueError("workspace_runtime_journal_invalid") from error
    expected_binding = to_primitive(binding)
    expected_pins = (
        ("adaptive", adaptive.artifact_digest),
        ("prematch", prematch.artifact_digest),
        ("trade_value", trade_value.artifact_digest),
    )
    expected_artifacts = {
        "adaptive": adaptive,
        "prematch": prematch,
        "trade_value": trade_value,
    }
    with JsonlStore(state_root, read_only=read_only) as store:
        bindings = tuple(store.records("derived_bindings"))
        artifacts = tuple(store.records("derived_artifacts"))
        manifests = tuple(store.records("derived_match_manifests"))
        books = tuple(store.records("raw_market_books"))
        markets = tuple(store.records("raw_kalshi_markets"))
    if len(bindings) != 1 or bindings[0] != expected_binding:
        raise ValueError("workspace_runtime_binding_mismatch")
    observed_artifacts: dict[str, dict[str, object]] = {}
    for row in artifacts:
        kind = row.get("kind")
        if type(kind) is not str or kind in observed_artifacts:
            raise ValueError("workspace_runtime_artifact_mismatch")
        observed_artifacts[kind] = row
    if set(observed_artifacts) != set(expected_artifacts):
        raise ValueError("workspace_runtime_artifact_mismatch")
    for kind, expected in expected_artifacts.items():
        row = observed_artifacts[kind]
        if (
            row.get("artifact_digest") != expected.artifact_digest
            or row.get("artifact") != to_primitive(expected)
        ):
            raise ValueError("workspace_runtime_artifact_mismatch")
    if len(manifests) != 1:
        raise ValueError("workspace_runtime_manifest_mismatch")
    runtime_manifest = manifests[0]
    stored_pins = runtime_manifest.get("artifact_digests")
    if (
        runtime_manifest.get("match_id") != binding.match_id
        or runtime_manifest.get("binding_digest") != digest("binding_record", binding)
        or type(stored_pins) is not list
        or any(type(pair) is not list or len(pair) != 2 for pair in stored_pins)
        or tuple((pair[0], pair[1]) for pair in stored_pins) != expected_pins
    ):
        raise ValueError("workspace_runtime_manifest_mismatch")
    allowed_tickers = frozenset((binding.player_a_ticker, binding.player_b_ticker))
    for row in books:
        if type(row) is not dict or set(row) != {
            "record_id", "market_ticker", "captured_at", "bids", "asks", "raw_digest",
        }:
            raise ValueError("workspace_runtime_market_book_invalid")
        try:
            def levels(value: object, name: str) -> tuple[BookLevel, ...]:
                if type(value) is not list:
                    raise ValueError("workspace_runtime_market_book_invalid")
                output: list[BookLevel] = []
                for item in value:
                    level = _mapping(item, frozenset({"price", "quantity"}), name)
                    output.append(BookLevel(
                        _decimal(level["price"], f"{name}_price"),
                        _decimal(level["quantity"], f"{name}_quantity"),
                    ))
                return tuple(output)

            book = MarketBook(
                record_id=_text(row["record_id"], "runtime_book_record_id"),
                market_ticker=_text(row["market_ticker"], "runtime_book_ticker"),
                captured_at=_datetime(row["captured_at"], "runtime_book_captured_at"),
                bids=levels(row["bids"], "runtime_book_bids"),
                asks=levels(row["asks"], "runtime_book_asks"),
                raw_digest=_digest_text(row["raw_digest"], "runtime_book_raw_digest"),
            )
        except ValueError:
            raise ValueError("workspace_runtime_market_book_invalid") from None
        if to_primitive(book) != row or book.market_ticker not in allowed_tickers:
            raise ValueError("workspace_runtime_market_book_mismatch")
    for row in markets:
        try:
            market = _market_from_dict(row)
            validate_market_evidence(market)
        except (KalshiPublicResponseError, ValueError):
            raise ValueError("workspace_runtime_market_evidence_invalid") from None
        if (
            to_primitive(market) != row
            or market.market_ticker not in allowed_tickers
            or market.event_ticker != binding.event_ticker
        ):
            raise ValueError("workspace_runtime_market_evidence_mismatch")


def _validate_state_root(
    state_root: Path,
    manifest: WorkspaceManifest,
    binding: Binding,
    prematch: PrematchArtifact,
    adaptive: AdaptiveArtifact,
    trade_value: TradeValueArtifact,
    *,
    read_only: bool = False,
) -> None:
    from .operator_io import load_state_identity
    from .store import JsonlStore

    if state_root.is_symlink() or not state_root.is_dir():
        raise ValueError("workspace_state_invalid")
    try:
        entries = {entry.name: entry for entry in state_root.iterdir()}
    except OSError as error:
        raise ValueError("workspace_state_invalid") from error
    if set(entries) != {"raw", "derived", _STATE_IDENTITY_PATH}:
        raise ValueError("workspace_state_invalid")
    if entries[_STATE_IDENTITY_PATH].is_symlink() or not entries[_STATE_IDENTITY_PATH].is_file():
        raise ValueError("workspace_state_invalid")
    if load_state_identity(entries[_STATE_IDENTITY_PATH]) != StateIdentity.create(manifest):
        raise ValueError("workspace_state_identity_mismatch")
    for name in ("raw", "derived"):
        category = entries[name]
        if category.is_symlink() or not category.is_dir():
            raise ValueError("workspace_state_invalid")
        children = tuple(category.iterdir())
        if any(
            child.is_symlink() or not child.is_file() or child.suffix != ".jsonl"
            for child in children
        ):
            raise ValueError("workspace_state_invalid")
        if any(child.stem not in _RUNTIME_JOURNAL_STREAMS for child in children):
            raise ValueError("workspace_state_stream_invalid")
    with JsonlStore(state_root, read_only=read_only):
        pass
    if any(
        child.stat().st_size > 0
        for name in ("raw", "derived")
        for child in entries[name].iterdir()
    ):
        _validate_runtime_journal(
            state_root,
            binding,
            prematch,
            adaptive,
            trade_value,
            read_only=read_only,
        )


def _validate_reviewed_artifacts(
    proposal: MatchProposal,
    reviewed_at: datetime,
    prematch: PrematchArtifact,
    adaptive: AdaptiveArtifact,
    trade_value: TradeValueArtifact,
) -> str:
    """Validate one deployable bootstrap or trained bundle and return its kind."""
    if (
        prematch.claim_status != _CLAIM_STATUS
        or adaptive.claim_status != _CLAIM_STATUS
        or trade_value.claim_status != _CLAIM_STATUS
        or prematch.edge_claim is not False
        or adaptive.edge_claim is not False
        or trade_value.edge_claim is not False
    ):
        raise ValueError("workspace_artifact_scope_invalid")
    training_kinds = (
        prematch.training_kind,
        adaptive.training_kind,
        trade_value.training_kind,
    )
    expected_rating_keys = {
        (proposal.tour, proposal.model_player_a_id),
        (proposal.tour, proposal.model_player_b_id),
    }
    ratings = {
        (rating.tour, rating.player_id): rating
        for rating in prematch.ratings
    }
    if training_kinds == ("bootstrap", "bootstrap", "bootstrap"):
        invalid = (
            prematch.cutoff != reviewed_at
            or adaptive.cutoff != reviewed_at
            or trade_value.cutoff != reviewed_at
            or set(ratings) != expected_rating_keys
            or prematch.supported_tour_surfaces != ((proposal.tour, proposal.surface),)
            or tuple(model.tour for model in prematch.tour_models) != (proposal.tour,)
        )
    elif training_kinds == ("trained", "trained", "trained"):
        invalid = (
            prematch.cutoff > reviewed_at
            or adaptive.cutoff > reviewed_at
            or trade_value.cutoff > reviewed_at
            or adaptive.cutoff != trade_value.cutoff
            or trade_value.source_digest not in adaptive.source_digests
            or proposal.match_id in prematch.training_match_ids
            or (proposal.tour, proposal.surface) not in prematch.supported_tour_surfaces
            or expected_rating_keys - set(ratings)
            or any(
                proposal.surface not in dict(ratings[key].surface_ratings)
                for key in expected_rating_keys
                if key in ratings
            )
            or proposal.tour not in {model.tour for model in prematch.tour_models}
        )
    else:
        invalid = True
    if (
        invalid
        or prematch.id_namespace != proposal.model_id_namespace
    ):
        raise ValueError("workspace_artifact_scope_invalid")
    return training_kinds[0]


def _validate_training_result(
    proposal: MatchProposal,
    training_result: TrainingResult,
) -> tuple[AdaptiveArtifact, TradeValueArtifact]:
    if type(training_result) is not TrainingResult:
        raise ValueError("approval_artifact_input_invalid")
    try:
        training_result.__post_init__()
    except ValueError as error:
        raise ValueError("approval_artifact_input_invalid") from error
    adaptive = training_result.artifacts.adaptive
    trade_value = training_result.artifacts.trade_value
    partition_match_ids = {
        match_id
        for group in (
            training_result.partitions.train_match_ids,
            training_result.partitions.validation_match_ids,
            training_result.partitions.test_match_ids,
        )
        for match_id in group
    }
    if proposal.match_id in partition_match_ids:
        raise ValueError("approval_artifact_scope_invalid")
    return adaptive, trade_value


def _validate_approved_workspace(
    manifest: WorkspaceManifest,
    proposal: MatchProposal,
    binding: Binding,
    prematch: PrematchArtifact,
    adaptive: AdaptiveArtifact,
    trade_value: TradeValueArtifact,
    training_result: TrainingResult | None,
) -> None:
    if (
        manifest.proposal_digest != proposal.proposal_digest
        or manifest.binding_digest != binding.reviewed_digest
        or manifest.prematch_digest != prematch.artifact_digest
        or manifest.adaptive_digest != adaptive.artifact_digest
        or manifest.trade_digest != trade_value.artifact_digest
        or manifest.training_result_digest != (
            None
            if training_result is None
            else training_result.artifacts.artifact_digest
        )
        or manifest.state_digest != _state_digest(
            proposal.proposal_digest, binding.reviewed_digest, prematch.artifact_digest,
            adaptive.artifact_digest, trade_value.artifact_digest,
            manifest.training_result_digest,
        )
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
    if (
        binding.reviewed_at < proposal.prepared_at
        or binding.reviewed_at >= proposal.scheduled_at
    ):
        raise ValueError("workspace_not_prestart")
    training_kind = _validate_reviewed_artifacts(
        proposal, binding.reviewed_at, prematch, adaptive, trade_value,
    )
    if training_kind == "bootstrap":
        if training_result is not None:
            raise ValueError("workspace_artifact_scope_invalid")
    elif training_result is None:
        raise ValueError("workspace_artifact_scope_invalid")
    else:
        result_adaptive, result_trade_value = _validate_training_result(
            proposal, training_result,
        )
        if result_adaptive != adaptive or result_trade_value != trade_value:
            raise ValueError("workspace_artifact_scope_invalid")


def _load_approval_generation(
    root: Path,
    generation_root: Path,
    *,
    expected_pointer: ApprovalPointer | None = None,
    read_only: bool = False,
) -> ApprovedWorkspace:
    from .operator_io import (
        load_adaptive_artifact,
        load_binding,
        load_match_proposal,
        load_prematch_artifact,
        load_training_result,
        load_trade_value_artifact,
        load_workspace_manifest,
    )

    _validate_generation_entries(generation_root)
    manifest = load_workspace_manifest(_confined_path(generation_root, _MANIFEST_PATH, "manifest"))
    proposal = load_match_proposal(_confined_path(root, manifest.proposal_path, "proposal"))
    binding = load_binding(_confined_path(generation_root, manifest.binding_path, "binding"))
    prematch = load_prematch_artifact(_confined_path(generation_root, manifest.prematch_path, "prematch"))
    adaptive = load_adaptive_artifact(_confined_path(generation_root, manifest.adaptive_path, "adaptive"))
    trade_value = load_trade_value_artifact(_confined_path(generation_root, manifest.trade_path, "trade"))
    if manifest.training_result_path is None:
        if (generation_root / _TRAINING_RESULT_PATH).exists():
            raise ValueError("approval_generation_layout_invalid")
        training_result = None
    else:
        training_result = load_training_result(_confined_path(
            generation_root,
            manifest.training_result_path,
            "training_result",
        ))
    state_root = _confined_path(generation_root, manifest.state_path, "state")
    _validate_approved_workspace(
        manifest, proposal, binding, prematch, adaptive, trade_value,
        training_result,
    )
    _validate_state_root(
        state_root, manifest, binding, prematch, adaptive, trade_value,
        read_only=read_only,
    )
    if expected_pointer is not None and (
        expected_pointer.manifest_digest != manifest.manifest_digest
        or expected_pointer.proposal_digest != manifest.proposal_digest
        or expected_pointer.state_digest != manifest.state_digest
        or expected_pointer.generation != generation_root.name
    ):
        raise ValueError("approval_pointer_mismatch")
    return ApprovedWorkspace(
        root=root, generation_root=generation_root, manifest=manifest, proposal=proposal,
        binding=binding, prematch=prematch, adaptive=adaptive, trade_value=trade_value,
        training_result=training_result, state_root=state_root,
    )


def load_approved_workspace(
    workspace: Path | str,
    *,
    read_only: bool = False,
) -> ApprovedWorkspace:
    """Load the pointer-selected canonical generation without provider or market I/O."""
    from .operator_io import load_approval_pointer

    root = _workspace_root(workspace)
    _workspace_entries(root, approved=True)
    pointer = load_approval_pointer(_confined_path(root, _CURRENT_APPROVAL_PATH, "approval_pointer"))
    return _load_approval_generation(
        root,
        _generation_root(root, pointer.generation),
        expected_pointer=pointer,
        read_only=read_only,
    )


def _approval_artifacts(
    proposal: MatchProposal,
    reviewed_by: str,
    reviewed_at: datetime,
    prematch_artifact: PrematchArtifact | None,
    training_result: TrainingResult | None,
) -> tuple[
    Binding,
    PrematchArtifact,
    AdaptiveArtifact,
    TradeValueArtifact,
    TrainingResult | None,
    WorkspaceManifest,
]:
    if (prematch_artifact is None) != (training_result is None):
        raise ValueError("approval_artifact_pair_required")
    if prematch_artifact is None:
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
        selected_training_result = None
    else:
        if type(prematch_artifact) is not PrematchArtifact or type(training_result) is not TrainingResult:
            raise ValueError("approval_artifact_input_invalid")
        try:
            prematch_artifact.__post_init__()
        except ValueError as error:
            raise ValueError("approval_artifact_input_invalid") from error
        adaptive_artifact, trade_artifact = _validate_training_result(
            proposal, training_result,
        )
        if (
            _validate_reviewed_artifacts(
                proposal, reviewed_at, prematch_artifact, adaptive_artifact, trade_artifact,
            ) != "trained"
        ):
            raise ValueError("approval_artifact_scope_invalid")
        prematch = prematch_artifact
        adaptive = adaptive_artifact
        trade_value = trade_artifact
        selected_training_result = training_result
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
    manifest = WorkspaceManifest.create(
        proposal=proposal,
        binding=binding,
        prematch=prematch,
        adaptive=adaptive,
        trade_value=trade_value,
        training_result=selected_training_result,
    )
    return (
        binding, prematch, adaptive, trade_value, selected_training_result,
        manifest,
    )


@dataclass(frozen=True, slots=True)
class _ApprovalPlan:
    proposal: MatchProposal
    binding: Binding
    prematch: PrematchArtifact
    adaptive: AdaptiveArtifact
    trade_value: TradeValueArtifact
    training_result: TrainingResult | None
    manifest: WorkspaceManifest
    generation_exists: bool
    already_approved: bool


def _approval_plan(
    workspace: Path | str,
    proposal_digest: str,
    reviewed_by: str,
    reviewed_at: datetime,
    prematch_artifact: PrematchArtifact | None,
    training_result: TrainingResult | None,
) -> _ApprovalPlan:
    from .operator_io import load_match_proposal

    root = _workspace_root(workspace)
    pointer_path = root / _CURRENT_APPROVAL_PATH
    _workspace_entries(root, approved=pointer_path.exists())
    proposal = load_match_proposal(
        _confined_path(root, _PROPOSAL_PATH, "proposal")
    )
    _digest_text(proposal_digest, "proposal_digest")
    if proposal_digest != proposal.proposal_digest:
        raise ValueError("proposal_digest_mismatch")
    _text(reviewed_by, "reviewed_by")
    reviewed_time = _utc(reviewed_at, "reviewed_at")
    if reviewed_time < proposal.prepared_at:
        raise ValueError("approval_before_preparation")
    if reviewed_time >= proposal.scheduled_at:
        raise ValueError("approval_not_prestart")
    existing = (
        load_approved_workspace(root, read_only=True)
        if pointer_path.exists()
        else None
    )
    artifact_time = (
        reviewed_time
        if existing is None
        else existing.manifest.reviewed_at
    )
    (
        binding,
        prematch,
        adaptive,
        trade_value,
        selected_training_result,
        manifest,
    ) = _approval_artifacts(
        proposal, reviewed_by, artifact_time, prematch_artifact,
        training_result,
    )
    if existing is not None:
        if existing.manifest != manifest:
            raise ValueError("approved_workspace_conflict")
        return _ApprovalPlan(
            proposal, binding, prematch, adaptive, trade_value,
            selected_training_result, existing.manifest, True, True,
        )
    generation_root = root / _APPROVALS_PATH / manifest.manifest_digest
    if generation_root.exists():
        existing = _load_approval_generation(
            root,
            _generation_root(root, manifest.manifest_digest),
            read_only=True,
        )
        if existing.manifest != manifest:
            raise ValueError("approval_generation_conflict")
        generation_exists = True
    else:
        generation_exists = False
    return _ApprovalPlan(
        proposal, binding, prematch, adaptive, trade_value,
        selected_training_result, manifest, generation_exists, False,
    )


def preview_proposal_approval(
    workspace: Path | str,
    proposal_digest: str,
    reviewed_by: str,
    reviewed_at: datetime,
    *,
    prematch_artifact: PrematchArtifact | None = None,
    training_result: TrainingResult | None = None,
) -> WorkspaceManifest:
    """Validate the exact approval result without locking or writing files."""
    return _approval_plan(
        workspace,
        proposal_digest,
        reviewed_by,
        reviewed_at,
        prematch_artifact,
        training_result,
    ).manifest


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


def _pointer_stage_directory(root: Path) -> Path:
    approvals = _approval_directory(root)
    stage = approvals / _POINTER_STAGE_PATH
    try:
        metadata = stage.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or stage.is_symlink():
            raise ValueError("pointer_stage_invalid")
    except FileNotFoundError:
        stage.mkdir()
        _fsync_directory(approvals)
    return stage


@contextmanager
def _approval_lock(root: Path):
    lock_path = root.parent / f".{root.name}.approval.lock"
    try:
        metadata = lock_path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or lock_path.is_symlink():
            raise ValueError("approval_lock_invalid")
    except FileNotFoundError:
        pass
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _stage_generation(
    root: Path,
    proposal: MatchProposal,
    binding: Binding,
    prematch: PrematchArtifact,
    adaptive: AdaptiveArtifact,
    trade_value: TradeValueArtifact,
    training_result: TrainingResult | None,
    manifest: WorkspaceManifest,
) -> None:
    from .operator_io import write_operator_json
    from .store import JsonlStore

    approvals = root / _APPROVALS_PATH
    created_approvals = not approvals.exists()
    approvals.mkdir(exist_ok=True)
    approvals = _approval_directory(root)
    generation_root = approvals / manifest.manifest_digest
    stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=approvals))
    try:
        write_operator_json(stage / _BINDING_PATH, binding)
        write_operator_json(stage / _PREMATCH_PATH, prematch)
        write_operator_json(stage / _ADAPTIVE_PATH, adaptive)
        write_operator_json(stage / _TRADE_PATH, trade_value)
        if training_result is not None:
            write_operator_json(
                stage / _TRAINING_RESULT_PATH,
                training_result,
            )
        with JsonlStore(stage / _STATE_PATH):
            pass
        write_operator_json(stage / _STATE_PATH / _STATE_IDENTITY_PATH, StateIdentity.create(manifest))
        write_operator_json(stage / _MANIFEST_PATH, manifest)
        _load_approval_generation(root, stage)
        os.replace(stage, generation_root)
        _fsync_directory(approvals)
    except BaseException:
        _remove_approval_stage(stage)
        if created_approvals:
            try:
                approvals.rmdir()
            except OSError:
                pass
        raise


def approve_proposal(
    workspace: Path | str,
    proposal_digest: str,
    reviewed_by: str,
    reviewed_at: datetime,
    *,
    prematch_artifact: PrematchArtifact | None = None,
    training_result: TrainingResult | None = None,
) -> WorkspaceManifest:
    """Publish one immutable generation, then atomically commit only its pointer."""
    from .operator_io import write_operator_json

    root = _workspace_root(workspace)
    with _approval_lock(root):
        plan = _approval_plan(
            root,
            proposal_digest,
            reviewed_by,
            reviewed_at,
            prematch_artifact,
            training_result,
        )
        if plan.already_approved:
            return plan.manifest
        if not plan.generation_exists:
            _stage_generation(
                root,
                plan.proposal,
                plan.binding,
                plan.prematch,
                plan.adaptive,
                plan.trade_value,
                plan.training_result,
                plan.manifest,
            )
        write_operator_json(
            root / _CURRENT_APPROVAL_PATH,
            ApprovalPointer.create(plan.manifest),
            temporary_directory=_pointer_stage_directory(root),
        )
        _fsync_directory(root)
        return plan.manifest
