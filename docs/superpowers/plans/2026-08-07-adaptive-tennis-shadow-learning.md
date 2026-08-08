# Adaptive Tennis Shadow Learning — Implementation Plan

> Execute this plan in the isolated `feature/expert-shadow-learning` worktree.
> Use test-driven development for every task. Do not modify the legacy bot,
> executor, Kalshi client, or sealed tennis-v1 packages.

**Goal:** Deliver a paper-only, replayable ATP/WTA BO3 learning lab that polls
Live Tennis every 30 seconds, simulates BUY_A/BUY_B/WAIT on trustworthy score
transitions, labels executable P&L at 30/60/300 seconds and settlement, and
trains frozen prematch/adaptive/trade-value artifacts on chronological unseen
matches.

**Architecture:** A new top-level `inci_shadow_lab` package owns immutable
contracts, canonical append-only persistence, GET-only transports, score
transition validation, paper fills, labeling, models, orchestration, and CLI.
It may reuse pure fee math from `fees.py` only; it must not import or call any
order-capable code.

**Runtime:** CPython 3.14.5, standard library, pinned `requests` dependency.

---

## Task 1: Canonical contracts and durable store

**Files:**

- Create: `inci_shadow_lab/__init__.py`
- Create: `inci_shadow_lab/contracts.py`
- Create: `inci_shadow_lab/canonical.py`
- Create: `inci_shadow_lab/store.py`
- Test: `tests/shadow_lab/test_contracts_store.py`

**Steps:**

1. Write failing tests for strict immutable records, UTC timestamps, finite
   Decimals, deterministic canonical JSON/digests, deterministic record IDs,
   duplicate-id idempotence, conflicting duplicates, truncated JSONL recovery,
   and fsynced append behavior through an injectable writer.
2. Run
   `/Users/mthanki/.venvs/inci-expert-py314/bin/python -m unittest tests.shadow_lab.test_contracts_store -v`
   and confirm the expected import/test failures.
3. Implement enums and dataclasses for player side, score, provider observation,
   transition, market book, binding, action, fill, labels, match manifest,
   terminal, artifact pin, partition, and training report. Reject bool-as-int,
   unknown fields, non-UTC times, invalid prices/depth, and mutable containers.
4. Implement canonical JSON with sorted keys, normalized Decimal strings, SHA-256
   domain separation, and a per-stream append-only JSONL store. Store raw and
   derived streams separately; build an in-memory ID/digest index at open and
   fail on corrupt committed rows.
5. Re-run focused tests until green and commit.

## Task 2: Live Tennis normalization and trustworthy transitions

**Files:**

- Create: `inci_shadow_lab/live_tennis.py`
- Create: `inci_shadow_lab/tennis_transition.py`
- Test: `tests/shadow_lab/test_live_tennis_transition.py`

**Steps:**

1. Write table-driven failing tests using synthetic official-schema payloads for
   ATP/WTA singles BO3 acceptance; doubles, ITF, Challenger, BO5, unknown format,
   missing IDs, bad server, non-finite/malformed score, and qualifying-policy
   rejection; plus tennis transitions through love/15/30/40/AD, games, sets,
   tiebreaks, duplicates, skips, corrections, and hidden deuce loops.
2. Run the focused suite and observe failures.
3. Implement strict `/matches/{id}/score` plus match-metadata normalization. Do
   not default an unknown format to BO3. Preserve provider and receipt clocks.
4. Implement single-step legal successor enumeration. Classify each pair as
   `ADJACENT_A`, `ADJACENT_B`, `DUPLICATE`, `GAP`, `CORRECTION`, or `INVALID`.
   Only the two adjacent states are actionable. Treat provider-time regression
   and identity changes as non-actionable.
5. Re-run tests until green and commit.

## Task 3: Free-tier GET-only transport and durable quota

**Files:**

- Create: `inci_shadow_lab/live_tennis_transport.py`
- Test: `tests/shadow_lab/test_live_tennis_transport.py`

**Steps:**

1. Write failing tests with fake HTTP sessions and clocks for exact URL/method,
   auth-header redaction, response bounds, content type, redirects, timeout,
   429 handling, fixed 30-second cadence, UTC day rollover, durable 90/day
   budget, restart recovery, and quota consumption on attempted requests.
