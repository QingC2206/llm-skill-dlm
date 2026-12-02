# DLM — LLM Knowledge Base & Task Workflow Pack

This document is for DLM pack maintainers. For runtime usage, see each skill's `SKILL.md`.

## Pack Structure

| Skill | When to Use | Outcome |
|---|---|---|
| [dlm-task](../dlm-task/SKILL.md) | Persistent task management, or coverage/parity requests and concrete modification subjects (inventory routing) | Epics/Subtasks backed by obligations, evidence, and boundaries; item-by-item closed inventories |
| [dlm-review](../dlm-review/SKILL.md) | User-requested, contract-required, or material-risk reviews | Evidence-backed review verdict and scoped follow-up actions |
| [dlm-load](../dlm-load/SKILL.md) | Next action requires task or domain context | Rendered task brief or targeted owner knowledge |
| [dlm-knowledge](../dlm-knowledge/SKILL.md) | Building, updating, writing back (`sediment`), or auditing `<knowledge_dir>/` (`docs-llm/` by default, or `doc_llm/`) | Accurate, navigable, and consumable Chinese knowledge base docs |
| [dlm-multi-llm-lease](../dlm-multi-llm-lease/SKILL.md) | User-selected shared claim/lease queue across decoupled modules following a unified SOP | Serial per-worker module claiming, priority-tier ordering, static remarks, reopen, and deferred closeout |
| [dlm-dispatch-hub](../dlm-dispatch-hub/SKILL.md) | User explicitly asks to elevate and lock the current conversation into a Global Unified Dispatch & Closeout Hub across DLM Epics/Subtasks/handoffs or general harness tasks (never auto-selected) | Top-level-conversation-first dispatch (`top_level_session` default, fail-closed anti-subagent-downgrade guard, `session bind/list/update` registry), DAG + write-conflict wave scheduling (`default` vs. user-confirmed `aggressive` git worktrees), live mid-flight task appending (`live_sync`), user-confirmed worker carrier/model/thinking depth (`profile`), anti-role-drift orchestration, and centralized closeout |

`_shared/` holds the shared implementation and reference specifications:

- `scripts/dlm.py`: Single CLI entrypoint; each skill's `scripts/dlm.py` is a thin forwarding wrapper.
- `scripts/dlm_*.py`: Configuration, ledger model, invariants, granularity signals, inventory, git scope attribution, view rendering, knowledge tools, and v1 adoption.
- `scripts/validate_doc_llm.py`, `sync_l1_route.py`, `doc_llm_scaffold_tool.py`, `l2_audit_map.py`, `context_manifest_tool.py`: Knowledge base and legacy v1 validation tools invoked via `dlm kb` and `dlm legacy check`.
- `scripts/legacy/`: Legacy v1 parsing modules and Chinese v1 templates used strictly for read-only reporting.
- `locales/`: Section heading locales for generated views (`zh-CN.json` is the default so `<tasks_dir>/` outputs remain in Chinese; `en.json` is available if overridden in `dlm.config.json`).
- `references/`: [CLI Reference](references/cli.md), [Ledger & Invariants](references/ledger.md), [Host Integration](references/host-integration.md), [Pack Governance](references/dlm_skill_pack_governance.md), [Knowledge Base Writing Rules](references/doc_llm_writing_rules.md), and [L2 Write-Back Contracts](references/l2_writeback_contracts.md).

## Core Design Principles

