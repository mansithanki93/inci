"""Pure delayed-IOC paper execution over captured market-book evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
import re

from fees import fee_usd

from .canonical import record_id
from .contracts import Action, ActionKind, Binding, BookLevel, Fill, FillOutcome, MarketBook


_ZERO = Decimal("0")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
# Paper economics are rounded under this pinned context, independent of callers.
_ECONOMICS_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)


class PaperBrokerError(ValueError):
    """Raised when paper-execution inputs cannot safely become evidence."""


@dataclass(frozen=True, slots=True)
class PaperOpportunity:
    """The three counterfactual actions and their two simulated BUY outcomes."""

    opportunity_id: str
    actions: tuple[Action, Action, Action]
    fills: tuple[Fill, Fill]


class PaperBroker:
    """Price independent BUY_A and BUY_B delayed-IOC counterfactuals."""

    __slots__ = ("_depth_cap", "_latency", "_max_staleness")

    def __init__(
        self,
        *,
        latency: timedelta,
        max_staleness: timedelta,
        depth_cap: Decimal | None = None,
    ) -> None:
        self._latency = _duration(latency, "latency", allow_zero=True)
        self._max_staleness = _duration(max_staleness, "max_staleness", allow_zero=True)
        if depth_cap is not None:
            if not isinstance(depth_cap, Decimal) or not depth_cap.is_finite() or depth_cap <= _ZERO:
                raise PaperBrokerError("depth_cap_invalid")
        self._depth_cap = depth_cap

    def simulate(
        self,
        *,
        match_id: str,
        transition_digest: str,
        decided_at: datetime,
        binding: Binding,
        requested_quantity: Decimal,
        books: tuple[MarketBook, ...],
    ) -> PaperOpportunity:
        """Create all actions and simulate each BUY against causal captured books."""
        if type(match_id) is not str or not match_id:
            raise PaperBrokerError("match_id_invalid")
        if type(transition_digest) is not str or _SHA256.fullmatch(transition_digest) is None:
            raise PaperBrokerError("transition_digest_invalid")
        if not isinstance(binding, Binding) or binding.match_id != match_id:
            raise PaperBrokerError("binding_invalid")
        if not isinstance(requested_quantity, Decimal) or not requested_quantity.is_finite() or requested_quantity <= _ZERO:
            raise PaperBrokerError("requested_quantity_invalid")
        if type(books) is not tuple:
            raise PaperBrokerError("books_must_be_tuple")

        opportunity_id = record_id("paper_opportunity", {
            "match_id": match_id,
            "transition_digest": transition_digest,
            "decided_at": decided_at,
            "binding_digest": binding.reviewed_digest,
            "requested_quantity": requested_quantity,
        })
        actions = self._actions(opportunity_id, decided_at, requested_quantity)
        target_at = actions[0].decided_at + self._latency
        self._validate_books(books, binding)
        fills = (
            self._fill(actions[0], binding.player_a_ticker, books, target_at),
            self._fill(actions[1], binding.player_b_ticker, books, target_at),
        )
        return PaperOpportunity(opportunity_id=opportunity_id, actions=actions, fills=fills)

    @staticmethod
    def _actions(
        opportunity_id: str,
        decided_at: datetime,
        requested_quantity: Decimal,
    ) -> tuple[Action, Action, Action]:
        actions: list[Action] = []
        for kind, quantity in (
            (ActionKind.BUY_A, requested_quantity),
            (ActionKind.BUY_B, requested_quantity),
            (ActionKind.WAIT, _ZERO),
        ):
            action_id = record_id("paper_action", {
                "opportunity_id": opportunity_id,
                "action": kind,
            })
            actions.append(Action(
                record_id=action_id,
                opportunity_id=opportunity_id,
                action=kind,
                decided_at=decided_at,
                requested_quantity=quantity,
            ))
        return (actions[0], actions[1], actions[2])

    @staticmethod
    def _validate_books(books: tuple[MarketBook, ...], binding: Binding) -> None:
        allowed_tickers = frozenset((binding.player_a_ticker, binding.player_b_ticker))
        record_ids: set[str] = set()
        previous_at: dict[str, datetime] = {}
        for book in books:
            if not isinstance(book, MarketBook):
                raise PaperBrokerError("book_invalid")
            if book.market_ticker not in allowed_tickers:
                raise PaperBrokerError("book_ticker_invalid")
            if book.record_id in record_ids:
                raise PaperBrokerError("book_duplicate")
            record_ids.add(book.record_id)
            prior = previous_at.get(book.market_ticker)
            if prior is not None and book.captured_at <= prior:
                raise PaperBrokerError("book_nonmonotonic")
            previous_at[book.market_ticker] = book.captured_at

    def _fill(
        self,
        action: Action,
        ticker: str,
        books: tuple[MarketBook, ...],
        target_at: datetime,
    ) -> Fill:
        selected, no_fill_outcome = self._first_causal_book(ticker, books, target_at)
        if no_fill_outcome is not None:
            return self._no_fill(action, ticker, target_at, selected, no_fill_outcome)
        assert selected is not None

        cap = action.requested_quantity
        if self._depth_cap is not None:
            cap = min(cap, self._depth_cap)
        depth_walk, quantity, vwap = _walk_asks(selected.asks, cap)
        if quantity == _ZERO:
            return self._no_fill(action, ticker, target_at, selected, FillOutcome.EMPTY_DEPTH)
        assert vwap is not None
        with localcontext(_ECONOMICS_CONTEXT):
            fee = fee_usd(vwap * Decimal("100"), quantity, side="BUY")
        outcome = FillOutcome.FILLED if quantity == action.requested_quantity else FillOutcome.PARTIAL
        fill_id = record_id("paper_fill", {
            "action_id": action.record_id,
            "market_ticker": ticker,
            "source_book_id": selected.record_id,
            "source_book_raw_digest": selected.raw_digest,
            "causal_target_at": target_at,
            "simulated_latency_ms": _milliseconds(self._latency),
            "staleness_window_ms": _milliseconds(self._max_staleness),
            "outcome": outcome,
            "filled_at": selected.captured_at,
            "quantity": quantity,
            "vwap": vwap,
            "fee": fee,
            "depth_walk": depth_walk,
        })
        return Fill(
            record_id=fill_id,
            action_id=action.record_id,
            market_ticker=ticker,
            source_book_id=selected.record_id,
            source_book_raw_digest=selected.raw_digest,
            causal_target_at=target_at,
            simulated_latency_ms=_milliseconds(self._latency),
            staleness_window_ms=_milliseconds(self._max_staleness),
            outcome=outcome,
            filled_at=selected.captured_at,
            quantity=quantity,
            vwap=vwap,
            fee=fee,
            depth_walk=depth_walk,
        )

    def _first_causal_book(
        self,
        ticker: str,
        books: tuple[MarketBook, ...],
        target_at: datetime,
    ) -> tuple[MarketBook | None, FillOutcome | None]:
        latest_at = target_at + self._max_staleness
        for book in books:
            if book.market_ticker != ticker:
                continue
            if book.captured_at < target_at:
                continue
            if book.captured_at > latest_at:
                return book, FillOutcome.BOOK_OUTSIDE_WINDOW
            return book, None
        return None, FillOutcome.NO_LATER_BOOK

    def _no_fill(
        self,
        action: Action,
        ticker: str,
        target_at: datetime,
        selected: MarketBook | None,
        outcome: FillOutcome,
    ) -> Fill:
        fill_id = record_id("paper_fill", {
            "action_id": action.record_id,
            "market_ticker": ticker,
            "source_book_id": None if selected is None else selected.record_id,
            "source_book_raw_digest": None if selected is None else selected.raw_digest,
            "causal_target_at": target_at,
            "simulated_latency_ms": _milliseconds(self._latency),
            "staleness_window_ms": _milliseconds(self._max_staleness),
            "outcome": outcome,
            "filled_at": target_at,
            "quantity": _ZERO,
        })
        return Fill(
            record_id=fill_id,
            action_id=action.record_id,
            market_ticker=ticker,
            source_book_id=None if selected is None else selected.record_id,
            source_book_raw_digest=None if selected is None else selected.raw_digest,
            causal_target_at=target_at,
            simulated_latency_ms=_milliseconds(self._latency),
            staleness_window_ms=_milliseconds(self._max_staleness),
            outcome=outcome,
            filled_at=target_at,
            quantity=_ZERO,
            vwap=None,
            fee=_ZERO,
            depth_walk=(),
        )


def _duration(value: object, name: str, *, allow_zero: bool) -> timedelta:
    if (
        not isinstance(value, timedelta)
        or value < timedelta(0)
        or (not allow_zero and value == timedelta(0))
        or value.microseconds % 1_000 != 0
    ):
        raise PaperBrokerError(f"{name}_invalid")
    return value


def _milliseconds(value: timedelta) -> int:
    return ((value.days * 86_400 + value.seconds) * 1_000) + (value.microseconds // 1_000)


def _walk_asks(asks: tuple[BookLevel, ...], limit: Decimal) -> tuple[tuple[BookLevel, ...], Decimal, Decimal | None]:
    """Consume visible asks in price order, returning exact consumed levels and VWAP."""
    with localcontext(_ECONOMICS_CONTEXT):
        remaining = limit
        notional = _ZERO
        depth_walk: list[BookLevel] = []
        for level in asks:
            if remaining == _ZERO:
                break
            taken = min(remaining, level.quantity)
            if taken == _ZERO:
                continue
            depth_walk.append(BookLevel(price=level.price, quantity=taken))
            notional += level.price * taken
            remaining -= taken
        quantity = limit - remaining
        if quantity == _ZERO:
            return (), _ZERO, None
        return tuple(depth_walk), quantity, +(notional / quantity)