2. Confirm failure, then implement a narrow client exposing only
   `get_match()`/`get_score()` and a poller whose interval constant is exactly
   30 seconds. No general request method is public.
3. Store quota attempts before network dispatch so crashes cannot exceed the
   budget. Never write the key or headers to exceptions or files. Read the key
   from `LIVETENNISAPI_KEY` or `LIVETENNIS_API_KEY`.
4. Re-run tests until green and commit.

## Task 4: Public Kalshi books and settlement

**Files:**

- Create: `inci_shadow_lab/kalshi_public.py`
- Test: `tests/shadow_lab/test_kalshi_public.py`

**Steps:**

1. Write failing transport/parser tests for public GET market and orderbook
   routes, both YES and NO ladders, dollar/cents fields, sorted depth, bounded
   bodies, redirects, non-JSON, rate limits, inconsistent tickers, finalized
   settlement, pending/disputed/amended/void states, and an HTTP spy proving no
   non-GET request can be issued.
2. Confirm failure, implement the two allowlisted routes with no credential
   parameters or authenticated headers, normalize books to YES contract bids and
   asks, and retain raw-response digests.
3. Re-run tests until green and commit.

## Task 5: Realistic paper actions and fills

**Files:**

- Create: `inci_shadow_lab/paper_broker.py`
- Test: `tests/shadow_lab/test_paper_broker.py`

**Steps:**

1. Write failing tests for exactly three actions per opportunity, delayed causal
   fill selection, multi-level ask walking, depth cap, partial/no-fill,
   independent A/B counterfactuals, no shared-capital mutation, Decimal VWAP,
   BUY fees, and deterministic opportunity/action/fill IDs.
2. Confirm failure, implement a pure `PaperBroker` with no transport reference.
   It receives captured books and uses the first book at or after decision time
   plus configured latency, within a staleness bound.
3. Reuse or reproduce the pinned Kalshi aggregate-fill fee formula with explicit
   tests against `fees.py`; do not import live execution code.
4. Re-run tests until green and commit.

## Task 6: Horizon and settlement labeling

**Files:**

- Create: `inci_shadow_lab/labels.py`
- Test: `tests/shadow_lab/test_labels.py`

**Steps:**

1. Write failing tests for 30/60/300-second causal selection, bid-depth walking,
   partial liquidation, separate BUY and SELL fees, early close, missing/stale
   book censoring, no-fill, WAIT=0, winning/losing settlement, void/unresolved,
   repeated idempotent reconciliation, and exact net P&L.
2. Confirm failure, implement pure horizon/settlement labelers that never drop an
   opportunity. Use explicit statuses rather than mapping unknown outcomes to
   zero.
3. Re-run tests until green and commit.

## Task 7: Prematch strength model and artifacts

**Files:**

- Create: `inci_shadow_lab/math_model.py`
- Create: `inci_shadow_lab/prematch.py`
- Test: `tests/shadow_lab/test_prematch.py`

**Steps:**

1. Write failing tests for normalized historical CSV ingestion, separate
   ATP/WTA ratings, surface ratings, chronological updates, no future leakage,
   inactivity, probability symmetry, reproducible artifacts, source/cutoff
   digests, calibration, and refusal to use an artifact trained after match
   start.
2. Confirm failure, implement deterministic surface-aware Elo and a small
   regularized logistic/calibration utility using only standard-library math.
3. Provide an explicit bootstrap artifact with neutral ratings and
   `edge_claim=false`; never silently treat bootstrap output as trained.
4. Re-run tests until green and commit.

## Task 8: Adaptive point features and frozen match model

**Files:**

- Create: `inci_shadow_lab/adaptive.py`
- Test: `tests/shadow_lab/test_adaptive.py`

**Steps:**

1. Write failing tests for prematch-logit anchoring, server/return separation,
   score/break/deciding-set/pressure/recent-residual/fatigue/surprise features,
   leverage weighting, the conservation interaction, feature causality, stable
   feature order, probability bounds, and artifact freezing across a match.
2. Confirm failure, implement deterministic feature extraction and logistic
   inference. Update match-local recent-state accumulators after prediction,
   while keeping coefficients immutable.
3. Implement training-row generation only from trustworthy completed-match
   transitions. The conservation coefficient remains learned and may be zero or
   contrary to the hypothesis.
4. Re-run tests until green and commit.

## Task 9: Trade-value learning and unseen-match evaluation

**Files:**