- **English Prompts, Chinese `<knowledge_dir>/` Output**: Skill prompts and references are written in English to maximize LLM instruction-following precision, while all generated scaffolds (`dlm-knowledge/templates/*.md`), default rendered views (`_shared/locales/zh-CN.json`), and authored `<knowledge_dir>/` (`docs-llm/` by default, auto-compatible with `doc_llm/` / `docs_llm/`) content remain in Chinese (`zh-CN`).
- **Single Machine Source of Truth (`ledger.json`) + Deterministic Human Markdown Views**: Each Epic's `ledger.json` stores 100% of facts and prose (background/design/scope, principles, decisions with quotes, obligations, populations, artifacts, hypotheses, limits, evidence, public-layer justifications, subtask design/entrypoints/notes/checkpoints/reviews, and audit `events`); transient git dirty-tree baselines live under `<cache_dir>/dlm/baselines/`. `dlm render` deterministically translates `ledger.json` into both a panoramic single-page `README.md` (with collapsible audit/review details) and standalone per-subtask `tasks/Sxxx.md` files strictly for human reading, while LLMs consume `dlm brief --json` and `dlm status --json`.
- **Deterministic Rules in Python**: Every mutating command runs `dlm_invariants.py` before writing; mutations that introduce new blocking violations are refused. `UNKNOWN` at a gate is treated as failure.
- **Completion Defined by Obligations**: Closing a subtask requires all owned obligations to be terminal or transferred to a named unfinished task; `coverage=full` obligations derive their status from item-level states, and evidence must list covered items.
- **Inventory Routing**: Coverage/parity requests or concrete modification subjects mechanically enumerate the full object set before item-by-item execution; parity mode enumerates both sides and computes the diff.
- **Epic Granularity**: Each Epic is one medium-sized, independently acceptable outcome; only `verifies` and named `artifact` relations are permitted across Epics; `plan-check --draft` surfaces granularity signals before touching disk.
- **Four Fixed Checkpoints**: Planning (`plan-check`), task start (`task start`), end-of-turn (`checkpoint`), and closure (`close`)—no extra process stages.
- **Zero Host Coupling**: Host-specific paths, gates, public layers, and thresholds live exclusively in `dlm.config.json`, `dlm.config.local.json`, and `dlm.policy.json`.

## Running Tests

```bash
cd _shared/scripts
python -m unittest discover -p "test_*.py"
```

`test_dlm_v2.py` covers positive and negative cases for every invariant, replays historical failure modes (partial delivery claimed as full completion, spot-checking claimed as 1:1 parity, roadmap/layer Epics, unverified hypotheses as prerequisites, budgets rejecting valid inputs, unattributed worktree changes vs. real boundary violations), and enforces zero host-specific tokens across the pack.

## Changelog

### 2026-12-02 — Sequential Staggered Top-Level Dispatch Pacing (`dlm-dispatch-hub`)

- Enforced **one-by-one staggered launching** for programmatic top-level worker conversations across `dlm-dispatch-hub/SKILL.md`, `references/worker-brief-and-merge.md`, `agents/openai.yaml`, and `scripts/dispatch_hub.py`: parallel wave slots and live-append hot-dispatches must never be burst-launched simultaneously; consecutive top-level conversation launches must be spaced by a randomized **1.0–2.0s** interval to avoid triggering anomaly/rate-limit protections.
- Added strictly read-only `dispatch_hub.py session pace [--min-seconds 1.0 --max-seconds 2.0] [--force] [--dry-run]` backed by high-precision `bound_timestamp` / `last_dispatch_timestamp` tracking in `session bind` (preserving timestamps across `session update` / `session unbind` and ignoring idempotent metadata-only updates and `manual_window` bindings), and surfaced machine-readable `dispatch_pacing` metadata in `plan` JSON and Markdown outputs.

### 2026-12-02 — Mechanical Cold-Start Completeness Gate (`cold_start.required` / `I16`)

- Added host policy `cold_start.required` (default `false`; configurable thresholds `min_epic_field_chars`, `min_epic_scope_chars`, `min_task_design_chars`) and deterministic invariant `I16` across `dlm_config.py`, `dlm_invariants.py`, `dlm.py`, `dlm_signals.py`, `dlm_handoff.py`, and `dispatch_hub.py`.
- When `cold_start.required` is `true`, `epic create`, `task create`, `task edit`, `task start`, `plan-check`, and `check` mechanically refuse non-`done` / non-`adopted` Epics missing substantive `background`, `design`, `scope`, or boundary globs (`write` / `generated` / `read_only`), refuse unfinished `deliver` subtasks across **all** depths (`Lite`–`Ultra`) missing `write`/`generated` globs, `--entrypoint`, substantive `--design`, non-boilerplate `--notes`, or bound `<Epic>/references/*.md#Heading` specs on ≥ 10-item `coverage=full` populations, and refuse `investigation` subtasks lacking both `--entrypoint` and `--source`. `dispatch_hub.py plan` marks incomplete subtasks `pre_start_blocked` so skeleton tasks are never dispatched to cold-start top-level conversations.

