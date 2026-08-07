# Adaptive Tennis Shadow Lab

The adaptive shadow lab is an isolated, paper-only research system for ATP/WTA
singles best-of-three matches. It observes trustworthy score changes and
simulates three independent choices—buy Player A, buy Player B, and wait—without
creating, cancelling, or reconciling a real order.

Every bootstrap artifact is marked `NO_EDGE_CLAIM`. That means the plumbing is
ready to collect evidence, but it does not yet claim that a trade is worth
taking. A trained model earns that status only through future, completed matches
and a one-time evaluation on matches it did not train or tune on.

## Safety boundary

`inci_shadow_lab` cannot import the legacy executor, authenticated Kalshi
client, safety/reconciliation modules, order journals, or P&L ledger. Its only
network capabilities are:

- Live Tennis: authenticated GET for one match and its current score;
- Kalshi: unauthenticated public GET for one market and its order book.

The paper broker has no network reference. It consumes captured books and
simulates a delayed IOC fill against visible ask depth. There is no command,
flag, environment variable, or injected credential that enables real orders.
An automated AST/import inventory test enforces this boundary.

## Scope and required evidence

Enrollment fails closed unless a reviewed binding proves:

- ATP or WTA main-tour singles;
- explicit best-of-three format;
- stable provider match and player identifiers;
- one Kalshi Event plus the Player A YES and Player B YES tickers;
- normalized player identities reviewed by the operator.

The binding is a JSON record matching the immutable `Binding` contract. It must
include `record_id`, `match_id`, `event_ticker`, `player_a_ticker`,
`player_b_ticker`, both player IDs and normalized names, and `reviewed_digest`.
The digest is evidence of an explicit review; the runtime does not guess a
binding from fuzzy names.

## Provider setup and quota

Set one of these variables in the runtime environment; never put its value in
Git, a binding, a report, or the state store:

```bash
export LIVETENNISAPI_KEY="..."
# accepted compatibility name:
export LIVETENNIS_API_KEY="..."
```

The collector polls at fixed monotonic deadlines every 30 seconds. It reserves
each request durably before dispatch and stops at 900 requests per UTC day. At
that cadence, one uninterrupted match can be observed for 7.5 hours. The final
100 calls of the documented 1,000-call free allowance are deliberately left for
discovery and recovery. Restarting the process does not reset the ledger.

The free endpoint is a scoreboard snapshot, not a guaranteed atomic point
stream. Only an adjacent, unambiguous legal score transition produces an
opportunity. Duplicates, skipped points, corrections, clock regressions, and
impossible states are retained as evidence but never assigned a fabricated
point winner.

## Commands

Use the CPython 3.14 environment pinned for this repository:

```bash
PY=/Users/mthanki/.venvs/inci-expert-py314/bin/python
$PY -m inci_shadow_lab --help
$PY -m inci_shadow_lab init-store --store /absolute/path/to/shadow-state
```

The explicit command surface is:

```text
init-store
validate-binding
collect
label-horizons
reconcile-settlement
train-prematch
train-adaptive
train-trade-value
evaluate
report
```

Before any network-backed operation, run its `--dry-run` form. A dry run
validates local configuration and reports `NO_EDGE_CLAIM`; it consumes no Live
Tennis request and performs no Kalshi request.

```bash
$PY -m inci_shadow_lab collect --store /absolute/path/to/shadow-state --dry-run
```

Command-specific inputs are explicit files or IDs. Use `--help` on a command
for the exact current contract. A non-dry collection requires the reviewed
binding, pinned model artifacts, a Live Tennis key, and public Kalshi ticker
mapping. Secrets are read only by the narrow Live Tennis transport.

## What is recorded

The state directory contains append-only, fsynced canonical JSONL streams for:

- raw provider snapshots and public market books;
- normalized transitions and non-actionable gaps;
- BUY_A, BUY_B, and WAIT actions and simulated fills;
- 30-, 60-, and 300-second liquidation labels;
- authoritative settlement revisions and labels;
- reviewed bindings, runtime configuration, manifests, and terminals;
- model artifacts, partitions, training runs, and one-time test reports.

Every derived record points back to immutable source evidence. `replay`
recomputes transitions, predictions, fills, fees, and labels and fails closed on
a mismatch. Do not hand-edit the store.

## Learning workflow

1. Train and freeze the surface-aware ATP/WTA prematch model using only records
   whose as-of time predates the match.
2. Start a match with prematch, adaptive, and trade-value artifact digests
   pinned in its manifest. Parameters never change during that match.
3. On each trustworthy score change, update match-local state and simulate all
   three actions. The model measures server, break advantage, deciding set,
   pressure, recent residuals, elapsed-play fatigue proxies, and surprise.
4. Label executable paper P&L after 30 seconds, 60 seconds, five minutes, and
   authoritative settlement using captured depth, latency, and fees.
5. Retrain only between completed matches. Split data chronologically by whole
   match into train, validation, and untouched test groups.
6. Evaluate the frozen version once on the held-out test group. Report sample
   count and independent match count, calibration, coverage, fee-inclusive P&L,
   drawdown, and match-cluster confidence intervals.

The conservation observation—whether a deciding-set leader can lose low-pressure
return points without materially worsening the outlook—is a signed interaction
whose coefficient is learned. It is not treated as a fact, and the report shows
its held-out slice even if the effect is zero or opposite.

## Limitations

- Thirty-second polling can miss multiple points. Those intervals are gaps, not
  training examples.
- Bootstrap and synthetic-test success do not establish predictive edge.
- The system needs enough independent completed matches; thousands of point
  rows from one match are not thousands of independent experiments.
- Public book snapshots do not reproduce queue position or every real fill.
- Paper fees, latency, depth, partial fills, and no-fills are modeled, but real
  execution can still be worse.
- Pending, disputed, amended, contradictory, or unknown settlements remain
  unresolved rather than being counted as zero.
- Results are for research, not proof of real-money profitability.

Keep the original raw inputs, published artifacts, test-evaluation ledger, and
reports together. A result without its replayable evidence and exact artifact
digests is not evaluable.
