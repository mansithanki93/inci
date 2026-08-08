from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import unittest
from unittest.mock import patch

from inci_shadow_lab.contracts import (
    Action,
    ActionKind,
    BookLevel,
    Fill,
    FillOutcome,
    MarketBook,
)
from inci_shadow_lab.kalshi_public import (
    KalshiMarket,
    KalshiSettlement,
    SettlementState,
)
from inci_shadow_lab.labels import (
    HorizonLabeler,
    LabelError,
    LabelReason,
    SettlementLabeler,
)


UTC = timezone.utc
DECIDED_AT = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)
FILL_AT = DECIDED_AT + timedelta(seconds=5)
ALL_HORIZONS_DUE_AT = DECIDED_AT + timedelta(seconds=310)
BUY_DIGEST = "a" * 64
SELL_DIGEST = "b" * 64
SETTLEMENT_DIGEST = "c" * 64


def action(kind: ActionKind = ActionKind.BUY_A) -> Action:
    return Action(
        record_id=f"action-{kind.value}",
        opportunity_id="opportunity-1",
        action=kind,
        decided_at=DECIDED_AT,
        requested_quantity=Decimal("3") if kind is not ActionKind.WAIT else Decimal("0"),
    )


def fill(
    *,
    outcome: FillOutcome = FillOutcome.FILLED,
    quantity: Decimal = Decimal("3"),
    vwap: Decimal | None = Decimal("0.40"),
    fee: Decimal = Decimal("0.0600"),
    seconds_after_decision: int = 5,
) -> Fill:
    if quantity == 0:
        vwap = None
        fee = Decimal("0")
    filled_at = DECIDED_AT + timedelta(seconds=seconds_after_decision)
    return Fill(
        record_id="fill-a",
        action_id=action().record_id,
        market_ticker="PLAYER-A",
        source_book_id="buy-book",
        source_book_raw_digest=BUY_DIGEST,
        causal_target_at=filled_at,
        simulated_latency_ms=seconds_after_decision * 1_000,
        staleness_window_ms=10_000,
        outcome=outcome,
        filled_at=filled_at,
        quantity=quantity,
        vwap=vwap,
        fee=fee,
        depth_walk=() if quantity == 0 else (BookLevel(Decimal("0.40"), quantity),),
    )


def book(
    seconds_after_decision: int,
    *,
    record_id: str,
    ticker: str = "PLAYER-A",
    bids: tuple[tuple[str, str], ...] = (("0.60", "1"), ("0.50", "2")),
) -> MarketBook:
    return MarketBook(
        record_id=record_id,
        market_ticker=ticker,
        captured_at=DECIDED_AT + timedelta(seconds=seconds_after_decision),
        bids=tuple(BookLevel(Decimal(price), Decimal(quantity)) for price, quantity in bids),
        asks=(),
        raw_digest=SELL_DIGEST,
    )


def market(
    *,
    record_id: str = "settlement-market",
    ticker: str = "PLAYER-A",
    lifecycle: str = "finalized",
    state: SettlementState = SettlementState.FINALIZED,
    payout: Decimal | None = Decimal("1"),
    settled_at: datetime | None = FILL_AT + timedelta(seconds=600),
    captured_at: datetime = FILL_AT + timedelta(seconds=601),
) -> KalshiMarket:
    return KalshiMarket(
        record_id=record_id,
        market_ticker=ticker,
        event_ticker="EVENT-1",
        lifecycle=lifecycle,
        captured_at=captured_at,
        settlement=KalshiSettlement(state=state, yes_payout=payout, settled_at=settled_at),
        source_digest=SETTLEMENT_DIGEST,
    )


class HorizonLabelerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.labeler = HorizonLabeler(max_lateness=timedelta(seconds=10))

    def test_positive_latency_is_included_inside_decision_clock_horizons(self) -> None:
        """Starting the horizon at the fill would grant delayed execution extra holding time."""
        labels = self.labeler.label(
            actions=(action(),),
            fills=(fill(seconds_after_decision=5),),
            books=(
                book(29, record_id="before-30", bids=(("0.99", "3"),)),
                book(30, record_id="at-30"),
                book(60, record_id="at-60"),
                book(300, record_id="at-300"),
            ),
            as_of=DECIDED_AT + timedelta(seconds=310),
        )

        self.assertEqual([label.source_book_id for label in labels], ["at-30", "at-60", "at-300"])
        self.assertEqual(
            [label.target_at for label in labels],
            [
                DECIDED_AT + timedelta(seconds=30),
                DECIDED_AT + timedelta(seconds=60),
                DECIDED_AT + timedelta(seconds=300),
            ],
        )

    def test_fill_after_target_is_no_fill_for_that_horizon(self) -> None:
        """A future execution cannot be backdated into an earlier decision outcome."""
        labels = self.labeler.label(
            actions=(action(),),
            fills=(fill(seconds_after_decision=31),),
            books=(
                book(60, record_id="at-60"),
                book(300, record_id="at-300"),
            ),
            as_of=DECIDED_AT + timedelta(seconds=310),
        )

        first = labels[0]
        self.assertEqual((first.horizon_seconds, first.target_at), (30, DECIDED_AT + timedelta(seconds=30)))
        self.assertEqual((first.status.value, first.net_pnl), ("no_fill", None))
        self.assertEqual((first.buy_quantity, first.buy_vwap, first.buy_fee), (Decimal("0"), None, Decimal("0")))
        self.assertEqual(
            [(label.horizon_seconds, label.source_book_id) for label in labels[1:]],
            [(60, "at-60"), (300, "at-300")],
        )

    def test_buy_and_wait_finalize_on_the_same_exact_decision_deadline(self) -> None:
        """Using fill time for BUY would make identical choices mature at different times."""
        labels = self.labeler.label(
            actions=(action(), action(ActionKind.WAIT)),
            fills=(fill(seconds_after_decision=5),),
            books=(book(30, record_id="at-30"),),
            as_of=DECIDED_AT + timedelta(seconds=40),
        )

        self.assertEqual(len(labels), 2)
        self.assertEqual([label.horizon_seconds for label in labels], [30, 30])
        self.assertEqual([label.target_at for label in labels], [DECIDED_AT + timedelta(seconds=30)] * 2)

    def test_emits_each_configured_horizon_from_decision_time(self) -> None:
        """Using fill time or skipping horizons would grant execution latency extra holding time."""
        labels = self.labeler.label(actions=(action(),), fills=(fill(),), books=(
            book(29, record_id="before-30", bids=(("0.99", "3"),)),
            book(30, record_id="at-30"),
            book(60, record_id="at-60"),
            book(300, record_id="at-300"),
        ), as_of=ALL_HORIZONS_DUE_AT)

        self.assertEqual([label.horizon_seconds for label in labels], [30, 60, 300])
        self.assertEqual([label.source_book_id for label in labels], ["at-30", "at-60", "at-300"])
        self.assertEqual(labels[0].target_at, DECIDED_AT + timedelta(seconds=30))
        self.assertEqual(labels[0].net_pnl, Decimal("0.2800"))

    def test_hits_bid_depth_and_keeps_partial_exit_explicit(self) -> None:
        """Treating unavailable bid depth as a full exit would fabricate realized P&L."""
        labels = self.labeler.label(actions=(action(),), fills=(fill(),), books=(
            book(30, record_id="partial", bids=(("0.60", "1"), ("0.50", "1"))),
            book(60, record_id="full-60", bids=(("0.60", "3"),)),
            book(300, record_id="full-300", bids=(("0.60", "3"),)),
        ), as_of=ALL_HORIZONS_DUE_AT)
        partial = labels[0]

        self.assertEqual(partial.status.value, "partial")
        self.assertEqual(partial.reason, LabelReason.PARTIAL_LIQUIDATION)
        self.assertIsNone(partial.net_pnl)
        self.assertEqual(partial.realized_pnl, Decimal("0.2200"))
        self.assertEqual(partial.quantity, Decimal("2"))
        self.assertEqual(partial.residual_quantity, Decimal("1"))
        self.assertEqual(partial.sell_vwap, Decimal("0.55"))
        self.assertEqual(partial.sell_depth_walk, (
            BookLevel(Decimal("0.60"), Decimal("1")),
            BookLevel(Decimal("0.50"), Decimal("1")),
        ))
        self.assertEqual(partial.buy_fee, Decimal("0.0600"))
        self.assertEqual(partial.sell_fee, Decimal("0.0400"))

    def test_missing_stale_closed_and_empty_books_are_censored_without_zero_pnl(self) -> None:
        """Replacing missing market evidence, closure, or empty bids with zero biases training targets."""
        missing = self.labeler.label(
            actions=(action(),), fills=(fill(),), books=(), as_of=ALL_HORIZONS_DUE_AT,
        )
        stale = self.labeler.label(actions=(action(),), fills=(fill(),), books=(
            book(41, record_id="late"),
            book(60, record_id="at-60"),
            book(300, record_id="at-300"),
        ), as_of=ALL_HORIZONS_DUE_AT)
        empty = self.labeler.label(actions=(action(),), fills=(fill(),), books=(
            book(30, record_id="empty", bids=()),
            book(60, record_id="at-60"),
            book(300, record_id="at-300"),
        ), as_of=ALL_HORIZONS_DUE_AT)
        closed = self.labeler.label(
            actions=(action(),), fills=(fill(),), books=(),
            markets=(market(
                lifecycle="closed", state=SettlementState.UNRESOLVED, payout=None, settled_at=None,
                captured_at=DECIDED_AT + timedelta(seconds=30),
            ),),
            as_of=ALL_HORIZONS_DUE_AT,
        )

        self.assertEqual((missing[0].status.value, missing[0].reason.value, missing[0].net_pnl), ("censored", "capture_gap", None))
        self.assertEqual((stale[0].status.value, stale[0].reason.value, stale[0].net_pnl), ("censored", "book_outside_window", None))
        self.assertEqual((empty[0].status.value, empty[0].reason.value, empty[0].net_pnl), ("censored", "empty_bid_depth", None))
        self.assertEqual((closed[0].status.value, closed[0].reason.value, closed[0].net_pnl), ("censored", "market_closed", None))
        self.assertEqual(
            (closed[0].closure_market_id, closed[0].closure_market_raw_digest,
             closed[0].closure_market_lifecycle, closed[0].closure_market_captured_at),
            ("settlement-market", SETTLEMENT_DIGEST, "closed", DECIDED_AT + timedelta(seconds=30)),
        )

    def test_closure_evidence_must_be_known_by_the_horizon_and_may_have_lifecycle_revisions(self) -> None:
        """A later closed snapshot cannot censor an earlier target, but an on-time revision can."""
        future = self.labeler.label(
            actions=(action(),), fills=(fill(),), books=(),
            markets=(market(lifecycle="closed", state=SettlementState.UNRESOLVED, payout=None, settled_at=None),),
            as_of=ALL_HORIZONS_DUE_AT,
        )
        revised = self.labeler.label(
            actions=(action(),), fills=(fill(),), books=(),
            markets=(
                market(
                    record_id="market-active", lifecycle="active", state=SettlementState.UNRESOLVED,
                    payout=None, settled_at=None, captured_at=DECIDED_AT + timedelta(seconds=20),
                ),
                market(
                    record_id="market-closed", lifecycle="closed", state=SettlementState.UNRESOLVED,
                    payout=None, settled_at=None, captured_at=DECIDED_AT + timedelta(seconds=30),
                ),
            ),
            as_of=ALL_HORIZONS_DUE_AT,
        )

        self.assertEqual((future[0].reason, future[0].closure_market_id), (LabelReason.CAPTURE_GAP, None))
        self.assertEqual((revised[0].reason, revised[0].closure_market_id), (LabelReason.MARKET_CLOSED, "market-closed"))

    def test_finalized_settlement_can_prove_causal_closure_and_market_stream_must_be_ordered(self) -> None:
        """A final timestamp can prove closure by target, while reordered or duplicate snapshots are ambiguous."""
        finalized = self.labeler.label(
            actions=(action(),), fills=(fill(),), books=(),
            markets=(market(
                lifecycle="finalized", state=SettlementState.FINALIZED, payout=Decimal("1"),
                settled_at=DECIDED_AT + timedelta(seconds=30), captured_at=DECIDED_AT + timedelta(seconds=35),
            ),),
            as_of=ALL_HORIZONS_DUE_AT,
        )
        invalid_streams = (
            (
                market(record_id="market-later", lifecycle="closed", state=SettlementState.UNRESOLVED, payout=None, settled_at=None, captured_at=DECIDED_AT + timedelta(seconds=30)),
                market(record_id="market-earlier", lifecycle="active", state=SettlementState.UNRESOLVED, payout=None, settled_at=None, captured_at=DECIDED_AT + timedelta(seconds=20)),
            ),
            (
                market(record_id="market-duplicate", lifecycle="active", state=SettlementState.UNRESOLVED, payout=None, settled_at=None, captured_at=DECIDED_AT + timedelta(seconds=20)),
                market(record_id="market-duplicate", lifecycle="closed", state=SettlementState.UNRESOLVED, payout=None, settled_at=None, captured_at=DECIDED_AT + timedelta(seconds=30)),
            ),
        )

        self.assertEqual((finalized[0].reason, finalized[0].closure_market_id), (LabelReason.MARKET_CLOSED, "settlement-market"))
        for markets in invalid_streams:
            with self.subTest(markets=markets), self.assertRaises(LabelError):
                self.labeler.label(
                    actions=(action(),), fills=(fill(),), books=(), markets=markets,
                    as_of=ALL_HORIZONS_DUE_AT,
                )

    def test_no_fill_and_wait_do_not_create_a_fake_exit(self) -> None:
        """Converting an unfilled BUY or WAIT into a priced exit misstates action outcomes."""
        no_fill = fill(outcome=FillOutcome.EMPTY_DEPTH, quantity=Decimal("0"))
        labels = self.labeler.label(
            actions=(action(), action(ActionKind.WAIT)),
            fills=(no_fill,),
            books=(book(30, record_id="at-30"), book(60, record_id="at-60"), book(300, record_id="at-300")),
            as_of=ALL_HORIZONS_DUE_AT,
        )

        self.assertEqual([(label.status.value, label.net_pnl, label.reason.value) for label in labels[:3]], [
            ("no_fill", None, "empty_depth"),
            ("no_fill", None, "empty_depth"),
            ("no_fill", None, "empty_depth"),
        ])
        self.assertEqual([(label.status.value, label.net_pnl, label.source_book_id) for label in labels[3:]], [
            ("available", Decimal("0"), None),
            ("available", Decimal("0"), None),
            ("available", Decimal("0"), None),
        ])

    def test_rejects_duplicate_nonmonotonic_wrong_or_unjoined_evidence(self) -> None:
        """Ambiguous or mismatched evidence cannot safely be selected for a deterministic label."""
        valid = (book(30, record_id="at-30"), book(60, record_id="at-60"), book(300, record_id="at-300"))
        bad_inputs = (
            valid + (book(301, record_id="at-300"),),
            (book(60, record_id="at-60"), book(30, record_id="at-30"), book(300, record_id="at-300")),
            valid + (book(30, record_id="wrong", ticker="PLAYER-B"),),
        )
        for books in bad_inputs:
            with self.subTest(books=books), self.assertRaises(LabelError):
                self.labeler.label(
                    actions=(action(),), fills=(fill(),), books=books,
                    as_of=ALL_HORIZONS_DUE_AT,
                )

    def test_label_ids_and_pinned_decimal_economics_ignore_ambient_context(self) -> None:
        """Caller Decimal precision must not change replayed records or exact fee-inclusive P&L."""
        observed = []
        for precision in (10, 16, 28):
            with localcontext() as context:
                context.prec = precision
                labels = self.labeler.label(actions=(action(),), fills=(fill(),), books=(
                    book(30, record_id="at-30", bids=(("0.61", "3"),)),
                    book(60, record_id="at-60", bids=(("0.61", "3"),)),
                    book(300, record_id="at-300", bids=(("0.61", "3"),)),
                ), as_of=ALL_HORIZONS_DUE_AT)
                observed.append((labels[0].record_id, labels[0].net_pnl, labels[0].sell_fee))
        self.assertEqual(observed[0], observed[1])
        self.assertEqual(observed[1], observed[2])
        self.assertEqual(observed[0][1:], (Decimal("0.5200"), Decimal("0.0500")))

    def test_wait_label_id_includes_the_lateness_window(self) -> None:
        """Different persisted window evidence must not collide under one append-only record ID."""
        short = HorizonLabeler(max_lateness=timedelta(seconds=1)).label(
            actions=(action(ActionKind.WAIT),), fills=(), books=(),
            as_of=DECIDED_AT + timedelta(seconds=399),
        )
        long = HorizonLabeler(max_lateness=timedelta(seconds=99)).label(
            actions=(action(ActionKind.WAIT),), fills=(), books=(),
            as_of=DECIDED_AT + timedelta(seconds=399),
        )
        self.assertNotEqual(short[0].record_id, long[0].record_id)

    def test_early_calls_do_not_finalize_any_label_status(self) -> None:
        """A pre-deadline call must not persist an outcome that later evidence could change."""
        before_first_deadline = DECIDED_AT + timedelta(seconds=39)
        filled_books = (
            book(30, record_id="partial", bids=(("0.60", "1"),)),
            book(60, record_id="at-60"),
            book(300, record_id="at-300"),
        )
        cases = (
            ((action(),), (fill(),), filled_books),
            ((action(),), (fill(),), ()),
            ((action(),), (fill(outcome=FillOutcome.EMPTY_DEPTH, quantity=Decimal("0")),), ()),
            ((action(ActionKind.WAIT),), (), ()),
        )

        for actions, fills, books in cases:
            with self.subTest(actions=actions, fills=fills, books=books):
                try:
                    labels = self.labeler.label(
                        actions=actions, fills=fills, books=books, as_of=before_first_deadline,
                    )
                except TypeError as exc:
                    self.fail(f"label() lacks the required as_of cutoff: {exc}")
                self.assertEqual(labels, ())

    def test_mixed_due_horizons_return_only_due_rows(self) -> None:
        """Finalizing 300 seconds while only 30/60 are due leaks future evidence into training."""
        labels = self.labeler.label(
            actions=(action(),),
            fills=(fill(),),
            books=(
                book(30, record_id="at-30"),
                book(60, record_id="at-60"),
                book(300, record_id="at-300"),
            ),
            as_of=DECIDED_AT + timedelta(seconds=70),
        )

        self.assertEqual([label.horizon_seconds for label in labels], [30, 60])
        self.assertEqual([label.source_book_id for label in labels], ["at-30", "at-60"])

    def test_explicit_aware_as_of_controls_finalization_without_an_ambient_clock(self) -> None:
        """Replays must depend only on their supplied clock, never wall-clock execution time."""
        class NoAmbientClock(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[no-untyped-def]
                raise AssertionError("ambient clock used")

        books = (
            book(30, record_id="at-30"),
            book(60, record_id="at-60"),
            book(300, record_id="at-300"),
        )
        before_due = NoAmbientClock(2026, 8, 7, 12, 0, 39, tzinfo=UTC)
        after_due = NoAmbientClock(2026, 8, 7, 12, 0, 45, tzinfo=UTC)

        with patch("inci_shadow_lab.labels.datetime", NoAmbientClock):
            self.assertEqual(
                self.labeler.label(actions=(action(),), fills=(fill(),), books=books, as_of=before_due),
                (),
            )
            labels = self.labeler.label(
                actions=(action(),), fills=(fill(),), books=books, as_of=after_due,
            )

        self.assertEqual([label.horizon_seconds for label in labels], [30])

    def test_as_of_must_be_an_aware_datetime(self) -> None:
        """Naive or non-datetime cutoffs make due-horizon comparisons host-dependent."""
        invalid = (datetime(2026, 8, 7, 12, 0), "2026-08-07T12:00:00Z")
        for as_of in invalid:
            with self.subTest(as_of=as_of), self.assertRaises(LabelError):
                self.labeler.label(actions=(action(),), fills=(fill(),), books=(), as_of=as_of)  # type: ignore[arg-type]


class SettlementLabelerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.labeler = SettlementLabeler()

    def test_finalized_winner_and_loser_preserve_exact_entry_economics(self) -> None:
        """Using a closing price instead of the recorded entry would corrupt settlement P&L."""
        winner = self.labeler.reconcile(actions=(action(),), fills=(fill(),), markets=(market(),))[0]
        loser = self.labeler.reconcile(
            actions=(action(),), fills=(fill(),),
            markets=(market(payout=Decimal("0")),),
        )[0]

        self.assertEqual((winner.status.value, winner.net_pnl), ("available", Decimal("1.7400")))
        self.assertEqual((loser.status.value, loser.net_pnl), ("available", Decimal("-1.2600")))
        self.assertEqual(winner.buy_fee, Decimal("0.0600"))
        self.assertEqual(winner.payout, Decimal("1"))
        self.assertEqual(winner.source_market_id, "settlement-market")
        self.assertEqual(winner.source_market_raw_digest, SETTLEMENT_DIGEST)

    def test_void_unresolved_no_fill_and_wait_have_explicit_non_fabricated_results(self) -> None:
        """Pending or void public state must not be projected into a binary settlement payout."""
        unresolved = self.labeler.reconcile(
            actions=(action(),), fills=(fill(),),
            markets=(market(lifecycle="closed", state=SettlementState.UNRESOLVED, payout=None, settled_at=None),),
        )[0]
        void = self.labeler.reconcile(
            actions=(action(),), fills=(fill(),),
            markets=(market(state=SettlementState.VOID, payout=None),),
        )[0]
        no_fill = self.labeler.reconcile(
            actions=(action(),), fills=(fill(outcome=FillOutcome.EMPTY_DEPTH, quantity=Decimal("0")),), markets=(market(),),
        )[0]
        wait = self.labeler.reconcile(actions=(action(ActionKind.WAIT),), fills=(), markets=())[0]

        self.assertEqual((unresolved.status.value, unresolved.net_pnl), ("unresolved", None))
        self.assertEqual(
            (unresolved.source_market_id, unresolved.source_market_raw_digest, unresolved.settled_at),
            ("settlement-market", SETTLEMENT_DIGEST, None),
        )
        self.assertEqual((void.status.value, void.net_pnl), ("void", None))
        self.assertEqual((no_fill.status.value, no_fill.net_pnl), ("no_fill", None))
        self.assertEqual((wait.status.value, wait.net_pnl, wait.source_market_id), ("available", Decimal("0"), None))

    def test_reconciliation_is_idempotent_and_rejects_contradictory_identity_or_time(self) -> None:
        """A mismatched or pre-fill finalization cannot authoritatively settle this filled contract."""
        first = self.labeler.reconcile(actions=(action(),), fills=(fill(),), markets=(market(),))
        second = self.labeler.reconcile(actions=(action(),), fills=(fill(),), markets=(market(),))
        self.assertEqual(first, second)
        bad_markets = (
            (market(ticker="PLAYER-B"),),
            (market(settled_at=FILL_AT - timedelta(seconds=1)),),
            (market(payout=Decimal("0.50")),),
            (market(state=SettlementState.VOID, payout=None, settled_at=FILL_AT - timedelta(seconds=1)),),
            (market(), market()),
        )
        for markets in bad_markets:
            with self.subTest(markets=markets), self.assertRaises(LabelError):
                self.labeler.reconcile(actions=(action(),), fills=(fill(),), markets=markets)


if __name__ == "__main__":
    unittest.main()
