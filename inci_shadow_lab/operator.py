"""Concrete, paper-only command orchestration for the operator CLI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import time
from pathlib import Path
from collections.abc import Callable, Mapping
import tempfile

from .kalshi_public import KalshiPublicTransport
from .labels import HorizonLabeler, SettlementLabeler
from .live_tennis import LiveTennisMatch, normalize_match, normalize_score
from .live_tennis_transport import DEFAULT_DAILY_BUDGET, LiveTennisTransport
from .operator_io import (
    load_adaptive_artifact,
    load_binding,
    load_prematch_artifact,
    load_training_result,
    load_trade_value_artifact,
)
from .paper_broker import PaperBroker
from .runtime import POLL_INTERVAL_SECONDS, PendingExecution, ShadowRuntime
from .store import JsonlStore


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class OperatorServices:
    """Production defaults with narrow test seams below the command boundary."""

    live_session: object | None = None
    kalshi_session: object | None = None
    clock: Callable[[], datetime] = _now
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    quota_root: Path | None = None

    def __post_init__(self) -> None:
        if (
            not callable(self.clock)
            or not callable(self.monotonic)
            or not callable(self.sleep)
            or (self.quota_root is not None and not isinstance(self.quota_root, Path))
        ):
            raise ValueError("operator_services_invalid")


def _runtime(
    *,
    store: JsonlStore,
    binding: object,
    prematch: object,
    adaptive: object,
    trade: object,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
) -> ShadowRuntime:
    return ShadowRuntime(
        store=store,
        binding=binding,  # type: ignore[arg-type]
        prematch_artifact=prematch,  # type: ignore[arg-type]
        adaptive_artifact=adaptive,  # type: ignore[arg-type]
        trade_value_artifact=trade,  # type: ignore[arg-type]
        broker=PaperBroker(
            latency=timedelta(milliseconds=latency_ms),
            max_staleness=timedelta(milliseconds=max_staleness_ms),
        ),
        horizon_labeler=HorizonLabeler(max_lateness=timedelta(seconds=5)),
        settlement_labeler=SettlementLabeler(),
        sleep=services.sleep,
        clock=services.clock,
    )


def _loaded_files(
    binding_path: Path,
    prematch_path: Path,
    adaptive_path: Path | None,
    trade_path: Path | None,
    *,
    training_result_path: Path | None = None,
) -> tuple[object, object, object, object]:
    binding = load_binding(binding_path)
    prematch = load_prematch_artifact(prematch_path)
    if training_result_path is not None:
        if adaptive_path is not None or trade_path is not None:
            raise ValueError("model_artifact_inputs_conflict")
        result = load_training_result(training_result_path)
        adaptive, trade = result.artifacts.adaptive, result.artifacts.trade_value
        _validate_runtime_bundle(binding, prematch, adaptive, trade)
        return binding, prematch, adaptive, trade
    if adaptive_path is None or trade_path is None:
        raise ValueError("model_artifacts_missing")
    adaptive = load_adaptive_artifact(adaptive_path)
    trade = load_trade_value_artifact(trade_path)
    # Standalone files cannot prove which partition and input digest produced
    # a trained pair.  Trained operation therefore requires the signed bundle.
    if adaptive.training_kind != "bootstrap" or trade.training_kind != "bootstrap":
        raise ValueError("trained_model_bundle_required")
    if adaptive.cutoff != trade.cutoff:
        raise ValueError("bootstrap_model_pair_mismatch")
    _validate_runtime_bundle(binding, prematch, adaptive, trade)
    return binding, prematch, adaptive, trade


def _validate_runtime_bundle(
    binding: object,
    prematch: object,
    adaptive: object,
    trade: object,
) -> None:
    """Prove local artifact coherence before any transport object or state writer opens."""
    from .contracts import Binding
    from .prematch import PrematchArtifact, predict_prematch
    from .adaptive import AdaptiveArtifact
    from .training import TradeValueArtifact
    from .runtime import ShadowRuntime

    if (
        type(binding) is not Binding
        or type(prematch) is not PrematchArtifact
        or type(adaptive) is not AdaptiveArtifact
        or type(trade) is not TradeValueArtifact
    ):
        raise ValueError("runtime_artifact_bundle_invalid")
    try:
        ShadowRuntime._validate_artifacts(prematch, adaptive, trade)
    except ValueError as error:
        raise ValueError("runtime_artifact_bundle_invalid") from error
    if (
        binding.provider_id_namespace != "livetennisapi:v1"
        or binding.model_id_namespace != prematch.id_namespace
        or adaptive.training_kind != trade.training_kind
    ):
        raise ValueError("runtime_artifact_bundle_mismatch")
    if any(
        artifact.cutoff >= binding.scheduled_at
        for artifact in (prematch, adaptive, trade)
    ):
        raise ValueError("runtime_artifact_cutoff_not_prestart")
    try:
        predict_prematch(
            prematch,
            match_start=binding.scheduled_at,
            tour=binding.tour,
            surface=binding.surface,
            player_a_id=binding.model_player_a_id,
            player_b_id=binding.model_player_b_id,
        )
    except ValueError as error:
        raise ValueError("runtime_prematch_scope_invalid") from error


def _quota_ledger_root(store_root: Path, services: OperatorServices) -> Path:
    """Keep provider quota state outside a caller's durable match state by default."""
    return services.quota_root if services.quota_root is not None else store_root.parent / "quota"


