"""Pure, causal horizon and authoritative-settlement labels for paper actions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from fees import fee_usd

from .canonical import record_id
from .contracts import (
    Action,
    ActionKind,
    BookLevel,
    Fill,
    FillOutcome,
    HorizonLabel,
    LabelReason,
    LabelStatus,
    MarketBook,
    SettlementLabel,
)
from .kalshi_public import KalshiMarket, SettlementState


_ZERO = Decimal("0")
_HORIZONS = (30, 60, 300)
_ECONOMICS_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)


class LabelError(ValueError):
    """Raised when evidence cannot safely become a deterministic label."""


def _milliseconds(value: timedelta) -> int:
    return ((value.days * 86_400 + value.seconds) * 1_000) + (value.microseconds // 1_000)


def _duration(value: object, name: str) -> timedelta:
    if not isinstance(value, timedelta) or value < timedelta(0) or value.microseconds % 1_000 != 0:
        raise LabelError(f"{name}_invalid")
    return value


def _aware(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise LabelError(f"{name}_must_be_aware")
    return value.astimezone(timezone.utc)


def _walk_bids(bids: tuple[BookLevel, ...], limit: Decimal) -> tuple[tuple[BookLevel, ...], Decimal, Decimal | None]:
    """Consume visible bids in descending-price order under pinned arithmetic."""
    with localcontext(_ECONOMICS_CONTEXT):
        remaining = limit
        proceeds = _ZERO
        depth_walk: list[BookLevel] = []
        for level in bids:
            if remaining == _ZERO:
                break
            taken = min(remaining, level.quantity)
            if taken == _ZERO:
                continue
            depth_walk.append(BookLevel(price=level.price, quantity=taken))
            proceeds += level.price * taken
            remaining -= taken
        quantity = limit - remaining
        if quantity == _ZERO:
            return (), _ZERO, None
        return tuple(depth_walk), quantity, +(proceeds / quantity)


def _fill_reason(outcome: FillOutcome) -> LabelReason:
    return {
        FillOutcome.NO_LATER_BOOK: LabelReason.NO_LATER_BOOK,
        FillOutcome.BOOK_OUTSIDE_WINDOW: LabelReason.BOOK_OUTSIDE_WINDOW,
        FillOutcome.EMPTY_DEPTH: LabelReason.EMPTY_DEPTH,
    }[outcome]


class _Evidence:
    @staticmethod
    def actions(actions: object, fills: object) -> tuple[tuple[Action, ...], dict[str, Fill]]:
        if type(actions) is not tuple or not actions:
            raise LabelError("actions_invalid")
        if type(fills) is not tuple:
            raise LabelError("fills_must_be_tuple")
        action_ids: set[str] = set()
        accepted: list[Action] = []
        for item in actions:
            if not isinstance(item, Action) or item.record_id in action_ids:
                raise LabelError("action_invalid")
            action_ids.add(item.record_id)
            accepted.append(item)
        joined: dict[str, Fill] = {}
        for item in fills:
            if not isinstance(item, Fill) or item.action_id not in action_ids or item.action_id in joined:
                raise LabelError("fill_invalid")
            owner = next(action for action in accepted if action.record_id == item.action_id)
            if owner.action is ActionKind.WAIT:
                raise LabelError("wait_fill_invalid")
            joined[item.action_id] = item
        if any(item.action is not ActionKind.WAIT and item.record_id not in joined for item in accepted):
            raise LabelError("fill_missing")
        return tuple(accepted), joined

    @staticmethod
    def books(books: object, tickers: frozenset[str]) -> tuple[MarketBook, ...]:
        if type(books) is not tuple:
            raise LabelError("books_must_be_tuple")
        record_ids: set[str] = set()
        previous: dict[str, object] = {}
        accepted: list[MarketBook] = []
        for item in books:
            if not isinstance(item, MarketBook) or item.market_ticker not in tickers:
                raise LabelError("book_invalid")
            if item.record_id in record_ids:
                raise LabelError("book_duplicate")
            record_ids.add(item.record_id)
            prior = previous.get(item.market_ticker)
            if prior is not None and item.captured_at <= prior:
                raise LabelError("book_nonmonotonic")
            previous[item.market_ticker] = item.captured_at
            accepted.append(item)
        return tuple(accepted)

    @staticmethod
    def markets(markets: object, tickers: frozenset[str]) -> tuple[KalshiMarket, ...]:
        if type(markets) is not tuple:
            raise LabelError("markets_must_be_tuple")
        record_ids: set[str] = set()
        previous: dict[str, datetime] = {}
        accepted: list[KalshiMarket] = []
        for item in markets:
            if not isinstance(item, KalshiMarket) or item.market_ticker not in tickers:
                raise LabelError("market_invalid")
            if item.record_id in record_ids:
                raise LabelError("market_duplicate")
            record_ids.add(item.record_id)
            prior = previous.get(item.market_ticker)
            if prior is not None and item.captured_at <= prior:
                raise LabelError("market_nonmonotonic")
            previous[item.market_ticker] = item.captured_at
            accepted.append(item)
        return tuple(accepted)


class HorizonLabeler:
    """Label every action at fixed post-decision horizons using only causal books."""

    __slots__ = ("_max_lateness",)

    def __init__(self, *, max_lateness: timedelta) -> None:
        self._max_lateness = _duration(max_lateness, "max_lateness")

    def label(
        self,
        *,
        actions: tuple[Action, ...],
        fills: tuple[Fill, ...],
        books: tuple[MarketBook, ...],
        as_of: datetime,
        markets: tuple[KalshiMarket, ...] = (),
    ) -> tuple[HorizonLabel, ...]:
        cutoff = _aware(as_of, "as_of")
        accepted_actions, by_action = _Evidence.actions(actions, fills)
        tickers = frozenset(fill.market_ticker for fill in by_action.values())
        accepted_books = _Evidence.books(books, tickers)
        accepted_markets = _Evidence.markets(markets, tickers)
        labels: list[HorizonLabel] = []
        for item in accepted_actions:
            if item.action is ActionKind.WAIT:
                labels.extend(
                    self._wait(item, horizon)
                    for horizon in _HORIZONS
                    if item.decided_at + timedelta(seconds=horizon) + self._max_lateness <= cutoff
                )
                continue
            fill = by_action[item.record_id]
            labels.extend(
                self._for_fill(item, fill, horizon, accepted_books, accepted_markets)
                for horizon in _HORIZONS
                if item.decided_at + timedelta(seconds=horizon) + self._max_lateness <= cutoff
            )
        return tuple(labels)

    def _wait(self, action: Action, horizon: int) -> HorizonLabel:
        target_at = action.decided_at + timedelta(seconds=horizon)
        payload = {
            "action_id": action.record_id, "horizon_seconds": horizon, "status": LabelStatus.AVAILABLE,
            "reason": LabelReason.WAIT, "target_at": target_at,
            "max_lateness_ms": _milliseconds(self._max_lateness),
        }
        return HorizonLabel(
            record_id=record_id("horizon_label", payload), action_id=action.record_id, market_ticker=None,
            horizon_seconds=horizon, status=LabelStatus.AVAILABLE, reason=LabelReason.WAIT,
            target_at=target_at, max_lateness_ms=_milliseconds(self._max_lateness), source_book_id=None,
            source_book_raw_digest=None, closure_market_id=None, closure_market_raw_digest=None,
            closure_market_lifecycle=None, closure_market_captured_at=None, buy_quantity=_ZERO, buy_vwap=None, buy_fee=_ZERO,
            quantity=_ZERO, residual_quantity=_ZERO, sell_vwap=None, sell_fee=None, sell_depth_walk=(),
            realized_pnl=_ZERO, net_pnl=_ZERO, labeled_at=target_at,
        )

    def _for_fill(
        self,
        action: Action,
        fill: Fill,
        horizon: int,
        books: tuple[MarketBook, ...],
        markets: tuple[KalshiMarket, ...],
    ) -> HorizonLabel:
        target_at = action.decided_at + timedelta(seconds=horizon)
        if fill.quantity == _ZERO:
            return self._unpriced(action, fill, horizon, target_at, LabelStatus.NO_FILL, _fill_reason(fill.outcome))
        if fill.filled_at > target_at:
            return self._record(
                action=action, fill=fill, horizon=horizon, target_at=target_at,
                status=LabelStatus.NO_FILL, reason=LabelReason.BOOK_OUTSIDE_WINDOW,
                source_book=None, quantity=_ZERO, residual_quantity=_ZERO, sell_vwap=None,
                sell_fee=None, depth_walk=(), realized_pnl=None, net_pnl=None,
                include_fill=False,
            )
        selected, reason = self._first_book(fill.market_ticker, books, target_at)
        if selected is None:
            closed_market = self._closed(fill.market_ticker, markets, target_at)
            if closed_market is not None:
                reason = LabelReason.MARKET_CLOSED
            return self._unpriced(action, fill, horizon, target_at, LabelStatus.CENSORED, reason, closure_market=closed_market)
        if reason is not None:
            return self._unpriced(action, fill, horizon, target_at, LabelStatus.CENSORED, reason, selected)
        depth_walk, quantity, sell_vwap = _walk_bids(selected.bids, fill.quantity)
        if quantity == _ZERO:
            return self._unpriced(action, fill, horizon, target_at, LabelStatus.CENSORED, LabelReason.EMPTY_BID_DEPTH, selected)
        assert sell_vwap is not None and fill.vwap is not None
        with localcontext(_ECONOMICS_CONTEXT):
            sell_fee = fee_usd(sell_vwap * Decimal("100"), quantity, side="SELL")
            proceeds = sell_vwap * quantity
            allocated_buy_cost = fill.vwap * quantity
            allocated_buy_fee = +(fill.fee * quantity / fill.quantity)
            realized = +(proceeds - allocated_buy_cost - allocated_buy_fee - sell_fee)
            residual = fill.quantity - quantity
            status = LabelStatus.AVAILABLE if residual == _ZERO else LabelStatus.PARTIAL
            label_reason = LabelReason.FILLED if residual == _ZERO else LabelReason.PARTIAL_LIQUIDATION
            net_pnl = realized if residual == _ZERO else None
        return self._record(
            action=action, fill=fill, horizon=horizon, target_at=target_at, status=status, reason=label_reason,
            source_book=selected, quantity=quantity, residual_quantity=residual, sell_vwap=sell_vwap,
            sell_fee=sell_fee, depth_walk=depth_walk, realized_pnl=realized, net_pnl=net_pnl,
        )

    def _first_book(
        self, ticker: str, books: tuple[MarketBook, ...], target_at: datetime,
    ) -> tuple[MarketBook | None, LabelReason | None]:
        latest_at = target_at + self._max_lateness
        for item in books:
            if item.market_ticker != ticker or item.captured_at < target_at:
                continue
            if item.captured_at > latest_at:
                return item, LabelReason.BOOK_OUTSIDE_WINDOW
            return item, None
        return None, LabelReason.CAPTURE_GAP

    def _closed(self, ticker: str, markets: tuple[KalshiMarket, ...], target_at: datetime) -> KalshiMarket | None:
        """Return only evidence which proves the market was closed by this target."""
        latest_at = target_at + self._max_lateness
        selected: KalshiMarket | None = None
        for item in markets:
            if item.market_ticker != ticker or item.captured_at > latest_at:
                continue
            lifecycle_closed = item.lifecycle in {"closed", "determined", "disputed", "amended"} and item.captured_at <= target_at
            settled_closed = (
                item.settlement.state in {SettlementState.FINALIZED, SettlementState.VOID}
                and item.settlement.settled_at is not None
                and item.settlement.settled_at <= target_at
            )
            if lifecycle_closed or settled_closed:
                selected = item
        return selected

    def _unpriced(
        self, action: Action, fill: Fill, horizon: int, target_at: datetime, status: LabelStatus,
        reason: LabelReason | None, source_book: MarketBook | None = None, closure_market: KalshiMarket | None = None,
    ) -> HorizonLabel:
        assert reason is not None
        return self._record(
            action=action, fill=fill, horizon=horizon, target_at=target_at, status=status, reason=reason,
            source_book=source_book, quantity=_ZERO, residual_quantity=fill.quantity, sell_vwap=None,
            sell_fee=None, depth_walk=(), realized_pnl=None, net_pnl=None, closure_market=closure_market,
        )

    def _record(
        self, *, action: Action, fill: Fill, horizon: int, target_at: datetime, status: LabelStatus,
        reason: LabelReason, source_book: MarketBook | None, quantity: Decimal, residual_quantity: Decimal,
        sell_vwap: Decimal | None, sell_fee: Decimal | None, depth_walk: tuple[BookLevel, ...],
        realized_pnl: Decimal | None, net_pnl: Decimal | None, closure_market: KalshiMarket | None = None,
        include_fill: bool = True,
    ) -> HorizonLabel:
        buy_quantity = fill.quantity if include_fill else _ZERO
        buy_vwap = fill.vwap if include_fill else None
        buy_fee = fill.fee if include_fill else _ZERO
        payload = {
            "action_id": action.record_id, "fill_id": fill.record_id, "horizon_seconds": horizon,
            "status": status, "reason": reason, "target_at": target_at,
            "max_lateness_ms": _milliseconds(self._max_lateness),
            "source_book_id": None if source_book is None else source_book.record_id,
            "source_book_raw_digest": None if source_book is None else source_book.raw_digest,
            "closure_market_id": None if closure_market is None else closure_market.record_id,
            "closure_market_raw_digest": None if closure_market is None else closure_market.raw_digest,
            "closure_market_lifecycle": None if closure_market is None else closure_market.lifecycle,
            "closure_market_captured_at": None if closure_market is None else closure_market.captured_at,
            "buy_quantity": buy_quantity, "buy_vwap": buy_vwap, "buy_fee": buy_fee,
            "quantity": quantity, "residual_quantity": residual_quantity, "sell_vwap": sell_vwap,
            "sell_fee": sell_fee, "sell_depth_walk": depth_walk, "realized_pnl": realized_pnl, "net_pnl": net_pnl,
        }
        return HorizonLabel(
            record_id=record_id("horizon_label", payload), action_id=action.record_id, market_ticker=fill.market_ticker,
            horizon_seconds=horizon, status=status, reason=reason, target_at=target_at,
            max_lateness_ms=_milliseconds(self._max_lateness),
            source_book_id=None if source_book is None else source_book.record_id,
            source_book_raw_digest=None if source_book is None else source_book.raw_digest,
            closure_market_id=None if closure_market is None else closure_market.record_id,
            closure_market_raw_digest=None if closure_market is None else closure_market.raw_digest,
            closure_market_lifecycle=None if closure_market is None else closure_market.lifecycle,
            closure_market_captured_at=None if closure_market is None else closure_market.captured_at,
            buy_quantity=buy_quantity, buy_vwap=buy_vwap, buy_fee=buy_fee, quantity=quantity,
            residual_quantity=residual_quantity, sell_vwap=sell_vwap, sell_fee=sell_fee,
            sell_depth_walk=depth_walk, realized_pnl=realized_pnl, net_pnl=net_pnl, labeled_at=target_at,
        )


class SettlementLabeler:
    """Reconcile each action only against a same-ticker authoritative public settlement."""

    def reconcile(
        self,
        *,
        actions: tuple[Action, ...],
        fills: tuple[Fill, ...],
        markets: tuple[KalshiMarket, ...],
    ) -> tuple[SettlementLabel, ...]:
        accepted_actions, by_action = _Evidence.actions(actions, fills)
        tickers = frozenset(fill.market_ticker for fill in by_action.values())
        accepted_markets = _Evidence.markets(markets, tickers)
        by_ticker = {item.market_ticker: item for item in accepted_markets}
        labels: list[SettlementLabel] = []
        for item in accepted_actions:
            if item.action is ActionKind.WAIT:
                labels.append(self._wait(item))
            else:
                labels.append(self._for_fill(item, by_action[item.record_id], by_ticker.get(by_action[item.record_id].market_ticker)))
        return tuple(labels)

    def _wait(self, action: Action) -> SettlementLabel:
        payload = {"action_id": action.record_id, "status": LabelStatus.AVAILABLE, "reason": LabelReason.WAIT}
        return SettlementLabel(
            record_id=record_id("settlement_label", payload), action_id=action.record_id, market_ticker=None,
            status=LabelStatus.AVAILABLE, reason=LabelReason.WAIT, source_market_id=None,
            source_market_raw_digest=None, settled_at=None, buy_quantity=_ZERO, buy_vwap=None,
            buy_fee=_ZERO, payout=None, net_pnl=_ZERO, labeled_at=action.decided_at,
        )

    def _for_fill(self, action: Action, fill: Fill, market: KalshiMarket | None) -> SettlementLabel:
        if fill.quantity == _ZERO:
            return self._record(action, fill, LabelStatus.NO_FILL, _fill_reason(fill.outcome), None, None, None)
        if market is None or market.settlement.state is SettlementState.UNRESOLVED:
            return self._record(action, fill, LabelStatus.UNRESOLVED, LabelReason.SETTLEMENT_UNRESOLVED, market, None, None)
        if market.settlement.state is SettlementState.VOID:
            if market.settlement.settled_at is None or market.settlement.settled_at < fill.filled_at or market.settlement.settled_at > market.captured_at:
                raise LabelError("settlement_before_fill")
            return self._record(action, fill, LabelStatus.VOID, LabelReason.SETTLEMENT_VOID, market, None, None)
        if market.settlement.state is not SettlementState.FINALIZED or market.settlement.yes_payout is None or market.settlement.settled_at is None:
            raise LabelError("settlement_invalid")
        if (
            market.settlement.yes_payout not in {_ZERO, Decimal("1")}
            or market.settlement.settled_at < fill.filled_at
            or market.settlement.settled_at > market.captured_at
        ):
            raise LabelError("settlement_before_fill")
        assert fill.vwap is not None
        with localcontext(_ECONOMICS_CONTEXT):
            net_pnl = +(market.settlement.yes_payout * fill.quantity - fill.vwap * fill.quantity - fill.fee)
        return self._record(action, fill, LabelStatus.AVAILABLE, LabelReason.SETTLEMENT_FINALIZED, market, market.settlement.yes_payout, net_pnl)

    @staticmethod
    def _record(
        action: Action, fill: Fill, status: LabelStatus, reason: LabelReason, market: KalshiMarket | None,
        payout: Decimal | None, net_pnl: Decimal | None,
    ) -> SettlementLabel:
        settled_at = None if market is None else market.settlement.settled_at
        payload = {
            "action_id": action.record_id, "fill_id": fill.record_id, "status": status, "reason": reason,
            "source_market_id": None if market is None else market.record_id,
            "source_market_raw_digest": None if market is None else market.raw_digest,
            "settled_at": settled_at, "buy_quantity": fill.quantity, "buy_vwap": fill.vwap,
            "buy_fee": fill.fee, "payout": payout, "net_pnl": net_pnl,
        }
        return SettlementLabel(
            record_id=record_id("settlement_label", payload), action_id=action.record_id, market_ticker=fill.market_ticker,
            status=status, reason=reason, source_market_id=None if market is None else market.record_id,
            source_market_raw_digest=None if market is None else market.raw_digest, settled_at=settled_at,
            buy_quantity=fill.quantity, buy_vwap=fill.vwap, buy_fee=fill.fee, payout=payout,
            net_pnl=net_pnl, labeled_at=fill.filled_at if settled_at is None else settled_at,
        )
