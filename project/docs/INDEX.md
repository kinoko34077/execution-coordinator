# Documentation Index

## Current operational state

- `packages/kinotch-time-policy/README.md` — #235 / PR #236 統合済み独立共通休日・料金判定。Python 3.10+。両実行経路の共通化は EC #255 / dev_agent #202 でソース統合済み。未完了の更新・実運用条件は devflow #1276 / #1281 と #235 を参照。

- `GPT_LIVENESS_PROJECTION.md` — optional read-only KAEP GPT-response evidence projection, finite freshness and explicit non-authority; F5A–D adapter does not ingest GitHub comments independently.

- `CURRENT_STATE.md` — accepted v0.1 runtime behavior, merged-main verification, operational smoke evidence, known limitations and next action.
- `pyproject.toml` / Issue #167 / [merged PR #168](https://github.com/kinoko34077/execution-coordinator/pull/168) — accepted installable, zero-runtime-dependency distribution of the existing read-only snapshot reader; this packages existing code and grants no Claim or execution authority (main `00fb0a76268b45d13c0d6fe5598fa961f3298d7d`).

## Implementation plan

- `docs/superpowers/plans/2026-09-27-v01-agent-first-core.md`
- `docs/superpowers/plans/2026-09-28-phase1-managed-frontier.md`
- `docs/superpowers/plans/2026-09-28-phase2-frontier-ranking.md`
- `docs/superpowers/plans/2026-09-28-phase3-capability-match.md`
- `docs/superpowers/plans/2026-09-28-phase5-execution-request.md`
- `docs/superpowers/plans/2026-09-28-phase4-autonomous-cycle.md`

## Runtime entry points

- `src/execution_coordinator/model.py` — runtime data model and bounded idempotency retention invariant.
- `src/execution_coordinator/engine.py` — pure claim/lease/fencing state transitions.
- `src/execution_coordinator/snapshot.py` — strict system-Issue snapshot codec with retention-order preservation. Writes compact JSON (schema v1, same fields and retention order); legacy whitespace-formatted snapshots remain readable.
- `src/execution_coordinator/github_state.py` — GitHub Issue REST state adapter.
- `src/execution_coordinator/query.py` — existing strict read-only snapshot reader; `get_state_result()` preserves validated source `updated_at` metadata.
- `src/execution_coordinator/frontier.py` — read-only composition of trusted discovery, runtime state and claimability projections.
- `src/execution_coordinator/managed_frontier.py` — deterministic read-only enumeration of normal and reconciliation demand from exact managed-repository Control identities.
- `src/execution_coordinator/ranking.py` — explicit metadata validation, hard dependency/claimability filters, and deterministic read-only frontier ranking.
- `src/execution_coordinator/portfolio_metadata.py` — strict portfolio-v2 companion metadata binding into existing ranking/requirements evidence.
- `src/execution_coordinator/bootstrap_pickup.py` — repository-scoped v1 plus portfolio null-target evidence composition and the existing single-selection claim bridge. Exact read-only CLI preflight: `pickup --target owner/repo --target-task-ref owner/repo#123 --expected-head <full-main-sha>` with the ordinary worker/devflow arguments. This requires the canonical Devflow reader dependencies and rejects `--execute` before I/O; matching HEAD observations and a classifier result do not authorize execution.
- `src/execution_coordinator/exact_claim_recovery.py` — internal immutable pre-dispatch KAEP attempt capture and read-only history/retained Claim, ACK and release record correlation plus observed Claim state in one strict snapshot. `NOT_OBSERVED` means missing retained evidence, not non-commit. No retry, release or live authority; known run ID is the original Claim run only. Caller owns retention and authentication. See devflow #885 and EC #222/#224.
- `src/execution_coordinator/actions_pickup.py` — trusted Issue-comment `/pickup`/`/release` transport, including optional Stage-1 work-class forwarding and omitted-target portfolio pickup.
- `src/execution_coordinator/capability.py` — versioned worker evidence, exact capability/environment subset matching, and worker-local omission projections.
- `src/execution_coordinator/autonomous.py` — bounded worker-scoped first-match selection, one serialized claim, acknowledge-before-work, and existing lifecycle release/fencing.
- `src/execution_coordinator/execution_request.py` — versioned acknowledged-claim request evidence, bootstrap context, provider-neutral launch outcomes, and explicit reconciliation requirements.
- `src/execution_coordinator/portable_job.py` — accepted F1 non-executing portable-job recipe/request validation and deterministic candidate backend routing for devflow #541; this is not an external runner, authenticated catalog, live Claim proof or GitHub mutation path (Issue #136 / merged PR #137).
- `src/execution_coordinator/codex_app_server.py` — accepted Stage-C Codex app-server transport for caller-supplied `ACCESS_TOKEN`, fixed-deadline RPC/turn handling, typed FAILED/AMBIGUOUS outcomes, and bounded subprocess cleanup; it does not own OAuth/token acquisition or provider E2E.
- `src/execution_coordinator/actions_controller.py` — accepted Stage-D role-aware Actions controller path, including exact reviewer PR/head offer context, live review-target revalidation, reviewer/implementer isolation, and bounded claim/launch context.
- `src/execution_coordinator/pull_request_read.py` — read-only exact GitHub Pull Request snapshot boundary used for Stage-D identity/state/head fencing.
- `src/execution_coordinator/mutate.py` — serialized mutation CLI/transaction entrypoint.
- `.github/workflows/mutate-state.yml` — global GitHub Actions mutation lane on default main.
- `.github/workflows/verify.yml` — deterministic unit/contract/compile verification.
- Issue #3 `[SYSTEM] Execution Coordination State` — live runtime current-state snapshot.