_QUOTA_LAYOUT_ENTRIES = frozenset({"raw", "derived", ".live_tennis_quota.lock"})
_QUOTA_STREAM = "raw_live_tennis_quota_attempts.jsonl"


def _path_forms(path: Path) -> tuple[Path, Path]:
    try:
        lexical = Path(os.path.abspath(path))
        return lexical, lexical.resolve(strict=False)
    except OSError as error:
        raise ValueError("quota_root_invalid") from error


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _validate_existing_quota_layout(root: Path) -> None:
    """Permit only the small JsonlStore layout owned by Live Tennis quota accounting."""
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError("quota_root_invalid")
    if not root.exists():
        ancestor = root.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            raise ValueError("quota_root_layout_invalid")
        return
    try:
        entries = {entry.name: entry for entry in root.iterdir()}
    except OSError as error:
        raise ValueError("quota_root_layout_invalid") from error
    if set(entries) not in (
        set(), {"raw", "derived"}, _QUOTA_LAYOUT_ENTRIES,
    ):
        raise ValueError("quota_root_layout_invalid")
    for name in ("raw", "derived"):
        if name not in entries:
            continue
        entry = entries[name]
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError("quota_root_layout_invalid")
        try:
            children = tuple(entry.iterdir())
        except OSError as error:
            raise ValueError("quota_root_layout_invalid") from error
        expected = {_QUOTA_STREAM} if name == "raw" else set()
        if {child.name for child in children} != expected or any(
            child.is_symlink() or not child.is_file()
            for child in children
        ):
            raise ValueError("quota_root_layout_invalid")
    lock = entries.get(".live_tennis_quota.lock")
    if lock is not None and (lock.is_symlink() or not lock.is_file()):
        raise ValueError("quota_root_layout_invalid")


def validate_quota_root(
    quota_root: Path,
    *,
    protected_paths: tuple[Path, ...],
) -> Path:
    """Return a safe dedicated quota root without opening a provider or state writer."""
    if not isinstance(quota_root, Path) or not protected_paths or any(
        not isinstance(path, Path) for path in protected_paths
    ):
        raise ValueError("quota_root_invalid")
    lexical_root, resolved_root = _path_forms(quota_root)
    if quota_root.is_symlink():
        raise ValueError("quota_root_symlink_invalid")
    for protected in protected_paths:
        lexical_protected, resolved_protected = _path_forms(protected)
        if (
            _paths_overlap(lexical_root, lexical_protected)
            or _paths_overlap(resolved_root, resolved_protected)
        ):
            raise ValueError("quota_root_overlaps_runtime_input")
    _validate_existing_quota_layout(lexical_root)
    return resolved_root