- Create: `inci_shadow_lab/training.py`
- Create: `inci_shadow_lab/report.py`
- Test: `tests/shadow_lab/test_training.py`

**Steps:**

1. Write failing tests for chronological match-grouped train/validation/test
   partitions, no match overlap, minimum independent-match counts, active-match
   retraining refusal, frozen artifact inputs, per-horizon targets, censor/no-fill
   handling, validation-only hyperparameter choice, one-time test evaluation,
   calibration/P&L metrics, match-cluster bootstrap confidence intervals, and
   conservation-slice reporting.
2. Confirm failure, implement small L2-regularized logistic and ridge models,
   deterministic feature normalization, artifact serialization/digesting, and
   reports that include samples plus independent match counts.
3. Ensure training publishes atomically only after all inputs and partitions are
   validated. Preserve prior artifacts on failure.
4. Re-run tests until green and commit.

## Task 10: Orchestrator, replay, and CLI

**Files:**

- Create: `inci_shadow_lab/runtime.py`
- Create: `inci_shadow_lab/replay.py`
- Create: `inci_shadow_lab/cli.py`
- Create: `inci_shadow_lab/__main__.py`
- Test: `tests/shadow_lab/test_runtime_cli.py`
- Test: `tests/shadow_lab/test_end_to_end.py`

**Steps:**

1. Write failing integration tests for binding validation, manifest artifact
   pinning, 30-second polling, raw-before-derived persistence, transition to
   three actions, paper fills, later horizon labels, terminal settlement,
   restart/idempotence, artifact-change refusal during a live match, and a full
   synthetic two-match train/freeze/unseen-evaluate flow.
2. Write CLI tests for `init-store`, `validate-binding`, `collect`,
   `label-horizons`, `reconcile-settlement`, `train-prematch`, `train-adaptive`,
   `train-trade-value`, `evaluate`, and `report`. Ensure bootstrap output says
   `NO_EDGE_CLAIM`.
3. Confirm failures, implement orchestration and replay. Inject clocks/sleep and
   transports so tests perform no real network calls.
4. Re-run focused integration tests until green and commit.

## Task 11: Capability boundary, operator docs, and smoke validation

**Files:**

- Create: `tests/shadow_lab/test_capability_boundary.py`
- Modify: `README.md`
- Create: `docs/adaptive-shadow-lab.md`

**Steps:**

1. Write a failing AST/import-inventory test that rejects imports of
   `executor`, `kalshi_client`, `safety`, `order_journal`, `order_resolution`,
   `pnl_ledger`, `requests.auth`, POST/PUT/PATCH/DELETE calls, subprocess, and
   socket usage from `inci_shadow_lab`. Allow network only in the two named
   GET-only transport modules.
2. Implement/fix the boundary until the test passes.
3. Document environment variables without values, binding format, free-plan
   90-call/44.5-minute implication, data limitations, collection, labeling,
   retraining, reports, and the fact that paper results are not proof of real
   trading profitability.
4. Add a `--dry-run` smoke path that validates configuration without consuming a
   provider request. Run it with an empty temporary store.
5. Re-run focused tests and commit.

## Task 12: Full verification and review

**Steps:**

1. Run all new tests:

   `/Users/mthanki/.venvs/inci-expert-py314/bin/python -m unittest discover -s tests/shadow_lab -v`

2. Run the canonical baseline:

   `/Users/mthanki/.venvs/inci-expert-py314/bin/python -B tests.py`

3. Run focused integrity/model suites:

   `/Users/mthanki/.venvs/inci-expert-py314/bin/python -B -m unittest test_runtime_integrity test_replay_evidence_integrity tests.tennis_v1.test_expert_dependency_boundary -v`

   `/Users/mthanki/.venvs/inci-expert-py314/bin/python -B test_espn_prob_gate.py`

   `/Users/mthanki/.venvs/inci-expert-py314/bin/python -B test_two_model_prior.py`

4. Run `python -m compileall -q inci_shadow_lab tests/shadow_lab`, CLI help, and
   dry-run smoke validation.
5. Request independent code review for correctness, leakage, paper-only safety,
   and design compliance. Fix all high/medium findings with focused regression
   tests and repeat verification.
6. Inspect `git diff --check`, `git status`, and the final commit graph. Do not
   claim real-data model qualification: report the implementation and synthetic
   verification separately from future data collection/training.
