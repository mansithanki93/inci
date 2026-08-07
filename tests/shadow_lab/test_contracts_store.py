from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path

from inci_shadow_lab.canonical import canonical_json, digest, record_id
from inci_shadow_lab.contracts import (
    Action,
    ActionKind,
    BookLevel,
    MarketBook,
    PlayerSide,
    ProviderObservation,
    Score,
)
from inci_shadow_lab.store import ConflictingRecordError, JsonlStore


UTC = timezone.utc
AT = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


def score() -> Score:
    return Score(sets_a=1, sets_b=0, games_a=3, games_b=2, points_a="30", points_b="15", server=PlayerSide.A)


def observation(record_id_value: str = "obs-1") -> ProviderObservation:
    return ProviderObservation(
        record_id=record_id_value,
        match_id="match-1",
        observed_at=AT,
        received_at=AT + timedelta(seconds=1),
        score=score(),
        raw_digest="a" * 64,
    )


class ContractTests(unittest.TestCase):
    def test_records_are_frozen_and_reject_unknown_fields(self) -> None:
        """Removing frozen/strict construction would permit invalid record mutation."""
        value = observation()
        with self.assertRaises(FrozenInstanceError):
            value.match_id = "other"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            ProviderObservation(  # type: ignore[call-arg]
                record_id="obs-1", match_id="match-1", observed_at=AT,
                received_at=AT, score=score(), raw_digest="a" * 64,
                unexpected="no",
            )

    def test_times_must_be_utc_and_integer_fields_reject_bools(self) -> None:
        """Dropping input validation would admit ambiguous time and score values."""
        with self.assertRaises(ValueError):
            ProviderObservation(
                record_id="obs-1", match_id="match-1",
                observed_at=datetime(2026, 8, 7, 12, 0), received_at=AT,
                score=score(), raw_digest="a" * 64,
            )
        with self.assertRaises(ValueError):
            Score(sets_a=True, sets_b=0, games_a=0, games_b=0, points_a="0", points_b="0", server=PlayerSide.A)

    def test_book_rejects_nonfinite_prices_nonpositive_depth_and_mutable_levels(self) -> None:
        """Weak book validation could produce impossible simulated fills."""
        with self.assertRaises(ValueError):
            BookLevel(price=Decimal("NaN"), quantity=Decimal("1"))
        with self.assertRaises(ValueError):
            BookLevel(price=Decimal("0.50"), quantity=Decimal("0"))
        with self.assertRaises(ValueError):
            MarketBook(
                record_id="book-1", market_ticker="TICKER", captured_at=AT,
                bids=[BookLevel(price=Decimal("0.49"), quantity=Decimal("3"))],
                asks=(), raw_digest="b" * 64,
            )

    def test_action_rejects_nonfinite_requested_quantity(self) -> None:
        """A nonfinite action quantity would invalidate fee and fill accounting."""
        with self.assertRaises(ValueError):
            Action(
                record_id="action-1", opportunity_id="opp-1", action=ActionKind.BUY_A,
                decided_at=AT, requested_quantity=Decimal("Infinity"),
            )


class CanonicalTests(unittest.TestCase):
    def test_canonical_json_normalizes_decimals_and_sorts_keys(self) -> None:
        """A serializer that preserves mapping order or decimal exponent is not reproducible."""
        self.assertEqual(
            canonical_json({"z": Decimal("1.2300"), "a": [Decimal("-0.00")]}),
            '{"a":["0"],"z":"1.23"}',
        )

    def test_digests_and_record_ids_are_domain_separated_and_deterministic(self) -> None:
        """Omitting domains or using random IDs would break replay idempotence."""
        payload = {"match": "m-1", "side": PlayerSide.A}
        self.assertEqual(digest("observation", payload), digest("observation", payload))
        self.assertNotEqual(digest("observation", payload), digest("book", payload))
        self.assertEqual(record_id("observation", payload), record_id("observation", payload))


class _RecordingWriter:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.fsynced = False

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def fileno(self) -> int:
        return -1

    def fsync(self) -> None:
        self.fsynced = True

    def close(self) -> None:
        pass


class StoreTests(unittest.TestCase):
    def test_duplicate_id_is_idempotent_but_conflicts_are_rejected(self) -> None:
        """An ID-only duplicate check could silently replace replay evidence."""
        with tempfile.TemporaryDirectory() as directory:
            with JsonlStore(Path(directory)) as store:
                self.assertTrue(store.append("raw_scores", observation()))
                self.assertFalse(store.append("raw_scores", observation()))
                with self.assertRaises(ConflictingRecordError):
                    store.append("raw_scores", observation("obs-1").__class__(
                        record_id="obs-1", match_id="other-match", observed_at=AT,
                        received_at=AT + timedelta(seconds=1), score=score(), raw_digest="a" * 64,
                    ))

    def test_open_discards_only_a_truncated_final_row(self) -> None:
        """Treating a torn tail as committed corruption blocks safe crash recovery."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with JsonlStore(root) as store:
                store.append("raw_scores", observation())
            path = root / "raw" / "raw_scores.jsonl"
            path.write_bytes(path.read_bytes() + b'{"record_id":"torn"')
            with JsonlStore(root) as reopened:
                self.assertEqual(
                    [item["record_id"] for item in reopened.records("raw_scores")],
                    ["obs-1"],
                )
            self.assertTrue(path.read_bytes().endswith(b"\n"))

    def test_open_rejects_corrupt_committed_rows(self) -> None:
        """Ignoring a complete bad row would make replay evidence silently incomplete."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "raw" / "raw_scores.jsonl"
            path.parent.mkdir()
            path.write_text('{"digest":"bad","record_id":"x","record":{}}\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                JsonlStore(root)

    def test_append_flushes_and_fsyncs_through_injectable_writer(self) -> None:
        """Skipping fsync could acknowledge a record that is not durable."""
        writer = _RecordingWriter()
        with tempfile.TemporaryDirectory() as directory:
            with JsonlStore(Path(directory), writer_factory=lambda _: writer) as store:
                self.assertTrue(store.append("derived_transitions", observation()))
        self.assertTrue(writer.fsynced)
        self.assertEqual(len(writer.writes), 1)
        self.assertTrue(writer.writes[0].endswith(b"\n"))


if __name__ == "__main__":
    unittest.main()
