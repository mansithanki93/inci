# Shadow Lab Operational Bootstrap Design

**Date:** 2026-08-10

**Status:** Approved for implementation

## Objective

Make the adaptive tennis shadow lab operable from a fresh machine without weakening its research claims or paper-only safety boundary. Cursor or the shell injects secrets as environment variables. The repository stores no secret, loads no dotenv file, and never gives Kalshi credentials to the shadow runtime.

The operator must be able to prepare an exact upcoming ATP/WTA singles BO3 match, review the provider and Kalshi identities, approve the proposal, receive all neutral bootstrap artifacts, collect at a fixed 30-second cadence, retain 10 Live Tennis requests for recovery/settlement, and finish the last 300-second paper labels after score polling ends.

## Non-negotiable safety boundary

- `inci_shadow_lab` remains paper-only. It exposes exactly `BUY_A`, `BUY_B`, and `WAIT` simulations and has no order-create, order-cancel, authenticated Kalshi, portfolio, or position route.
- Live Tennis credentials are read only from `LIVETENNISAPI_KEY`, with `LIVETENNIS_API_KEY` as the existing compatibility fallback. Missing, empty, or obvious placeholder values fail before network access.
- Kalshi shadow market data stays unauthenticated and public. Ambient `KALSHI_*` variables may exist but must not affect requests, imports, headers, or behavior.
- All generated bootstrap models retain `NO_EDGE_CLAIM` and `edge_claim=false`. Setup does not describe them as expert or profitable.
- Player/contract orientation is never guessed from names. Exact Live Tennis match ID and exact two Kalshi YES tickers are operator inputs and are bound by a reviewed digest.
- No real secrets or secret-shaped values are written to proposals, manifests, journals, logs, exceptions, or test fixtures.

## Two-phase setup

### `prepare-match`

Inputs are a workspace path, exact Live Tennis match ID, exact Player A/Player B Kalshi YES tickers, model player IDs, and optional injected test services. The command:

1. Reads the injected Live Tennis key through the narrow transport.
2. Fetches an upcoming/live match metadata snapshot and rejects anything outside ATP/WTA main-draw singles BO3 on hard/clay/grass.
3. Fetches both public Kalshi market snapshots.
4. Requires exact requested tickers, distinct sides, one shared non-empty Event ticker, acceptable pre-settlement lifecycle, and capture clocks not in the future.
5. Writes a canonical non-secret `proposal.json` containing exact provider identity, model-ID mapping, market evidence identities/digests, preparation time, scheduled start, and `NO_EDGE_CLAIM`.
6. Prints the proposal digest for human review.

Preparation may occur only before the scheduled start. `normalize_match` remains strict for runtime live/completed score processing; a separate enrollment normalizer accepts `upcoming` without allowing an upcoming object into the score runtime.

### `approve-match`

Inputs are the workspace, exact proposal digest, and reviewer identity. The command samples the current UTC time under the workspace lock; callers cannot supply or backdate it. Approval must happen at or after preparation and strictly before the scheduled start. It revalidates the canonical proposal and atomically publishes:

- `binding.json`, using exact provider/model identities and reviewed digest;
- `artifacts/prematch.json`, scoped to the two model player IDs, tour, and surface;
- `artifacts/adaptive.json`;
- `artifacts/trade.json`;
- `artifacts/training-result.json` only for a reviewed trained approval;
- `run-manifest.json`, containing only paths, identities, digests, fixed cadence, paper-only mode, and claim status;
- the empty append-only `state/` store.

Neutral bootstrap artifact cutoff is the approval time. Reviewed trained artifacts retain their own strictly pre-start cutoffs and are copied without mutation. Re-running the identical approval before start is idempotent. Conflicting proposals, digests, reviewers, artifacts, or an existing different manifest fail closed without partial publication.

## Workspace operation

`collect`, `label-horizons`, and `reconcile-settlement` require one `--workspace`. It resolves the approved manifest and exact artifacts. Runtime commands do not accept arbitrary stores, bindings, artifacts, or training-result paths. Training and evaluation remain offline file/store workflows. Activating a trained bundle later requires a separately reviewed workspace approval; it cannot bypass approval through a runtime flag.

`doctor --workspace ...` performs no network calls and reports only readiness facts:

- Live Tennis key: configured/missing/placeholder (never its value);
- Kalshi market data: public/no key required;
- paper-only capability boundary: enabled;
- proposal or approval state;
- binding/artifact/manifest digest consistency;
- artifact scope, namespace, cutoff, and scheduled-start compatibility;
- state replay validity when the store has derived evidence;
- shared quota location and current UTC-day use.

Dry-run uses the same local validation and never spends quota.

## Provider quota and locking

The Live Tennis free plan permits 100 requests per UTC day. One shared quota ledger, independent of match workspace, accounts across every process and match. Its default is `${INCI_SHADOW_STATE_ROOT:-~/.local/state/inci-shadow}/live-tennis-quota`; tests inject a temporary root. The configured provider-state base and final ledger must both be disjoint from the canonical workspace root.

- Transport hard limit: 100/day.
- Collection allowance: at most 90/day across match metadata and score polls.
- Reserved allowance: final 10 calls remain available for recovery and settlement.
- Default fresh collection: one metadata request plus at most 89 score polls.

Every mutating workspace command holds a non-blocking per-workspace process lock. A second process receives `workspace_busy`; it never opens a competing journal writer.

## Post-roll labeling

After the final Live Tennis score poll, `collect` keeps polling only public Kalshi books/market lifecycle at the same fixed 30-second cadence for a configurable post-roll, default 300 seconds. It performs no Live Tennis call and no simulated new entry during post-roll. It only finalizes existing 30/60/300-second outcomes with causal evidence. `--post-roll-seconds` must be a non-negative multiple of 30.

## Failure behavior

- Any write failure after workspace mutation begins poisons that invocation; restart must pass manifest/replay checks before continuing.
- Network or schema failure during preparation leaves no approved workspace.
- A proposal is never silently refreshed after review; new evidence creates a new proposal digest and requires new approval.
- Upcoming/live metadata identity must exactly equal the approved identity at collection start.
- Settlement remains provider-terminal-first and retryable until the public sibling markets become authoritative.

## Verification

Tests must prove:

- upcoming enrollment succeeds while runtime normalization still rejects upcoming;
- exact proposal digest and approval cutoff/orientation rules;
- neutral prematch/adaptive/trade artifact generation and idempotent atomic publication;
- same-event Kalshi pair validation and rejection of swapped/cross-event/malformed markets;
- environment lookup redaction and placeholder rejection;
- ambient Kalshi credentials have no effect and no order-capable import appears;
- provider-wide 100-call ledger with 90-call collection ceiling and 10-call reserve across two workspaces/processes;
- process-lock exclusion;
- workspace manifest resolution and dry-run/doctor cross-artifact validation;
- exact 30-second post-roll, no new actions, and final horizon evidence;
- full shadow-lab suite plus core/integrity/capability tests.