def _runtime_quota_protected_paths(
    store_root: Path,
    binding_path: Path,
    prematch_path: Path,
    adaptive_path: Path | None,
    trade_path: Path | None,
    training_result_path: Path | None,
) -> tuple[Path, ...]:
    """Collect runtime paths and, when applicable, their approved workspace boundary."""
    from .match_setup import load_approved_workspace

    protected = [
        path for path in (
            store_root, binding_path, prematch_path, adaptive_path, trade_path,
            training_result_path,
        )
        if path is not None
    ]
    for candidate_state in _path_forms(store_root):
        if (
            candidate_state.name != "state"
            or len(candidate_state.parents) < 3
            or candidate_state.parents[1].name != "approvals"
        ):
            continue
        workspace_root = candidate_state.parents[2]
        if not (workspace_root / "current-approval.json").is_file():
            continue
        try:
            approved = load_approved_workspace(workspace_root)
        except (OSError, ValueError):
            continue
        if _path_forms(approved.state_root)[1] != _path_forms(store_root)[1]:
            continue
        manifest = approved.manifest
        protected.extend((
            approved.root, approved.generation_root, approved.state_root,
            approved.generation_root / manifest.binding_path,
            approved.generation_root / manifest.prematch_path,
            approved.generation_root / manifest.adaptive_path,
            approved.generation_root / manifest.trade_path,
        ))
        break
    return tuple(protected)


def _validated_runtime_quota_root(
    store_root: Path,
    binding_path: Path,
    prematch_path: Path,
    adaptive_path: Path | None,
    trade_path: Path | None,
    training_result_path: Path | None,
    services: OperatorServices,
) -> Path:
    return validate_quota_root(
        _quota_ledger_root(store_root, services),
        protected_paths=_runtime_quota_protected_paths(
            store_root, binding_path, prematch_path, adaptive_path, trade_path,
            training_result_path,
        ),
    )


def _book_pair(kalshi: object, binding: object) -> tuple[object, object]:
    return (
        kalshi.get_orderbook(binding.player_a_ticker),  # type: ignore[attr-defined]
        kalshi.get_orderbook(binding.player_b_ticker),  # type: ignore[attr-defined]
    )


def _market_pair(kalshi: object, binding: object) -> tuple[object, object]:
    return (
        kalshi.get_market(binding.player_a_ticker),  # type: ignore[attr-defined]
        kalshi.get_market(binding.player_b_ticker),  # type: ignore[attr-defined]
    )


def _deduplicated_evidence(items: tuple[object, ...]) -> tuple[object, ...]:
    by_id: dict[str, object] = {}
    for item in items:
        record_id = getattr(item, "record_id", None)
        if type(record_id) is not str or not record_id:
            raise ValueError("stored_horizon_evidence_invalid")
        prior = by_id.setdefault(record_id, item)
        if prior != item:
            raise ValueError("stored_horizon_evidence_conflict")
    return tuple(sorted(
        by_id.values(),
        key=lambda item: (
            getattr(item, "captured_at"),
            getattr(item, "market_ticker"),
            getattr(item, "record_id"),
        ),
    ))


