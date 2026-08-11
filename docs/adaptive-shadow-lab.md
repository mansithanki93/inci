# Adaptive Tennis Shadow Lab

The shadow lab is a paper-only research workflow for one exact ATP/WTA
main-draw singles best-of-three match. It observes Live Tennis scores and public
Kalshi books, then simulates `BUY_A`, `BUY_B`, and `WAIT`. It cannot create,
cancel, or reconcile a real order.

Every proposal, approved manifest, model artifact, and workspace-flow command
status is marked `NO_EDGE_CLAIM`; artifacts also carry `edge_claim=false`.
Bootstrap readiness proves only that the evidence pipeline works. It is not an
expert opinion, a trade recommendation, or evidence of profitability.

## Safety and credentials

The package has two narrow network capabilities:

- Live Tennis: authenticated GET for one exact match and its score;
- Kalshi: unauthenticated GET for one exact market or its public order book.

There is no authenticated Kalshi client, portfolio route, order route, mode
switch, or credential that can enable real trading. Ambient `KALSHI_*`
variables are ignored. The paper broker receives captured books, never a
network session.

Cursor or the launching shell must inject the Live Tennis key. The repository
does not load `.env`, Keychain, or another credential file, and no CLI flag
accepts a key. `.env.example` is a rejected placeholder, not configuration.

For a shell:

```bash
export LIVETENNISAPI_KEY="<real value supplied outside Git>"
# Compatibility fallback, used only when the primary name is absent:
# export LIVETENNIS_API_KEY="<real value supplied outside Git>"
```

For Cursor, configure `LIVETENNISAPI_KEY` in the environment that launches the
agent or command. `.cursor/environment.json` installs the pinned runtime but
does not hold the secret. Missing, empty, and obvious placeholder values fail
before a provider request. Never paste a key into this repository, a workspace,
an issue, or command output.

Use the repository-local CPython 3.14 environment:

```bash
bash .cursor/install.sh
PY=.venv/bin/python
```

## Human inputs

Before preparation, obtain and verify these exact values; the lab never fuzzy
matches names or infers contract orientation:

- Live Tennis match ID;
- model player ID corresponding to provider Player A;
- model player ID corresponding to provider Player B;
- Kalshi YES ticker corresponding to Player A;
- Kalshi YES ticker corresponding to Player B;
- an absolute workspace path outside Git.

The provider record must explicitly establish ATP/WTA main-draw singles,
best-of-three, hard/clay/grass, a scheduled start, and `upcoming` status. The
two public Kalshi markets must be distinct sides of one Event.

## Exact operator flow

Set non-secret shell variables for the reviewed identities:

```bash
WORKSPACE=/absolute/path/to/matches/provider-match-id
MATCH_ID=provider-match-id
MODEL_A_ID=exact-model-player-a-id
MODEL_B_ID=exact-model-player-b-id
PLAYER_A_TICKER=EXACT-PLAYER-A-YES-TICKER
PLAYER_B_TICKER=EXACT-PLAYER-B-YES-TICKER
```

### 1. Prepare

Preparation fetches one exact provider match and exactly the two requested
public markets. It writes only `proposal.json` and prints its digest.

```bash
$PY -m inci_shadow_lab prepare-match \
  --workspace "$WORKSPACE" \
  --match-id "$MATCH_ID" \
  --model-player-a-id "$MODEL_A_ID" \
  --model-player-b-id "$MODEL_B_ID" \
  --player-a-ticker "$PLAYER_A_TICKER" \
  --player-b-ticker "$PLAYER_B_TICKER"
```

Inspect `$WORKSPACE/proposal.json`. Confirm the scheduled start, tour, surface,
provider Player A/B order, model-ID mapping, both tickers, shared Event ticker,
paper mode, and `NO_EDGE_CLAIM`. If any value is wrong, do not approve; create a
new empty workspace and prepare again.

### 2. Approve

Copy the printed proposal digest exactly and supply the reviewer identity.
Approval samples the current UTC time while holding the workspace lock; the
timestamp cannot be supplied or backdated. It must be at or after proposal
preparation and strictly before the scheduled start:

```bash
PROPOSAL_DIGEST=64-character-digest-from-prepare
REVIEWED_BY=operator-identity

$PY -m inci_shadow_lab approve-match \
  --workspace "$WORKSPACE" \
  --proposal-digest "$PROPOSAL_DIGEST" \
  --reviewed-by "$REVIEWED_BY"
```

