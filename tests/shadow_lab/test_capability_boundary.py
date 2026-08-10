from __future__ import annotations

import ast
import inspect
import os
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "inci_shadow_lab"
NETWORK_MODULES = {"live_tennis_transport.py", "kalshi_public.py"}
FORBIDDEN_IMPORT_ROOTS = {
    "executor",
    "kalshi_client",
    "order_journal",
    "order_resolution",
    "pnl_ledger",
    "safety",
    "socket",
    "subprocess",
}
FORBIDDEN_NETWORK_METHODS = {"delete", "patch", "post", "put", "request"}
FORBIDDEN_ORDER_NAMES = {
    "cancel_order",
    "create_order",
    "kalshi_api_key",
    "kalshi_private_key",
}


class CapabilityBoundaryTests(unittest.TestCase):
    def test_runtime_orchestration_accepts_no_unreviewed_path_inputs(self) -> None:
        """A caller must not bypass approval with stores, artifacts, or training results."""
        from inci_shadow_lab.operator import (
            collect,
            label_horizons,
            reconcile_settlement,
        )

        expected = {
            collect: (
                "workspace", "poll_count", "latency_ms",
                "max_staleness_ms", "services", "post_roll_seconds",
            ),
            label_horizons: (
                "workspace", "latency_ms", "max_staleness_ms", "services",
            ),
            reconcile_settlement: (
                "workspace", "latency_ms", "max_staleness_ms", "services",
            ),
        }
        for function, names in expected.items():
            with self.subTest(function=function.__name__):
                parameters = inspect.signature(function).parameters
                self.assertEqual(tuple(parameters), names)
                self.assertTrue(all(
                    parameter.kind is inspect.Parameter.KEYWORD_ONLY
                    for parameter in parameters.values()
                ))

    def test_cli_has_no_effect_handler_injection_surface(self) -> None:
        """Public command execution must always use the reviewed production boundary."""
        from inci_shadow_lab.cli import main

        self.assertNotIn("handlers", inspect.signature(main).parameters)

    def test_package_has_no_real_order_or_general_network_capability(self) -> None:
        violations: list[str] = []
        for path in sorted(PACKAGE.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".", 1)[0]
                        if root in FORBIDDEN_IMPORT_ROOTS:
                            violations.append(f"{path.name}:{node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    root = module.lstrip(".").split(".", 1)[0]
                    if root in FORBIDDEN_IMPORT_ROOTS or module == "requests.auth":
                        violations.append(f"{path.name}:{node.lineno}: from {module}")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    method = node.func.attr.casefold()
                    if method in FORBIDDEN_NETWORK_METHODS:
                        violations.append(f"{path.name}:{node.lineno}: .{method}()")

            source = path.read_text(encoding="utf-8")
            if path.name not in NETWORK_MODULES and (
                "import requests" in source
                or "from requests" in source
                or "urllib.request" in source
            ):
                violations.append(f"{path.name}: network import outside allowlist")

        self.assertEqual(violations, [])

    def test_transports_expose_only_named_get_operations(self) -> None:
        from inci_shadow_lab.kalshi_public import KalshiPublicTransport
        from inci_shadow_lab.live_tennis_transport import LiveTennisTransport

        live_public = {
            name for name, value in vars(LiveTennisTransport).items()
            if callable(value) and not name.startswith("_")
        }
        kalshi_public = {
            name for name, value in vars(KalshiPublicTransport).items()
            if callable(value) and not name.startswith("_")
        }
        self.assertEqual(live_public, {"close", "get_match", "get_score", "quota_used"})
        self.assertEqual(kalshi_public, {"get_market", "get_orderbook"})

    def test_package_contains_no_order_route_or_exchange_credential_surface(self) -> None:
        violations: list[str] = []
        for path in sorted(PACKAGE.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                name = None
                if isinstance(node, ast.Name):
                    name = node.id.casefold()
                elif isinstance(node, ast.Attribute):
                    name = node.attr.casefold()
                    if path.name not in NETWORK_MODULES and name == "_session":
                        violations.append(f"{path.name}:{node.lineno}: transport session outside allowlist")
                if name in FORBIDDEN_ORDER_NAMES:
                    violations.append(f"{path.name}:{node.lineno}: {name}")
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    literal = node.value.casefold().strip()
                    if literal.startswith(("/orders", "/portfolio")) or "/trade-api/v2/orders" in literal:
                        violations.append(f"{path.name}:{node.lineno}: order-capable route literal")
        self.assertEqual(violations, [])

    def test_public_kalshi_requests_ignore_ambient_exchange_credentials(self) -> None:
        """Public market reads must not inherit ambient exchange secrets through the process environment."""
        from inci_shadow_lab.kalshi_public import KalshiPublicTransport

        class Response:
            status_code = 200
            headers = {"Content-Type": "application/json"}

            def iter_content(self, _chunk_size: int):
                yield b'{"market":{"ticker":"PUBLIC-YES","event_ticker":"EVENT-1","market_type":"binary","status":"active"}}'

            def close(self) -> None:
                pass

        class Session:
            def __init__(self) -> None:
                self.headers: dict[str, str] | None = None

            def get(self, _url: str, **kwargs: object) -> Response:
                headers = kwargs["headers"]
                assert isinstance(headers, dict)
                self.headers = headers
                return Response()

        session = Session()
        with patch.dict(os.environ, {
            "KALSHI_API_KEY": "ambient-exchange-secret",
            "KALSHI_PRIVATE_KEY": "ambient-private-secret",
            "KALSHI_ACCESS_KEY": "ambient-access-secret",
        }, clear=True):
            market = KalshiPublicTransport(session=session).get_market("PUBLIC-YES")
        self.assertEqual(market.market_ticker, "PUBLIC-YES")
        self.assertEqual(session.headers, {
            "Accept": "application/json",
            "User-Agent": "inci-shadow-lab/kalshi-public",
        })

    def test_operator_documentation_exists_and_is_linked(self) -> None:
        guide = ROOT / "docs" / "adaptive-shadow-lab.md"
        self.assertTrue(guide.is_file())
        text = guide.read_text(encoding="utf-8")
        for required in (
            "NO_EDGE_CLAIM",
            "LIVETENNISAPI_KEY",
            "100 requests/day",
            "90 requests",
            "44.5 minutes",
            "30 seconds",
            "ATP/WTA",
            "best-of-three",
            "paper-only",
            "binding",
            "replay",
        ):
            self.assertIn(required, text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("docs/adaptive-shadow-lab.md", readme)


if __name__ == "__main__":
    unittest.main()
