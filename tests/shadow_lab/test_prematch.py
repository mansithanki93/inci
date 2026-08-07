from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
import unittest

from inci_shadow_lab.math_model import (
    fit_logistic_calibration,
    logistic_loss,
    sigmoid,
)
from inci_shadow_lab.prematch import (
    BASE_COLUMNS,
    ENRICHED_COLUMNS,
    ArtifactUseError,
    CsvSchemaError,
    PrematchCovariates,
    bootstrap_artifact,
    build_training_examples,
    parse_historical_csv,
    predict_prematch,
    train_prematch,
)


UTC = timezone.utc
CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)


def csv_bytes(rows: tuple[tuple[str, ...], ...], columns: tuple[str, ...] = BASE_COLUMNS) -> bytes:
    lines = [",".join(columns), *(",".join(row) for row in rows)]
    return ("\n".join(lines) + "\n").encode("ascii")


def row(
    match_id: str,
    started: str,
    tour: str,
    surface: str,
    player_a: str,
    player_b: str,
    winner: str,
) -> tuple[str, ...]:
    return match_id, started, tour, surface, player_a, player_b, winner


class HistoricalCsvTests(unittest.TestCase):
    def test_parser_pins_exact_schema_types_and_raw_identity(self) -> None:
        raw = csv_bytes((row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a"),))

        dataset = parse_historical_csv(raw)

        self.assertEqual(dataset.columns, BASE_COLUMNS)
        self.assertEqual(dataset.source_digest, sha256(raw).hexdigest())
        self.assertEqual(len(dataset.schema_digest), 64)
        self.assertEqual(dataset.matches[0].started_at, datetime(2025, 1, 1, tzinfo=UTC))
        self.assertEqual(dataset.matches[0].tour, "ATP")
        self.assertEqual(dataset.matches[0].surface, "HARD")

    def test_parser_rejects_unknown_partial_reordered_and_blank_schemas(self) -> None:
        valid = row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a")
        cases = (
            csv_bytes((valid + ("x",),), BASE_COLUMNS + ("extra",)),
            csv_bytes((valid,), tuple(reversed(BASE_COLUMNS))),
            csv_bytes((valid + ("2024-12-31T00:00:00Z",),), BASE_COLUMNS + ("features_as_of_utc",)),
            csv_bytes((row("", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a"),)),
        )
        for raw in cases:
            with self.subTest(raw=raw), self.assertRaises(CsvSchemaError):
                parse_historical_csv(raw)

    def test_parser_rejects_duplicate_ids_and_corrupt_domain_values(self) -> None:
        valid = row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a")
        cases = (
            csv_bytes((valid, valid)),
            csv_bytes((row("m1", "2025-01-01 00:00:00", "ATP", "HARD", "a", "b", "a"),)),
            csv_bytes((row("m1", "2025-01-01T00:00:00Z", "CHALLENGER", "HARD", "a", "b", "a"),)),
            csv_bytes((row("m1", "2025-01-01T00:00:00Z", "ATP", "CARPET", "a", "b", "a"),)),
            csv_bytes((row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "a", "a"),)),
            csv_bytes((row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "c"),)),
        )
        for raw in cases:
            with self.subTest(raw=raw), self.assertRaises(CsvSchemaError):
                parse_historical_csv(raw)

    def test_enriched_values_are_all_explicit_typed_and_strictly_pre_start(self) -> None:
        enriched = row("m1", "2025-01-02T00:00:00Z", "WTA", "CLAY", "a", "b", "a") + (
            "2025-01-01T00:00:00Z", "10", "20", "0.65", "0.60", "0.40", "0.35",
        )
        match = parse_historical_csv(csv_bytes((enriched,), ENRICHED_COLUMNS)).matches[0]
        self.assertEqual(match.rank_a, 10)
        self.assertEqual(match.serve_win_rate_a, Decimal("0.65"))

        bad_rows = (
            enriched[:8] + ("",) + enriched[9:],
            enriched[:8] + ("10.5",) + enriched[9:],
            enriched[:10] + ("1.01",) + enriched[11:],
            enriched[:7] + ("2025-01-02T00:00:00Z",) + enriched[8:],
        )
        for bad in bad_rows:
            with self.subTest(bad=bad), self.assertRaises(CsvSchemaError):
                parse_historical_csv(csv_bytes((bad,), ENRICHED_COLUMNS))


class CausalEloTests(unittest.TestCase):
    def test_cutoff_excludes_future_rows_from_training_state(self) -> None:
        past = row("past", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a")
        future = row("future", "2027-01-01T00:00:00Z", "ATP", "HARD", "b", "a", "b")
        with_future = train_prematch(parse_historical_csv(csv_bytes((past, future))), cutoff=CUTOFF)
        past_only = train_prematch(parse_historical_csv(csv_bytes((past,))), cutoff=CUTOFF)

        self.assertEqual(with_future.match_count, 1)
        self.assertEqual(with_future.ratings, past_only.ratings)
        self.assertEqual(with_future.tour_models, past_only.tour_models)
        self.assertNotEqual(with_future.source_digests, past_only.source_digests)

    def test_tied_matches_predict_before_group_updates_and_ignore_source_order(self) -> None:
        tied = (
            row("m2", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "c", "a"),
            row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a"),
        )
        first = parse_historical_csv(csv_bytes(tied))
        second = parse_historical_csv(csv_bytes(tuple(reversed(tied))))

        examples = build_training_examples(first, cutoff=CUTOFF)
        artifact_one = train_prematch(first, cutoff=CUTOFF)
        artifact_two = train_prematch(second, cutoff=CUTOFF)

        self.assertEqual([example.match_id for example in examples], ["m1", "m2"])
        self.assertEqual([example.features[0] for example in examples], [Decimal("0"), Decimal("0")])
        self.assertEqual(artifact_one.ratings, artifact_two.ratings)
        self.assertEqual(artifact_one.tour_models, artifact_two.tour_models)

    def test_tours_never_share_ratings_or_fitted_parameters(self) -> None:
        atp = (
            row("atp-1", "2025-01-01T00:00:00Z", "ATP", "HARD", "same", "atp-b", "same"),
            row("atp-2", "2025-02-01T00:00:00Z", "ATP", "HARD", "same", "atp-b", "same"),
        )
        wta = (
            row("wta-1", "2025-01-02T00:00:00Z", "WTA", "HARD", "wta-a", "wta-b", "wta-a"),
            row("wta-2", "2025-02-02T00:00:00Z", "WTA", "HARD", "wta-a", "wta-b", "wta-b"),
        )
        only_atp = train_prematch(parse_historical_csv(csv_bytes(atp)), cutoff=CUTOFF)
        both = train_prematch(parse_historical_csv(csv_bytes(atp + wta)), cutoff=CUTOFF)

        atp_rating = next(r for r in both.ratings if r.tour == "ATP" and r.player_id == "same")
        self.assertEqual(atp_rating, next(r for r in only_atp.ratings if r.player_id == "same"))
        prediction = dict(match_start=datetime(2026, 2, 1, tzinfo=UTC), tour="ATP", surface="HARD", player_a_id="same", player_b_id="atp-b")
        self.assertEqual(predict_prematch(only_atp, **prediction), predict_prematch(both, **prediction))

    def test_surface_rating_and_recent_inactivity_features_are_causal(self) -> None:
        rows = (
            row("b-old", "2025-01-01T00:00:00Z", "ATP", "HARD", "b", "x", "b"),
            row("a-hard", "2025-01-25T00:00:00Z", "ATP", "HARD", "a", "y", "a"),
            row("a-clay", "2025-01-26T00:00:00Z", "ATP", "CLAY", "a", "z", "z"),
            row("target", "2025-02-01T00:00:00Z", "ATP", "HARD", "a", "b", "a"),
        )
        dataset = parse_historical_csv(csv_bytes(rows))
        examples = build_training_examples(dataset, cutoff=CUTOFF)
        target = next(example for example in examples if example.match_id == "target")
        feature = dict(zip(target.feature_order, target.features, strict=True))
        artifact = train_prematch(dataset, cutoff=CUTOFF)
        a = next(r for r in artifact.ratings if r.tour == "ATP" and r.player_id == "a")

        self.assertEqual(feature["recent_match_count_diff"], Decimal("1"))
        # Inactivity is tour-wide: A's Jan 26 clay match is her latest match.
        self.assertEqual(feature["inactivity_days_advantage"], Decimal("25"))
        self.assertNotEqual(a.overall, a.surface_ratings[0][1])
        self.assertNotEqual(dict(a.surface_ratings)["HARD"], dict(a.surface_ratings)["CLAY"])


class PrematchArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        rows = (
            row("m1", "2025-01-01T00:00:00Z", "ATP", "HARD", "a", "b", "a"),
            row("m2", "2025-02-01T00:00:00Z", "ATP", "HARD", "a", "b", "a"),
            row("m3", "2025-03-01T00:00:00Z", "ATP", "CLAY", "b", "a", "b"),
        )
        self.raw = csv_bytes(rows)
        self.artifact = train_prematch(parse_historical_csv(self.raw), cutoff=CUTOFF)

    def test_artifact_is_immutable_complete_and_bit_reproducible(self) -> None:
        other = train_prematch(parse_historical_csv(self.raw), cutoff=CUTOFF)

        self.assertEqual(self.artifact, other)
        self.assertEqual(len(self.artifact.artifact_digest), 64)
        self.assertEqual(self.artifact.source_digests, (sha256(self.raw).hexdigest(),))
        self.assertEqual(self.artifact.sample_count, 6)
        self.assertEqual(self.artifact.match_count, 3)
        self.assertEqual(self.artifact.claim_status, "NO_EDGE_CLAIM")
        self.assertFalse(self.artifact.edge_claim)
        with self.assertRaises(FrozenInstanceError):
            self.artifact.match_count = 99  # type: ignore[misc]

    def test_artifact_arithmetic_is_independent_of_ambient_decimal_context(self) -> None:
        dataset = parse_historical_csv(self.raw)
        with localcontext() as context:
            context.prec = 8
            low_precision = train_prematch(dataset, cutoff=CUTOFF)
        with localcontext() as context:
            context.prec = 50
            high_precision = train_prematch(dataset, cutoff=CUTOFF)

        self.assertEqual(low_precision, high_precision)

    def test_probability_is_bounded_and_exactly_symmetric(self) -> None:
        kwargs = dict(match_start=datetime(2026, 2, 1, tzinfo=UTC), tour="ATP", surface="HARD")
        ab = predict_prematch(self.artifact, player_a_id="a", player_b_id="b", **kwargs)
        ba = predict_prematch(self.artifact, player_a_id="b", player_b_id="a", **kwargs)

        self.assertGreater(ab, Decimal("0"))
        self.assertLess(ab, Decimal("1"))
        self.assertEqual(ab + ba, Decimal("1"))

    def test_use_rejects_noncausal_cutoff_and_unsupported_scope(self) -> None:
        valid = dict(
            artifact=self.artifact, match_start=datetime(2026, 2, 1, tzinfo=UTC),
            tour="ATP", surface="HARD", player_a_id="a", player_b_id="b",
        )
        invalid = (
            {**valid, "match_start": CUTOFF},
            {**valid, "tour": "WTA"},
            {**valid, "surface": "GRASS"},
            {**valid, "player_b_id": "unknown"},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs), self.assertRaises(ArtifactUseError):
                predict_prematch(**kwargs)

    def test_bootstrap_is_neutral_scoped_and_explicitly_has_no_edge_claim(self) -> None:
        artifact = bootstrap_artifact(
            cutoff=CUTOFF,
            supported_players=(("ATP", "a"), ("ATP", "b")),
            supported_surfaces=("HARD",),
        )
        probability = predict_prematch(
            artifact, match_start=datetime(2026, 2, 1, tzinfo=UTC), tour="ATP",
            surface="HARD", player_a_id="a", player_b_id="b",
        )

        self.assertEqual(probability, Decimal("0.5"))
        self.assertEqual((artifact.training_kind, artifact.claim_status, artifact.edge_claim), ("bootstrap", "NO_EDGE_CLAIM", False))
        self.assertEqual((artifact.match_count, artifact.sample_count), (0, 0))

    def test_enriched_prediction_requires_explicit_pre_start_covariates(self) -> None:
        enriched = row("m1", "2025-01-02T00:00:00Z", "ATP", "HARD", "a", "b", "a") + (
            "2025-01-01T00:00:00Z", "10", "20", "0.65", "0.60", "0.40", "0.35",
        )
        artifact = train_prematch(parse_historical_csv(csv_bytes((enriched,), ENRICHED_COLUMNS)), cutoff=CUTOFF)
        start = datetime(2026, 2, 1, tzinfo=UTC)
        with self.assertRaises(ArtifactUseError):
            predict_prematch(artifact, match_start=start, tour="ATP", surface="HARD", player_a_id="a", player_b_id="b")
        with self.assertRaises(ArtifactUseError):
            predict_prematch(
                artifact, match_start=start, tour="ATP", surface="HARD", player_a_id="a", player_b_id="b",
                covariates=PrematchCovariates(start, 10, 20, Decimal(".6"), Decimal(".6"), Decimal(".4"), Decimal(".4")),
            )


class MathModelTests(unittest.TestCase):
    def test_sigmoid_is_bounded_and_symmetric_for_extreme_values(self) -> None:
        for value in (Decimal("0"), Decimal("1.25"), Decimal("100000"), Decimal("-100000")):
            with self.subTest(value=value):
                probability = sigmoid(value)
                self.assertGreater(probability, Decimal("0"))
                self.assertLess(probability, Decimal("1"))
                self.assertEqual(probability + sigmoid(-value), Decimal("1"))

    def test_regularized_calibration_is_deterministic_and_improves_overconfidence(self) -> None:
        logits = (Decimal("4"), Decimal("3"), Decimal("-3"), Decimal("-4"))
        labels = (1, 0, 1, 0)
        before = logistic_loss(logits, labels)
        first = fit_logistic_calibration(logits, labels, iterations=200)
        second = fit_logistic_calibration(logits, labels, iterations=200)
        after = logistic_loss(tuple(first * value for value in logits), labels)

        self.assertEqual(first, second)
        self.assertGreaterEqual(first, Decimal("0"))
        self.assertLess(after, before)


if __name__ == "__main__":
    unittest.main()
