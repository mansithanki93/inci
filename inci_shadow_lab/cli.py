"""Paper-only operator commands with optional test-time handler injection."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import Sequence, TextIO

from .replay import ReplayVerifier
from .store import JsonlStore


COMMANDS = (
    "init-store", "validate-binding", "collect", "label-horizons",
    "reconcile-settlement", "train-prematch", "train-adaptive",
    "train-trade-value", "evaluate", "report", "prepare-match",
    "approve-match", "doctor",
)
RUNTIME_COMMANDS = frozenset({"collect", "label-horizons", "reconcile-settlement"})
NO_EDGE_CLAIM = "NO_EDGE_CLAIM"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="inci-shadow-lab")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in COMMANDS:
        child = subparsers.add_parser(command)
        if command not in {"prepare-match", "approve-match", "doctor"}:
            child.add_argument("--store", required=command not in RUNTIME_COMMANDS)
        if command == "init-store":
            child.add_argument("--bootstrap-cutoff", dest="bootstrap_cutoff")
            child.add_argument("--artifact-dir", dest="artifact_dir")
        if command != "init-store":
            child.add_argument("--dry-run", action="store_true")
        if command == "validate-binding":
            child.add_argument("--binding")
            child.add_argument("--binding-spec", dest="binding_spec")
            child.add_argument("--match-json")
        elif command == "train-prematch":
            child.add_argument("--csv")
            child.add_argument("--cutoff")
            child.add_argument("--output")
        elif command in RUNTIME_COMMANDS:
            child.add_argument("--workspace")
            child.add_argument("--binding")
            child.add_argument("--prematch-artifact", dest="prematch_artifact")
            child.add_argument("--adaptive-artifact", dest="adaptive_artifact")
            child.add_argument("--trade-artifact", dest="trade_artifact")
            child.add_argument("--training-result", dest="training_result")
            child.add_argument("--latency-ms", dest="latency_ms", type=int, default=500)
            child.add_argument("--max-staleness-ms", dest="max_staleness_ms", type=int, default=5_000)
            if command == "collect":
                from .live_tennis_transport import DEFAULT_DAILY_BUDGET

                child.add_argument(
                    "--poll-count", dest="poll_count", type=int,
                    default=DEFAULT_DAILY_BUDGET - 1,
                )
        elif command in {"train-adaptive", "train-trade-value"}:
            child.add_argument("--match-store", dest="match_stores", action="append")
            child.add_argument("--output")
            child.add_argument("--min-train-matches", dest="min_train_matches", type=int, default=30)
            child.add_argument("--validation-matches", dest="validation_matches", type=int, default=10)
            child.add_argument("--test-matches", dest="test_matches", type=int, default=10)
            child.add_argument("--iterations", type=int, default=200)
            child.add_argument("--l2", dest="l2_candidates", action="append")
        elif command == "evaluate":
            child.add_argument("--enroll", action="store_true")
            child.add_argument("--training-result", dest="training_result")
            child.add_argument("--prematch-artifact", dest="prematch_artifact")
            child.add_argument("--future-matches-json", dest="future_matches_json")
            child.add_argument("--cohort-plan", dest="cohort_plan")
            child.add_argument("--match-store", dest="match_stores", action="append")
            child.add_argument("--output")
            child.add_argument("--bootstrap-iterations", dest="bootstrap_iterations", type=int, default=1_000)
        elif command == "report":
            child.add_argument("--evaluation-report", dest="evaluation_report")
        elif command == "prepare-match":
            child.add_argument("--workspace", required=True)
            child.add_argument("--match-id", dest="match_id", required=True)
            child.add_argument("--model-player-a-id", dest="model_player_a_id", required=True)
            child.add_argument("--model-player-b-id", dest="model_player_b_id", required=True)
            child.add_argument("--player-a-ticker", dest="player_a_ticker", required=True)
            child.add_argument("--player-b-ticker", dest="player_b_ticker", required=True)
        elif command == "approve-match":
            child.add_argument("--workspace", required=True)
            child.add_argument("--proposal-digest", dest="proposal_digest", required=True)
            child.add_argument("--reviewed-by", dest="reviewed_by", required=True)
            child.add_argument("--reviewed-at", dest="reviewed_at", required=True)
        elif command == "doctor":
            child.add_argument("--workspace")
    return parser


CommandHandler = Callable[[Path], object]


def _required(args: argparse.Namespace, name: str) -> str:
    value = getattr(args, name)
    if type(value) is not str or not value:
        _parser().error(f"{args.command} requires --{name.replace('_', '-')}")
    return value


def _validate_binding_command(args: argparse.Namespace, *, publish: bool = True) -> str:
    from .live_tennis import normalize_match
    from .operator_io import (
        load_binding,
        load_binding_spec,
        load_plain_json,
        write_operator_json,
    )
    from .runtime import validate_binding

    binding_path = Path(_required(args, "binding"))
    if args.binding_spec is None:
        binding = load_binding(binding_path)
    else:
        if type(args.binding_spec) is not str or not args.binding_spec:
            _parser().error("validate-binding requires a nonempty --binding-spec")
        if publish and binding_path.exists():
            raise ValueError("binding_output_already_exists")
        binding = load_binding_spec(args.binding_spec)
    match = normalize_match(load_plain_json(_required(args, "match_json")))
    if match is None:
        raise ValueError("match_json_not_eligible")
    validate_binding(binding, match)
    if args.binding_spec is not None and publish:
        write_operator_json(binding_path, binding)
    return f"binding_digest={binding.reviewed_digest}"


def _train_prematch_command(args: argparse.Namespace, *, publish: bool = True) -> str:
    from .operator_io import parse_utc, write_operator_json
    from .prematch import parse_historical_csv, train_prematch

    try:
        raw = Path(_required(args, "csv")).read_bytes()
    except OSError as error:
        raise ValueError("prematch_csv_unavailable") from error
    artifact = train_prematch(
        parse_historical_csv(raw),
        cutoff=parse_utc(_required(args, "cutoff"), "cutoff"),
    )
    output = _required(args, "output")
    if publish:
        write_operator_json(output, artifact)
    return f"artifact_digest={artifact.artifact_digest}"


def _collect_command(args: argparse.Namespace, services: object | None) -> str:
    from .operator import OperatorServices, collect

    dependencies = OperatorServices() if services is None else services
    if type(args.poll_count) is not int:
        _parser().error("collect requires --poll-count between 1 and 89")
    (
        root, binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path, suggested_quota_root, quota_protected_paths,
    ) = _runtime_inputs(args)
    dependencies = _with_runtime_quota_root(
        dependencies, suggested_quota_root, quota_protected_paths,
    )
    observations, opportunities = collect(
        store_root=root,
        binding_path=binding_path,
        prematch_path=prematch_path,
        adaptive_path=adaptive_path,
        trade_path=trade_path,
        training_result_path=training_result_path,
        poll_count=args.poll_count,
        latency_ms=args.latency_ms,
        max_staleness_ms=args.max_staleness_ms,
        services=dependencies,  # type: ignore[arg-type]
    )
    return f"observations={observations}; opportunities={opportunities}"


def _post_collection_command(args: argparse.Namespace, services: object | None) -> str:
    from .operator import OperatorServices, label_horizons, reconcile_settlement

    dependencies = OperatorServices() if services is None else services
    (
        root, binding_path, prematch_path, adaptive_path, trade_path,
        training_result_path, suggested_quota_root, quota_protected_paths,
    ) = _runtime_inputs(args)
    if args.command == "reconcile-settlement":
        dependencies = _with_runtime_quota_root(
            dependencies, suggested_quota_root, quota_protected_paths,
        )
    inputs = {
        "store_root": root,
        "binding_path": binding_path,
        "prematch_path": prematch_path,
        "adaptive_path": adaptive_path,
        "trade_path": trade_path,
        "training_result_path": training_result_path,
        "latency_ms": args.latency_ms,
        "max_staleness_ms": args.max_staleness_ms,
        "services": dependencies,
    }
    count = (
        label_horizons(**inputs)  # type: ignore[arg-type]
        if args.command == "label-horizons"
        else reconcile_settlement(**inputs)  # type: ignore[arg-type]
    )
    return f"labels={count}"


def _runtime_model_paths(args: argparse.Namespace) -> tuple[Path | None, Path | None, Path | None]:
    training_result = getattr(args, "training_result", None)
    adaptive = getattr(args, "adaptive_artifact", None)
    trade = getattr(args, "trade_artifact", None)
    if type(training_result) is str and training_result:
        if adaptive is not None or trade is not None:
            _parser().error(f"{args.command} accepts either --training-result or standalone bootstrap artifacts")
        return None, None, Path(training_result)
    return (
        Path(_required(args, "adaptive_artifact")),
        Path(_required(args, "trade_artifact")),
        None,
    )


def _runtime_inputs(
    args: argparse.Namespace,
) -> tuple[
    Path, Path, Path, Path | None, Path | None, Path | None, Path | None,
    tuple[Path, ...],
]:
    """Resolve either one immutable approved workspace or the legacy explicit paths."""
    workspace = getattr(args, "workspace", None)
    if workspace is not None:
        mixed = tuple(
            name for name in (
                "store", "binding", "prematch_artifact", "adaptive_artifact",
                "trade_artifact", "training_result",
            )
            if getattr(args, name, None) is not None
        )
        if mixed:
            _parser().error(
                f"{args.command} --workspace cannot be combined with "
                "--store or explicit runtime inputs",
            )
        from .match_setup import load_approved_workspace

        approved = load_approved_workspace(workspace)
        manifest = approved.manifest
        binding_path = approved.generation_root / manifest.binding_path
        prematch_path = approved.generation_root / manifest.prematch_path
        adaptive_path = approved.generation_root / manifest.adaptive_path
        trade_path = approved.generation_root / manifest.trade_path
        return (
            approved.state_root,
            binding_path,
            prematch_path,
            adaptive_path,
            trade_path,
            None,
            approved.root.parent / ".inci-shadow-live-tennis-quota",
            (
                approved.root, approved.generation_root, approved.state_root,
                binding_path, prematch_path, adaptive_path, trade_path,
            ),
        )
    adaptive_path, trade_path, training_result_path = _runtime_model_paths(args)
    root = Path(_required(args, "store"))
    binding_path = Path(_required(args, "binding"))
    prematch_path = Path(_required(args, "prematch_artifact"))
    return (
        root,
        binding_path,
        prematch_path,
        adaptive_path,
        trade_path,
        training_result_path,
        None,
        tuple(
            path for path in (
                root, binding_path, prematch_path, adaptive_path, trade_path,
                training_result_path,
            )
            if path is not None
        ),
    )


def _with_runtime_quota_root(
    services: object,
    suggested_quota_root: Path | None,
    protected_paths: tuple[Path, ...],
) -> object:
    """Use the configured ledger when supplied, otherwise keep workspace quota sibling-local."""
    from .operator import OperatorServices, validate_quota_root

    if type(services) is OperatorServices:
        quota_root = services.quota_root or suggested_quota_root
        if quota_root is not None:
            return replace(
                services,
                quota_root=validate_quota_root(
                    quota_root, protected_paths=protected_paths,
                ),
            )
    return services


def _prepare_match_command(args: argparse.Namespace, services: object | None) -> str:
    from .operator import OperatorServices, prepare_match

    dependencies = OperatorServices() if services is None else services
    proposal = prepare_match(
        workspace=Path(_required(args, "workspace")),
        match_id=_required(args, "match_id"),
        model_player_a_id=_required(args, "model_player_a_id"),
        model_player_b_id=_required(args, "model_player_b_id"),
        player_a_ticker=_required(args, "player_a_ticker"),
        player_b_ticker=_required(args, "player_b_ticker"),
        services=dependencies,  # type: ignore[arg-type]
    )
    return f"proposal_digest={proposal.proposal_digest}"


def _approve_match_command(args: argparse.Namespace) -> str:
    from .operator import approve_match
    from .operator_io import parse_utc

    manifest = approve_match(
        workspace=Path(_required(args, "workspace")),
        proposal_digest=_required(args, "proposal_digest"),
        reviewed_by=_required(args, "reviewed_by"),
        reviewed_at=parse_utc(_required(args, "reviewed_at"), "reviewed_at"),
    )
    return f"manifest_digest={manifest.manifest_digest}"


def _doctor_command(args: argparse.Namespace) -> str:
    from .operator import doctor_status

    workspace = None if args.workspace is None else Path(args.workspace)
    return doctor_status(workspace=workspace)


def _train_bundle_command(args: argparse.Namespace, root: Path) -> str:
    from .operator import train_bundle

    if type(args.match_stores) is not list or not args.match_stores:
        _parser().error(f"{args.command} requires at least one --match-store")
    candidates = ("0.01", "0.05", "0.2") if args.l2_candidates is None else tuple(args.l2_candidates)
    result = train_bundle(
        store_root=root,
        match_roots=tuple(Path(value) for value in args.match_stores),
        output_path=Path(_required(args, "output")),
        min_train_matches=args.min_train_matches,
        validation_matches=args.validation_matches,
        test_matches=args.test_matches,
        iterations=args.iterations,
        l2_candidates=candidates,
    )
    return (
        f"coherent_bundle_digest={result.artifacts.artifact_digest}; "
        "coupled_adaptive_trade_bundle=true"
    )


def _evaluate_command(args: argparse.Namespace, root: Path, services: object | None) -> str:
    from .operator import OperatorServices, enroll_evaluation, evaluate_future_once

    dependencies = OperatorServices() if services is None else services
    if args.enroll:
        plan = enroll_evaluation(
            training_result_path=Path(_required(args, "training_result")),
            prematch_path=Path(_required(args, "prematch_artifact")),
            future_matches_path=Path(_required(args, "future_matches_json")),
            cohort_path=Path(_required(args, "cohort_plan")),
            services=dependencies,  # type: ignore[arg-type]
        )
        return f"cohort_digest={plan.cohort_digest}; labels_not_read=true"
    if type(args.match_stores) is not list or not args.match_stores:
        _parser().error("evaluate requires at least one --match-store")
    report = evaluate_future_once(
        ledger_root=root,
        training_result_path=Path(_required(args, "training_result")),
        cohort_path=Path(_required(args, "cohort_plan")),
        match_roots=tuple(Path(value) for value in args.match_stores),
        output_path=Path(_required(args, "output")),
        bootstrap_iterations=args.bootstrap_iterations,
        services=dependencies,  # type: ignore[arg-type]
    )
    return f"report_digest={report.report_digest}; cohort_matches={report.cohort_match_count}"


def _evaluation_report(path: str) -> str:
    from .operator_io import load_evaluation_report

    report = load_evaluation_report(path)
    metrics = ",".join(f"{name}={value}" for name, value in report.metrics)
    return (
        f"report_digest={report.report_digest}; "
        f"cohort_matches={report.cohort_match_count}; "
        f"adaptive_samples={report.adaptive_sample_count}; "
        f"adaptive_matches={report.adaptive_match_count}; "
        f"trade_samples={report.trade_sample_count}; "
        f"trade_matches={report.trade_match_count}; metrics={metrics}"
    )


def _dry_run_command(args: argparse.Namespace, root: Path | None) -> str:
    """Validate every local input without opening a transport or writing state."""
    if args.command == "prepare-match":
        from .operator import _proposal_text

        values = (
            _proposal_text(_required(args, "match_id"), "match_id"),
            _proposal_text(_required(args, "model_player_a_id"), "model_player_a_id"),
            _proposal_text(_required(args, "model_player_b_id"), "model_player_b_id"),
            _proposal_text(_required(args, "player_a_ticker"), "player_a_ticker"),
            _proposal_text(_required(args, "player_b_ticker"), "player_b_ticker"),
        )
        if values[1] == values[2] or values[3] == values[4]:
            raise ValueError("proposal_identifiers_not_distinct")
        from .live_tennis_transport import live_tennis_api_key_from_environment

        live_tennis_api_key_from_environment()
        return "prepare identifiers and provider key valid; no network opened"
    if args.command == "approve-match":
        from .operator_io import load_match_proposal, parse_utc

        proposal = load_match_proposal(Path(_required(args, "workspace")) / "proposal.json")
        if proposal.proposal_digest != _required(args, "proposal_digest"):
            raise ValueError("proposal_digest_mismatch")
        parse_utc(_required(args, "reviewed_at"), "reviewed_at")
        _required(args, "reviewed_by")
        return "proposal and approval inputs valid; no workspace write"
    if args.command == "doctor":
        return _doctor_command(args)
    if args.command == "validate-binding":
        return _validate_binding_command(args, publish=False)
    if args.command == "train-prematch":
        return _train_prematch_command(args, publish=False)
    if args.command in RUNTIME_COMMANDS:
        from .live_tennis_transport import (
            DEFAULT_DAILY_BUDGET,
            live_tennis_api_key_from_environment,
        )
        from .operator import _loaded_files

        (
            _state_root, binding, prematch, adaptive, trade, result, _quota_root,
            _quota_protected_paths,
        ) = _runtime_inputs(args)
        _loaded_files(
            binding,
            prematch,
            adaptive,
            trade,
            training_result_path=result,
        )
        if type(args.latency_ms) is not int or args.latency_ms < 0:
            raise ValueError("latency_ms_invalid")
        if type(args.max_staleness_ms) is not int or args.max_staleness_ms < 1:
            raise ValueError("max_staleness_ms_invalid")
        if args.command == "collect":
            if type(args.poll_count) is not int or not 1 <= args.poll_count < DEFAULT_DAILY_BUDGET:
                _parser().error("collect requires --poll-count between 1 and 89")
        if args.command in {"collect", "reconcile-settlement"}:
            live_tennis_api_key_from_environment()
        return "local inputs and canonical digests valid"
    if args.command in {"train-adaptive", "train-trade-value"}:
        from decimal import Decimal
        from .dataset_builder import build_training_dataset
        from .training import TrainingConfig, partition_matches

        if type(args.match_stores) is not list or not args.match_stores:
            _parser().error(f"{args.command} requires at least one --match-store")
        _required(args, "output")
        candidates = ("0.01", "0.05", "0.2") if args.l2_candidates is None else tuple(args.l2_candidates)
        config = TrainingConfig(
            min_train_matches=args.min_train_matches,
            validation_matches=args.validation_matches,
            test_matches=args.test_matches,
            iterations=args.iterations,
            l2_candidates=tuple(Decimal(value) for value in candidates),
        )
        dataset = build_training_dataset(tuple(Path(value) for value in args.match_stores))
        partition_matches(dataset, config)
        return "verified dataset and coupled training configuration valid"
    if args.command == "evaluate":
        from .operator import _raw_evidence_digest
        from .operator_io import (
            load_future_test_cohort,
            load_prematch_artifact,
            load_training_result,
        )

        load_training_result(_required(args, "training_result"))
        if args.enroll:
            load_prematch_artifact(_required(args, "prematch_artifact"))
            # Reuse the full strict schema/cohort validation without publishing.
            from .operator import OperatorServices, enroll_evaluation
            enroll_evaluation(
                training_result_path=Path(args.training_result),
                prematch_path=Path(args.prematch_artifact),
                future_matches_path=Path(_required(args, "future_matches_json")),
                cohort_path=Path(_required(args, "cohort_plan")),
                services=OperatorServices(),
                publish=False,
            )
        else:
            load_future_test_cohort(_required(args, "cohort_plan"))
            _required(args, "output")
            if type(args.match_stores) is not list or not args.match_stores:
                _parser().error("evaluate requires at least one --match-store")
            _raw_evidence_digest(tuple(Path(value) for value in args.match_stores))
            if type(args.bootstrap_iterations) is not int or args.bootstrap_iterations < 1:
                raise ValueError("bootstrap_iterations_invalid")
        return "prospective evaluation inputs valid; labels not read"
    if args.command == "report":
        if args.evaluation_report:
            return _evaluation_report(args.evaluation_report)
        if root is None:
            _parser().error("report requires --store")
        ReplayVerifier(root).verify()
        return "replay evidence valid"
    raise ValueError("dry_run_command_invalid")


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, handlers: Mapping[str, CommandHandler] | None = None, services: object | None = None) -> int:
    output = sys.stdout if stdout is None else stdout
    args = _parser().parse_args(argv)
    if args.command == "init-store":
        root = Path(_required(args, "store"))
        with JsonlStore(root):
            pass
        detail = ""
        if args.bootstrap_cutoff is not None or args.artifact_dir is not None:
            if type(args.bootstrap_cutoff) is not str or type(args.artifact_dir) is not str:
                _parser().error("init-store requires both --bootstrap-cutoff and --artifact-dir")
            from .adaptive import bootstrap_adaptive_artifact
            from .operator_io import parse_utc, write_operator_json
            from .training import bootstrap_trade_value_artifact

            cutoff = parse_utc(args.bootstrap_cutoff, "bootstrap_cutoff")
            artifact_dir = Path(args.artifact_dir)
            adaptive = bootstrap_adaptive_artifact(cutoff=cutoff)
            trade = bootstrap_trade_value_artifact(cutoff=cutoff)
            write_operator_json(artifact_dir / "bootstrap-adaptive.json", adaptive)
            write_operator_json(artifact_dir / "bootstrap-trade.json", trade)
            detail = "; bootstrap artifacts published with NO_EDGE_CLAIM"
        print(f"initialized {root}{detail}", file=output)
        return 0
    if args.dry_run:
        root = Path(args.store) if getattr(args, "store", None) is not None else None
        detail = _dry_run_command(args, root)
        print(f"{args.command}: {NO_EDGE_CLAIM}; {detail}; dry-run uses no network or order capability", file=output)
        return 0
    if args.command == "prepare-match":
        print(
            f"prepare-match: {NO_EDGE_CLAIM}; {_prepare_match_command(args, services)}",
            file=output,
        )
        return 0
    if args.command == "approve-match":
        print(
            f"approve-match: {NO_EDGE_CLAIM}; {_approve_match_command(args)}",
            file=output,
        )
        return 0
    if args.command == "doctor":
        print(f"doctor: {NO_EDGE_CLAIM}; {_doctor_command(args)}", file=output)
        return 0
    if args.command == "report" and args.evaluation_report:
        print(f"report: {NO_EDGE_CLAIM}; {_evaluation_report(args.evaluation_report)}", file=output)
        return 0
    if args.command == "report":
        root = Path(_required(args, "store"))
        summary = ReplayVerifier(root).verify()
        print(f"report: {NO_EDGE_CLAIM}; replay transitions={summary.transition_count}", file=output)
        return 0
    handler = None if handlers is None else handlers.get(args.command)
    if handler is None:
        if args.command == "validate-binding":
            detail = _validate_binding_command(args)
        elif args.command == "train-prematch":
            detail = _train_prematch_command(args)
        elif args.command == "collect":
            detail = _collect_command(args, services)
        elif args.command in {"label-horizons", "reconcile-settlement"}:
            detail = _post_collection_command(args, services)
        elif args.command in {"train-adaptive", "train-trade-value"}:
            root = Path(_required(args, "store"))
            detail = _train_bundle_command(args, root)
        elif args.command == "evaluate":
            root = Path(_required(args, "store"))
            detail = _evaluate_command(args, root, services)
        else:
            _parser().error(f"{args.command} requires an injected paper-only command handler")
        print(f"{args.command}: {NO_EDGE_CLAIM}; {detail}", file=output)
        return 0
    result = handler(Path(_required(args, "store")))
    if type(result) is int and result != 0:
        return result
    print(f"{args.command}: {NO_EDGE_CLAIM}; completed through injected paper-only handler", file=output)
    return 0
