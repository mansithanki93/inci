from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import json
from pathlib import Path
import unittest

from fees import fee_usd
from inci_shadow_lab.canonical import canonical_json, record_id, to_primitive
from inci_shadow_lab.contracts import ActionKind, Binding, BookLevel, MarketBook
from inci_shadow_lab.paper_broker import PaperBroker, PaperBrokerError


UTC = timezone.utc
DECIDED_AT = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)
SOURCE_DIGEST = "a" * 64


def binding() -> Binding:
    return Binding.create(provider_id_namespace="livetennisapi:v1", match_id="match-1", player_a_id="player-a", player_a_name="A", player_b_id="player-b", player_b_name="B", model_id_namespace="historical-csv-v1", model_player_a_id="player-a", model_player_b_id="player-b", tour="ATP", surface="HARD", scheduled_at=DECIDED_AT - timedelta(days=1), event_ticker="EVENT-1", player_a_ticker="PLAYER-A", player_b_ticker="PLAYER-B", reviewed_at=DECIDED_AT - timedelta(days=2), reviewed_by="reviewer")


def book(
    ticker: str,
    seconds: int,
    *,
    record_id: str,
    asks: tuple[tuple[str, str], ...] = (("0.40", "1.25"), ("0.41", "2.00")),
    raw_digest: str = SOURCE_DIGEST,
) -> MarketBook:
    return MarketBook(
        record_id=record_id,
        market_ticker=ticker,
        captured_at=DECIDED_AT + timedelta(seconds=seconds),
        bids=(),
        asks=tuple(BookLevel(Decimal(price), Decimal(quantity)) for price, quantity in asks),
        raw_digest=raw_digest,
    )


class PaperBrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.broker = PaperBroker(latency=timedelta(seconds=5), max_staleness=timedelta(seconds=10))

    def test_creates_exactly_three_deterministic_actions_and_no_wait_fill(self) -> None:
        """Dropping an action or creating a WAIT fill would bias counterfactual labels."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("2.50"),
            books=(book("PLAYER-A", 5, record_id="book-a"), book("PLAYER-B", 5, record_id="book-b")),
        )
        repeated = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("2.50"),
            books=(book("PLAYER-A", 5, record_id="book-a"), book("PLAYER-B", 5, record_id="book-b")),
        )

        self.assertEqual(result, repeated)
        self.assertEqual([action.action for action in result.actions], [ActionKind.BUY_A, ActionKind.BUY_B, ActionKind.WAIT])
        self.assertEqual([action.requested_quantity for action in result.actions], [Decimal("2.50"), Decimal("2.50"), Decimal("0")])
        self.assertEqual(len({action.record_id for action in result.actions}), 3)
        self.assertEqual(len(result.fills), 2)
        self.assertEqual({fill.action_id for fill in result.fills}, {result.actions[0].record_id, result.actions[1].record_id})
        self.assertEqual(len({fill.record_id for fill in result.fills}), 2)

    def test_uses_first_causal_book_at_or_after_latency(self) -> None:
        """Choosing a pre-latency or later book would leak unavailable pricing."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("1"),
            books=(
                book("PLAYER-A", 4, record_id="book-a-before", asks=(("0.20", "2.00"),)),
                book("PLAYER-A", 5, record_id="book-a-causal", asks=(("0.40", "2.00"),)),
                book("PLAYER-A", 6, record_id="book-a-later", asks=(("0.80", "2.00"),)),
                book("PLAYER-B", 5, record_id="book-b-causal", asks=(("0.50", "2.00"),)),
            ),
        )

        self.assertEqual(result.fills[0].filled_at, DECIDED_AT + timedelta(seconds=5))
        self.assertEqual(result.fills[0].vwap, Decimal("0.40"))

    def test_fill_persists_causal_provenance_and_explicit_outcome(self) -> None:
        """Dropping source/causal fields would make fills and no-fills unreplayable evidence."""
        outside = book("PLAYER-A", 16, record_id="book-a-outside", raw_digest="d" * 64)
        empty = book("PLAYER-A", 5, record_id="book-a-empty", asks=(), raw_digest="e" * 64)
        filled = book(
            "PLAYER-A", 5, record_id="book-a-filled", asks=(("0.40", "2.00"),), raw_digest="f" * 64,
        )
        cases = (
            ("no later book", (), "no_later_book", None),
            ("first later book outside window", (outside,), "book_outside_window", outside),
            ("causal empty depth", (empty,), "empty_depth", empty),
            ("causal full fill", (filled,), "filled", filled),
        )
        for name, evidence, outcome, selected in cases:
            with self.subTest(name=name):
                result = self.broker.simulate(
                    match_id="match-1",
                    transition_digest="c" * 64,
                    decided_at=DECIDED_AT,
                    binding=binding(),
                    requested_quantity=Decimal("1"),
                    books=evidence,
                )
                fill = result.fills[0]
                serialized = json.loads(canonical_json(fill))
                fill_payload = {
                    key: value
                    for key, value in to_primitive(fill).items()
                    if key != "record_id"
                }
                self.assertEqual(
                    fill.record_id, record_id("paper_fill", fill_payload),
                )

                self.assertEqual(fill.market_ticker, "PLAYER-A")
                self.assertEqual(fill.causal_target_at, DECIDED_AT + timedelta(seconds=5))
                self.assertEqual(fill.simulated_latency_ms, 5_000)
                self.assertEqual(fill.staleness_window_ms, 10_000)
                self.assertEqual(fill.outcome.value, outcome)
                self.assertEqual(serialized["market_ticker"], "PLAYER-A")
                self.assertEqual(serialized["causal_target_at"], "2026-08-07T12:00:05.000000Z")
                if selected is None:
                    self.assertIsNone(fill.source_book_id)
                    self.assertIsNone(fill.source_book_raw_digest)
                    self.assertIsNone(serialized["source_book_id"])
                    self.assertIsNone(serialized["source_book_raw_digest"])
                else:
                    self.assertEqual(fill.source_book_id, selected.record_id)
                    self.assertEqual(fill.source_book_raw_digest, selected.raw_digest)
                    self.assertEqual(serialized["source_book_id"], selected.record_id)
                    self.assertEqual(serialized["source_book_raw_digest"], selected.raw_digest)
                    joined = {book_value.record_id: book_value for book_value in evidence}[fill.source_book_id]
                    self.assertEqual(joined.market_ticker, fill.market_ticker)
                    self.assertEqual(joined.raw_digest, fill.source_book_raw_digest)
                    if outcome == "filled":
                        self.assertEqual(fill.depth_walk, (BookLevel(Decimal("0.40"), Decimal("1")),))
                        replay = self.broker.simulate(
                            match_id="match-1",
                            transition_digest="c" * 64,
                            decided_at=DECIDED_AT,
                            binding=binding(),
                            requested_quantity=Decimal("1"),
                            books=(joined,),
                        )
                        self.assertEqual(replay.fills[0], fill)

    def test_partial_outcome_is_explicit(self) -> None:
        """A quantity below the action request must be marked partial, not silently treated as filled."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("2"),
            books=(book("PLAYER-A", 5, record_id="book-a", asks=(("0.40", "1.00"),)),),
        )

        self.assertEqual(result.fills[0].outcome.value, "partial")

    def test_walks_multiple_asks_with_decimal_vwap_and_aggregate_buy_fee(self) -> None:
        """A best-ask-only fill or per-level fee would misstate executable BUY economics."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("2.50"),
            books=(
                book("PLAYER-A", 5, record_id="book-a"),
                book("PLAYER-B", 5, record_id="book-b"),
            ),
        )
        fill = result.fills[0]

        self.assertEqual(fill.quantity, Decimal("2.50"))
        self.assertEqual(fill.depth_walk, (
            BookLevel(Decimal("0.40"), Decimal("1.25")),
            BookLevel(Decimal("0.41"), Decimal("1.25")),
        ))
        self.assertEqual(fill.vwap, Decimal("0.405"))
        self.assertEqual(fill.fee, fee_usd(Decimal("40.5"), Decimal("2.50"), side="BUY"))

    def test_vwap_fee_and_fill_id_ignore_ambient_decimal_context(self) -> None:
        """Using caller Decimal precision would make the same captured execution non-replayable."""
        executions = []
        for precision in (10, 16, 28):
            with localcontext() as context:
                context.prec = precision
                result = self.broker.simulate(
                    match_id="match-1",
                    transition_digest="c" * 64,
                    decided_at=DECIDED_AT,
                    binding=binding(),
                    requested_quantity=Decimal("3"),
                    books=(
                        book("PLAYER-A", 5, record_id="book-a", asks=(("0.40", "1"), ("0.41", "2"))),
                        book("PLAYER-B", 5, record_id="book-b"),
                    ),
                )
                fill = result.fills[0]
                executions.append((fill.vwap, fill.fee, fill.record_id))

        self.assertEqual(executions[0], executions[1])
        self.assertEqual(executions[1], executions[2])
        self.assertEqual(executions[0][0], Decimal("0.4066666666666666666666666667"))
        self.assertEqual(executions[0][1], Decimal("0.0600"))

    def test_depth_cap_and_visible_depth_produce_partial_fills(self) -> None:
        """Ignoring the configured cap or displayed quantity would overstate fill size."""
        broker = PaperBroker(
            latency=timedelta(seconds=5), max_staleness=timedelta(seconds=10), depth_cap=Decimal("1.75"),
        )
        result = broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("3.00"),
            books=(
                book("PLAYER-A", 5, record_id="book-a"),
                book("PLAYER-B", 5, record_id="book-b"),
            ),
        )

        self.assertEqual(result.fills[0].quantity, Decimal("1.75"))
        self.assertEqual(result.fills[0].depth_walk, (
            BookLevel(Decimal("0.40"), Decimal("1.25")),
            BookLevel(Decimal("0.41"), Decimal("0.50")),
        ))

    def test_insufficient_visible_depth_cancels_the_remaining_quantity(self) -> None:
        """Filling the requested clip after visible asks run out would invent unavailable liquidity."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("4.00"),
            books=(
                book("PLAYER-A", 5, record_id="book-a"),
                book("PLAYER-B", 5, record_id="book-b"),
            ),
        )

        self.assertEqual(result.fills[0].quantity, Decimal("3.25"))
        self.assertEqual(result.fills[0].depth_walk, (
            BookLevel(Decimal("0.40"), Decimal("1.25")),
            BookLevel(Decimal("0.41"), Decimal("2.00")),
        ))

    def test_missing_or_stale_book_is_an_explicit_no_fill(self) -> None:
        """Treating stale or absent market evidence as a fill would fabricate execution."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("1"),
            books=(
                book("PLAYER-A", 16, record_id="book-a-stale"),
                book("PLAYER-B", 5, record_id="book-b", asks=()),
            ),
        )

        self.assertEqual(result.fills[0].quantity, Decimal("0"))
        self.assertIsNone(result.fills[0].vwap)
        self.assertEqual(result.fills[0].fee, Decimal("0"))
        self.assertEqual(result.fills[0].depth_walk, ())
        self.assertEqual(result.fills[0].filled_at, DECIDED_AT + timedelta(seconds=5))
        self.assertEqual(result.fills[1].quantity, Decimal("0"))
        self.assertEqual(result.fills[1].filled_at, DECIDED_AT + timedelta(seconds=5))

    def test_buy_sides_are_independent_counterfactuals_without_shared_capital(self) -> None:
        """Sharing one capital/depth budget would make one shadow action suppress the other."""
        result = self.broker.simulate(
            match_id="match-1",
            transition_digest="c" * 64,
            decided_at=DECIDED_AT,
            binding=binding(),
            requested_quantity=Decimal("2"),
            books=(
                book("PLAYER-A", 5, record_id="book-a", asks=(("0.40", "2.00"),)),
                book("PLAYER-B", 5, record_id="book-b", asks=(("0.60", "2.00"),)),
            ),
        )

        self.assertEqual([fill.quantity for fill in result.fills], [Decimal("2"), Decimal("2")])
        self.assertEqual([fill.vwap for fill in result.fills], [Decimal("0.40"), Decimal("0.60")])

    def test_rejects_wrong_ticker_duplicate_and_nonmonotonic_book_evidence(self) -> None:
        """Accepting malformed evidence could bind fills to the wrong or reordered market state."""
        cases = (
            (
                "wrong ticker",
                (book("PLAYER-A", 5, record_id="book-a"), book("OTHER", 5, record_id="book-other")),
            ),
            (
                "duplicate id",
                (book("PLAYER-A", 5, record_id="book-duplicate"), book("PLAYER-A", 6, record_id="book-duplicate")),
            ),
            (
                "nonmonotonic time",
                (book("PLAYER-A", 6, record_id="book-a-later"), book("PLAYER-A", 5, record_id="book-a-earlier")),
            ),
        )
        for name, evidence in cases:
            with self.subTest(name=name), self.assertRaises(PaperBrokerError):
                self.broker.simulate(
                    match_id="match-1",
                    transition_digest="c" * 64,
                    decided_at=DECIDED_AT,
                    binding=binding(),
                    requested_quantity=Decimal("1"),
                    books=evidence,
                )

    def test_transition_digest_must_be_lowercase_sha256_hex(self) -> None:
        """A non-SHA source identity would produce an unverifiable opportunity record."""
        valid = "c" * 64
        self.broker.simulate(
            match_id="match-1", transition_digest=valid, decided_at=DECIDED_AT,
            binding=binding(), requested_quantity=Decimal("1"), books=(),
        )
        invalid_digests = ("z" * 64, "C" * 64, "c" * 63, "c" * 65, 42)
        for invalid in invalid_digests:
            with self.subTest(value=invalid), self.assertRaises(PaperBrokerError):
                self.broker.simulate(
                    match_id="match-1", transition_digest=invalid, decided_at=DECIDED_AT,
                    binding=binding(), requested_quantity=Decimal("1"), books=(),
                )

    def test_module_imports_only_contract_canonical_and_pure_fee_dependencies(self) -> None:
        """Adding a live execution or transport dependency would breach the paper-only boundary."""
        module_path = Path(__file__).parents[2] / "inci_shadow_lab" / "paper_broker.py"
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imported = {
            alias.name.split(".", 1)[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            node.module.split(".", 1)[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0
        )
        self.assertFalse({"executor", "kalshi_client", "safety", "requests", "socket"} & imported)


if __name__ == "__main__":
    unittest.main()
