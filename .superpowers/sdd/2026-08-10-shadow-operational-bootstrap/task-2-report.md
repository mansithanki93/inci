# Task 2 report — atomic approval and workspace artifacts

## RED

The first Task 2 test run was deliberately against the Task 1 baseline:

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup.ProposalApprovalTests -v
```

It failed as expected with:

```text
ImportError: cannot import name 'approve_proposal' from 'inci_shadow_lab.match_setup'
```

Two further protection tests were written before their fixes and failed as
expected: an extra unpinned artifact was accepted, and a re-signed binding
with a different Player A market ticker was accepted. A final manifest
coverage test failed with:

```text
AttributeError: 'WorkspaceManifest' object has no attribute 'event_ticker'
```

## GREEN

- Added `approve_proposal(workspace, proposal_digest, reviewed_by, reviewed_at)`.
  It loads only canonical local proposal JSON, requires the exact digest and a
  strictly pre-start approval time, creates a binding with the exact proposal
  identity, and generates scoped neutral bootstrap prematch/adaptive/trade
  artifacts at that approval cutoff.
- Added immutable `WorkspaceManifest` plus `ApprovedWorkspace` and
  `load_approved_workspace`. The loader rechecks canonical envelopes and
  digests, all provider/model/player/market identities, neutral paper-only
  metadata, artifact scopes/cutoffs, fixed 30-second cadence, canonical fixed
  paths, state identity, regular-file layout, and symlink/path escape refusal.
- Extended strict operator JSON handling with canonical proposal and workspace
  manifest readers/writers.
- Publication stages the complete replacement workspace, validates it locally,
  then renames the prior proposal-only workspace to a rollback sibling and
  atomically renames the staged directory into place. Pre-publication failures
  remove the stage and leave only `proposal.json`; identical retries return the
  same manifest and any differing approval fails closed.
- Added six approval/workspace tests covering generated artifacts, strict
  cutoff/digest/idempotency/conflict behavior, canonical path/file scope,
  binding-market orientation, and injected publication failure cleanup.

## Verification

```sh
.venv/bin/python -m unittest \
  tests.shadow_lab.test_match_setup \
  tests.shadow_lab.test_live_tennis_transition \
  tests.shadow_lab.test_operator_cli -v
```

Result: **44 tests passed**.

```sh
.venv/bin/python -m unittest discover -s tests/shadow_lab -t . -v
```

Result: **341 tests passed**.

```sh
.venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab
git diff --check
```

Both exited 0 with no diagnostics.

## Self-review

- The approval and loader paths make no network request and introduce no
  authenticated Kalshi or order capability.
- All generated artifacts carry `NO_EDGE_CLAIM`, `edge_claim=false`, and
  paper-only mode; prematch scope contains only the proposal's two exact model
  players, tour, and surface.
- The loader rejects tampered/noncanonical envelopes, digest changes, external
  paths, symlinks, unexpected artifacts, mismatched binding tickers, and an
  approval cutoff at scheduled start.
- Publication starts from a proposal-only workspace and preserves no partially
  approved root after an injected stage-write failure.

## Commit

`Add atomic paper workspace approval`

## Concerns

None for Task 2. Task 3 still needs to expose the local proposal/approval and
workspace resolution contracts through the operator CLI.

## Fix round 1 — reviewer findings

### RED

Before changing the original publication implementation, the focused approval
suite failed with five assertions and one error. The failures proved that the
old direct root-to-backup rename left an unsafe crash window, had no held
per-workspace `fcntl` lock, accepted a foreign valid state tree, and accepted
digest-valid but noncanonical proposal and manifest timestamp spellings. The
expected generation-and-pointer layout was also absent.

### GREEN

- Replaced root replacement publication with immutable
  `approvals/<manifest-digest>` generations and the sole atomic commit marker
  `current-approval.json`. The workspace root is never renamed away. Each
  generation is locally revalidated and fsynced before its pointer is written;
  unpointed stage/generation directories are ignored, and an identical retry
  can publish a completed orphan generation.
- Added an exclusive, regular-file `fcntl` lock per workspace that covers the
  current-state check, generation staging, validation, and pointer commit.
  Conflicting approvals cannot both commit; an identical retry remains
  idempotent.
- Added a canonical immutable state identity sentinel bound to manifest,
  proposal, binding, all artifacts, and state digest. State digest now includes
  the immutable approval inputs but excludes append-only runtime JSONL evidence.
  The loader rejects a foreign state tree while accepting valid runtime
  evidence append operations.
- Made typed proposal and manifest readers require exact raw-payload equality
  with `to_primitive(loaded_value)`, rejecting semantically equivalent but
  noncanonical UTC timestamp encodings.
- Removed the duplicate `MatchProposal` dataclass field declarations.

### Verification

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup.ProposalApprovalTests -v
```

