# Task 2 — Live Tennis normalization and trustworthy transitions

## Summary

Implemented fail-closed ATP/WTA singles BO3 match and score normalization, plus
one-point transition classification. Numeric tiebreak scores are represented as
`TB:<points>` so a 30-second snapshot never converts unobserved tiebreak points
into a set result.

## Files

- `inci_shadow_lab/live_tennis.py` — metadata and `/matches/{id}/score` normalization with provider/receipt clocks.
- `inci_shadow_lab/tennis_transition.py` — legal successor enumeration and `ADJACENT_A`, `ADJACENT_B`, `DUPLICATE`, `GAP`, `CORRECTION`, and `INVALID` classification.
- `inci_shadow_lab/contracts.py` — accepts the strict internal `TB:<nonnegative integer>` score token.
- `tests/shadow_lab/test_live_tennis_transition.py` — table-driven normalization and transition coverage.

## TDD evidence

- Red: `/Users/mthanki/.venvs/inci-expert-py314/bin/python -m unittest tests.shadow_lab.test_live_tennis_transition -v` failed with `ModuleNotFoundError: inci_shadow_lab.live_tennis` before implementation.
- Additional red: numeric-tiebreak tests failed because `Score` rejected `TB:0` and the normalizer could not preserve numeric tiebreak points.
- Green: `/Users/mthanki/.venvs/inci-expert-py314/bin/python -m unittest tests.shadow_lab.test_live_tennis_transition tests.shadow_lab.test_contracts_store -v && git diff --check` passed: 27 tests, 0 failures, exit 0.

## Commit

Implementation: `7aed195 Add strict Live Tennis score transitions`

## Risks / limits

- At 6-6, snapshots without explicit numeric tiebreak points are retained but produce no legal successor; a later set result is a `GAP`, not an inferred point winner.
- Qualifying is rejected by default when the provider flag or round text identifies it; custom policy callbacks can impose stricter rejection.