def _stored_horizon_evidence(
    runtime: ShadowRuntime,
    store: JsonlStore,
    *,
    books: tuple[object, ...] = (),
    markets: tuple[object, ...] = (),
) -> tuple[tuple[object, ...], tuple[object, ...]]:
    from decimal import Decimal
    from .kalshi_public import KalshiMarket, KalshiSettlement, SettlementState

    stored_books = tuple(
        runtime._read_market_book(row)
        for row in store.records("raw_market_books")
    )
    stored_markets: list[KalshiMarket] = []
    for row in store.records("raw_kalshi_markets"):
        try:
            settlement = row["settlement"]
            if type(settlement) is not dict:
                raise TypeError
            payout = settlement["yes_payout"]
            settled_at = settlement["settled_at"]
            stored_markets.append(KalshiMarket(
                record_id=row["record_id"],
                market_ticker=row["market_ticker"],
                event_ticker=row["event_ticker"],
                lifecycle=row["lifecycle"],
                captured_at=runtime._parse_utc(row["captured_at"]),
                settlement=KalshiSettlement(
                    SettlementState(settlement["state"]),
                    None if payout is None else Decimal(payout),
                    None if settled_at is None else runtime._parse_utc(settled_at),
                ),
                source_digest=row["source_digest"],
            ))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("stored_horizon_market_invalid") from error
    return (
        _deduplicated_evidence(stored_books + books),
        _deduplicated_evidence(tuple(stored_markets) + markets),
    )


def _score_gap_reason(payload: object) -> str:
    if isinstance(payload, Mapping):
        nested = payload.get("score")
        row = nested if isinstance(nested, Mapping) else payload
        timestamp = row.get(
            "timestamp", row.get("updated_at", row.get("last_updated")),
        )
        if timestamp is None:
            return "provider_timestamp_missing"
    return "provider_score_untrustworthy"


def _proposal_workspace(workspace: Path | str) -> Path:
    root = Path(workspace)
    if root.exists():
        if root.is_symlink() or not root.is_dir():
            raise ValueError("proposal_workspace_invalid")
        try:
            if any(root.iterdir()):
                raise ValueError("proposal_workspace_not_empty")
        except OSError as error:
            raise ValueError("proposal_workspace_invalid") from error
        return root
    try:
        root.mkdir(parents=True, exist_ok=False)
    except OSError as error:
        raise ValueError("proposal_workspace_unavailable") from error
    if root.is_symlink() or not root.is_dir():
        raise ValueError("proposal_workspace_invalid")
    return root


def _proposal_text(value: object, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"proposal_{name}_invalid")
    return value.strip()


def prepare_match(
    *,
    workspace: Path | str,
    match_id: str,
    model_player_a_id: str,
    model_player_b_id: str,
    player_a_ticker: str,
    player_b_ticker: str,
    services: OperatorServices,
):
    """Collect exactly one pre-start provider record and two public markets into a proposal."""
    from .live_tennis import normalize_enrollment_match
    from .match_setup import MatchProposal
    from .operator_io import write_operator_json

    if type(services) is not OperatorServices:
        raise ValueError("prepare_services_invalid")
    requested_match_id = _proposal_text(match_id, "match_id")
    requested_model_a = _proposal_text(model_player_a_id, "model_player_a_id")
    requested_model_b = _proposal_text(model_player_b_id, "model_player_b_id")
    requested_ticker_a = _proposal_text(player_a_ticker, "player_a_ticker")
    requested_ticker_b = _proposal_text(player_b_ticker, "player_b_ticker")
    if requested_model_a == requested_model_b or requested_ticker_a == requested_ticker_b:
        raise ValueError("proposal_identifiers_not_distinct")
    root = _proposal_workspace(workspace)
    # Proposal preparation deliberately has no durable runtime state.  The
    # provider quota ledger becomes shared operational state in the next task;
    # until then this disposable ledger ensures the workspace contains only the
    # reviewable proposal consumed by Task 2.
    with tempfile.TemporaryDirectory(prefix="inci-shadow-prepare-") as temporary:
        with LiveTennisTransport(
            session=services.live_session,
            ledger_root=Path(temporary) / "quota",
            clock=services.clock,
        ) as live, KalshiPublicTransport(
            session=services.kalshi_session,
            clock=services.clock,
        ) as kalshi:
            enrollment = normalize_enrollment_match(live.get_match(requested_match_id))
            if enrollment is None or enrollment.match.match_id != requested_match_id:
                raise ValueError("provider_match_not_eligible")
            player_a_market = kalshi.get_market(requested_ticker_a)
            player_b_market = kalshi.get_market(requested_ticker_b)
            proposal = MatchProposal.create(
                enrollment=enrollment,
                provider_id_namespace="livetennisapi:v1",
                model_id_namespace="historical-csv-v1",
                model_player_a_id=requested_model_a,
                model_player_b_id=requested_model_b,
                player_a_ticker=requested_ticker_a,
                player_b_ticker=requested_ticker_b,
                player_a_market=player_a_market,
                player_b_market=player_b_market,
                prepared_at=services.clock(),
            )
    write_operator_json(root / "proposal.json", proposal)
    return proposal


