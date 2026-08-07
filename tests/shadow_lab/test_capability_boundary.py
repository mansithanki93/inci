from __future__ import annotations

import ast
from pathlib import Path
import unittest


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


class CapabilityBoundaryTests(unittest.TestCase):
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

    def test_operator_documentation_exists_and_is_linked(self) -> None:
        guide = ROOT / "docs" / "adaptive-shadow-lab.md"
        self.assertTrue(guide.is_file())
        text = guide.read_text(encoding="utf-8")
        for required in (
            "NO_EDGE_CLAIM",
            "LIVETENNISAPI_KEY",
            "900",
            "7.5 hours",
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
