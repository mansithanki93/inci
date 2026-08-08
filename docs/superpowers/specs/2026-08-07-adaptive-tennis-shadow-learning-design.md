# Adaptive Tennis Shadow Learning — Design

**Date:** 2026-08-07  
**Status:** Approved for implementation  
**Scope:** ATP/WTA singles, best-of-three, paper research only

## Objective

Build an isolated research system that observes live tennis and public Kalshi
books, then evaluates three simultaneous decisions after every trustworthy score
change:

1. buy Player A,
2. buy Player B,
3. wait.

Each buy is an independent shadow opportunity. It is priced as a delayed IOC
taker fill, capped by visible depth, and labeled at 30 seconds, 60 seconds,
300 seconds, and authoritative settlement. No component may create, cancel, or
reconcile a real order.

The system learns three different things without confusing them:

- **prematch strength** — the starting opinion about the players;
- **in-match tennis state** — how score, server, pressure, recent performance,
  and surprise change match-win probability;
- **trade value** — whether an executable paper buy is likely to be profitable
  at a specific horizon after fees, depth, and latency.

## Safety boundary

The implementation lives in a new `inci_shadow_lab` package. It must not import
the legacy order-capable `executor`, `kalshi_client`, `safety`, reconciliation,
or order-resolution modules.

Network access is split into two narrow transports:

- a Live Tennis API GET-only transport using only the configured score API key;
- an unauthenticated public Kalshi GET-only transport for markets and books.

Neither transport exposes a general request method to runtime code. Every route
is allowlisted. The shadow broker has no network reference and only consumes
captured book snapshots. An AST/import test and transport-spy tests enforce the
boundary.

## Eligibility and identity

Enrollment fails closed unless the provider record proves all of:

- tour is `atp` or `wta`;
- singles (`is_doubles == false`);
- explicit best-of-three format;
- two stable player identifiers and names;
- live or completed lifecycle state;
- a stable provider match identifier.

Market binding is explicit rather than guessed every tick. A binding record
contains the Live Tennis match ID, Event ticker, Player A YES ticker, Player B
YES ticker, normalized player identities, and an operator-reviewed digest. The
runtime will not infer a binding solely from fuzzy names.

## Live score collection

The free Live Tennis endpoint is polled at a fixed 30-second interval. A durable
quota ledger limits the default run to 90 requests per UTC provider day, leaving
10 of the currently documented FREE 100-request allowance for discovery or
recovery. One metadata request plus 89 score polls covers about 44.5 minutes.
The collector
persists receipt time, provider timestamp, response digest, normalized score,
and request count; it never persists the API key.

The free endpoint is a current-state snapshot, not an atomic point stream.
Therefore a score transition is trustworthy only when the previous and current
snapshots are adjacent under tennis scoring and have:

- increasing receipt time;
- nondecreasing provider time when both timestamps are present;
- unchanged match/player/format identity;
- an unambiguous single legal point winner and server;
- no skipped, corrected, or torn state.

Duplicates are retained as observations but do not create opportunities.
Multi-point jumps, regressions, impossible changes, and ambiguous deuce loops
are marked as gaps and do not fabricate point winners. The next observed state
may become a new baseline, but learning resumes only after a later legal adjacent
transition.

## Prematch model

The initial model is a reproducible, surface-aware Elo/logistic baseline. It is
trained from a normalized historical match-results CSV with strict chronological
cutoffs. ATP and WTA ratings are separate. Features include:

- overall Elo difference;
- surface Elo difference;
- recent match count and inactivity;
- optional pre-start rank difference and aggregate service/return statistics
  when present.

The artifact records training cutoff, schema, feature order, coefficients,
calibration parameters, source digests, and artifact digest. A match can only
load an artifact whose cutoff predates match start. The prematch probability is
frozen in the match manifest.

## In-match model

The in-match layer starts from the frozen prematch log-odds. It applies a frozen
regularized logistic adjustment to features derived only from data available at
the transition:

- server and whether Player A won the observed point;
- sets, games, and points;
- break advantage and deciding-set state;
- pressure/leverage (break point, game point, tiebreak, late set);
- recent point residuals by server and returner;
- fatigue proxies (elapsed time, points played, long games, consecutive
  high-pressure points);
- point surprise relative to the previous frozen prediction.

The user’s conservation hypothesis is represented as a testable interaction,
not a hard-coded truth:

`deciding_set × leader_has_break_advantage × leader_returning × low_pressure`