def approve_match(
    *,
    workspace: Path | str,
    proposal_digest: str,
    reviewed_by: str,
    reviewed_at: datetime,
):
    """Publish an already reviewed local proposal without opening a transport."""
    from .match_setup import approve_proposal

    return approve_proposal(workspace, proposal_digest, reviewed_by, reviewed_at)


def doctor_status(*, workspace: Path | str | None) -> str:
    """Report only local readiness states; never print a credential or call a provider."""
    from .live_tennis_transport import live_tennis_api_key_from_environment

    try:
        live_tennis_api_key_from_environment()
        key_status = "configured"
    except ValueError as error:
        key_status = "missing" if str(error) == "live_tennis_api_key_missing" else "invalid"
    if workspace is None:
        workspace_status = "not-requested"
    else:
        from .match_setup import (
            _workspace_entries,
            _workspace_root,
            load_approved_workspace,
        )
        from .operator_io import load_match_proposal

        try:
            root = _workspace_root(workspace)
            if (root / "current-approval.json").exists():
                load_approved_workspace(root)
                workspace_status = "approved"
            else:
                _workspace_entries(root, approved=False)
                load_match_proposal(root / "proposal.json")
                workspace_status = "prepared"
        except ValueError:
            workspace_status = "invalid"
    return (
        f"live_tennis_api_key={key_status}; kalshi_public=credential-blind; "
        f"workspace={workspace_status}"
    )


def collect(
    *,
    store_root: Path,
    binding_path: Path,
    prematch_path: Path,
    adaptive_path: Path | None,
    trade_path: Path | None,
    training_result_path: Path | None = None,
    poll_count: int,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
) -> tuple[int, int]:
    """Run a bounded fixed-cadence score/book collection session."""
    if (
        # One request resolves match metadata before score polling.  Keep the
        # whole invocation within the transport's FREE-plan usable budget.
        type(poll_count) is not int or not 1 <= poll_count < DEFAULT_DAILY_BUDGET
        or type(latency_ms) is not int or latency_ms < 0
        or type(max_staleness_ms) is not int or max_staleness_ms < 1
        or type(services) is not OperatorServices
    ):
        raise ValueError("collect_config_invalid")
    binding, prematch, adaptive, trade = _loaded_files(
        binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path=training_result_path,
    )
    quota_root = _validated_runtime_quota_root(
        store_root, binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path, services,
    )
    with LiveTennisTransport(
        session=services.live_session,
        ledger_root=quota_root,
        clock=services.clock,
    ) as live, KalshiPublicTransport(
        session=services.kalshi_session, clock=services.clock,
    ) as kalshi, JsonlStore(store_root) as store:
        match = normalize_match(live.get_match(binding.match_id))  # type: ignore[attr-defined]
        if match is None:
            raise ValueError("provider_match_not_eligible")
        runtime = _runtime(
            store=store, binding=binding, prematch=prematch, adaptive=adaptive,
            trade=trade, latency_ms=latency_ms, max_staleness_ms=max_staleness_ms,
            services=services,
        )
        runtime.start(match)

        def capture_horizon_evidence() -> tuple[object, ...]:
            current_books = _book_pair(kalshi, binding)
            current_markets = _market_pair(kalshi, binding)
            if any(True for _ in store.records("derived_actions")):
                books, markets = _stored_horizon_evidence(
                    runtime, store, books=current_books, markets=current_markets,
                )
                runtime.label_horizons(
                    books=books,
                    markets=markets,
                    as_of=services.clock(),
                )
            return current_books

        deadline = services.monotonic()
        opportunities = 0
        for index in range(poll_count):
            now = services.monotonic()
            if now < deadline:
                services.sleep(deadline - now)
            payload = live.get_score(binding.match_id)  # type: ignore[attr-defined]
            received_at = services.clock()
            snapshot = normalize_score(match, payload, received_at=received_at)
            if snapshot is None:
                runtime.record_score_gap(
                    payload,
                    received_at=received_at,
                    reason=_score_gap_reason(payload),
                )
                capture_horizon_evidence()
            else:
                current_books = capture_horizon_evidence()
                started = runtime.begin_decision(
                    snapshot,
                    raw_payload=payload,
                    decision_books=current_books,
                )
                if isinstance(started, PendingExecution):
                    if latency_ms:
                        services.sleep(latency_ms / 1_000)
                    outcome = runtime.complete_execution(
                        started,
                        execution_books=_book_pair(kalshi, binding),
                    )
                else:
                    outcome = started
                opportunities += outcome.opportunity is not None
            deadline += POLL_INTERVAL_SECONDS
            if index + 1 < poll_count:
                completed = services.monotonic()
                while deadline <= completed:
                    deadline += POLL_INTERVAL_SECONDS
        return poll_count, opportunities


