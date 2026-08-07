"""Fsynced append-only canonical JSONL persistence for shadow-lab records."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import os
from pathlib import Path
from typing import Any, Protocol

from .canonical import CanonicalError, canonical_json_bytes, digest, to_primitive


class StoreError(ValueError):
    """Base failure for the durable stream store."""


class ConflictingRecordError(StoreError):
    """The same record ID was supplied with different canonical content."""


class StreamCorruptionError(StoreError):
    """A complete stream row is malformed, noncanonical, or digest-invalid."""


class _Writer(Protocol):
    def write(self, data: bytes) -> int: ...
    def flush(self) -> None: ...
    def fsync(self) -> None: ...
    def close(self) -> None: ...


class _FileWriter:
    def __init__(self, path: Path) -> None:
        self._file = path.open("ab")

    def write(self, data: bytes) -> int:
        return self._file.write(data)

    def flush(self) -> None:
        self._file.flush()

    def fsync(self) -> None:
        os.fsync(self._file.fileno())

    def close(self) -> None:
        self._file.close()


WriterFactory = Callable[[Path], _Writer]


class JsonlStore:
    """A per-stream append-only JSONL store with crash-tail recovery."""

    def __init__(self, root: Path | str, *, writer_factory: WriterFactory | None = None) -> None:
        self.root = Path(root)
        self._writer_factory = writer_factory or _FileWriter
        self._index: dict[str, dict[str, str]] = {}
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._writers: dict[str, _Writer] = {}
        self.root.mkdir(parents=True, exist_ok=True)
        for category in ("raw", "derived"):
            directory = self.root / category
            directory.mkdir(exist_ok=True)
            for path in sorted(directory.glob("*.jsonl")):
                self._load(path, category)

    def __enter__(self) -> JsonlStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        for writer in self._writers.values():
            writer.close()
        self._writers.clear()

    @staticmethod
    def _category(stream: str) -> str:
        if type(stream) is not str or not stream or "/" in stream or "\\" in stream or stream.endswith(".jsonl"):
            raise StoreError("stream_name_invalid")
        return "raw" if stream.startswith("raw_") else "derived"

    def _path(self, stream: str) -> Path:
        return self.root / self._category(stream) / f"{stream}.jsonl"

    @staticmethod
    def _row(stream: str, record: object) -> tuple[dict[str, object], str, dict[str, Any]]:
        primitive = to_primitive(record)
        if type(primitive) is not dict:
            raise StoreError("record_must_be_object")
        record_id = primitive.get("record_id")
        if type(record_id) is not str or not record_id:
            raise StoreError("record_id_missing")
        record_digest = digest(f"stream:{stream}", primitive)
        row: dict[str, object] = {"digest": record_digest, "record": primitive, "record_id": record_id}
        return row, record_digest, primitive

    def _load(self, path: Path, category: str) -> None:
        stream = path.stem
        if self._category(stream) != category:
            raise StreamCorruptionError("stream_category_invalid")
        content = path.read_bytes()
        rows = content.splitlines(keepends=True)
        good_offset = 0
        for position, line in enumerate(rows):
            final = position == len(rows) - 1
            if not line.endswith(b"\n"):
                if final:
                    path.write_bytes(content[:good_offset])
                    break
                raise StreamCorruptionError("committed_row_missing_newline")
            try:
                row = json.loads(line.decode("ascii"))
                expected = canonical_json_bytes(row) + b"\n"
                if expected != line or type(row) is not dict or set(row) != {"digest", "record", "record_id"}:
                    raise ValueError
                if type(row["record"]) is not dict or type(row["record_id"]) is not str or row["record"].get("record_id") != row["record_id"]:
                    raise ValueError
                calculated = digest(f"stream:{stream}", row["record"])
                if row["digest"] != calculated:
                    raise ValueError
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, CanonicalError):
                raise StreamCorruptionError("committed_row_invalid") from None
            self._remember(stream, row["record_id"], row["digest"], row["record"])
            good_offset += len(line)

    def _remember(self, stream: str, record_id: str, record_digest: str, record: dict[str, Any]) -> None:
        index = self._index.setdefault(stream, {})
        existing = index.get(record_id)
        if existing is not None:
            if existing != record_digest:
                raise StreamCorruptionError("duplicate_record_id_conflict")
            return
        index[record_id] = record_digest
        self._records.setdefault(stream, []).append(record)

    def append(self, stream: str, record: object) -> bool:
        """Append one record, returning false for an already-durable equal ID."""
        self._category(stream)
        row, record_digest, primitive = self._row(stream, record)
        existing = self._index.setdefault(stream, {}).get(row["record_id"])
        if existing is not None:
            if existing == record_digest:
                return False
            raise ConflictingRecordError("duplicate_record_id_conflict")
        data = canonical_json_bytes(row) + b"\n"
        writer = self._writers.get(stream)
        if writer is None:
            writer = self._writer_factory(self._path(stream))
            self._writers[stream] = writer
        written = writer.write(data)
        if written != len(data):
            raise OSError("short_stream_write")
        writer.flush()
        writer.fsync()
        self._remember(stream, row["record_id"], record_digest, primitive)
        return True

    def records(self, stream: str) -> Iterator[dict[str, Any]]:
        self._category(stream)
        yield from tuple(self._records.get(stream, ()))