Result: **13 tests passed**, including root-move injection, pointer-write
failure/retry, lock contention, foreign-state refusal, append-only evidence,
and noncanonical typed-loader regressions.

```sh
.venv/bin/python -m unittest discover -s tests/shadow_lab -t .
```

Result: **348 tests passed**.

```sh
.venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab
git diff --check
```

Both exited 0 with no diagnostics.

### Concerns

None. The persistent lock file is intentionally retained as an empty regular
file after release; it contains no approval data and scopes future approvals
to the same workspace.

## Fix round 2 — remaining review findings

### RED

The new focused regressions failed before this round's implementation:

- an injected pre-rename pointer-write crash left
  `.current-approval.json.*.tmp` in the strict workspace root;
- retaining the local immutable state sentinel while replacing runtime journal
  evidence from another approval loaded successfully;
- a nonempty journal without `derived_bindings`, and an unknown journal stream,
  also loaded successfully.

### GREEN

- `write_operator_json` now accepts a validated same-filesystem temporary
  directory. Approval pointer publication uses the internal
  `approvals/.stage-pointer` directory, so a crash before pointer rename cannot
  pollute the canonical workspace root. The retry test preserves an actual
  pointer temporary artifact and verifies that an identical retry commits.
- Nonempty state journals now accept only the known shadow-runtime streams,
  are replay-verified, and must contain exactly the selected approval's
  canonical binding, three canonical artifacts, and one runtime manifest with
  matching runtime binding digest, match ID, and ordered artifact pins. Empty
  freshly approved state remains valid.
- Added regressions for pointer-temp crash/retry, replayable evidence growth,
  mixed local/foreign derived evidence while retaining the local sentinel,
  missing runtime binding, and unknown evidence streams.

### Verification

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup.ProposalApprovalTests -v
```

Result: **17 tests passed**.

```sh
.venv/bin/python -m unittest discover -s tests/shadow_lab -t .
```

Result: **352 tests passed**.

```sh
.venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab
git diff --check
```

Both exited 0 with no diagnostics.

### Concerns

None. Runtime-state validation remains local and replay-only; it introduces no
provider I/O, authenticated Kalshi access, or order capability.

## Fix round 3 — unreferenced raw market evidence

### RED

Three new focused regressions failed before this fix: replay-valid but
unreferenced `raw_market_books` accepted a foreign ticker;
`raw_kalshi_markets` accepted a foreign ticker/event; and an approved ticker
paired with a different event ticker also loaded successfully.

### GREEN

- Runtime-journal loading now validates every `raw_market_books` row as a
  canonical `MarketBook` and requires its ticker to be exactly one of the two
  reviewed binding tickers.
- It validates every `raw_kalshi_markets` row as canonical public market
  evidence and requires both a reviewed ticker and the exact reviewed event
  ticker. This closes unreferenced, missing, and conflicting market-identity
  paths while preserving replay validation.
- Added three regressions covering foreign book ticker, foreign market
  ticker/event, and an approved ticker with a mismatched event.

### Verification

```sh
.venv/bin/python -m unittest tests.shadow_lab.test_match_setup.ProposalApprovalTests -v
```

Result: **20 tests passed**.

```sh
.venv/bin/python -m unittest discover -s tests/shadow_lab -t .
```

Result: **355 tests passed**.

```sh
.venv/bin/python -m compileall -q inci_shadow_lab tests/shadow_lab
git diff --check
```

Both exited 0 with no diagnostics.

### Concerns

None. The additional checks inspect only local canonical JSONL evidence.