def label_horizons(
    *,
    store_root: Path,
    binding_path: Path,
    prematch_path: Path,
    adaptive_path: Path | None,
    trade_path: Path | None,
    training_result_path: Path | None = None,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
) -> int:
    """Fetch one public book pair and finalize only labels causally due now."""
    if type(latency_ms) is not int or latency_ms < 0 or type(max_staleness_ms) is not int or max_staleness_ms < 1:
        raise ValueError("label_config_invalid")
    binding, prematch, adaptive, trade = _loaded_files(
        binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path=training_result_path,
    )
    match = LiveTennisMatch(
        binding.match_id, binding.tour.casefold(), binding.player_a_id,  # type: ignore[attr-defined]
        binding.player_a_name, binding.player_b_id, binding.player_b_name,  # type: ignore[attr-defined]
        3, "live", binding.surface.casefold(), binding.scheduled_at,  # type: ignore[attr-defined]
    )
    with KalshiPublicTransport(
        session=services.kalshi_session, clock=services.clock,
    ) as kalshi, JsonlStore(store_root) as store:
        runtime = _runtime(
            store=store, binding=binding, prematch=prematch, adaptive=adaptive,
            trade=trade, latency_ms=latency_ms, max_staleness_ms=max_staleness_ms,
            services=services,
        )
        runtime.start(match)
        current_books = _book_pair(kalshi, binding)
        current_markets = _market_pair(kalshi, binding)
        books, markets = _stored_horizon_evidence(
            runtime, store, books=current_books, markets=current_markets,
        )
        labels = runtime.label_horizons(
            books=books,
            as_of=services.clock(),
            markets=markets,
        )
        return len(labels)


