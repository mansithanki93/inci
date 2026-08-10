# Shadow Lab Operational Bootstrap Implementation Plan

> **For Codex:** Execute with `superpowers:subagent-driven-development`. Each task requires strict RED-GREEN TDD, a focused independent review, and a commit before the next task.

**Goal:** Turn the existing paper-only adaptive tennis shadow lab into a safe, one-workspace operational workflow for exact upcoming matches while retaining neutral claims and public-only Kalshi access.

**Architecture:** Add canonical setup contracts and pure validation first, then atomic workspace approval/artifact publication, then expose the workflow through the CLI, and finally harden shared quota/locking/post-roll operation. Existing live score, runtime, model, replay, and public Kalshi contracts remain the source of truth.

**Tech stack:** Python 3.14 stdlib dataclasses/Decimal/JSON/fcntl, existing `requests` transport seams, `unittest`, append-only `JsonlStore`.

## Global Constraints

- `inci_shadow_lab` must remain incapable of real Kalshi orders. No authenticated Kalshi request, credential header, legacy client import, create/cancel endpoint, portfolio route, or mode switch may enter its transitive runtime.
- Credentials come only from `LIVETENNISAPI_KEY` or compatibility fallback `LIVETENNIS_API_KEY`. Cursor/shell owns injection. Do not implement dotenv, Keychain, CLI secret flags, or secret persistence. Reject obvious placeholder values before network access.
- Kalshi data is public GET-only and ignores every `KALSHI_*` environment variable.
- Exact identifiers only; never fuzzy-match names or infer ticker orientation.
- ATP/WTA main-draw singles BO3, hard/clay/grass only.
- All bootstrap artifacts and outputs say `NO_EDGE_CLAIM`, `edge_claim=false`, and paper-only.
- Fixed cadence remains exactly 30 seconds. Post-roll performs no Live Tennis calls and creates no new actions.
- Use `apply_patch` for edits. Preserve unrelated work. Every production change begins with a failing focused test.

### Task 1: Add strict pre-start proposal contracts

**Files:**
- Create: `inci_shadow_lab/match_setup.py`
- Modify: `inci_shadow_lab/live_tennis.py`
- Create: `tests/shadow_lab/test_match_setup.py`
- Modify: `tests/shadow_lab/test_live_tennis_transition.py`

**RED:** Add tests that require a separate enrollment normalizer to accept only `upcoming` or `live` ATP/WTA main-draw singles BO3 with explicit scheduled time, while `normalize_match` continues rejecting `upcoming`. Add canonical `MatchProposal.create(...)` tests for exact provider/model identity, exact two requested Kalshi market tickers, same Event ticker, distinct orientation, non-future capture, pre-start preparation, deterministic record/digest, serialization round trip, and rejection of swapped/cross-event/malformed/settled input. Confirm no secret field can be represented.

**GREEN:** Implement the minimum immutable contracts and validators. Reuse `KalshiMarket` plus `validate_market_evidence`; do not add a network call here. Use canonical domain-separated hashes and strict UTC values. Proposal claim status is exactly `NO_EDGE_CLAIM` and mode is exactly `paper`.

**Verify:** focused setup/normalization tests, compile, diff check. Commit.

### Task 2: Add atomic approval and workspace artifacts

**Files:**
- Modify: `inci_shadow_lab/match_setup.py`
- Modify: `inci_shadow_lab/operator_io.py`
- Modify: `tests/shadow_lab/test_match_setup.py`

**RED:** Test `approve_proposal(workspace, proposal_digest, reviewed_by, reviewed_at)` publishes exactly one binding, neutral prematch/adaptive/trade artifacts, state store, and run manifest. Require cutoff strictly before scheduled start, exact digest, model namespace/player scope, `NO_EDGE_CLAIM`, paper-only mode, canonical path/digest validation, idempotent identical retry, conflict refusal, and atomic cleanup/no partial approved files after injected publication failure.

**GREEN:** Add strict JSON loaders/writers and a staging-directory plus atomic rename publication. Generate the binding with exact proposal identity. Generate prematch bootstrap scoped to proposal tour/model IDs/surface and existing adaptive/trade bootstraps at the same approval cutoff. Define `WorkspaceManifest` and `load_approved_workspace` that revalidates every digest, scope, cutoff, path confinement, and state identity without network access.

**Verify:** focused setup/operator-I/O tests, Tasks 1-2 cumulative tests, compile, diff check. Commit.

### Task 3: Expose prepare/approve/doctor and workspace resolution

**Files:**
- Modify: `inci_shadow_lab/operator.py`
- Modify: `inci_shadow_lab/cli.py`
- Modify: `inci_shadow_lab/live_tennis_transport.py`
- Modify: `tests/shadow_lab/test_operator_cli.py`
- Modify: `tests/shadow_lab/test_live_tennis_transport.py`
- Modify: `tests/shadow_lab/test_capability_boundary.py`
- Add: `.env.example`