Approval is local and atomic: it makes no provider or Kalshi request. An
identical pre-start retry is idempotent; a conflicting retry fails closed. The
sampled time is recorded in the binding and manifest and is the neutral
bootstrap artifact cutoff.

Omitting model paths creates the neutral bootstrap. To promote a frozen trained
bundle for this future match, run the same approval with both reviewed paths:

```bash
$PY -m inci_shadow_lab approve-match \
  --workspace "$WORKSPACE" \
  --proposal-digest "$PROPOSAL_DIGEST" \
  --reviewed-by "$REVIEWED_BY" \
  --prematch-artifact /absolute/path/to/prematch.json \
  --training-result /absolute/path/to/training-result.json
```

The two flags are inseparable. Approval strictly reloads both files, checks
their cutoffs and exact match scope, and copies their immutable artifacts into
the workspace. Trained artifacts keep their own validated pre-start cutoffs;
approval freezes them without rewriting those cutoffs. `--dry-run` performs
the same locked local validation with the current clock and without writing.

### 3. Check readiness

`doctor` is local, makes no network request, and never prints the key:

```bash
$PY -m inci_shadow_lab doctor --workspace "$WORKSPACE"
```

Proceed only when it reports `live_tennis_api_key=configured`,
`kalshi_public=credential-blind`, `kalshi_key_required=false`,
`paper_only=enabled`, `workspace=approved`, `workspace_digests=valid`,
`workspace_replay=valid`, and `quota_status=valid`. It also prints the canonical
`quota_root`, `quota_utc_day`, `quota_used`, and `collection_remaining`.
Missing and placeholder Live Tennis values are reported by status; the value
is never printed. A useful preflight also validates the exact runtime inputs
and prints `poll_count=auto`, `quota_used`, `collection_remaining`, and
`effective_poll_count` without spending quota or writing state:

```bash
$PY -m inci_shadow_lab collect \
  --workspace "$WORKSPACE" \
  --latency-ms 500 \
  --max-staleness-ms 5000 \
  --post-roll-seconds 300 \
  --dry-run
```

### 4. Collect and post-roll

Start collection only for the approved exact match:

```bash
$PY -m inci_shadow_lab collect \
  --workspace "$WORKSPACE" \
  --latency-ms 500 \
  --max-staleness-ms 5000 \
  --post-roll-seconds 300
```

Score polls use fixed monotonic deadlines every 30 seconds. Only an adjacent legal
score transition creates the simultaneous `BUY_A`, `BUY_B`, and `WAIT` paper
actions. Duplicates, skipped points, corrections, and untrustworthy timestamps
remain non-actionable evidence.

Leaving `--poll-count` unset is the normal path: collection automatically uses
the remaining same-day collection allowance after reserving its metadata call.
Use an explicit lower count only for a deliberately shorter run.

After the last score poll, the default 300-second post-roll makes no Live
Tennis request and creates no action. It captures only public books and market
lifecycle at 30-second deadlines through +300 seconds so the final paper
horizon can be labeled. `--post-roll-seconds` must be zero or a non-negative
multiple of 30. Keep 300 unless deliberately diagnosing an interrupted run.

If post-roll was interrupted, this public-only command can catch up due labels:

```bash
$PY -m inci_shadow_lab label-horizons --workspace "$WORKSPACE"
```

### 5. Record terminal evidence and settlement

After Live Tennis reports the match completed, run:

```bash
$PY -m inci_shadow_lab reconcile-settlement --workspace "$WORKSPACE"
```

The command first durably records the provider terminal, which prevents later
paper decisions. It then reads the two public Kalshi markets. Only one mutually
consistent finalized sibling pair produces authoritative settlement labels.
Pending, disputed, amended, void, contradictory, or unavailable outcomes stay
unresolved; rerun the same command later.

### 6. Replay, build rows, train, and evaluate

Resolve the immutable approved state path from the workspace layout below, then
verify it before using any row:

```bash
MANIFEST_DIGEST=64-character-digest-from-approve
MATCH_STATE="$WORKSPACE/approvals/$MANIFEST_DIGEST/state"
$PY -m inci_shadow_lab report --store "$MATCH_STATE"
```

Training aliases replay every supplied match store and build causal adaptive
and trade rows internally. They publish one coupled adaptive/trade result; they
require enough independent completed matches, not merely many rows from one
match:

