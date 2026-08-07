"""Small explicit command surface; command handlers never create network clients."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import Sequence, TextIO

from .replay import ReplayVerifier
from .store import JsonlStore


COMMANDS = ("init-store", "validate-binding", "collect", "label-horizons", "reconcile-settlement", "train-prematch", "train-adaptive", "train-trade-value", "evaluate", "report")
NO_EDGE_CLAIM = "NO_EDGE_CLAIM"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="inci-shadow-lab")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in COMMANDS:
        child = subparsers.add_parser(command)
        child.add_argument("--store", required=True)
        if command != "init-store":
            child.add_argument("--dry-run", action="store_true")
    return parser


CommandHandler = Callable[[Path], object]


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, handlers: Mapping[str, CommandHandler] | None = None) -> int:
    output = sys.stdout if stdout is None else stdout
    args = _parser().parse_args(argv)
    root = Path(args.store)
    if args.command == "init-store":
        with JsonlStore(root):
            pass
        print(f"initialized {root}", file=output)
        return 0
    if args.dry_run:
        print(f"{args.command}: {NO_EDGE_CLAIM}; dry-run uses no network or order capability", file=output)
        return 0
    if args.command == "report":
        summary = ReplayVerifier(root).verify()
        print(f"report: {NO_EDGE_CLAIM}; replay transitions={summary.transition_count}", file=output)
        return 0
    handler = None if handlers is None else handlers.get(args.command)
    if handler is None:
        _parser().error(f"{args.command} requires an injected paper-only command handler")
    result = handler(root)
    if type(result) is int and result != 0:
        return result
    print(f"{args.command}: {NO_EDGE_CLAIM}; completed through injected paper-only handler", file=output)
    return 0
