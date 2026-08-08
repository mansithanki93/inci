"""Causal conversion from replay-verified match stores to training inputs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from .adaptive import ADAPTIVE_FEATURE_ORDER, AdaptiveTrainingRow
from .canonical import digest
from .contracts import (
    ActionKind,
    FillOutcome,
    LabelStatus,
    PlayerSide,
    Terminal,
    TerminalStatus,
)
from .replay import ReplayVerifier
from .store import JsonlStore
from .training import (
    HORIZONS,
    CompletedMatchInput,
    TradeHorizonTarget,
    TradePredictorInput,
    TradeTrainingRow,
    TrainingDataset,
)


class DatasetBuilderError(ValueError):
    """A replayable store is not an admissible causal training input."""


_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _utc(value: object, name: str) -> datetime:
    if type(value) is not str:
        raise DatasetBuilderError(f"{name}_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise DatasetBuilderError(f"{name}_invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise DatasetBuilderError(f"{name}_must_be_utc")
    return parsed.astimezone(timezone.utc)


def _one(rows: tuple[dict[str, object], ...], name: str) -> dict[str, object]:
    if len(rows) != 1:
        raise DatasetBuilderError(f"exactly_one_{name}_required")
    return rows[0]


def _identity(store: JsonlStore) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    manifest = _one(tuple(store.records("derived_match_manifests")), "manifest")
    binding = _one(tuple(store.records("derived_bindings")), "binding")
    config = _one(tuple(store.records("derived_runtime_configs")), "runtime_config")
    match_id = manifest.get("match_id")
    if (
        type(match_id) is not str
        or binding.get("match_id") != match_id
        or config.get("match_id") != match_id
        or config.get("binding_digest") != manifest.get("binding_digest")
        or manifest.get("binding_digest") != digest("binding_record", binding)
        or manifest.get("surface") != binding.get("surface")
        or binding.get("tour") not in {"ATP", "WTA"}
        or binding.get("surface") not in {"CLAY", "GRASS", "HARD"}
    ):
        raise DatasetBuilderError("store_identity_mismatch")
    return manifest, binding, config


def _terminal(store: JsonlStore, match_id: str) -> tuple[Terminal, datetime]:
    row = _one(tuple(store.records("derived_terminals")), "completed_terminal")
    source = _one(
        tuple(store.records("raw_terminal_evidence")),
        "provider_terminal_evidence",
    )
    try:
        terminal = Terminal(
            record_id=row["record_id"],
            match_id=row["match_id"],
            ended_at=_utc(row["ended_at"], "terminal_ended_at"),
            status=TerminalStatus(row["status"]),
            result=None if row["result"] is None else PlayerSide(row["result"]),
        )
        terminal_received_at = _utc(
            source["evidence"]["received_at"], "terminal_received_at",
        )
    except (KeyError, TypeError, ValueError) as error:
        raise DatasetBuilderError("completed_terminal_invalid") from error
    if (
        terminal.match_id != match_id
        or terminal.status is not TerminalStatus.COMPLETED
        or terminal.result is None
        or terminal_received_at < terminal.ended_at
    ):
        raise DatasetBuilderError("provider_completed_terminal_required")
    settlement_intents = tuple(
        item for item in store.records("derived_reconciliation_intents")
        if item.get("match_id") == match_id and item.get("kind") == "settlement"
    )
    if len(settlement_intents) != 1:
        raise DatasetBuilderError("authoritative_settlement_required")
    market_ids = settlement_intents[0].get("market_ids")
    if (
        type(market_ids) is not list
        or len(market_ids) != 2
        or len(set(market_ids)) != 2
    ):
        raise DatasetBuilderError("authoritative_settlement_required")
    return terminal, terminal_received_at


def _pins(manifest: dict[str, object]) -> tuple[tuple[str, str], ...]:
    value = manifest.get("artifact_digests")
    if type(value) is not list:
        raise DatasetBuilderError("artifact_pins_invalid")
    if any(type(item) is not list or len(item) != 2 for item in value):
        raise DatasetBuilderError("artifact_pins_invalid") from None
    pins = tuple((item[0], item[1]) for item in value)
    if (
        tuple(name for name, _ in pins)
        != ("adaptive", "prematch", "trade_value")
        or any(
            type(artifact_digest) is not str
            or _DIGEST.fullmatch(artifact_digest) is None
            for _, artifact_digest in pins
        )
    ):
        raise DatasetBuilderError("artifact_pins_invalid")
    return pins


def _training_available_at(
    store: JsonlStore, terminal_received_at: datetime,
) -> datetime:
    available = [terminal_received_at]
    for row in store.records("derived_reconciliation_intents"):
        try:
            available.append(
                _utc(row["clock_observed_at"], "reconciliation_clock_observed_at")
            )
        except (KeyError, TypeError, ValueError) as error:
            raise DatasetBuilderError("reconciliation_availability_invalid") from error
    return max(available)


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not str:
        raise DatasetBuilderError(f"{name}_invalid")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        raise DatasetBuilderError(f"{name}_invalid") from None
    if not parsed.is_finite():
        raise DatasetBuilderError(f"{name}_invalid")
    return parsed


def _adaptive_row(
    *,
    prediction_row: dict[str, object],
    context: dict[str, object],
    terminal: Terminal,
    match_id: str,
    manifest: dict[str, object],
    pins: tuple[tuple[str, str], ...],
) -> AdaptiveTrainingRow:
    try:
        prediction = prediction_row["prediction"]
        if type(prediction) is not dict:
            raise TypeError
        feature_pairs = prediction["features"]
        if type(feature_pairs) is not list:
            raise TypeError
        names = tuple(pair[0] for pair in feature_pairs)
        if names != ADAPTIVE_FEATURE_ORDER:
            raise DatasetBuilderError("adaptive_feature_schema_mismatch")
        if (
            prediction_row["record_id"] != context["prediction_id"]
            or prediction["prediction_id"] != context["prediction_id"]
            or prediction["match_id"] != match_id
            or prediction["artifact_digest"] != dict(pins)["adaptive"]
            or prediction["prematch_probability"] != manifest["prematch_probability"]
        ):
            raise DatasetBuilderError("adaptive_prediction_context_mismatch")
        point_winner = PlayerSide(prediction["point_winner"])
        return AdaptiveTrainingRow(
            match_id=match_id,
            artifact_digest=prediction["artifact_digest"],
            prematch_probability=_decimal(
                prediction["prematch_probability"], "adaptive_prematch_probability"
            ),
            transition_id=context["transition_id"],
            features=tuple(
                _decimal(pair[1], f"adaptive_feature_{index}")
                for index, pair in enumerate(feature_pairs)
            ),
            label=1 if terminal.result is PlayerSide.A else 0,
            point_winner=point_winner,
            point_weight=_decimal(prediction["point_weight"], "point_weight"),
            point_probability_a=_decimal(
                prediction["point_probability_a"], "point_probability_a"
            ),
        )
    except DatasetBuilderError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise DatasetBuilderError("adaptive_prediction_invalid") from error


def _predictor(
    row: dict[str, object],
    *,
    context: dict[str, object],
    action: dict[str, object],
    binding: dict[str, object],
    match_id: str,
    pins: tuple[tuple[str, str], ...],
) -> TradePredictorInput:
    try:
        value = row["predictor"]
        if type(value) is not dict:
            raise TypeError
        artifact_digests = tuple((pair[0], pair[1]) for pair in value["artifact_digests"])
        predictor = TradePredictorInput(
            predictor_id=value["predictor_id"],
            opportunity_id=value["opportunity_id"],
            action_id=value["action_id"],
            match_id=value["match_id"],
            decision_at=_utc(value["decision_at"], "predictor_decision_at"),
            tour=value["tour"],
            surface=value["surface"],
            artifact_digests=artifact_digests,
            action_kind=ActionKind(value["action_kind"]),
            features=tuple(
                _decimal(item, f"trade_feature_{index}")
                for index, item in enumerate(value["features"])
            ),
        )
    except DatasetBuilderError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise DatasetBuilderError("trade_predictor_invalid") from error
    if (
        row.get("record_id") != predictor.predictor_id
        or predictor.predictor_id not in context.get("trade_predictor_ids", ())
        or predictor.action_id != action.get("record_id")
        or predictor.action_kind.value != action.get("action")
        or predictor.opportunity_id != context.get("opportunity_id")
        or predictor.opportunity_id != action.get("opportunity_id")
        or predictor.match_id != match_id
        or predictor.decision_at != _utc(context.get("decided_at"), "context_decided_at")
        or predictor.decision_at != _utc(action.get("decided_at"), "action_decided_at")
        or predictor.tour != binding.get("tour")
        or predictor.surface != binding.get("surface")
        or predictor.artifact_digests != pins
        or tuple(tuple(pair) for pair in context.get("artifact_digests", ())) != pins
    ):
        raise DatasetBuilderError("trade_predictor_context_mismatch")
    return predictor


def _target(
    label: dict[str, object],
    *,
    predictor: TradePredictorInput,
    fill: dict[str, object],
) -> TradeHorizonTarget:
    try:
        horizon = label["horizon_seconds"]
        if type(horizon) is not int:
            raise TypeError
        target = TradeHorizonTarget(
            row_id=label["record_id"],
            predictor_id=predictor.predictor_id,
            horizon_seconds=horizon,
            target_at=_utc(label["target_at"], "horizon_target_at"),
            fill_outcome=FillOutcome(fill["outcome"]),
            label_status=LabelStatus(label["status"]),
            net_pnl=(
                None
                if label["net_pnl"] is None
                else _decimal(label["net_pnl"], "horizon_net_pnl")
            ),
        )
    except DatasetBuilderError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise DatasetBuilderError("horizon_target_invalid") from error
    if (
        label.get("action_id") != predictor.action_id
        or fill.get("action_id") != predictor.action_id
        or target.target_at
        != predictor.decision_at + timedelta(seconds=target.horizon_seconds)
    ):
        raise DatasetBuilderError("horizon_target_context_mismatch")
    return target


def _training_rows(
    store: JsonlStore,
    *,
    manifest: dict[str, object],
    binding: dict[str, object],
    terminal: Terminal,
    pins: tuple[tuple[str, str], ...],
) -> tuple[tuple[AdaptiveTrainingRow, ...], tuple[TradeTrainingRow, ...]]:
    match_id = manifest["match_id"]
    assert isinstance(match_id, str)
    contexts = tuple(store.records("derived_decision_contexts"))
    prediction_rows = {
        row["record_id"]: row
        for row in store.records("derived_adaptive_predictions")
    }
    predictor_rows = {
        row["record_id"]: row for row in store.records("derived_trade_predictors")
    }
    actions = {row["record_id"]: row for row in store.records("derived_actions")}
    fills_by_action: dict[str, list[dict[str, object]]] = {}
    for fill in store.records("derived_fills"):
        fills_by_action.setdefault(fill["action_id"], []).append(fill)
    labels_by_action: dict[str, list[dict[str, object]]] = {}
    for label in store.records("derived_horizon_labels"):
        labels_by_action.setdefault(label["action_id"], []).append(label)

    adaptive_rows: list[AdaptiveTrainingRow] = []
    trade_rows: list[TradeTrainingRow] = []
    seen_predictions: set[str] = set()
    seen_predictors: set[str] = set()
    for context in contexts:
        if context.get("match_id") != match_id:
            raise DatasetBuilderError("decision_context_match_mismatch")
        prediction_id = context.get("prediction_id")
        if type(prediction_id) is not str or prediction_id in seen_predictions:
            raise DatasetBuilderError("adaptive_prediction_context_duplicate")
        try:
            prediction_row = prediction_rows[prediction_id]
        except KeyError:
            raise DatasetBuilderError("adaptive_prediction_context_missing") from None
        adaptive_rows.append(
            _adaptive_row(
                prediction_row=prediction_row,
                context=context,
                terminal=terminal,
                match_id=match_id,
                manifest=manifest,
                pins=pins,
            )
        )
        seen_predictions.add(prediction_id)

        context_action_ids = context.get("action_ids")
        context_predictor_ids = context.get("trade_predictor_ids")
        if type(context_action_ids) is not list or type(context_predictor_ids) is not list:
            raise DatasetBuilderError("decision_context_children_invalid")
        action_by_kind: dict[ActionKind, dict[str, object]] = {}
        for action_id in context_action_ids:
            try:
                action = actions[action_id]
                kind = ActionKind(action["action"])
            except (KeyError, TypeError, ValueError) as error:
                raise DatasetBuilderError("decision_context_action_invalid") from error
            if kind in action_by_kind:
                raise DatasetBuilderError("decision_context_action_duplicate")
            action_by_kind[kind] = action
        for predictor_id in context_predictor_ids:
            if type(predictor_id) is not str or predictor_id in seen_predictors:
                raise DatasetBuilderError("trade_predictor_context_duplicate")
            try:
                row = predictor_rows[predictor_id]
                value = row["predictor"]
                action = actions[value["action_id"]]
            except (KeyError, TypeError) as error:
                raise DatasetBuilderError("trade_predictor_context_missing") from error
            predictor = _predictor(
                row,
                context=context,
                action=action,
                binding=binding,
                match_id=match_id,
                pins=pins,
            )
            if action_by_kind.get(predictor.action_kind) != action:
                raise DatasetBuilderError("trade_predictor_action_mismatch")
            seen_predictors.add(predictor_id)
            if predictor.action_kind is ActionKind.WAIT:
                wait_horizons = tuple(
                    label.get("horizon_seconds")
                    for label in labels_by_action.get(predictor.action_id, ())
                )
                if (
                    len(wait_horizons) != len(HORIZONS)
                    or set(wait_horizons) != set(HORIZONS)
                ):
                    raise DatasetBuilderError("all_wait_horizon_labels_required")
                continue
            fills = fills_by_action.get(predictor.action_id, ())
            if len(fills) != 1:
                raise DatasetBuilderError("exactly_one_buy_fill_required")
            labels = labels_by_action.get(predictor.action_id, ())
            by_horizon: dict[int, dict[str, object]] = {}
            for label in labels:
                horizon = label.get("horizon_seconds")
                if type(horizon) is not int or horizon in by_horizon:
                    raise DatasetBuilderError("buy_horizon_label_duplicate")
                by_horizon[horizon] = label
            if set(by_horizon) != set(HORIZONS):
                raise DatasetBuilderError("all_buy_horizon_labels_required")
            for horizon in HORIZONS:
                target = _target(
                    by_horizon[horizon], predictor=predictor, fill=fills[0]
                )
                try:
                    trade_rows.append(TradeTrainingRow(predictor, target))
                except ValueError as error:
                    raise DatasetBuilderError("trade_training_row_invalid") from error
    if seen_predictions != set(prediction_rows):
        raise DatasetBuilderError("unbound_adaptive_prediction")
    if seen_predictors != set(predictor_rows):
        raise DatasetBuilderError("unbound_trade_predictor")
    return tuple(adaptive_rows), tuple(trade_rows)


def _build_completed(store: JsonlStore) -> CompletedMatchInput:
    manifest, binding, _config = _identity(store)
    match_id = manifest["match_id"]
    assert isinstance(match_id, str)
    terminal, terminal_received_at = _terminal(store, match_id)
    pins = _pins(manifest)
    adaptive_rows, trade_rows = _training_rows(
        store,
        manifest=manifest,
        binding=binding,
        terminal=terminal,
        pins=pins,
    )
    return CompletedMatchInput(
        match_id=match_id,
        started_at=_utc(manifest.get("started_at"), "started_at"),
        tour=str(binding.get("tour")),
        surface=str(manifest.get("surface")),
        artifact_digests=pins,
        terminal=terminal,
        terminal_received_at=terminal_received_at,
        training_available_at=_training_available_at(
            store, terminal_received_at,
        ),
        adaptive_rows=adaptive_rows,
        trade_rows=trade_rows,
    )


def verify_and_build_match(root: Path | str) -> CompletedMatchInput:
    """Replay a completed store before exposing any row to model training."""

    ReplayVerifier(root).verify()
    with JsonlStore(root) as store:
        return _build_completed(store)


def build_training_dataset(match_roots: tuple[Path | str, ...]) -> TrainingDataset:
    """Build completed rows while retaining verified active match identities."""

    if type(match_roots) is not tuple:
        raise DatasetBuilderError("match_roots_must_be_tuple")
    matches: list[CompletedMatchInput] = []
    active: list[str] = []
    seen_match_ids: set[str] = set()
    for root in match_roots:
        ReplayVerifier(root).verify()
        with JsonlStore(root) as store:
            manifest, _binding, _config = _identity(store)
            match_id = manifest["match_id"]
            assert isinstance(match_id, str)
            if match_id in seen_match_ids:
                raise DatasetBuilderError("duplicate_match_id")
            seen_match_ids.add(match_id)
            terminals = tuple(store.records("derived_terminals"))
            if not terminals:
                active.append(match_id)
                continue
            matches.append(_build_completed(store))
    matches.sort(key=lambda item: (item.started_at, item.match_id))
    return TrainingDataset(
        matches=tuple(matches),
        active_match_ids=tuple(sorted(active)),
    )