```bash
$PY -m inci_shadow_lab train-adaptive \
  --store /absolute/path/to/model-ledger \
  --match-store /absolute/path/to/match-01-state \
  --match-store /absolute/path/to/match-02-state \
  --output /absolute/path/to/training-result.json \
  --min-train-matches 30 \
  --validation-matches 10 \
  --test-matches 10
```

The default split is chronological and grouped by whole match. Retrain only
between completed matches. For each future match, prepare a new proposal and
promote the prematch artifact plus coupled training result through the paired
`approve-match` flags above. That approval freezes all three models for the
entire match. A training result can never be injected into `collect`,
`label-horizons`, or `reconcile-settlement`.

Commit the future evaluation identities before their starts, then evaluate the
frozen bundle once after every enrolled match is authoritative:

```bash
$PY -m inci_shadow_lab evaluate \
  --store /absolute/path/to/evaluation-ledger \
  --enroll \
  --training-result /absolute/path/to/training-result.json \
  --prematch-artifact /absolute/path/to/prematch.json \
  --future-matches-json /absolute/path/to/future.json \
  --cohort-plan /absolute/path/to/cohort.json

$PY -m inci_shadow_lab evaluate \
  --store /absolute/path/to/evaluation-ledger \
  --training-result /absolute/path/to/training-result.json \
  --cohort-plan /absolute/path/to/cohort.json \
  --match-store /absolute/path/to/future-match-state \
  --output /absolute/path/to/evaluation-report.json

$PY -m inci_shadow_lab report \
  --store /absolute/path/to/evaluation-ledger \
  --evaluation-report /absolute/path/to/evaluation-report.json
```

`future.json` is an array of exact identities, for example
`[{"match_id":"provider-match-id","started_at":"2026-08-10T20:00:00Z"}]`.

## Workspace and global state

One approved workspace has this canonical shape; do not hand-edit it:

```text
match-workspace/
├── proposal.json
├── current-approval.json
└── approvals/
    └── <manifest-digest>/
        ├── binding.json
        ├── run-manifest.json
        ├── artifacts/
        │   ├── prematch.json
        │   ├── adaptive.json
        │   ├── trade.json
        │   └── training-result.json  # trained approval only
        └── state/
            ├── identity.json
            ├── raw/
            └── derived/
```

Each derived record links to immutable raw evidence. `ReplayVerifier`
recomputes transitions, predictions, fills, fees, horizon labels, and
settlement labels and fails closed on a mismatch. The active generation is
selected atomically by `current-approval.json`. A neutral bootstrap generation
contains only prematch/adaptive/trade artifacts. A trained generation also
persists the exact reviewed training-result wrapper; `run-manifest.json` and
`state/identity.json` bind its digest. A non-blocking lock on the workspace
directory prevents concurrent workspace mutations, doctor reads, and
approval/runtime dry-runs.

Live Tennis quota is global across workspaces and cooperative processes. Its
default location is:

```text
${INCI_SHADOW_STATE_ROOT:-~/.local/state/inci-shadow}/live-tennis-quota
```

The FREE limit is 100 requests/day per UTC day. The collection cap is 90 requests,
reserving calls 91–100 for terminal/recovery work. With
`--poll-count` omitted, collection and its dry-run preflight read the shared
ledger and use the remaining allowance after the collection metadata call:
normally 88 score polls when same-day preparation used one call, or 89 when it
did not. That upper bound is about 44.5 minutes. Any other same-day provider
call reduces the automatic count. `collection_remaining` includes that
metadata call, so auto `effective_poll_count` is one less; an explicit count
above it fails before any provider GET. `doctor` and dry-run inspect this ledger
under a shared lock and never create or repair it. Restarting a process does
not reset quota. The quota directory must remain outside every match workspace.

## Research limitations

- Thirty-second snapshots can miss points; ambiguous intervals are gaps, not
  invented training examples.
- Public books do not reproduce queue position or every real fill. Paper IOC
  fees, latency, depth, partial fills, and no-fills are models.
- Thousands of point rows from one match are not thousands of independent
  experiments.
- Pending or contradictory settlements are unknown, not zero-valued results.
- Bootstrap and synthetic success establish no predictive edge.
- Held-out evaluation is evidence about this paper model only. It does not
  prove real-money profitability and does not authorize real trading.

Keep raw evidence, approved artifacts, training outputs, cohort plans, and the
one-time evaluation report together. A result without replayable evidence and
exact artifact digests is not evaluable.