def reconcile_settlement(
    *,
    store_root: Path,
    binding_path: Path,
    prematch_path: Path,
    adaptive_path: Path | None,
    trade_path: Path | None,
    training_result_path: Path | None = None,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
) -> int:
    """Fetch provider terminal evidence plus both finalized public markets."""
    if type(latency_ms) is not int or latency_ms < 0 or type(max_staleness_ms) is not int or max_staleness_ms < 1:
        raise ValueError("settlement_config_invalid")
    binding, prematch, adaptive, trade = _loaded_files(
        binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path=training_result_path,
    )
    quota_root = _validated_runtime_quota_root(
        store_root, binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path, services,
    )
    with LiveTennisTransport(
        session=services.live_session,
        ledger_root=quota_root,
        clock=services.clock,
    ) as live, KalshiPublicTransport(
        session=services.kalshi_session, clock=services.clock,
    ) as kalshi, JsonlStore(store_root) as store:
        terminal_payload = live.get_match(binding.match_id)  # type: ignore[attr-defined]
        match = normalize_match(terminal_payload)
        if match is None or match.status != "completed":
            raise ValueError("provider_match_not_terminal")
        runtime = _runtime(
            store=store, binding=binding, prematch=prematch, adaptive=adaptive,
            trade=trade, latency_ms=latency_ms, max_staleness_ms=max_staleness_ms,
            services=services,
        )
        runtime.start(match)
        received_at = services.clock()
        # Provider completion is the first durable boundary.  Market transport
        # may fail or remain disputed without permitting later paper decisions.
        runtime.reconcile_settlement(
            markets=(),
            terminal_payload=terminal_payload,
            terminal_received_at=received_at,
        )
        markets = (
            kalshi.get_market(binding.player_a_ticker),  # type: ignore[attr-defined]
            kalshi.get_market(binding.player_b_ticker),  # type: ignore[attr-defined]
        )
        labels = runtime.reconcile_settlement(
            markets=markets,
            terminal_payload=terminal_payload,
            terminal_received_at=services.clock(),
        )
        return len(labels)


def train_bundle(
    *,
    store_root: Path,
    match_roots: tuple[Path, ...],
    output_path: Path,
    min_train_matches: int,
    validation_matches: int,
    test_matches: int,
    iterations: int,
    l2_candidates: tuple[object, ...],
):
    """Replay-verify completed stores, then atomically publish both models."""
    from decimal import Decimal
    from .dataset_builder import build_training_dataset
    from .operator_io import write_operator_json
    from .training import AtomicArtifactPublisher, TrainingConfig, train_and_publish

    if type(match_roots) is not tuple or not match_roots:
        raise ValueError("training_match_stores_missing")
    candidates = tuple(
        item if isinstance(item, Decimal) else Decimal(str(item))
        for item in l2_candidates
    )
    config = TrainingConfig(
        min_train_matches=min_train_matches,
        validation_matches=validation_matches,
        test_matches=test_matches,
        iterations=iterations,
        l2_candidates=candidates,
    )
    dataset = build_training_dataset(match_roots)
    result = train_and_publish(dataset, config, AtomicArtifactPublisher(store_root))
    write_operator_json(
        output_path.with_name(f"{output_path.stem}.adaptive.json"),
        result.artifacts.adaptive,
    )
    write_operator_json(
        output_path.with_name(f"{output_path.stem}.trade.json"),
        result.artifacts.trade_value,
    )
    write_operator_json(output_path, result)
    return result


def enroll_evaluation(
    *,
    training_result_path: Path,
    prematch_path: Path,
    future_matches_path: Path,
    cohort_path: Path,
    services: OperatorServices,
    publish: bool = True,
):
    """Persist a candidate/future-match cohort before any listed match starts."""
    from .operator_io import (
        load_plain_json,
        load_training_result,
        parse_utc,
        write_operator_json,
    )
    from .report import FutureTestCohortPlan

    result = load_training_result(training_result_path)
    prematch = load_prematch_artifact(prematch_path)
    raw = load_plain_json(future_matches_path)
    if type(raw) is not list or not raw:
        raise ValueError("future_matches_invalid")
    matches: list[tuple[str, datetime]] = []
    for item in raw:
        if type(item) is not dict or set(item) != {"match_id", "started_at"}:
            raise ValueError("future_matches_invalid")
        match_id = item["match_id"]
        if type(match_id) is not str or not match_id:
            raise ValueError("future_matches_invalid")
        matches.append((match_id, parse_utc(item["started_at"], "future_match_start")))
    pins = tuple(sorted((
        ("adaptive", result.artifacts.adaptive.artifact_digest),
        ("prematch", prematch.artifact_digest),
        ("trade_value", result.artifacts.trade_value.artifact_digest),
    )))
    plan = FutureTestCohortPlan.create(
        result=result,
        artifact_digests=pins,
        planned_at=services.clock(),
        matches=tuple(matches),
    )
    if publish:
        write_operator_json(cohort_path, plan)
    return plan


