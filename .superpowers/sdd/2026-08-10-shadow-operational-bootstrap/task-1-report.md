# Task 1 report — strict pre-start proposal contracts

## RED

Command:

```sh
python3 -m unittest tests.shadow_lab.test_match_setup tests.shadow_lab.test_live_tennis_transition
```

Output before production implementation:

```text
ImportError: cannot import name 'normalize_enrollment_match' from 'inci_shadow_lab.live_tennis'
```

The same initial run also reported that the system interpreter lacked the
existing `requests` dependency. A local `.venv` was created and populated from
the pinned `requirements.txt`; no source dependency was changed. A subsequent
focused RED for the pre-start status boundary was:

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup.MatchProposalTests.test_create_rejects_swapped_cross_event_malformed_settled_or_late_evidence
```

```text
FAIL: AssertionError: ValueError not raised
```

This was the expected failure for a directly constructed `completed` match
being accepted into `MatchProposal.create`.

## Files

- Created `inci_shadow_lab/match_setup.py`
  - immutable canonical `MatchProposal` records;
  - exact provider/model namespaces, exact two-ticker orientation, one Event,
    public-market evidence validation, strict UTC clocks, pre-start and
    non-future-capture checks;
  - `NO_EDGE_CLAIM`, `edge_claim=false`, and `paper` are fixed;
  - strict canonical `from_dict` round trip and no secret-bearing field.
- Modified `inci_shadow_lab/live_tennis.py`
  - added `normalize_enrollment_match` for `upcoming`/`live` metadata;
  - retained `normalize_match` runtime rejection of `upcoming`.
- Created `tests/shadow_lab/test_match_setup.py`.
- Modified `tests/shadow_lab/test_live_tennis_transition.py`.

## GREEN and verification

Command:

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup tests.shadow_lab.test_live_tennis_transition && .venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab && git diff --check
```

Output:

```text
...............
----------------------------------------------------------------------
Ran 15 tests in 0.003s

OK
```

`compileall` and `git diff --check` exited 0 with no output. After staging,
`git diff --cached --check` also exited 0 with no output.

## Self-review

- `match_setup.py` makes no network call and reuses only `KalshiMarket` plus
  `validate_market_evidence` for public market evidence.
- Both exact tickers must equal their requested orientation and share one
  non-empty Event ticker; they cannot be swapped or duplicated.
- Prepared time is strictly before scheduled start and both market capture
  clocks must be at or before preparation.
- Settled/finalized lifecycle evidence is rejected, and construction has only
  declared frozen slots (no secret field).
- The proposal digest and record ID use separate canonical domains.

## Commit

`Add strict pre-start proposal contracts`

## Concerns

None for Task 1. The local `.venv` is ignored/untracked and was created only
to run the required tests because the assigned worktree had no pre-existing
test environment.

## Review fix round 1

### RED

Command:

```sh
.venv/bin/python -m unittest \
  tests.shadow_lab.test_live_tennis_transition.LiveTennisNormalizationTests.test_enrollment_normalization_allows_upcoming_without_relaxing_runtime_match_normalization \
  tests.shadow_lab.test_match_setup.MatchProposalTests.test_proposal_requires_upcoming_enrollment_proof_not_a_generic_live_match
```

Output before this fix:

```text
FAIL: normalize_enrollment_match(match_payload(status="live")) returned LiveTennisMatch(... status='live' ...)
FAIL: normalize_enrollment_match(...) returned a generic LiveTennisMatch
```

### Fix

- Enrollment now accepts **only** `upcoming`; live/completed remain runtime-only.
- `normalize_enrollment_match` now returns frozen `EnrollmentMatch`, not the
  generic runtime match. It binds the normalized match, raw source digest,
  explicit `main_draw=true`, `singles=true`, `best_of=3`, `status=upcoming`,
  and a domain-separated eligibility digest.
- `MatchProposal.create` accepts only that exact proof type. The proposal
  serializes and hashes the proof, and strict round-trip loading rejects a
  missing, false, or forged eligibility field.

### GREEN and verification

Command:

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup tests.shadow_lab.test_live_tennis_transition && \
  .venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab && \
  git diff --check
```

Output:

```text
.................
----------------------------------------------------------------------
Ran 17 tests in 0.004s

OK
```

`compileall` and `git diff --check` exited 0 with no additional output.

### Review-fix commit

`Harden proposal enrollment proof`

## Review fix round 2

### RED

Command:

```sh
.venv/bin/python -m unittest \
  tests.shadow_lab.test_live_tennis_transition.LiveTennisNormalizationTests.test_enrollment_normalization_allows_upcoming_without_relaxing_runtime_match_normalization \
  tests.shadow_lab.test_live_tennis_transition.LiveTennisNormalizationTests.test_enrollment_proof_has_no_public_generic_match_wrapper_or_constructor \
  tests.shadow_lab.test_match_setup.MatchProposalTests.test_proposal_requires_upcoming_enrollment_proof_not_a_generic_live_match
```

Output before this fix:

```text
FAIL: live enrollment was rejected
FAIL: EnrollmentMatch.create was publicly present
FAIL: generic/direct EnrollmentMatch construction was possible
```

### Fix

- Corrected the normalization contract: eligible `upcoming` **and** `live`
  payloads normalize to an enrollment proof; runtime `normalize_match` still
  rejects `upcoming`.
- Disabled direct `EnrollmentMatch` initialization and removed its public
  generic-match factory. The normalizer computes the source digest from the
  original provider mapping and creates the immutable proof through a
  module-private validated restoration path.
- `MatchProposal.create` continues to require `EnrollmentMatch`, but now
  rejects any non-`upcoming` proof, so a live match can never become a
  pre-start proposal.

### GREEN and verification

Command:

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup tests.shadow_lab.test_live_tennis_transition && \
  .venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab && \
  git diff --check
```

Output:

```text
..................
----------------------------------------------------------------------
Ran 18 tests in 0.004s

OK
```

`compileall` and `git diff --check` exited 0 with no additional output.

### Review-fix commit

`Restrict enrollment proof construction`
