from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import unittest

from inci_shadow_lab.kalshi_public import (
    BASE_URL,
    MAX_RESPONSE_BYTES,
    REQUEST_TIMEOUT_S,
    KalshiPublicRateLimited,
    KalshiPublicResponseError,
    KalshiPublicTransport,
    SettlementState,
)


UTC = timezone.utc
NOW = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        payload: object | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "application/json"}
        self.content = (
            content if content is not None else json.dumps(payload or {}).encode("utf-8")
        )
        self.close_calls = 0

    def iter_content(self, chunk_size: int) -> list[bytes]:
        return [
            self.content[index:index + chunk_size]
            for index in range(0, len(self.content), chunk_size)
        ]

    def close(self) -> None:
        self.close_calls += 1


class GetOnlySession:
    """The fake intentionally exposes only GET; any generic HTTP path cannot run."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, str], float, bool, bool]] = []

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str],
        timeout: float,
        allow_redirects: bool,
        stream: bool,
    ) -> FakeResponse:
        self.calls.append((url, headers, timeout, allow_redirects, stream))
        return self.responses.pop(0)


def market_payload(
    *,
    ticker: str = "KXTENNIS-26AUG07-PLAYERA",
    status: str = "active",
    result: str | None = None,
    settlement_value: str | None = None,
    settlement_value_cents: int | None = None,
    settlement_ts: str | None = None,
) -> dict[str, object]:
    market: dict[str, object] = {
        "ticker": ticker,
        "event_ticker": "KXTENNIS-26AUG07",
        "market_type": "binary",
        "status": status,
    }
    if result is not None:
        market["result"] = result
    if settlement_value is not None:
        market["settlement_value_dollars"] = settlement_value
    if settlement_value_cents is not None:
        market["settlement_value"] = settlement_value_cents
    if settlement_ts is not None:
        market["settlement_ts"] = settlement_ts
    return {"market": market}


class KalshiPublicTransportTests(unittest.TestCase):
    def make_transport(self, *responses: FakeResponse) -> tuple[KalshiPublicTransport, GetOnlySession]:
        session = GetOnlySession(list(responses))
        return KalshiPublicTransport(session=session, clock=lambda: NOW), session

    def test_allowlisted_get_routes_have_no_credentials_or_general_request_escape_hatch(self) -> None:
        """Adding an order route, auth header, or arbitrary request method would breach paper-only scope."""
        client, session = self.make_transport(
            FakeResponse(payload=market_payload()),
            FakeResponse(payload={"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}),
        )

        client.get_market("KXTENNIS-26AUG07-PLAYERA")
        client.get_orderbook("KXTENNIS-26AUG07-PLAYERA")

        self.assertFalse(hasattr(client, "request"))
        self.assertEqual([call[0] for call in session.calls], [
            f"{BASE_URL}/markets/KXTENNIS-26AUG07-PLAYERA",
            f"{BASE_URL}/markets/KXTENNIS-26AUG07-PLAYERA/orderbook",
        ])
        for _url, headers, timeout, redirects, stream in session.calls:
            self.assertEqual(headers, {
                "Accept": "application/json",
                "User-Agent": "inci-shadow-lab/kalshi-public",
            })
            self.assertEqual(timeout, REQUEST_TIMEOUT_S)
            self.assertFalse(redirects)
            self.assertTrue(stream)

    def test_normalizes_yes_bids_and_no_bids_into_sorted_full_yes_book(self) -> None:
        """Failing to invert NO bids would make simulated BUY fills use the wrong YES ask."""
        client, _session = self.make_transport(FakeResponse(payload={
            "orderbook_fp": {
                "yes_dollars": [["0.2000", "2.50"], ["0.4100", "3.00"], ["0.3000", "4.00"]],
                "no_dollars": [["0.1000", "1.00"], ["0.3500", "6.25"], ["0.2500", "2.00"]],
            },
        }))

        book = client.get_orderbook("KXTENNIS-26AUG07-PLAYERA")

        self.assertEqual(book.market_ticker, "KXTENNIS-26AUG07-PLAYERA")
        self.assertEqual(
            tuple((level.price, level.quantity) for level in book.bids),
            ((Decimal("0.41"), Decimal("3")), (Decimal("0.3"), Decimal("4")), (Decimal("0.2"), Decimal("2.5"))),
        )
        self.assertEqual(
            tuple((level.price, level.quantity) for level in book.asks),
            ((Decimal("0.65"), Decimal("6.25")), (Decimal("0.75"), Decimal("2")), (Decimal("0.9"), Decimal("1"))),
        )

    def test_accepts_legacy_cent_ladders_and_rejects_mismatched_embedded_ticker(self) -> None:
        """A cents-only response is still a valid binary book, but attaching a book to another market corrupts identity."""
        client, _session = self.make_transport(FakeResponse(payload={
            "ticker": "KXTENNIS-26AUG07-PLAYERA",
            "orderbook": {"yes": [[41, 3], [30, 4]], "no": [[35, 6], [25, 2]]},
        }))
        book = client.get_orderbook("KXTENNIS-26AUG07-PLAYERA")
        self.assertEqual(book.bids[0].price, Decimal("0.41"))
        self.assertEqual(book.asks[0].price, Decimal("0.65"))

        rejected, _session = self.make_transport(FakeResponse(payload={
            "ticker": "KXTENNIS-26AUG07-PLAYERB",
            "orderbook_fp": {"yes_dollars": [], "no_dollars": []},
        }))
        with self.assertRaisesRegex(KalshiPublicResponseError, "kalshi_public_ticker_mismatch"):
            rejected.get_orderbook("KXTENNIS-26AUG07-PLAYERA")

    def test_enforces_current_fixed_point_types_precision_and_legacy_cent_wrapper_types(self) -> None:
        """Off-schema precision or implicit numeric coercion must not become executable shadow depth."""
        cases = (
            ("fixed price integer", {"orderbook_fp": {"yes_dollars": [[41, "1.00"]], "no_dollars": []}}),
            ("fixed price precision", {"orderbook_fp": {"yes_dollars": [["0.12345", "1.00"]], "no_dollars": []}}),
            ("fixed quantity integer", {"orderbook_fp": {"yes_dollars": [["0.41", 1]], "no_dollars": []}}),
            ("fixed quantity no fractional digits", {"orderbook_fp": {"yes_dollars": [["0.41", "1"]], "no_dollars": []}}),
            ("fixed quantity one fractional digit", {"orderbook_fp": {"yes_dollars": [["0.41", "1.2"]], "no_dollars": []}}),
            ("fixed quantity precision", {"orderbook_fp": {"yes_dollars": [["0.41", "1.234"]], "no_dollars": []}}),
            ("legacy price string", {"orderbook": {"yes": [["41", 1]], "no": []}}),
            ("legacy quantity string", {"orderbook": {"yes": [[41, "1"]], "no": []}}),
            ("legacy boolean quantity", {"orderbook": {"yes": [[41, True]], "no": []}}),
        )
        for name, payload in cases:
            with self.subTest(name=name):
                client, _session = self.make_transport(FakeResponse(payload=payload))
                with self.assertRaisesRegex(KalshiPublicResponseError, "kalshi_public_orderbook_level_invalid"):
                    client.get_orderbook("KXTENNIS-26AUG07-PLAYERA")

    def test_prefers_current_fixed_point_wrapper_only_when_retained_legacy_ladders_agree(self) -> None:
        """Dual representations are usable only when they describe exactly the same provider depth."""
        identical = {
            "orderbook_fp": {
                "yes_dollars": [["0.3000", "4.00"], ["0.4100", "3.00"]],
                "no_dollars": [["0.3500", "6.00"]],
            },
            "orderbook": {
                "yes": [[41, 3], [30, 4]],
                "no": [[35, 6]],
            },
        }
        client, _session = self.make_transport(FakeResponse(payload=identical))
        self.assertEqual(client.get_orderbook("KXTENNIS-26AUG07-PLAYERA").bids[0].price, Decimal("0.41"))

        inconsistent = {**identical, "orderbook": {"yes": [[40, 3], [30, 4]], "no": [[35, 6]]}}
        rejected, _session = self.make_transport(FakeResponse(payload=inconsistent))
        with self.assertRaisesRegex(KalshiPublicResponseError, "kalshi_public_orderbook_inconsistent"):
            rejected.get_orderbook("KXTENNIS-26AUG07-PLAYERA")

    def test_rejects_ambiguous_malformed_duplicate_or_crossed_book_evidence(self) -> None:
        """Silently repairing malformed provider depth could create a fictitious executable paper fill."""
        cases = (
            ("duplicate", {
                "orderbook_fp": {"yes_dollars": [["0.41", "1.00"], ["0.41", "2.00"]], "no_dollars": []},
            }, "kalshi_public_orderbook_duplicate_level"),
            ("malformed", {
                "orderbook_fp": {"yes_dollars": [["NaN", "1.00"]], "no_dollars": []},
            }, "kalshi_public_orderbook_level_invalid"),
            ("out of range", {
                "orderbook_fp": {"yes_dollars": [["1.01", "1.00"]], "no_dollars": []},
            }, "kalshi_public_orderbook_level_invalid"),
            ("crossed", {
                "orderbook_fp": {"yes_dollars": [["0.70", "1.00"]], "no_dollars": [["0.40", "1.00"]]},
            }, "kalshi_public_orderbook_crossed"),
        )
        for name, payload, expected in cases:
            with self.subTest(name=name):
                client, _session = self.make_transport(FakeResponse(payload=payload))
                with self.assertRaisesRegex(KalshiPublicResponseError, expected):
                    client.get_orderbook("KXTENNIS-26AUG07-PLAYERA")

    def test_market_identity_lifecycle_settlement_and_source_digest_are_explicit(self) -> None:
        """Treating determination or dispute as final would label unsettled paper trades as paid out."""
        finalized_payload = market_payload(
            status="finalized",
            result="yes",
            settlement_value="1.0000",
            settlement_ts="2026-08-07T12:00:00Z",
        )
        raw = json.dumps(finalized_payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        client, _session = self.make_transport(FakeResponse(content=raw))
        market = client.get_market("KXTENNIS-26AUG07-PLAYERA")
        self.assertEqual(market.market_ticker, "KXTENNIS-26AUG07-PLAYERA")
        self.assertEqual(market.event_ticker, "KXTENNIS-26AUG07")
        self.assertEqual(market.lifecycle, "finalized")
        self.assertEqual(market.settlement.state, SettlementState.FINALIZED)
        self.assertEqual(market.settlement.yes_payout, Decimal("1"))
        self.assertEqual(market.source_digest, hashlib.sha256(raw).hexdigest())

        for status in ("closed", "determined", "disputed", "amended"):
            with self.subTest(status=status):
                pending_payload = market_payload(status=status)
                if status != "closed":
                    pending_payload = market_payload(
                        status=status, result="yes", settlement_value="1.0000",
                    )
                pending, _session = self.make_transport(FakeResponse(payload=pending_payload))
                self.assertEqual(
                    pending.get_market("KXTENNIS-26AUG07-PLAYERA").settlement.state,
                    SettlementState.UNRESOLVED,
                )

        voided, _session = self.make_transport(FakeResponse(payload=market_payload(
            status="finalized", result="void", settlement_value="0.0000",
            settlement_ts="2026-08-07T12:00:00Z",
        )))
        self.assertEqual(
            voided.get_market("KXTENNIS-26AUG07-PLAYERA").settlement.state,
            SettlementState.VOID,
        )

        # Production open markets currently emit result="" rather than omitting the field.
        for blank in ("", "   "):
            with self.subTest(result=repr(blank)):
                blank_result, _session = self.make_transport(FakeResponse(payload=market_payload(
                    status="active", result=blank,
                )))
                self.assertEqual(
                    blank_result.get_market("KXTENNIS-26AUG07-PLAYERA").settlement.state,
                    SettlementState.UNRESOLVED,
                )

    def test_retains_determined_disputed_and_amended_revisions_as_unresolved(self) -> None:
        """A lifecycle revision can retain prior settlement fields but is never an authoritative payout."""
        for status in ("determined", "disputed", "amended"):
            with self.subTest(status=status):
                client, _session = self.make_transport(FakeResponse(payload=market_payload(
                    status=status,
                    result="yes",
                    settlement_value="1.0000",
                    settlement_value_cents=100,
                    settlement_ts="2026-08-07T12:00:00Z",
                )))
                market = client.get_market("KXTENNIS-26AUG07-PLAYERA")
                self.assertEqual(market.settlement.state, SettlementState.UNRESOLVED)
                self.assertEqual(market.settlement.settled_at, NOW)

    def test_rejects_unknown_or_inconsistent_market_lifecycle_and_settlement_evidence(self) -> None:
        """A changed lifecycle/result schema must remain unresolved rather than inventing a settlement label."""
        cases = (
            ("unknown lifecycle", market_payload(status="mystery"), "kalshi_public_lifecycle_invalid"),
            ("unknown result", market_payload(status="finalized", result="maybe"), "kalshi_public_settlement_invalid"),
            ("missing result", market_payload(status="finalized"), "kalshi_public_settlement_invalid"),
            ("missing settlement value", market_payload(
                status="finalized", result="yes", settlement_ts="2026-08-07T12:00:00Z",
            ), "kalshi_public_settlement_invalid"),
            ("missing settlement timestamp", market_payload(
                status="finalized", result="yes", settlement_value="1.0000",
            ), "kalshi_public_settlement_invalid"),
            ("wrong yes payout", market_payload(
                status="finalized", result="yes", settlement_value="0.9900",
                settlement_ts="2026-08-07T12:00:00Z",
            ), "kalshi_public_settlement_invalid"),
            ("wrong no payout", market_payload(
                status="finalized", result="no", settlement_value="1.0000",
                settlement_ts="2026-08-07T12:00:00Z",
            ), "kalshi_public_settlement_invalid"),
            ("bad settlement value", market_payload(
                status="finalized", result="yes", settlement_value="NaN",
                settlement_ts="2026-08-07T12:00:00Z",
            ), "kalshi_public_settlement_invalid"),
            ("bad settlement timestamp", market_payload(
                status="finalized", result="yes", settlement_value="1.0000",
                settlement_ts="not-a-time",
            ), "kalshi_public_settlement_invalid"),
            ("wrong market identity", market_payload(ticker="KXTENNIS-26AUG07-PLAYERB"), "kalshi_public_ticker_mismatch"),
            ("premature settlement timestamp", market_payload(
                status="active", settlement_ts="2026-08-07T12:00:00Z",
            ), "kalshi_public_settlement_invalid"),
            ("inconsistent dollar and cents settlement values", market_payload(
                status="finalized", result="yes", settlement_value="1.0000",
                settlement_value_cents=0, settlement_ts="2026-08-07T12:00:00Z",
            ), "kalshi_public_settlement_invalid"),
            ("future settlement timestamp", market_payload(
                status="finalized", result="yes", settlement_value="1.0000",
                settlement_value_cents=100, settlement_ts="2026-08-07T12:00:01Z",
            ), "kalshi_public_settlement_invalid"),
        )
        for name, payload, expected in cases:
            with self.subTest(name=name):
                client, _session = self.make_transport(FakeResponse(payload=payload))
                with self.assertRaisesRegex(KalshiPublicResponseError, expected):
                    client.get_market("KXTENNIS-26AUG07-PLAYERA")

    def test_refuses_redirect_non_json_rate_limited_and_oversized_bodies_and_closes_each_response(self) -> None:
        """Following redirects or retaining bad streams can leak collection scope or exhaust the connection pool."""
        cases = (
            (FakeResponse(302), KalshiPublicResponseError, "kalshi_public_redirect_refused"),
            (FakeResponse(headers={"Content-Type": "text/html"}), KalshiPublicResponseError, "kalshi_public_content_type_invalid"),
            (FakeResponse(content=b"x" * (MAX_RESPONSE_BYTES + 1)), KalshiPublicResponseError, "kalshi_public_response_too_large"),
            (FakeResponse(429), KalshiPublicRateLimited, "kalshi_public_rate_limited"),
            (FakeResponse(content=b"not-json"), KalshiPublicResponseError, "kalshi_public_json_invalid"),
        )
        for response, error, message in cases:
            with self.subTest(message=message):
                client, _session = self.make_transport(response)
                with self.assertRaisesRegex(error, message):
                    client.get_market("KXTENNIS-26AUG07-PLAYERA")
                self.assertEqual(response.close_calls, 1)