def _raw_evidence_digest(match_roots: tuple[Path, ...]) -> str:
    from .canonical import digest

    tapes: list[tuple[int, tuple[tuple[str, str], ...]]] = []
    for index, root in enumerate(match_roots):
        raw_directory = root / "raw"
        files = tuple(sorted(raw_directory.glob("*.jsonl"))) if raw_directory.is_dir() else ()
        if not files:
            raise ValueError("raw_match_tape_missing")
        tapes.append((index, tuple((path.name, sha256(path.read_bytes()).hexdigest()) for path in files)))
    return digest("prospective_raw_match_tapes", tuple(tapes))


def _require_unchanged_raw_evidence(
    match_roots: tuple[Path, ...], sealed_digest: str,
) -> None:
    if _raw_evidence_digest(match_roots) != sealed_digest:
        raise ValueError("raw_evidence_changed_after_seal")


def _recover_completed_evaluation(
    *, ledger: object, result: object, plan: object, raw_digest: str,
):
    from .operator_io import load_ledger_evaluation_report, load_plain_json

    path = ledger._path(result.artifacts.artifact_digest, plan.cohort_digest, "evaluation")  # type: ignore[attr-defined]
    if not path.is_file():
        return None
    raw = load_plain_json(path)
    if type(raw) is dict and raw.get("state") == "consumed":
        return None
    report = load_ledger_evaluation_report(path)
    if (
        report.artifact_digest != result.artifacts.artifact_digest  # type: ignore[attr-defined]
        or report.cohort_digest != plan.cohort_digest  # type: ignore[attr-defined]
        or report.raw_evidence_digest != raw_digest
    ):
        raise ValueError("completed_evaluation_identity_mismatch")
    return report


def evaluate_future_once(
    *,
    ledger_root: Path,
    training_result_path: Path,
    cohort_path: Path,
    match_roots: tuple[Path, ...],
    output_path: Path,
    bootstrap_iterations: int,
    services: OperatorServices,
):
    """Bind the raw tape before reading labels, then consume it exactly once."""
    from .dataset_builder import build_training_dataset
    from .operator_io import (
        load_future_test_cohort,
        load_training_result,
        write_operator_json,
    )
    from .report import EvaluationLedger, SealedTestEvidence, evaluate_test_once

    if type(match_roots) is not tuple or not match_roots:
        raise ValueError("evaluation_match_stores_missing")
    result = load_training_result(training_result_path)
    plan = load_future_test_cohort(cohort_path)
    ledger = EvaluationLedger(ledger_root)
    raw_digest = _raw_evidence_digest(match_roots)
    completed = _recover_completed_evaluation(
        ledger=ledger, result=result, plan=plan, raw_digest=raw_digest,
    )
    if completed is not None:
        if output_path.exists():
            from .operator_io import load_evaluation_report
            from .report import ReportError

            existing = load_evaluation_report(output_path)
            if existing != completed:
                raise ValueError("evaluation_output_conflicts_with_ledger")
            raise ReportError("test_partition_already_evaluated")
        write_operator_json(output_path, completed)
        return completed
    raw_sealed_at = services.clock()
    intent = ledger.begin_label_read(
        plan=plan,
        raw_evidence_digest=raw_digest,
        raw_evidence_sealed_at=raw_sealed_at,
        intended_at=services.clock(),
    )
    # Label-bearing streams are not opened until the durable intent above.
    dataset = build_training_dataset(match_roots)
    _require_unchanged_raw_evidence(match_roots, raw_digest)
    if dataset.active_match_ids:
        raise ValueError("evaluation_match_not_terminal")
    evidence = SealedTestEvidence.create(
        plan=plan,
        label_read_intent=intent,
        sealed_at=services.clock(),
        matches=dataset.matches,
    )
    report = evaluate_test_once(
        result,
        evidence,
        ledger,
        generated_at=services.clock(),
        bootstrap_iterations=bootstrap_iterations,
    )
    write_operator_json(output_path, report)
    return report
