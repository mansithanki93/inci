"""Concrete, paper-only command orchestration for the operator CLI."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import fcntl
import os
import stat
import time
from pathlib import Path
from collections.abc import Callable, Mapping

from .kalshi_public import KalshiPublicTransport
from .labels import HorizonLabeler, SettlementLabeler
from .live_tennis import LiveTennisMatch, normalize_match, normalize_score
from .live_tennis_transport import (
    COLLECTION_DAILY_ALLOWANCE,
    LiveTennisTransport,
    inspect_live_tennis_quota,
    validate_live_tennis_ledger_root,
)
from .operator_io import load_prematch_artifact, load_training_result
from .paper_broker import PaperBroker
from .runtime import POLL_INTERVAL_SECONDS, PendingExecution, ShadowRuntime
from .store import JsonlStore


_HORIZON_MAX_LATENESS_SECONDS = 5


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
        horizon_labeler=HorizonLabeler(
            max_lateness=timedelta(seconds=_HORIZON_MAX_LATENESS_SECONDS),
        ),
        settlement_labeler=SettlementLabeler(),
        sleep=services.sleep,
        clock=services.clock,
    )


@contextmanager
def _workspace_lock(workspace: Path | str, *, create_parent: bool = False):
    root = Path(os.path.abspath(Path(workspace)))
    if not root.name:
        raise ValueError("workspace_lock_invalid")
    if create_parent:
        try:
            root.parent.mkdir(parents=True, exist_ok=True)
            root.mkdir(exist_ok=True)
        except OSError as error:
            raise ValueError("workspace_lock_invalid") from error
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        descriptor = os.open(root, flags)
    except OSError as error:
        raise ValueError("workspace_lock_invalid") from error
    try:
        opened_root = os.fstat(descriptor)
    except OSError as error:
        os.close(descriptor)
        raise ValueError("workspace_lock_invalid") from error
    if not stat.S_ISDIR(opened_root.st_mode):
        os.close(descriptor)
        raise ValueError("workspace_lock_invalid")
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("workspace_busy") from None
        try:
            current_root = os.stat(root, follow_symlinks=False)
        except OSError as error:
            raise ValueError("workspace_lock_invalid") from error
        if (
            not stat.S_ISDIR(current_root.st_mode)
            or (opened_root.st_dev, opened_root.st_ino)
            != (current_root.st_dev, current_root.st_ino)
        ):
            raise ValueError("workspace_lock_replaced")
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _path_forms(path: Path) -> tuple[Path, Path]:
    try:
        lexical = Path(os.path.abspath(path))
        return lexical, lexical.resolve(strict=False)
    except OSError as error:
        raise ValueError("quota_root_invalid") from error


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _configured_quota_paths(
    services: OperatorServices,
) -> tuple[Path | None, Path]:
    if type(services) is not OperatorServices:
        raise ValueError("quota_root_invalid")
    if services.quota_root is not None:
        return None, services.quota_root
    configured_root = os.environ.get("INCI_SHADOW_STATE_ROOT")
    provider_state_root = (
        Path(configured_root).expanduser()
        if configured_root
        else Path.home() / ".local" / "state" / "inci-shadow"
    )
    return provider_state_root, provider_state_root / "live-tennis-quota"


def _quota_ledger_root(
    services: OperatorServices,
    *,
    workspace_root: Path,
) -> Path:
    """Resolve one provider-wide ledger independently of the match workspace."""
    if type(services) is not OperatorServices or not isinstance(workspace_root, Path):
        raise ValueError("quota_root_invalid")
    workspace_forms = _path_forms(workspace_root)
    provider_state_root, quota_root = _configured_quota_paths(services)
    checked_paths = (
        (provider_state_root, False), (quota_root, True),
    ) if provider_state_root is not None else ((quota_root, True),)
    lexical_root = quota_root
    for candidate, is_final in checked_paths:
        lexical_candidate, resolved_candidate = _path_forms(candidate)
        if is_final:
            lexical_root = lexical_candidate
        if (
            _paths_overlap(lexical_candidate, workspace_forms[0])
            or _paths_overlap(resolved_candidate, workspace_forms[1])
        ):
            raise ValueError("quota_root_overlaps_runtime_input")
    return validate_live_tennis_ledger_root(lexical_root)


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
    with _workspace_lock(workspace, create_parent=True):
        root = _proposal_workspace(workspace)
        quota_root = _quota_ledger_root(services, workspace_root=root)
        with LiveTennisTransport(
            session=services.live_session,
            ledger_root=quota_root,
            clock=services.clock,
            daily_budget=COLLECTION_DAILY_ALLOWANCE,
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
    prematch_path: Path | str | None = None,
    training_result_path: Path | str | None = None,
    services: OperatorServices,
    publish: bool = True,
):
    """Publish an already reviewed local proposal without opening a transport."""
    from .match_setup import approve_proposal, preview_proposal_approval

    if type(services) is not OperatorServices or type(publish) is not bool:
        raise ValueError("operator_services_invalid")
    with _workspace_lock(workspace):
        if (prematch_path is None) != (training_result_path is None):
            raise ValueError("approval_artifact_pair_required")
        prematch = (
            None if prematch_path is None
            else load_prematch_artifact(prematch_path)
        )
        training_result = (
            None if training_result_path is None
            else load_training_result(training_result_path)
        )
        reviewed_at = services.clock()
        manifest = preview_proposal_approval(
            workspace,
            proposal_digest,
            reviewed_by,
            reviewed_at,
            prematch_artifact=prematch,
            training_result=training_result,
        )
        if not publish:
            return manifest
        return approve_proposal(
            workspace,
            proposal_digest,
            reviewed_by,
            reviewed_at,
            prematch_artifact=prematch,
            training_result=training_result,
        )


def doctor_status(
    *,
    workspace: Path | str | None,
    services: OperatorServices | None = None,
) -> str:
    """Report only local readiness states; never print a credential or call a provider."""
    from .live_tennis_transport import live_tennis_api_key_from_environment

    dependencies = OperatorServices() if services is None else services
    if type(dependencies) is not OperatorServices:
        raise ValueError("operator_services_invalid")
    try:
        live_tennis_api_key_from_environment()
        key_status = "configured"
    except ValueError as error:
        key_status = {
            "live_tennis_api_key_missing": "missing",
            "live_tennis_api_key_placeholder": "placeholder",
        }.get(str(error), "invalid")
    if workspace is None:
        workspace_status = "not-requested"
        digest_status = "not-requested"
        replay_status = "not-requested"
    else:
        from .match_setup import (
            _workspace_entries,
            _workspace_root,
            load_approved_workspace,
        )
        from .operator_io import load_match_proposal

        try:
            with _workspace_lock(workspace):
                root = _workspace_root(workspace)
                if (root / "current-approval.json").exists():
                    load_approved_workspace(root, read_only=True)
                    workspace_status = "approved"
                    digest_status = "valid"
                    replay_status = "valid"
                else:
                    _workspace_entries(root, approved=False)
                    load_match_proposal(root / "proposal.json")
                    workspace_status = "prepared"
                    digest_status = "not-approved"
                    replay_status = "not-applicable"
        except ValueError:
            workspace_status = "invalid"
            digest_status = "invalid"
            replay_status = "invalid"
    provider_state_root, configured_quota_root = _configured_quota_paths(
        dependencies,
    )
    del provider_state_root
    quota_display = Path(os.path.abspath(configured_quota_root))
    try:
        quota_root = (
            validate_live_tennis_ledger_root(quota_display)
            if workspace is None
            else _quota_ledger_root(
                dependencies,
                workspace_root=Path(os.path.abspath(Path(workspace))),
            )
        )
        quota = inspect_live_tennis_quota(quota_root, clock=dependencies.clock)
        quota_detail = (
            f"quota_status=valid; quota_root={quota.ledger_root}; "
            f"quota_utc_day={quota.utc_day}; quota_used={quota.used}; "
            f"collection_remaining={quota.collection_remaining}"
        )
    except ValueError:
        quota_detail = (
            f"quota_status=invalid; quota_root={quota_display}; "
            "quota_utc_day=unknown; quota_used=unknown; "
            "collection_remaining=unknown"
        )
    return (
        f"live_tennis_api_key={key_status}; kalshi_public=credential-blind; "
        "kalshi_key_required=false; paper_only=enabled; "
        f"workspace={workspace_status}; workspace_digests={digest_status}; "
        f"workspace_replay={replay_status}; {quota_detail}"
    )


def collect(
    *,
    workspace: Path | str,
    poll_count: int | None,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
    post_roll_seconds: int = 300,
) -> tuple[int, int]:
    """Run score collection, then public-evidence-only post-roll labeling."""
    if (
        # One metadata request plus score polls must fit the 90-call collection
        # allowance.  The transport's remaining ten calls are recovery-only.
        (
            poll_count is not None
            and (
                type(poll_count) is not int
                or not 1 <= poll_count < COLLECTION_DAILY_ALLOWANCE
            )
        )
        or type(latency_ms) is not int or latency_ms < 0
        or type(max_staleness_ms) is not int or max_staleness_ms < 1
        or type(services) is not OperatorServices
        or type(post_roll_seconds) is not int
        or post_roll_seconds < 0
        or post_roll_seconds % POLL_INTERVAL_SECONDS != 0
    ):
        raise ValueError("collect_config_invalid")
    from .match_setup import load_approved_workspace

    with _workspace_lock(workspace):
        approved = load_approved_workspace(workspace)
        binding, prematch = approved.binding, approved.prematch
        adaptive, trade = approved.adaptive, approved.trade_value
        quota_root = _quota_ledger_root(services, workspace_root=approved.root)
        with LiveTennisTransport(
            session=services.live_session,
            ledger_root=quota_root,
            clock=services.clock,
            daily_budget=COLLECTION_DAILY_ALLOWANCE,
        ) as live, KalshiPublicTransport(
            session=services.kalshi_session, clock=services.clock,
        ) as kalshi, JsonlStore(approved.state_root) as store:
            remaining_polls = (
                COLLECTION_DAILY_ALLOWANCE - live.quota_used() - 1
            )
            if remaining_polls < 1 or (
                poll_count is not None and poll_count > remaining_polls
            ):
                raise ValueError("collect_quota_remaining_insufficient")
            effective_poll_count = (
                remaining_polls if poll_count is None else poll_count
            )
            raw_match = live.get_match(binding.match_id)  # type: ignore[attr-defined]
            match = normalize_match(raw_match)
            if match is None:
                from .live_tennis import normalize_enrollment_match

                enrolled = normalize_enrollment_match(raw_match)
                if (
                    enrolled is not None
                    and enrolled.match.match_id == binding.match_id
                    and enrolled.status == "upcoming"
                ):
                    raise ValueError("provider_match_not_live")
                raise ValueError("provider_match_not_eligible")
            runtime = _runtime(
                store=store, binding=binding, prematch=prematch, adaptive=adaptive,
                trade=trade, latency_ms=latency_ms, max_staleness_ms=max_staleness_ms,
                services=services,
            )
            runtime.start(match)

            def capture_horizon_evidence() -> tuple[tuple[object, ...], float]:
                current_books = _book_pair(kalshi, binding)
                book_capture_completed = services.monotonic()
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
                return current_books, book_capture_completed

            deadline = services.monotonic()
            opportunities = 0
            final_book_capture = deadline
            for index in range(effective_poll_count):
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
                    _, final_book_capture = capture_horizon_evidence()
                else:
                    current_books, final_book_capture = capture_horizon_evidence()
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
                if index + 1 < effective_poll_count:
                    completed = services.monotonic()
                    while deadline <= completed:
                        deadline += POLL_INTERVAL_SECONDS

            deadline = final_book_capture + POLL_INTERVAL_SECONDS
            for _ in range(post_roll_seconds // POLL_INTERVAL_SECONDS):
                now = services.monotonic()
                if now < deadline:
                    services.sleep(deadline - now)
                capture_horizon_evidence()
                deadline += POLL_INTERVAL_SECONDS

            # Exact +300 evidence is sufficient, but the existing label
            # contract closes its five-second admissibility window before
            # publishing.  No network request occurs during this grace wait.
            if post_roll_seconds and any(True for _ in store.records("derived_actions")):
                services.sleep(_HORIZON_MAX_LATENESS_SECONDS)
                books, markets = _stored_horizon_evidence(runtime, store)
                runtime.label_horizons(
                    books=books, markets=markets, as_of=services.clock(),
                )
            return effective_poll_count, opportunities


def label_horizons(
    *,
    workspace: Path | str,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
) -> int:
    """Fetch one public book pair and finalize only labels causally due now."""
    if (
        type(latency_ms) is not int or latency_ms < 0
        or type(max_staleness_ms) is not int or max_staleness_ms < 1
        or type(services) is not OperatorServices
    ):
        raise ValueError("label_config_invalid")
    from .match_setup import load_approved_workspace

    with _workspace_lock(workspace):
        approved = load_approved_workspace(workspace)
        binding, prematch = approved.binding, approved.prematch
        adaptive, trade = approved.adaptive, approved.trade_value
        match = LiveTennisMatch(
            binding.match_id, binding.tour.casefold(), binding.player_a_id,  # type: ignore[attr-defined]
            binding.player_a_name, binding.player_b_id, binding.player_b_name,  # type: ignore[attr-defined]
            3, "live", binding.surface.casefold(), binding.scheduled_at,  # type: ignore[attr-defined]
        )
        with KalshiPublicTransport(
            session=services.kalshi_session, clock=services.clock,
        ) as kalshi, JsonlStore(approved.state_root) as store:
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
    workspace: Path | str,
    latency_ms: int,
    max_staleness_ms: int,
    services: OperatorServices,
) -> int:
    """Fetch provider terminal evidence plus both finalized public markets."""
    if (
        type(latency_ms) is not int or latency_ms < 0
        or type(max_staleness_ms) is not int or max_staleness_ms < 1
        or type(services) is not OperatorServices
    ):
        raise ValueError("settlement_config_invalid")
    from .match_setup import load_approved_workspace

    with _workspace_lock(workspace):
        approved = load_approved_workspace(workspace)
        binding, prematch = approved.binding, approved.prematch
        adaptive, trade = approved.adaptive, approved.trade_value
        quota_root = _quota_ledger_root(services, workspace_root=approved.root)
        with LiveTennisTransport(
            session=services.live_session,
            ledger_root=quota_root,
            clock=services.clock,
        ) as live, KalshiPublicTransport(
            session=services.kalshi_session, clock=services.clock,
        ) as kalshi, JsonlStore(approved.state_root) as store:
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
