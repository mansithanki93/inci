from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import tempfile
import unittest
from pathlib import Path

from inci_shadow_lab.canonical import canonical_json, digest, record_id
from inci_shadow_lab.contracts import (
    Action,
    ActionKind,
    BookLevel,
    Fill,
    FillOutcome,
    MarketBook,
    MatchManifest,
    PlayerSide,
    ProviderObservation,
    Score,
)
from inci_shadow_lab.store import (
    ConflictingRecordError,
    JsonlStore,
    StoreError,
    StorePoisonedError,
    StreamCorruptionError,
)
from inci_shadow_lab.replay import ReplayVerifier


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
    def test_match_manifest_pins_strict_frozen_prematch_probability(self) -> None:
        values = dict(record_id="manifest-1", match_id="match-1", started_at=AT, collector_started_at=AT, binding_digest="a" * 64, artifact_digests=(("adaptive", "b" * 64), ("prematch", "c" * 64), ("trade_value", "d" * 64)), surface="HARD")
        with self.assertRaises(TypeError):
            MatchManifest(**values)  # type: ignore[call-arg]
        for probability in (Decimal("0"), Decimal("1"), Decimal("NaN")):
            with self.subTest(probability=probability), self.assertRaises(ValueError):
                MatchManifest(**values, prematch_probability=probability)

    def test_match_manifest_requires_sorted_complete_unique_artifact_pins(self) -> None:
        base = dict(record_id="manifest-1", match_id="match-1", started_at=AT, collector_started_at=AT, binding_digest="a" * 64, prematch_probability=Decimal("0.5"), surface="HARD")
        invalid = (
            (("prematch", "c" * 64), ("adaptive", "b" * 64), ("trade_value", "d" * 64)),
            (("adaptive", "b" * 64), ("prematch", "c" * 64)),
            (("adaptive", "b" * 64), ("adaptive", "c" * 64), ("trade_value", "d" * 64)),
            (("adaptive", "b" * 64), ("prematch", "c" * 64), ("trade_value", "d" * 64), ("other", "e" * 64)),
        )
        for pins in invalid:
            with self.subTest(pins=pins), self.assertRaises(ValueError):
                MatchManifest(**base, artifact_digests=pins)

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

    def test_no_fill_outcome_cannot_carry_a_fee(self) -> None:
        """A charged no-fill would create paper P&L without an execution."""
        with self.assertRaises(ValueError):
            Fill(
                record_id="fill-1",
                action_id="action-1",
                market_ticker="TICKER",
                source_book_id=None,
                source_book_raw_digest=None,
                causal_target_at=AT,
                simulated_latency_ms=5_000,
                staleness_window_ms=10_000,
                outcome=FillOutcome.NO_LATER_BOOK,
                filled_at=AT,
                quantity=Decimal("0"),
                vwap=None,
                fee=Decimal("0.01"),
                depth_walk=(),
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

    def test_decimal_encoding_is_exact_and_independent_of_ambient_context(self) -> None:
        """Context-rounded decimal serialization could collapse distinct records."""
        left = Decimal("123456789012345678901234567890123456789")
        right = Decimal("123456789012345678901234567890123456788")
        with localcontext() as context:
            context.prec = 5
            left_json = canonical_json({"value": left})
            left_digest = digest("number", {"value": left})
            right_json = canonical_json({"value": right})
            right_digest = digest("number", {"value": right})
        with localcontext() as context:
            context.prec = 80
            self.assertEqual(canonical_json({"value": left}), left_json)
            self.assertEqual(digest("number", {"value": left}), left_digest)
        self.assertNotEqual(left_json, right_json)
        self.assertNotEqual(left_digest, right_digest)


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


class _ShortFileWriter:
    def __init__(self, path: Path, count: int) -> None:
        self._file = path.open("ab")
        self._count = count

    def write(self, data: bytes) -> int:
        return self._file.write(data[:self._count])

    def flush(self) -> None:
        self._file.flush()

    def fsync(self) -> None:
        __import__("os").fsync(self._file.fileno())

    def close(self) -> None:
        self._file.close()


class StoreTests(unittest.TestCase):
    def test_read_only_replay_preserves_and_rejects_a_torn_journal(self) -> None:
        """Forgetting to pass read-only through replay would recover evidence in place."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            with JsonlStore(root):
                pass
            path = root / "raw" / "raw_score_observations.jsonl"
            torn = b'{"record_id":"torn"'
            path.write_bytes(torn)

            with self.assertRaisesRegex(
                StreamCorruptionError,
                "^uncommitted_tail_present$",
            ):
                ReplayVerifier(root, read_only=True).verify()

            self.assertEqual(path.read_bytes(), torn)

    def test_read_only_open_never_creates_a_missing_store(self) -> None:
        """Dropping read-only creation checks would let diagnostics write state."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "missing"

            with self.assertRaisesRegex(StoreError, "^store_root_missing$"):
                JsonlStore(root, read_only=True)

            self.assertFalse(root.exists())

    def test_read_only_open_never_fsyncs_existing_state(self) -> None:
        """Calling directory fsync from a diagnostic path would violate read-only operation."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            with JsonlStore(root) as store:
                store.append("raw_scores", observation())

            def forbidden_fsync(_path: Path) -> None:
                raise AssertionError("read-only open attempted fsync")

            with JsonlStore(
                root,
                read_only=True,
                fsync_directory=forbidden_fsync,
            ) as store:
                self.assertEqual(
                    [item["record_id"] for item in store.records("raw_scores")],
                    ["obs-1"],
                )

    def test_read_only_open_rejects_and_preserves_a_torn_tail(self) -> None:
        """Recovering a torn tail from doctor or dry-run would silently mutate evidence."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            with JsonlStore(root) as store:
                store.append("raw_scores", observation())
            path = root / "raw" / "raw_scores.jsonl"
            torn = path.read_bytes() + b'{"record_id":"torn"'
            path.write_bytes(torn)

            with self.assertRaisesRegex(
                StreamCorruptionError,
                "^uncommitted_tail_present$",
            ):
                JsonlStore(root, read_only=True)

            self.assertEqual(path.read_bytes(), torn)

    def test_read_only_store_rejects_append_without_creating_a_stream(self) -> None:
        """Allowing append would turn a read-only verification handle into a writer."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            with JsonlStore(root):
                pass

            with JsonlStore(root, read_only=True) as store:
                with self.assertRaisesRegex(StoreError, "^store_read_only$"):
                    store.append("raw_scores", observation())

            self.assertFalse((root / "raw" / "raw_scores.jsonl").exists())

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

    def test_torn_tail_recovery_truncates_and_fsyncs_without_rewriting_prefix(self) -> None:
        """Replacing the stream during recovery could lose fsynced rows on a crash."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with JsonlStore(root) as store:
                store.append("raw_scores", observation())
            path = root / "raw" / "raw_scores.jsonl"
            prefix = path.read_bytes()
            path.write_bytes(prefix + b'{"record_id":"torn"')
            calls: list[tuple[Path, int]] = []

            def truncate_and_fsync(candidate: Path, offset: int) -> None:
                calls.append((candidate, offset))
                with candidate.open("r+b") as file:
                    file.truncate(offset)
                    file.flush()
                    __import__("os").fsync(file.fileno())

            with JsonlStore(root, truncate_and_fsync=truncate_and_fsync):
                pass
            self.assertEqual(calls, [(path, len(prefix))])
            self.assertEqual(path.read_bytes(), prefix)

    def test_torn_tail_recovery_failure_leaves_committed_prefix_untouched(self) -> None:
        """A failed recovery must not replace or rewrite durable prefix bytes."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with JsonlStore(root) as store:
                store.append("raw_scores", observation())
            path = root / "raw" / "raw_scores.jsonl"
            original = path.read_bytes()
            torn = original + b'{"record_id":"torn"'
            path.write_bytes(torn)

            def failed_truncate(candidate: Path, offset: int) -> None:
                self.assertEqual(candidate.read_bytes()[:offset], original)
                raise OSError("simulated recovery crash")

            with self.assertRaisesRegex(OSError, "simulated recovery crash"):
                JsonlStore(root, truncate_and_fsync=failed_truncate)
            self.assertEqual(path.read_bytes(), torn)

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

    def test_first_append_fsyncs_the_stream_directory_before_acknowledging(self) -> None:
        """A new stream filename can disappear after a crash without directory fsync."""
        writer = _RecordingWriter()
        directories: list[Path] = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            root.mkdir()
            with JsonlStore(
                root,
                writer_factory=lambda _: writer,
                fsync_directory=directories.append,
            ) as store:
                self.assertTrue(store.append("raw_scores", observation()))
                self.assertTrue(store.append("raw_scores", observation("obs-2")))
            self.assertEqual(directories, [root.parent, root, root / "raw"])

    def test_directory_fsync_order_persists_new_root_categories_and_stream(self) -> None:
        """Unsynced root/category entries could lose an acknowledged new stream."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "state"
            directories: list[Path] = []
            writer = _RecordingWriter()
            with JsonlStore(
                root,
                writer_factory=lambda _: writer,
                fsync_directory=directories.append,
            ) as store:
                self.assertTrue(store.append("raw_scores", observation()))
            self.assertEqual(directories, [parent, root, root / "raw"])

    def test_reopen_retries_root_parent_fsync_before_append_after_creation_failure(self) -> None:
        """A visible root without a parent fsync is not a durable state root."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "state"
            initial_calls: list[Path] = []

            def fail_root_parent(candidate: Path) -> None:
                initial_calls.append(candidate)
                if candidate == parent:
                    raise OSError("root parent fsync failed")

            with self.assertRaisesRegex(OSError, "root parent fsync failed"):
                JsonlStore(root, fsync_directory=fail_root_parent)
            self.assertTrue(root.is_dir())
            self.assertEqual(initial_calls, [parent])

            reopened_calls: list[Path] = []
            writer = _RecordingWriter()
            with JsonlStore(
                root,
                writer_factory=lambda _: writer,
                fsync_directory=reopened_calls.append,
            ) as reopened:
                self.assertTrue(reopened.append("raw_scores", observation()))
            self.assertEqual(reopened_calls, [parent, root, root / "raw"])

    def test_reopen_retries_category_root_fsync_before_append_after_creation_failure(self) -> None:
        """Visible categories without a root fsync must not permit acknowledgements."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "state"
            root.mkdir()
            initial_calls: list[Path] = []

            def fail_category_root(candidate: Path) -> None:
                initial_calls.append(candidate)
                if candidate == root:
                    raise OSError("category root fsync failed")

            with self.assertRaisesRegex(OSError, "category root fsync failed"):
                JsonlStore(root, fsync_directory=fail_category_root)
            self.assertTrue((root / "raw").is_dir())
            self.assertTrue((root / "derived").is_dir())
            self.assertEqual(initial_calls, [parent, root])

            reopened_calls: list[Path] = []
            writer = _RecordingWriter()
            with JsonlStore(
                root,
                writer_factory=lambda _: writer,
                fsync_directory=reopened_calls.append,
            ) as reopened:
                self.assertTrue(reopened.append("raw_scores", observation()))
            self.assertEqual(reopened_calls, [parent, root, root / "raw"])

    def test_short_write_poisons_store_until_reopen_recovers_torn_tail(self) -> None:
        """Retrying behind a partial row could acknowledge a corrupt JSONL stream."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with JsonlStore(
                root,
                writer_factory=lambda path: _ShortFileWriter(path, 5),
            ) as store:
                with self.assertRaises(OSError):
                    store.append("raw_scores", observation())
                with self.assertRaises(StorePoisonedError):
                    store.append("raw_scores", observation())
            with JsonlStore(root) as reopened:
                self.assertEqual(list(reopened.records("raw_scores")), [])
                self.assertTrue(reopened.append("raw_scores", observation()))
            with JsonlStore(root) as verified:
                self.assertEqual(
                    [item["record_id"] for item in verified.records("raw_scores")],
                    ["obs-1"],
                )

    def test_directory_fsync_failure_poisons_store_until_reopen_makes_entry_durable(self) -> None:
        """Retrying after an entry-sync failure must not bypass the pending fsync."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "state"
            root.mkdir()
            initial_calls: list[Path] = []

            def fail_stream_directory(candidate: Path) -> None:
                initial_calls.append(candidate)
                if candidate == root / "raw":
                    raise OSError("directory fsync failed")

            with JsonlStore(root, fsync_directory=fail_stream_directory) as store:
                with self.assertRaisesRegex(OSError, "directory fsync failed"):
                    store.append("raw_scores", observation())
                with self.assertRaises(StorePoisonedError):
                    store.append("raw_scores", observation())
            self.assertEqual(initial_calls, [root.parent, root, root / "raw"])

            reopened_calls: list[Path] = []
            with JsonlStore(root, fsync_directory=reopened_calls.append) as reopened:
                self.assertFalse(reopened.append("raw_scores", observation()))
                self.assertTrue(reopened.append("raw_scores", observation("obs-2")))
            self.assertEqual(reopened_calls, [root.parent, root, root / "raw"])
            with JsonlStore(root) as verified:
                self.assertEqual(
                    [item["record_id"] for item in verified.records("raw_scores")],
                    ["obs-1", "obs-2"],
                )

    def test_records_returns_defensive_deep_copies(self) -> None:
        """Exposed nested records could diverge in-memory replay inputs from disk."""
        record = {"record_id": "generic-1", "payload": {"values": ["original"]}}
        with tempfile.TemporaryDirectory() as directory:
            with JsonlStore(Path(directory)) as store:
                store.append("derived_generic", record)
                returned = next(store.records("derived_generic"))
                returned["record_id"] = "changed"
                returned["payload"]["values"].append("changed")
                self.assertEqual(
                    list(store.records("derived_generic")),
                    [record],
                )


if __name__ == "__main__":
    unittest.main()