Its coefficient is learned only from completed historical matches. A return
point lost in that situation may receive less negative weight if unseen-match
evaluation supports it. Poor performance on the leader’s own serve remains a
separate feature. The model never records “effort” as an observed fact.

The model and all coefficients are pinned when a match starts. Online state may
update (recent points, residuals, fatigue proxies), but parameters do not.

## Shadow action simulation

Every trustworthy transition creates exactly three action records sharing one
opportunity ID:

- `BUY_A`
- `BUY_B`
- `WAIT`

For each buy, the broker waits for the configured simulated latency and uses the
first causally later captured book. It lifts asks from best price upward, never
exceeding requested quantity or visible depth. Unfilled quantity is canceled.
Each fill stores its depth walk, VWAP, exact quantity, simulated latency, and
fee estimate. A no-fill is a valid outcome, not silently dropped. `WAIT` has
zero immediate P&L and no fill.

The simulation does not reserve shared capital: the purpose is counterfactual
action learning from the same state. A later policy evaluation can impose a
capital budget without changing the raw opportunity labels.

## Horizon and settlement labels

At 30, 60, and 300 seconds after each simulated fill, the labeler uses the first
causally available book at or after the target time within a bounded lateness
window. Liquidation hits bid depth. Net P&L is:

`sell proceeds - buy cost - buy fee - sell fee`

Partial liquidation, absent depth, stale books, market closure, and capture gaps
are explicit label states. They are never converted to zero.

Settlement labels are joined only from an authoritative finalized public market
record. Pending, disputed, amended, void, or contradictory results remain
unresolved until their semantics are known. Settlement P&L preserves entry fill
and fee economics and includes every enrolled opportunity.

## Learning and evaluation

Training runs only between completed matches. A match manifest pins all artifact
digests at start, and the runtime refuses an artifact change until that match is
terminal.

Rows are split chronologically and grouped by match:

- older matches: training;
- later completed matches: validation;
- newest untouched matches: test.

No transition from one match can appear in multiple partitions. Hyperparameters
are selected on validation only. The test partition is reported once per
artifact and remains immutable.

The trade-value model is a small regularized logistic/regression model for each
horizon. Inputs combine frozen tennis features with executable market features:

- model fair probability minus ask;
- spread, price, depth, imbalance, recent book move;
- score-transition age and capture staleness;
- simulated quantity, latency, and fees.

Targets include positive net P&L, net P&L magnitude, no-fill, and censoring.
Reports show sample size, independent match count, coverage, calibration,
fee-inclusive mean P&L, profitable fraction, lower confidence bounds, drawdown,
and results by ATP/WTA/surface. Win rate alone is insufficient.

## Persistence and replay

The state root contains append-only canonical JSONL streams for:

- raw score observations;
- normalized transitions and gaps;
- raw public market/book observations;
- opportunities and simulated fills;
- horizon and settlement labels;
- match manifests and terminals;
- training runs, partitions, artifacts, and evaluation reports.

Every derived row references source row digests. Writes are fsynced and
idempotent by deterministic record ID. Replay recomputes transitions, fills,
fees, labels, and features from captured inputs and fails on a digest mismatch.

Provider data retention is limited to what is needed for this internal paper
research system; raw provider responses are not redistributed.

## Runtime commands

One CLI exposes explicit modes:

- `init-store`
- `validate-binding`
- `collect --binding ...` (30-second Live Tennis polling)
- `label-horizons`
- `reconcile-settlement`
- `train-prematch`
- `train-adaptive`
- `train-trade-value`
- `evaluate`
- `report`

Collection can start with bootstrap artifacts that make no edge claim. It still
records all three actions so qualified artifacts can be trained after enough
independent completed matches. The CLI labels bootstrap output clearly and does
not recommend trades.

## Acceptance criteria

1. No real-order capability is importable or reachable from the new package.
2. Live Tennis polling is exactly 30 seconds and respects a durable 90/day
   default budget.
3. Only adjacent, unambiguous score changes create opportunities.
4. Every eligible transition creates BUY_A, BUY_B, and WAIT records.
5. Paper fills honor latency, ask price, visible depth, partial/no-fill, and
   fee rounding.
6. Labels at 30/60/300 seconds and settlement are causal and explicit about
   missing/censored data.
7. Prematch, adaptive, and trade-value artifacts are immutable and pinned per
   match.
8. Retraining rejects active matches and uses chronological match-held-out
   partitions.
9. The conservation interaction is measurable and evaluated on unseen matches,
   not hard-coded as profitable.
10. Unit, integration, replay, dependency-boundary, and synthetic end-to-end
    tests pass alongside the existing 222-test baseline.