### 2026-12-02 — Top-Level Conversation First Carrier Guard & Session Registry (`dlm-dispatch-hub`)

- Flipped `dlm-dispatch-hub` carrier priority to **independent top-level conversations first** (`top_level_session` default in `SKILL.md`, `references/worker-brief-and-merge.md`, `agents/openai.yaml`, and `scripts/dispatch_hub.py`). Silent fallback to subagents is prohibited: when no programmatic top-level conversation channel exists, the Hub falls back to `manual_window` (self-contained briefs for user-opened top-level windows), and downgrading to `subagent` requires explicit user authorization recorded verbatim via `--carrier subagent --carrier-downgrade-confirmation "<quote>"` (fail-closed in both `profile set` and `session bind`, plus profile load validation).
- Added cross-platform top-level conversation adapters and canonical terminology distinguishing **Independent Top-Level Conversations / Peer Root Sessions** from **Child Subagents / In-Turn Delegated Workers**, covering Codex (`codex-desktop-dispatch` / `codex_app` App Tools, forbidding `spawn_agent` or standalone `codex exec`), Antigravity (`conversations` / `ConversationService` with explicit override of generic `invoke_subagent` notes), Claude Desktop (`Code` tab Local Sessions + `ListAgents`/`SendMessage` peer coordination or `manual_window` fallback, forbidding silent `Agent`/`Task` subagent substitution), and a universal 4-step probe/selection standard for other platforms, plus optional `--carrier-backend` tracking on `profile set`.
- Added deterministic slot-to-conversation session registry commands (`dispatch_hub.py session bind / update / list / show / unbind / clear`) stored under `<cache_dir>/dispatch_hub/sessions/<session>.json` (strictly read-only on `list`, `show`, and `plan`; duplicate-dispatch prevention unless `--replace`, active worker-session-ID collision refusal, and append-only retirement into `history` on terminal states). `plan` now surfaces `default_worker_carrier`, `worker_carrier`, `subagent_downgrade_allowed`, per-slot/task `bound_session`, `live_sync.active_sessions`, `live_sync.unbound_in_flight_task_ids`, and consistency warnings for stale/unmatched/unauthorized-subagent bindings.

### 2026-11-30 — Strictly Read-Only Hub Inspection Commands (`dlm-dispatch-hub`)

- `plan`, `profile show`, and `worktree inspect` no longer create `<cache_dir>/dispatch_hub/` or `<cache_dir>/dispatch_worktrees/`. The state directories are provisioned only by `profile set` and `worktree create`. `profile clear` takes its lock only when a profile file exists, and `worktree cleanup` of an unknown run no longer provisions the worktrees root.
- The Hub runs git with `--no-optional-locks` and sets `GIT_OPTIONAL_LOCKS=0` for shared-layer git calls, so `git status` scans never rewrite `.git/index` while workers run git in the same worktree.

### 2026-11-30 — Reorder Contract Change for Interleaved and ID-Bound Unstarted Subtasks (`dlm_order`)

Behavior change for every `dlm-task` user; the three cases below were refused with `I6` before.

