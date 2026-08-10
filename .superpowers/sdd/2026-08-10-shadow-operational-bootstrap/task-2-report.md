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