## Accepted v0.1 surfaces

- Issue #1 — repository-local v0.1 implementation and acceptance evidence; reconciliation/closure follows accepted merged-main smoke.
- PR #2 — merged v0.1 runtime implementation at main `ed5ed58fab79c161cacdbdb9b7dfd421209bec6f`.
- post-merge Verify run `36266236803` — PASS.
- merged-main claim smoke `36266294818` — PASS.
- merged-main release smoke `36266348606` — PASS; Issue #3 returns to no active claims.

## Phase 0 composed-read slice

- Issue #58 — bounded `compose_claimability_read()` path from explicit trusted Control discovery through validated runtime state to existing claimability projections; no runtime mutation.

## Phase 1 managed-frontier slice

- Issue #60 — bounded `enumerate_managed_frontier()` path from exact bootstrap-resolved Control identities through cached normal/reconciliation discovery and the existing claimability projection; fresh and recovery demand remain separate, with no ranking or runtime mutation.

## Phase 2 deterministic-ranking slice

- Issue #62 — bounded `rank_managed_frontier()` path with versioned provenance-bound metadata, explicit dependency/claimability hard filters, deterministic lexicographic ordering, omission evidence, and a separate recovery track; no ownership or runtime mutation.

## Phase 3 exact capability/environment matching

- Issue #64 — bounded `match_ranked_frontier()` / `match_ranked_frontier_for_workers()` projection with versioned worker and candidate evidence, exact subset matching, per-worker fail-closed omissions, and a separate recovery track; no ownership or runtime mutation.

## Portfolio-scope broad pickup v2

- Issue #85 — accepted devflow #208 / PR #220 runtime consumer: strict companion metadata validation, binding to current v1 candidate body digest + fingerprint, existing ranking hard-filter reuse, exact requirement projection, null-target managed-portfolio evidence composition, and one-selection/no-fallthrough claim integration. Repository-scoped v1 remains compatible; recovery stays separate.

## Stage 1 work-class and Issue-comment pickup transport

- Issue #89 / PR #90 — accepted Stage-1 work-class runtime propagation and `accepted_work_classes` integration.
- Issue #94 / PR #95 — accepted Issue-comment `work_class` parsing/forwarding into the existing `run_pickup()` contract; omission preserves legacy unconstrained behavior. Reviewed head `77822567e9c3394e62ecd2acaea6d2f5a7e8aafc`, PR-head Verify `36663015030`, Formal Review v2 `5361037472`, post-main Verify `36663126842`.
- Issue #97 / PR #98 — accepted Issue-comment portfolio reachability: `target:` is optional for `/pickup`; omission maps to the already-accepted `target_repository=None` path while explicit repository targets remain unchanged. Reviewed head `d115131ba958a69a7f590ad130dc24257a7252af`, exact-head Verify `36664746320`, post-main Verify `36664825599`.
- Issue #101 / PR #102 — accepted executable manual-pickup expired-claim self-heal: when current runtime evidence contains a lease-expired claim, executable pickup invokes the existing serialized `expire` authority before gathering/classifying fresh evidence; live/no-expired and read-only paths do not add an expiry mutation. Reviewed head `e105efddaa26e9c58c5dcfbfecca49c488a2cedb`, exact-head Verify `36791560180`, merge `9a7b7bf0e06a2d830d8ad1bef229e17d8290c0b1`, post-main Verify `36791704211`, merged-main expire smoke `36791763888`, clean release `36791826011`.
- These transport/availability slices do not create a second scheduler or authority. Canonical work-class semantics remain in devflow; claim/lease/conflict authority remains the existing serialized execution-coordinator state machine.