- `auto_reorder_unstarted` (`task create --before`, `task edit --add-after`, `task topo-sort`) now handles an interleaved locked/unlocked task list. When parallel `--allow-out-of-order` starts leave draft tasks between active ones, those drafts are reordered and renumbered into free IDs after their prerequisites, and active/done IDs stay fixed. The renumbering can leave ID gaps (for example `S001, S003, S004, S005` once `S002` moved).
- Unstarted tasks whose ID is bound externally (`handoff_tail`, `J#` justification, handoff-linked obligations) keep their `S###` but may now be placed after a prerequisite created later, so ID order can differ from execution order (for example `S001, S003, S004, S002, S005`). Execution order (list position) stays topological, and `find_order_inversions` / `I6` still guard it.
- Tasks with execution history (active/done/dropped, adopted, checkpointed, reviewed, `started_git_heads`, or `V#` evidence) still refuse any edge that would make them depend on a later task (`I6`).
- `_task_id_width` derives the width from non-adopted IDs (largest width), so adopted legacy IDs such as `S01` / `S01_ext` no longer shrink new IDs to two digits.
- Updated `dlm-task/SKILL.md`, `dlm-task/references/slicing.md`, and `references/cli.md` accordingly.

### 2026-11-30 — Shared-Layer Public Names and Structured Explicit-Block Marker

- `dlm_config.load_host` accepts `root=` to anchor an already-discovered workspace root. `dlm_config.SKILL_CONTAINER_DOTDIRS`, `dlm_config.is_inside_skills_tree`, `dlm_order.is_doc_only_glob_or_path`, and `dlm_handoff.load_ledger_cached` are now public aliases, so sibling skills do not import `_`-prefixed internals.
- `dlm task block` now also stores `explicit_block` (the `--on` reason), and `dlm task start` clears it. Consumers treat a task as explicitly parked only while `status == "blocked"` and `blocked_on == [explicit_block]`, since readiness, regression, and handoff blocks overwrite `blocked_on`.

### 2026-11-30 — Global Unified Dispatch & Closeout Hub (`dlm-dispatch-hub`)

- Added `dlm-dispatch-hub` (`SKILL.md`, `references/worker-brief-and-merge.md`, `scripts/dispatch_hub.py`, `scripts/dlm.py`, `agents/openai.yaml`, and `scripts/test_dispatch_hub.py`). The skill is user-invoked only (`allow_implicit_invocation: false`, description restricted to explicit requests). When invoked, it elevates and locks the current conversation into a sticky push-based Global Dispatch & Closeout Hub (with strict anti-role-drift guardrails preventing the Hub from degrading into direct task coding/debugging) across both DLM Epics/Subtasks/`_handoffs` and standalone generic harness task manifests (`--manifest`), covering delegated subagents/workflows, user-authorized programmatic top-level harness sessions, and multi-window brief fallback.
- Added user-confirmed worker execution profiles (`dispatch_hub.py profile show / set / clear`, `--tier`, `--tiers-json`, `--require-worker-profile`) with zero hardcoded model names or thinking-depth enums: `plan` surfaces `requires_worker_profile_confirmation` and resolves per-slot `effective_worker` (`model` + `thinking_depth`) reused automatically across waves and live appends.
- Added live mid-flight task append & dynamic replanning (`追加模式`): `dispatch_hub.py manifest append / update` (collision-free monotonic auto-IDs across multi-round appends, inline authorization/boundary updates, atomic cycle & glob validation, and `--replan`), `plan` `live_sync` differential classification (`keep_running` in-flight slots, `dispatch_now` hot-joinable slots, `wait_in_flight` / `wait_subwave` / `wait_wave` queued slots, `in_flight_warnings`, and `active_worktree_slots`). It relies on the interleaved reorder contract described in the `dlm_order` entry above. Manifest public-layer unlocks need a verbatim user quote: `public_layer_justified: true` without a non-empty `public_layer_confirmation` is rejected by `append`, `update`, and `plan`, and `plan` echoes the quote per task.
- Implemented two parallelism strategy tiers in `dispatch_hub.py plan`: `default` (dependency-ordered serial baseline with automatic shared-worktree parallel waves strictly when tasks have zero logical/layer coupling and disjoint declared write scopes, emitting exact `--allow-parallel` / `--allow-out-of-order` flags and sibling `--foreign` globs) and `aggressive` (risk-assessed, user-confirmed isolated `git worktree` + branch waves under `<cache_dir>/dispatch_worktrees/` with lowest-overlap-first `suggested_merge_order` while keeping hard DAG and logical-coupling prerequisites serial), plus deduplicated workspace-wide `_handoffs/` visibility (including unassigned and non-active-Epic unresolved findings) and standalone nested `.git` boundary protection in `resolve_hub_context`.
- Added deterministic worktree lifecycle commands (`worktree create / inspect / cleanup`) supporting both root repositories and nested git submodule repositories (`--repo`), workspace-relative & repo-relative boundary auditing across full commit ranges, crash-safe kernel descriptor locking, and unmerged/dirty deletion guards (accepting `git merge` ancestors, `git cherry` patch-equivalent cherry-picks, and multi-commit `git merge --squash` tree equivalence). `cleanup --delete-branches` checks the recorded slot branch tip as well as the worktree `HEAD`, so a worker that switched branches or detached `HEAD` cannot cause an unmerged slot branch to be deleted. `inspect` reports `head_branch`, `head_on_slot_branch`, and `branch_sha`, and fails closed when `HEAD` has left the slot branch. Cleanup refuses manifest slot paths outside `<run_id>/slots/` before any removal, including `--force` `rmtree`. Registered `dlm-dispatch-hub` in `scripts/link_workspace.py` and `test_dlm_pack_markdown_links.py`.

