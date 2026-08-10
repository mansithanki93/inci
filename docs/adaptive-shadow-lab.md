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

Create it from a reviewed binding-spec JSON with exactly these fields:
`provider_id_namespace`, `match_id`, both provider player IDs and names,
`model_id_namespace`, both model player IDs, `tour`, `surface`, `scheduled_at`,
`event_ticker`, both player tickers, `reviewed_at`, and `reviewed_by`. The
command derives and validates the immutable record and review digest; the
runtime never guesses a binding from fuzzy names.

## Provider setup and quota

Set one of these variables in the runtime environment; never put its value in
Git, a binding, a report, or the state store:

```bash
export LIVETENNISAPI_KEY="..."
# accepted compatibility name:
export LIVETENNIS_API_KEY="..."
```

The collector polls at fixed monotonic deadlines every 30 seconds. It reserves
each request durably before dispatch and stops at 90 requests per UTC day. The
current FREE allowance is 100 requests/day, so 10 calls remain reserved for
discovery and recovery. After the required match-metadata lookup, a collection
run can make at most 89 score polls—about 44.5 minutes at this cadence.
Restarting the process does not reset the ledger.

The shared quota ledger lives in one owner-only provider-state directory
(`0700`) and file (`0600`). Transports are process-local: a child created by
`fork` must construct its own transport rather than use an inherited instance.
The ledger lock coordinates cooperative processes running as that same owner.
Retained descriptors protect an active transport from pathname replacement,
but deletion or replacement of the entire private provider-state root by its
owner between independent transport lifecycles is outside this local trust
boundary.

The free endpoint is a scoreboard snapshot, not a guaranteed atomic point
stream. Only an adjacent, unambiguous legal score transition produces an
opportunity. Duplicates, skipped points, corrections, clock regressions, and
impossible states are retained as evidence but never assigned a fabricated
point winner.

## Commands

Use the CPython 3.14 environment pinned for this repository. The first command
creates neutral adaptive and trade artifacts; both are explicitly
`NO_EDGE_CLAIM`:

```bash
PY=/Users/mthanki/.venvs/inci-expert-py314/bin/python
STATE=/absolute/path/to/one-match-state
ARTIFACTS=/absolute/path/to/artifacts

$PY -m inci_shadow_lab init-store \
  --store "$STATE" \
  --bootstrap-cutoff 2026-08-01T00:00:00Z \
  --artifact-dir "$ARTIFACTS"
```

Create and validate the reviewed binding against a previously captured Live
Tennis match JSON, then train the prematch artifact from the strict historical
CSV:

```bash
$PY -m inci_shadow_lab validate-binding \
  --store "$STATE" --binding binding.json \
  --binding-spec binding-spec.json --match-json match.json

$PY -m inci_shadow_lab train-prematch \
  --store "$STATE" --csv history.csv \
  --cutoff 2026-08-01T00:00:00Z --output prematch.json
```

Run the same collection command once with `--dry-run`, then without it. A dry
run requires and validates the real files, digests, configuration, and provider
key, but makes no network request and writes no state:

```bash
$PY -m inci_shadow_lab collect \
  --store "$STATE" --binding binding.json \
  --prematch-artifact prematch.json \
  --adaptive-artifact "$ARTIFACTS/bootstrap-adaptive.json" \
  --trade-artifact "$ARTIFACTS/bootstrap-trade.json" \
  --poll-count 89 --latency-ms 500 --max-staleness-ms 5000 \
  --dry-run

$PY -m inci_shadow_lab collect \
  --store "$STATE" --binding binding.json \
  --prematch-artifact prematch.json \
  --adaptive-artifact "$ARTIFACTS/bootstrap-adaptive.json" \
  --trade-artifact "$ARTIFACTS/bootstrap-trade.json" \
  --poll-count 89 --latency-ms 500 --max-staleness-ms 5000
```

The collector automatically finalizes any due 30/60/300-second labels. These
commands safely catch up from durable public-book evidence and later reconcile
the provider terminal with the authoritative Kalshi sibling pair:

```bash
$PY -m inci_shadow_lab label-horizons \
  --store "$STATE" --binding binding.json \
  --prematch-artifact prematch.json \
  --adaptive-artifact "$ARTIFACTS/bootstrap-adaptive.json" \
  --trade-artifact "$ARTIFACTS/bootstrap-trade.json"

$PY -m inci_shadow_lab reconcile-settlement \
  --store "$STATE" --binding binding.json \
  --prematch-artifact prematch.json \
  --adaptive-artifact "$ARTIFACTS/bootstrap-adaptive.json" \
  --trade-artifact "$ARTIFACTS/bootstrap-trade.json"
```

A pending, disputed, or contradictory Kalshi pair does not emit a provisional
P&L label. The provider terminal is retained and the match is locked; rerun the
same settlement command later. Only one mutually consistent finalized sibling
pair completes settlement and makes the match trainable.

After enough independently completed match stores exist, either training alias
runs one coupled adaptive-plus-trade training job and publishes one coherent
result bundle:

```bash
$PY -m inci_shadow_lab train-adaptive \
  --store /absolute/path/to/model-ledger \
  --match-store /absolute/path/to/match-1 \
  --match-store /absolute/path/to/match-2 \
  --output training-result.json \
  --min-train-matches 30 --validation-matches 10 --test-matches 10
```

For later collection, replace both standalone bootstrap artifact arguments with
`--training-result training-result.json`. Standalone trained adaptive/trade
files are rejected so mismatched heads cannot be combined.

Enroll future matches before they start, then evaluate that exact frozen cohort
once after every enrolled match store is complete:

```bash
$PY -m inci_shadow_lab evaluate \
  --store /absolute/path/to/evaluation-ledger --enroll \
  --training-result training-result.json --prematch-artifact prematch.json \
  --future-matches-json future.json --cohort-plan cohort.json

$PY -m inci_shadow_lab evaluate \
  --store /absolute/path/to/evaluation-ledger \
  --training-result training-result.json --cohort-plan cohort.json \
  --match-store /absolute/path/to/future-match-1 \
  --output evaluation-report.json

$PY -m inci_shadow_lab report \
  --store /absolute/path/to/evaluation-ledger \
  --evaluation-report evaluation-report.json
```

`future.json` is an array of exact identities such as
`[{"match_id":"provider-match-id","started_at":"2026-08-10T12:00:00Z"}]`.
Use `$PY -m inci_shadow_lab COMMAND --help` for optional tuning arguments.
Secrets are read only by the narrow Live Tennis GET transport.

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