## Reviewer-provenance pickup eligibility

- Issue #105 / PR #106 — accepted end-to-end propagation of direct `review_provenance` and candidate `different_reviewer_requirement` through repository- and portfolio-scope pickup.
- Explicit different-reviewer demand fails closed on missing/malformed provenance, rejects the same normalized reviewer/implementer signature as `REVIEWER_INDEPENDENCE_CONFLICT`, and keeps a differing accepted signature eligible when all other gates pass.
- Runtime transport identity (`worker_system`, session, provider or GitHub actor) does not substitute for Review Provenance identity; exact-head submitted Review freshness remains a devflow merge/readiness concern.
- Accepted evidence: reviewed head `ecedded0d7b9933b1ea79688e7092bb782b63d66`, exact-head Verify `36799188340`, Formal Review `5373746812`, merge `3437f6fa3abe991d89d1168372cc10b4f4c73036`, post-main Verify `36799401103`, missing/same/different canary cycles 6–8, release mutation `36799961806`, final runtime `claims: {}`.

## Phase 4 agent-first autonomous cycle

- Issue #66 — bounded `run_autonomous_cycle()` boundary over one already refreshed `CapabilityMatchResult`: first eligible match only, one claim attempt, no fallback after rejection, acknowledge-before-work, and existing `AgentSession` release/fencing. No refresh, scheduler, provider/controller, repo-monitor or second authority.

## Phase 5 provider-independent execution-request boundary

- Issue #68 — typed `ExecutionRequest` / `DispatchOutcome` boundary over an already acknowledged `RUNNING` claim: exact evidence/freshness binding, explicit capability/environment and bootstrap context, launch accepted/unavailable/failed outcomes, and pre-acknowledge reconciliation evidence. No provider adapter, scheduler, controller, repo-monitor or second authority.

## Stage C provider transport

- Issue #110 / merged PR #119 — accepted Codex app-server transport using caller-supplied `ACCESS_TOKEN`; Issue #116 subprocess stdout cleanup is included. Post-main Verify `37386388521` SUCCESS. OAuth/token acquisition/storage/rotation and real provider-backed E2E remain outside the adapter.

## Stage D reviewer-role auto-launch

- Issue #121 / merged PR #122 — accepted exact-head reviewer launch path with structured PR/head context, live PR/head fencing before claim, read-only reviewer checkout/tooling, implementer-path isolation, and context-less reviewer pre-offer rejection.
- Repair exact head `2615dbd6001b949dc2d38198a926dd84251905cd`; PR Verify `37615896078` SUCCESS; same-system Review `5441949882` clean; different-system Codex `gpt-6-astra` Review `5442040496` blocking findings 0; merge `a7044cd4098aa1d8f8f385f7250d626b7b61c41a`; post-main Verify `37619042288` SUCCESS.
- Human reports GitHub App / Claude OIDC external identity configuration complete, but real Claude/OIDC provider-backed E2E remains a separate unaccepted security/environment gate.


## Future follow-up candidate

- Issue #10 — extends the accepted acknowledge-before-work adapter over existing progress/wait/resume/fail runtime operations.
- The candidate is not accepted until exact-head CI, formal Review, merge, post-merge Verify, and merged-main smoke complete.

## External canonical references

- devflow Work Order `#105` — parent multi-agent execution coordination objective and later-phase authority.
- devflow protocol/spec Issue `#106` / merged PR `#108` — accepted Protocol v1 authority on devflow main `c0d44e809a835f30263d87fdb2baa62ecddfd4bd`.
- devflow Issue `#211` / merged PR `#284` — accepted reviewer-provenance pickup-eligibility contract consumed by local #105 / PR #106.
- devflow Repository Control `#107` — cross-repository index for this repository.

## Repository role

This repository owns runtime implementation only. Cross-repository policy and protocol semantics remain in devflow. Durable repository task truth remains in owning repositories. `kinotch-repo-monitor` is an observer, not an execution authority.