### 2026-11-27 — Commit-Aware Attribution, Optional Commit-Before-Close, Directory Budgets

- `dlm_scope.attribute` now also attributes in-scope paths changed by commits made since the subtask's `started_git_heads` (`committed_since`). Previously committing before `close` emptied the worktree-based attribution and silently skipped gate (`I12`), public-layer (`I9`), and boundary checks; committed out-of-scope paths are warned (`SCOPE`) rather than treated as conflicts, since they are usually concurrent work.
- `dlm close` warns (`COMMIT`) and records `uncommitted_paths` when attributed changes are still uncommitted; new host policy `close.require_committed` (default `false`) turns this into a refusal (`I15`) unless `--allow-uncommitted "<reason>"` is recorded as `uncommitted_reason`.
- `dlm limit --kind product --dir-budget-mib N` records an Epic task-directory budget (`dir_budget_bytes`); `route-health.md` gains a section on automatic baselines, per-indicator definition signatures, and accepted budgets.
- Five tests added (committing does not bypass gates; required commit refuses then allows with reason; passes after commit; warning when not required; directory budget needs a product basis).

### 2026-11-26 — Route Card Recorded and Enforced by the CLI

- `dlm epic create` accepts `--route Q1..Q7=answer` and stores the answers in `ledger.json` (`epic.route_card`); `dlm_render.py` adds a route card section to the Epic `README.md`. Blank answers and unknown keys are rejected.
- New host policy field `route_card.required` (default `false`): when `true`, `epic create` refuses an Epic without all seven answers. Existing Epics are never blocked.
- New command `dlm epic route <E> --route Qn=... [--decision D#]` fills in or updates answers through the shared `commit` path (redo Q6 when replanning).
- New advisory signal `ROUTE` (`dlm_signals.py`) for active or paused Epics with missing answers. Four tests in `RouteCard` cover reject/accept, malformed input, default-off signalling, and updates; references (`route-card.md`, `cli.md`, `host-integration.md`, `ledger.md`, `dlm-task/SKILL.md`) updated.

### 2026-11-26 — Route Card, Route Health & Failure-Mode Lifecycle

- Added `dlm-task/references/route-card.md`: seven questions (deliverable vs. verification, consumer and default route, foundation readiness, reuse lookup, denominator and work units, supersession, wrong-route signals) presented together with Epic principles under the same confirmation, redone at replanning (Q6) and answered for cross-layer or public-layer subtasks (Q1/Q2/Q4). Referenced from `dlm-task/SKILL.md` and `references/epic-sizing.md`; no new approval stage.
- Added `dlm-review/references/route-health.md` and a `Route Health` section in `dlm-review/SKILL.md`: full-tree, trend-based drift check before Epic closure, after failure-mode changes, or on request; generic indicators (correction density, pending age, process-to-product ratio, reopen pressure) plus host-declared indicators; crossed thresholds trigger a route review with the user and never add gates. The `route_health` policy field is reserved and not yet read by the CLI.
- Added `dlm-knowledge/references/failure-modes.md`: six-field entry format, two host families (ownership / route), mandatory stock census when an entry is added or tightened, escape checks, capability-level wording, and retirement. Referenced from the `sediment` mode in `dlm-knowledge/SKILL.md`.