**RED:** Add callback-free CLI tests for `prepare-match`, `approve-match`, and `doctor`; `prepare-match` uses injected provider/public-market sessions and writes only the proposal; `approve-match` is local; `doctor` is local and redacted. Test existing collect/label/settle commands resolve `--workspace`, reject mixed explicit inputs, and fail before network on cross-artifact mismatch. Test key precedence/compatibility, empty/placeholder rejection, no error leakage, and that ambient Kalshi credential variables do not affect requests or imports.

**GREEN:** Add minimal environment lookup helper used by the existing Live Tennis transport, plus a placeholder-only `.env.example`. Add operator orchestration and CLI parsers/dispatch. `prepare-match` fetches one exact match and two exact public markets, then calls Task 1 pure contracts. `approve-match` calls Task 2. `doctor` reports statuses only. Workspace resolution feeds the existing runtime files. Preserve legacy explicit arguments and reject ambiguous mixes.

**Verify:** focused CLI/transport/capability tests, Tasks 1-3 cumulative tests, compile, CLI help, diff check. Commit.

### Task 4: Collapse runtime operation to approved workspaces

**Files:**
- Modify: `inci_shadow_lab/cli.py`
- Modify: `inci_shadow_lab/operator.py`
- Modify: `tests/shadow_lab/test_operator_cli.py`
- Modify: `tests/shadow_lab/test_runtime_cli.py`
- Modify: `tests/shadow_lab/test_capability_boundary.py`

**Architecture ruling:** The user's simplicity directive supersedes Task 3's compatibility branch. `collect`, `label-horizons`, and `reconcile-settlement` have one operational truth: an approved workspace. Offline training/evaluation keep explicit stores/files. Runtime activation of a trained model needs a future reviewed approval flow and is not accepted by direct `--training-result` injection.

**RED:** Prove all three runtime CLI commands require `--workspace` and reject `--store`, binding/artifact, and training-result flags. Prove the three Python orchestration functions accept a workspace plus scalar runtime options/services only. Prove an invalid/tampered workspace fails before quota/network, while two valid workspaces share a safe provider root outside both. Preserve paper-only/public-Kalshi capability tests.

**GREEN:** Remove runtime explicit-path parser branches, `_runtime_model_paths`, direct loader/preflight compatibility code, handler injection fallback, and match-store-derived quota rules. Runtime operator functions call `load_approved_workspace()` exactly once. Resolve the quota independently and validate its configured base and final path only against the canonical workspace root. Keep `train-*`, `evaluate`, and offline report path/store APIs unchanged.

**Verify:** focused operator/runtime/capability tests, full shadow suite, compile/help/diff check. Commit and independently review before Task 5.

### Task 5: Enforce shared quota, workspace lock, and 300-second post-roll

**Files:**
- Modify: `inci_shadow_lab/live_tennis_transport.py`
- Modify: `inci_shadow_lab/operator.py`
- Modify: `inci_shadow_lab/cli.py`
- Modify: `tests/shadow_lab/test_live_tennis_transport.py`
- Modify: `tests/shadow_lab/test_operator_cli.py`

**RED:** Prove two match workspaces and concurrent transports share one UTC-day ledger; collection cannot consume beyond 90 but settlement/recovery may use calls 91-100; call 101 fails before dispatch. Test the global root override and no secret persistence. Test a second mutating process receives `workspace_busy`. Test default post-roll captures public book/market evidence at exact +30-second deadlines through +300, makes no Live Tennis request, opens no new decisions, and allows last-entry 300-second labels; invalid intervals fail closed.

**GREEN:** Raise the transport hard limit to 100 and separate the operator collection allowance of 90. Resolve one provider-wide ledger from injected services, `INCI_SHADOW_STATE_ROOT`, or the documented home-state default. Add a non-blocking `fcntl` workspace lock around mutating commands. Extend `collect` with `post_roll_seconds=300`, exact monotonic deadlines, public evidence-only captures, and label finalization.

**Verify:** focused quota/operator tests, Tasks 1-4 cumulative tests, compile, diff check. Commit.

### Task 6: Finish documentation and end-to-end verification

**Files:**
- Modify: `docs/adaptive-shadow-lab.md`
- Modify: `README.md` only if its operator entry point is otherwise inaccurate
- Create or modify: `tests/shadow_lab/test_operational_bootstrap_e2e.py`

**RED:** Add a full injected-services scenario: placeholder env rejection; real-shaped injected Live Tennis key; prepare upcoming exact match; approve digest; doctor ready; start live collection from workspace; simulate BUY_A/BUY_B/WAIT only; run 300-second post-roll; reconcile provider terminal then authoritative public settlement; replay; build training rows. Assert all outputs remain paper-only/`NO_EDGE_CLAIM`, no secret bytes occur anywhere under workspace, exact two public Kalshi routes only, and no order capability is importable.

**GREEN:** Fix only integration defects found by the scenario. Document Cursor/shell environment injection, exact commands, required human inputs, workspace layout, global quota, post-roll, neutral bootstrap limitation, training/evaluation workflow, and explicit prohibition of real trading.

**Verify:** focused end-to-end test; full `tests/shadow_lab`; 222 core tests; 58 integrity tests; focused prior/gate suites; compileall; `git diff --check`. Request independent whole-branch review and fix all high/medium findings. Commit.