### 2026-11-25 — Creation-Time Cold-Start Completeness & Domain Scope Purity (`I13`)

- Strengthened `dlm-task` (`SKILL.md`, `references/slicing.md`, `references/epic-sizing.md`) and `cold_start_signals` in `dlm_signals.py` to require creation-time cold-start information completeness across every newly created Epic (`ledger.json` + `<tasks>/Exxx_slug/references/*.md`), flagging `High`/`Max`/`Ultra` deliverable subtasks that lack concrete `design` contracts as well as unanchored high-risk subtasks.
- Extended deterministic invariant `I13` in `dlm_invariants.py` across active Epic/Subtask prose and `<tasks>/Exxx_slug/references/*.md` to reject out-of-scope workspace cloning, pulling, branch syncing, submodule initialization, and cross-device checkout instructions (unless the Epic's own write boundary explicitly targets repository/submodule tooling).

### 2026-11-21 — Concurrent Review Handoffs (`dlm handoff`) & Epic-Tail Convergence

- Added `dlm_handoff.py` (`dlm handoff create / add / split / route / defer / dismiss / accept / list / show / render / check`) storing cross-session and concurrent-worktree review packages under `<tasks_dir>/_handoffs/X###_<slug>/` (`dlm.handoff/1` JSON, SHA-256-verified Chinese `README.md`, `file:///`-sanitized `report.md`, and optional `inventory.json`) with zero writes to concurrent `Exxx/ledger.json` or `backlog.md` during triage.
- Converged external handoff enforcement at Epic closure (`dlm epic close` invariant `H1` + non-blocking `[HANDOFF-SWEEP]` tail prompt when subtask obligations leave `open`) so mid-stream subtasks `S001..S00k` experience zero preemption; added `dlm handoff accept --into <E> --new-task` to append tail subtasks `S_{k+1}` (auto-partitioning coupled layers, mounting `report.md#Heading` sources, forwarding exit artifact producers, and supporting `blocked` pre-final-suite subtasks) plus anti-free-riding `V.handoffs[]` full-scope verification (`H2`) and dual-track `I8` user authorization for deferring/dismissing blocking findings.
- Hardened concurrent worktree safety across `dlm_model.py`, `dlm_paths.py`, `dlm_scope.py`, `dlm_order.py`, and `dlm_signals.py`: re-entrant `<cache_dir>/dlm/locks/` mutexes, SHA-256 CAS + Windows-retried atomic file replacement, exact `patterns_overlap` for suffix wildcards, separation of `in_scope_attributed` vs. `out_of_task_scope` with persisted `review.attributed_paths`, cross-Epic active code write-scope overlap guards, `after`-edge connectivity in `ledger_signals`, and atomic `done` Epic reactivation on `reopen`.

### 2026-11-20 — Epic-Local `references/` Governance & Cold-Start Anti-Drift Hardening

- Standardized `<tasks>/Exxx_slug/references/` as the authoritative home for Epic-scoped companion specifications, hidden-trap analyses, verification matrices, and per-item contract tables; enforced deterministic invariant `I13` in `dlm_invariants.py` to hard-reject placing Epic-specific companion docs (`Exxx_*.md` / `Exxx_*.tsv`) outside `<tasks>/Exxx_slug/` (such as top-level `docs/`) and to reject machine-local/ephemeral session scratch paths across active Epic/Subtask prose, sources, and artifact locators.
- Added first-class Epic-local `--source references/<spec>.md#Heading::intent` (and `evidence/...`) shorthand resolution in `dlm.py`, plus automatic discovery and projection of `<EpicDir>/references/*.md` into `README.md` (`## Epic 内部参考规格`), `tasks/Sxxx.md` clickable relative links, and `dlm brief [--json]`.
- Added cold-start context completeness signals (`cold_start_signals` in `dlm_signals.py`) surfaced by `dlm plan-check` and `dlm check` to catch path-echoing boilerplate `notes`, unanchored `Max`/`Ultra` subtasks lacking both `design` and `sources`, and multi-item (`≥ 10`) `coverage=full` subtasks lacking an Epic-local `references/*.md` per-item contract specification.

### 2026-11-18 — Topological Subtask Ordering, Anti-Oscillation Convergence, Execution Hardening & Pure JSON SSOT

- Eliminated out-of-order subtask jumps (`S1 → S5 → S2...`) and non-converging `close ↔ reopen` ping-pong loops (`dlm_order.py`): default automatic pre-start forward-shift topological reordering (`--produces A#`, `--before S###`, `--after S###`, `dlm task topo-sort`, keeping started/completed IDs locked and atomically rewriting all ledger/cache references), `dlm next [--json]` wave scheduler, monotonic `task start` order & single-active shared-worktree guards, automatic write-overlap non-regression preservers (`auto_preserves`) enforced on `dlm close`, automatic downstream blocking on artifact contract downgrade, and an `I8` oscillation circuit breaker requiring a user decision on ≥ 2 substantive reopens of the same obligation.
- Hardened execution-phase guardrails against drift, out-of-bounds edits, responsibility imbalance, and audit-history loss: pre-start `public_layers` justification gate on `dlm task start`, post-start out-of-scope dirty-path detection (with `--foreign` exemption), hard conflict rejection on `dlm checkpoint --verdict aligned`, host `layer_coupling_rules` + subtask `--owner-role` / `--forbidden-sink` / `--coupling-decision`, verbatim user `origin_quote` and auto-mounted module `AGENTS.md` / Domain `L0/L2` guardrails in `dlm brief`, append-only `checkpoints[]` / `reviews[]` / `reopens[]` history chains, and lightweight `git_heads` commit SHA stamps on `task start`, `evidence`, `close`, and `epic close`.
- Consolidated 100% of Epic/Subtask prose (`background`, `design`, `scope`, `entrypoints`, `notes`) and audit `events` into `ledger.json` (retiring hand-edited `epic.md` and `journal.md`), moved transient git dirty-tree `baseline` snapshots out of `ledger.json` into `<cache_dir>/dlm/baselines/`, and added `--json` output to `dlm brief`, `dlm task start`, `dlm status`, and `dlm scope` plus `dlm epic edit`.
- Upgraded `dlm render` to deterministically generate both a panoramic single-page `README.md` (covering background/design, grouped boundaries, full active decisions with verbatim quotes and collapsible superseded history, public-layer justifications, obligation-to-evidence cross-references with invalidated-evidence strikethrough, inventory exception tables, inline subtask dossiers with collapsible completion reviews, automatic relative-link rebasing across `README.md` vs `tasks/Sxxx.md`, and capped collapsible audit logs staying within 512 KB web-viewer limits) and standalone per-subtask `tasks/Sxxx.md` human views (guarded by SHA-256 verification in `dlm check`), plus `dlm kb check --json` multi-directory JSON merging and non-blocking `I1` warnings when historical sources of completed tasks are later removed.
- Added `dlm.config.local.json` (gitignored per-machine `cache_dir` override over tracked `dlm.config.json`, with strict key validation), `DLM_CACHE_DIR`, `dlm paths [--json]`, `docs_task/` auto-discovery, `forbid_cache_evidence` host policy option, portable `<cache_dir>/work_item_claims/...` lease bridging, and `scripts/link_workspace.py`.

### 2026-11-08 — Time-Zone-Aware Journal Stamps & Fewer False Coverage Warnings

- `journal.md` entries and inventory `updated` stamps now carry the UTC offset (`YYYY-MM-DD HH:MM ±HHMM`), so entries written from hosts in different time zones stay in order. Existing entries are left as written.
- Coverage-word detection (D7 warnings in `check`/`plan-check`) ignores compounds that contain a trigger without meaning coverage (`所有权`, `所有者`, `深度图`), through the shared `find_trigger` helper.

### 2026-11-03 — Explicit Continuation of Completed Legacy Epics

- `dlm adopt --resume-quote` accepts an explicit user request to continue a completed v1 Epic, records that decision, and preserves every historical subtask's completion state and document. Completed history remains read-only without that quote; dry-run still makes no changes.

### 2026-10-30 — Default `docs-llm/` Directory, `doc_llm/` Compatibility, `dlm-multi-llm-lease` Rename, English Prompts & Scope Fix

- Standardized the shared lease skill as `dlm-multi-llm-lease` and enhanced it with upfront unified-SOP & advisory coupling checks, priority-tier claiming (`priority_order` / `"优先级"`), mandatory default `"备注"` (`remark`) column with empty-string normalization and legacy table compatibility, targeted module claiming (`--module`), atomic reopen (`reopen_work_item.py` / `claim_next_work_item.py --reopen`), and same-worker expired lease auto-renewal.
- Changed `DEFAULT_KNOWLEDGE_DIR` in `dlm_config.py` to `"docs-llm"` while auto-detecting existing `doc_llm/` / `docs_llm/` directories (`KNOWN_KNOWLEDGE_DIRS = ("docs-llm", "doc_llm", "docs_llm")`) and honoring explicit `dlm.config.json` / `DLM_DOC_LLM_DIR` overrides across all v2 and knowledge-base tools.
- Converted all skill prompts (`SKILL.md`), reference docs (`references/*.md`), and maintainer docs to English while keeping `dlm-knowledge/templates/*.md`, `_shared/locales/zh-CN.json` (default `locale="zh-CN"`), and `<knowledge_dir>/` output contracts in Chinese.
- Fixed `dlm_scope.py` so unattributed git worktree changes outside a task's `write`/`generated` boundary remain `unattributed` even when matching Epic `forbidden`/`read_only` globs, while explicitly claimed `--changed` paths and in-scope paths violating boundaries continue to be rejected.

### 2026-10-29 — Epic Granularity & Prose Governance from Real Counterexamples

- Replayed a repository sliced into 13–14 horizontal stage/layer Epics: added cross-Epic dependency counts (task `needs` + Epic `relations`) and dependency-web signals across `--draft`, mutating commands, and `dlm check`; added the horizontal-layer counterexample to `epic-sizing.md`.
- Added prose-governance signals (duplicated paragraphs across files, accumulated dated log lines, overly long task bodies) and repeated full-validation signals (`--duration` on evidence, validation counts on `checkpoint`).
- Added `task drop` (requires user decision and resolved obligations) and mapped stopped/archived v1 tasks to `dropped` on `adopt`.
- Auto-detected 2-digit vs. 3-digit ID widths (`E01`/`E001`, `S01`/`S001`).

### 2026-10-29 — v2 Review Hardening

- Closed 9 loopholes across the 15 historical failure scenarios: mandatory obligation provenance (`--origin` or `--derives`), user decision required for `na` on reference items in `coverage=full` populations and for swapping `--population`, unaccepted transferred-in obligations block target `close`, missing evidence files on disk fail `close` as `UNKNOWN`, `inv mark` on Epic populations enforces invariants, `--changed` adds to git observations, `task create`/`task start` records an in-scope git baseline, and `brief` strips stale v1 state sections on adopted tasks.

### 2026-10-29 — DLM v2 Architecture

- Replaced Markdown state parsing with `ledger.json` + single `dlm` CLI; consolidated 6 skills into 4 (`dlm-task`, `dlm-review`, `dlm-load`, `dlm-knowledge`); added `dlm inv`, Epic granularity signals, 5 deterministic `reopen` causes, 3 limit kinds, and full host decoupling.
