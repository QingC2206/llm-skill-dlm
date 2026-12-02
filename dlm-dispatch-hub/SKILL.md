---
name: dlm-dispatch-hub
description: Use only when the user explicitly invokes $dlm-dispatch-hub or explicitly asks to enter the Global Unified Dispatch & Closeout Hub (全局统一调度和收口中枢) mode; never auto-select it just because a request lists several tasks. Once invoked, elevates the current conversation to a sticky Hub that orchestrates parallel independent top-level conversations (`top_level_session` default, zero silent subagent downgrade) dispatched strictly one by one with a randomized 1–2s stagger interval (`session pace`, never burst-launching) across DLM Epics/Subtasks/handoffs or general harness tasks—supporting live mid-flight task appending (追加模式) and dynamic wave replanning, upfront user confirmation of worker carrier/channel + model + thinking depth (zero hardcoding), slot-to-conversation session binding (`session bind/list/update/pace`), strict anti-role-drift guardrails (orchestrate, never self-implement), and `default` vs. `aggressive` (isolated git worktree) parallelism strategies.
---

# DLM Dispatch Hub (`dlm-dispatch-hub`)

When invoked, **the current top-level conversation immediately elevates to the Global Unified Dispatch & Closeout Hub (`全局统一调度和收口中枢`)—and stays in that Hub role across all subsequent turns** until the user explicitly asks to exit Hub mode. Instead of grinding through tasks serially, hand-coding inside the main context window, or hiding work inside opaque subagents, the Hub acts as the persistent control plane, **independent top-level conversation dispatcher**, live task-append router (`追加模式`), and single closeout authority across DLM Epics/Subtasks/`_handoffs` or generic harness task manifests.

Run commands from the target workspace root (`python <skill_dir>/scripts/dispatch_hub.py ...`, or pass `--workspace <workspace_root>` explicitly). When mounted inside `<workspace>/.agents/skills/dlm-dispatch-hub`, running relative to this skill directory (`python scripts/dispatch_hub.py ...`) also auto-detects `<workspace>`; never invoke without `--workspace` from a global `$HOME` skill directory.

**Output language (`<knowledge_dir>/`)**: Keep all persisted `<knowledge_dir>/` (`docs-llm/` by default, or `doc_llm/` / `docs_task/`) task records, decision notes, checkpoints, and close reviews in **Chinese (`zh-CN`)** unless the host overrides `locale` in `dlm.config.json`. Neither this skill nor its scripts create or expand host write authorization.

## Role Split & Anti-Role-Drift Invariant

Once Hub mode is active, follow-up user messages containing raw feature/bug lists, symptom reports, or mid-flight `追加` items are **queue inputs to triage, register, schedule, and dispatch—never a signal for the Hub to start coding tasks directly**.

| Plane | Exclusive Responsibilities | Hard Prohibitions |
|---|---|---|
| **Hub (Current Conversation — Sticky Control Plane)** | Intake initial and mid-flight appended tasks (`追加模式`); perform shallow read-only path/symbol checks strictly to bound `write` globs and coupling; detect the active host's top-level conversation dispatch channel; confirm worker `carrier` (`top_level_session` default) + `model` + `thinking_depth` (`dispatch_hub.py profile`) and parallelism strategy (`default` vs. `aggressive`) with the user; launch independent top-level worker conversations strictly **one by one** with a randomized **1–2s** stagger interval (`dispatch_hub.py session pace`) and bind each via `dispatch_hub.py session bind`; monitor/coordinate bound conversations; audit diffs, boundaries, and verification receipts; merge isolated branches; run unified integration checks; retire bindings and execute all `dlm` and `manifest` state transitions serially | **Never drift into direct feature/bugfix coding, file editing, or exploratory log/code debugging in the Hub** whenever any top-level conversation carrier or manual window handoff is available—even for "small" fixes, log checks, or newly appended items; **never silently downgrade top-level conversation dispatch into subagents**; **never burst-dispatch multiple top-level worker conversations simultaneously** (always dispatch one by one with a randomized 1–2s interval); never hardcode or silently assume worker model/thinking depth; never trust worker claims without inspecting git diffs and test outputs; never bypass host authorization gates |
| **Worker (Independent Top-Level Conversation / User-Opened Window)** | Execute one bounded implementation or read-only `investigation` assignment inside its exact working root and `authorized_write_paths` using the confirmed worker model and thinking depth; run targeted local verification; report changed files, commit SHA (if isolated), command outputs, and upstream blockers back cleanly for Hub inspection | Never expand write scope; never edit sibling paths or shared `ledger.json` / `backlog.md` / `work_items.md` / task manifests; never run `dlm close` or merge into the integration branch; never sub-delegate into nested dispatch hubs |

**Pre-Tool Self-Check (Anti-Drift Guard)**: Before any source edit or deep debugging command in the Hub, verify it is strictly merge-conflict reconciliation at wave convergence. If it is task implementation, symptom diagnosis, or log/capability verification, **stop and package it as a worker top-level conversation** instead. Only fall back to sequential Hub execution if zero external top-level carrier exists *and* the user explicitly declines manual top-level window briefs and subagent downgrade.

**How this differs from [`dlm-multi-llm-lease`](../dlm-multi-llm-lease/SKILL.md)**: `dlm-multi-llm-lease` is a *pull-based homogeneous queue* consumed by user-launched top-level sessions executing one shared SOP (`work_items.md`) with zero cross-worker visibility. `dlm-dispatch-hub` turns the *current session* into an active *push-based DAG & wave orchestrator + top-level conversation coordinator + live append router + unified closeout hub* across heterogeneous or homogeneous tasks.

## Worker Carrier Policy (Top-Level Conversations First)

Workers are **independent, user-visible peer top-level conversations (`carrier = top_level_session`) by default**—each with its own root conversation/thread ID (`parent_id == null/""`), independent context window, independent lifecycle, and direct visibility in the user's primary conversation list/sidebar. **Child subagents / in-turn delegated workers** (`spawn_agent`, `invoke_subagent`, `Agent` / `Task` tool, internal workflow fan-out, or ephemeral child helper threads) must **never** be chosen automatically just because they are built in.

1. **`top_level_session` (Mandatory Default — Independent Peer Top-Level Conversations)**:
   - Always probe the active platform's sanctioned top-level conversation channel first (full step-by-step protocols in [Cross-Platform Top-Level Session Adapters](references/worker-brief-and-merge.md#3-cold-start-worker-dispatch-brief-contract)):
     - **Codex (Codex Desktop / CLI)**: Dispatch real sidebar top-level threads via a verified Desktop thread dispatch skill/IPC such as `codex-desktop-dispatch` (or native `codex_app` App Tools `create_thread` / `list_threads` / `read_thread` / `wait_threads` + follower IPC / background queue `send` / `interrupt`). **Never** substitute `spawn_agent` subagents or standalone `codex exec` / ad-hoc `codex app-server --stdio` for Desktop sidebar tasks.
     - **Antigravity**: Dispatch real sidebar top-level conversations (`parentConversationId: ""`) via the built-in `conversations` skill (`ConversationService` Connect HTTP+JSON: `ListConversations`, `CreateConversation`, `GetConversation`, `UpdateConversation`), auditing via `transcript.jsonl` + git diff. **Explicitly override the generic "use `invoke_subagent` instead" note in `conversations`**—under `$dlm-dispatch-hub`, user-visible independent top-level conversations are the requested carrier, NOT `invoke_subagent`, `run_workflow` fan-out, or unprompted `/swarm` workers.
     - **Claude Desktop (Code Tab / Local Sessions & Claude Code)**: Target independent top-level **Local Sessions** in the Claude Desktop sidebar / Code tab (or standalone peer top-level Claude Code sessions)—**never** silently substitute the `Agent` / `Task` subagent tool (`Explore`, `Plan`, child subagents). When a sanctioned top-level creation channel exists, launch peer sessions and coordinate via Cross-Session Messaging (`ListAgents` / `SendMessage`); when running in standard Claude Desktop UI without a programmatic create-session RPC, first check `ListAgents` for idle user-opened peer Local Sessions to dispatch via `SendMessage`, otherwise fall back cleanly to `manual_window` (emitting briefs for user-opened Code-tab Local Sessions via `Ctrl+N`/`Cmd+N`, then coordinating via `ListAgents`/`SendMessage` if enabled).
     - **Other Platforms / Harnesses (Universal Rule)**: Require a **peer root conversation / independent top-level session** (distinct root session ID, independent context window, visible in the host's primary session list/sidebar or standalone window, surviving independently of the Hub turn) via the host's sanctioned session API/IPC/CLI. **Never** substitute an **in-turn child subagent / delegated sub-task** (spawned inside the parent tool-call tree, hidden from the primary session list, or terminating into a parent tool return), and never probe undocumented endpoints or bypass host sandbox/permission boundaries.
   - **Sequential Staggered Launch (Anti-Burst Pacing)**: Even when a wave or live append has multiple parallel `dispatch_now` slots, **never launch all top-level conversations in one simultaneous burst** (never issue multiple session-creation/dispatch tool calls in parallel in a single turn, and never run an unpaced tight loop), as bulk simultaneous creation can be flagged as anomalous behavior or trigger rate limits. Always launch top-level worker conversations **strictly one by one**: before each subsequent top-level launch, enforce a **randomized 1.0–2.0s interval** (`python scripts/dispatch_hub.py session pace`, or a fresh `random.uniform(1.0, 2.0)` pause inside a sequential dispatch loop) and bind each conversation via `dispatch_hub.py session bind` before launching the next. (Workers still execute concurrently once launched; only their launch calls are serialized and staggered.)
   - Immediately record every dispatched top-level conversation via `dispatch_hub.py session bind` so `plan` (`live_sync.active_sessions`) tracks it across turns, records `bound_timestamp` for subsequent `session pace` spacing, and prevents duplicate dispatch.
2. **`manual_window` (Default Fallback When No Programmatic Top-Level Creation Channel Exists)**:
   - If the active platform exposes no sanctioned programmatic top-level session creation API (or its Desktop IPC/service is unavailable, e.g., headless Codex CLI, standard Claude Desktop UI without pre-opened peer sessions, or another harness lacking session-creation RPCs), **do not silently fall back to subagents**. Instead, emit self-contained eight-item cold-start briefs (with isolated `<worktree_path>` if `aggressive` is confirmed) for the user to launch separate top-level sessions/windows directly, and track them via `dispatch_hub.py session bind --carrier manual_window`.
3. **`subagent` (Opt-In Downgrade Only — Fail-Closed)**:
   - Downgrading to child subagents is allowed **only** when the user explicitly authorizes it in the conversation. `dispatch_hub.py profile set --carrier subagent` and `session bind --carrier subagent` deterministically fail closed unless `--carrier-downgrade-confirmation "<verbatim user quote>"` is provided.

## Worker Carrier, Model & Thinking-Depth Confirmation (Zero Hardcoding)

Available models, reasoning-effort controls, and top-level conversation API parameters differ across harnesses and environments. **Never hardcode vendor model IDs or thinking-depth enums.**

1. **Inspect Host Top-Level Channel & Session Profile**:
   - Run `python scripts/dispatch_hub.py plan` (or `profile show`) and inspect `worker_carrier`, `requires_worker_profile_confirmation`, and `worker_profile`.
   - Probe the active harness's top-level conversation channel and verify which worker controls it exposes (e.g., per-conversation `model` and `thinking`/`reasoning` effort, `wait`/`read`/`send`/`interrupt`, or API limits such as `model`-only creation without cross-conversation `send`).
2. **Confirm Upfront Before First Worker Dispatch**:
   - If the user already specified worker carrier/channel (or accepts default `top_level_session`), model, and thinking depth in the conversation, persist them immediately via `profile set` without re-asking.
   - Otherwise, before launching the first worker wave, **explicitly confirm with the user** (in the same single turn as any strategy/risk confirmation; see [Upfront Confirmation Templates](references/worker-brief-and-merge.md#2-upfront-worker-profile--aggressive-plan-templates)):
     - **Worker Carrier & Top-Level Channel**: Default `top_level_session` via the detected host top-level conversation channel (or `manual_window` if unavailable), transparently noting any channel API limits and confirming that subagents will not be used unless the user explicitly opts to downgrade;
     - **Worker Model**: A single model for all top-level conversations, complexity-tiered overrides (`--tier <tier>=<model>@<depth>`), or `inherit_host` when the channel inherits workspace defaults;
     - **Thinking / Reasoning Depth**: Uniform or per-tier thinking/effort depth supported by the active channel (or `inherit_host` / `channel_default` when the channel does not expose a separate reasoning-depth parameter).
3. **Persist & Reuse Across Waves and Live Appends**:
   ```bash
   python scripts/dispatch_hub.py profile set \
     --carrier top_level_session \
     [--carrier-backend "<detected_channel_label>"] \
     --model "<confirmed_model>" \
     --thinking-depth "<confirmed_depth>" \
     [--tier <tier>=<model>@<depth> ...] \
     --confirmation "<verbatim user quote>"
   ```
   - Saved under `<cache_dir>/dispatch_hub/profiles/<session>.json` (gitignored). Omitting `--carrier` also defaults to `top_level_session`. Subsequent waves and mid-flight appended (`追加`) tasks automatically resolve per-slot `effective_worker` (`model` + `thinking_depth`) without re-prompting unless the user changes preferences or adds an uncovered tier. Pass `--require-worker-profile` on `plan`, `session bind`, or `worktree create` to enforce fail-closed pre-dispatch checks.

## Parallelism Strategy Tiers (`default` vs. `aggressive`)

### 1. `default` — Ordered Serial + Conflict-Free Shared-Worktree Parallel

Active by default (`默认策略`) unless the user requests or confirms `aggressive`.

- **Default Baseline**: Follow topological/dependency order (`Wave 1 → Wave 2 → ...`). Execute serially whenever tasks have prerequisite dependencies, logical/contract coupling, overlapping or undeclared file write scopes, or shared mutable build/lock contention.
- **Automatic Parallel Promotion**: Within the current ready wave, dispatch multiple top-level worker conversations in parallel inside the shared workspace **if and only if all four hold**:
  1. **DAG & Gate Ready**: All upstream prerequisites (`needs` artifacts, `after`/`deps` edges) and pre-start host gates (such as public-layer justifications) are satisfied;
  2. **Zero Logical / Semantic Coupling**: Neither task consumes an unsettled interface, schema, state machine, or behavioral side effect being authored concurrently by a wave peer;
  3. **Disjoint Declared Write Scopes**: Zero overlap across `write` and `generated` globs (including shared manifests, barrel exports, registries, and lockfiles); tasks with empty/undeclared write scopes are treated as overlapping everything until bounded;
  4. **Shared-Resource Safety**: No unserialized contention on a single stateful build directory, test database, port, or global lock (if build/test tools share one mutable output directory, restrict workers to disjoint checks or serialize build steps at Hub wave convergence).
- **Dynamic Switching**: Partition mixed waves into conflict-free sub-waves (`Wave 1.1 → Wave 1.2`) or split *parallel disjoint implementation* from *serial Hub aggregation*.

### 2. `aggressive` — Risk-Assessed, User-Confirmed Git Branch & Isolated Worktree Parallel + Unified Merge Closeout

Used as the escalated tier (`激进策略`) when physical workspace overlap, shared registry/manifest edits, or per-task build-sandbox contention would force slow serialization under `default`, and faster convergence is desired.

- **Mechanism**: Provision dedicated branches and isolated `git worktree` directories under `<cache_dir>/dispatch_worktrees/<run_id>/slots/<slot_id>` via `scripts/dispatch_hub.py worktree create`. Each top-level worker conversation targets its dedicated `<worktree_path>` and commits cleanly on its slot branch; the Hub audits, merges in ascending conflict-risk order, resolves conflicts, runs unified verification, and cleans up worktrees/branches.
- **Calibrated Risk Degree — Never Blind Global Parallelism** (see [Strategy Calibration Matrix](references/worker-brief-and-merge.md#1-strategy-calibration-matrix)):
  1. **Unsettled Contract Edges Stay Serial**: Freeze/land new or changing signatures, ABIs/APIs, shared controls, or schemas first, then fan out isolated worktrees for consumers.
  2. **Contention Granularity**: Independent additions to shared manifests/project lists/registries or distinct functions (`Low`–`Medium` risk) fit `aggressive`; simultaneous structural rewrites of the *exact same functions/menus/state machines* (`High` risk) stay serial or consolidated into one slot.
  3. **Repo / Submodule & Resource Budget**: Cap concurrent slots (`--max-parallel`, typically 2–4); scope single-submodule tasks via `--repo <subpath>` (never run `git submodule update --init --recursive`); for `multi_repo=true` tasks, either create coordinated `--repo` slots under one `--run-id` or keep serial.
  4. **Authorization Invariance**: Isolated worktrees never bypass host write restrictions, public-layer approval gates, or user-confirmed contract changes.
- **Mandatory User Confirmation on the Concrete Degree**: Present the calibrated **Dispatch Plan & Risk Matrix** (`max_parallel`, overlap surfaces, conflict risk, kept-serial edges, base branch/SHA) and obtain **explicit user confirmation** before running `worktree create` (record via `dlm decide --source user` when inside a DLM Epic).

## Live Append Mode & Mid-Flight Replanning

Users frequently append (`追加模式`) new task batches, bug observations, clarifications, or missing authorizations while waves are already running. Handle live appends continuously without losing Hub discipline (see [Live Append Playbook](references/worker-brief-and-merge.md#5-live-append-mode--mid-flight-replanning-playbook)):

1. **Never Disrupt Unaffected In-Flight Top-Level Conversations**: Keep all non-superseded active conversations (`dispatch_action: "keep_running"`) running undisturbed; never reset the worktree or open a duplicate conversation for a task already bound in `live_sync.active_sessions`.
2. **Normalize IDs & Slice Cohesively**:
   - Map restarted user bullet numbering across rounds (`1..7`, `#8`, `1..7`, `1..4`) onto monotonic task IDs (`dlm task create` `S###` in DLM Epics, or `dispatch_hub.py manifest append` `T###` in generic manifests) while recording verbatim user round/quote provenance (`dlm decide --source user` or `--origin-round`).
   - **Consolidate same-surface edits**: Merge bullets that reshape the *exact same component, context menu, toolbar, or dialog* into one cohesive multi-obligation worker slot rather than spawning colliding parallel micro-workers.
   - **Extract upstream producers & diagnostic probes**: Place shared SDK/common-control extractions ahead of consumer slots (`--produces A#` / `--before` / `deps`); turn symptom reports, persisted-log checks, and cross-layer capability questions into fast read-only `investigation` worker top-level conversations that feed settled facts into downstream implementation slots.
3. **Absorb Mid-Flight Authorizations & Scope Grants**:
   - When a live message grants authorization or cross-cutting scope, record the user decision immediately (`dlm decide --source user`), expand Epic/manifest write boundaries (`dlm epic boundary --add-write ... --decision D#` or `manifest update --add-write ... --public-layer-justified true --public-layer-confirmation "<verbatim user quote>" --clear-blocked`; the manifest refuses a justified flag without the quote), and satisfy any required host public-layer justification (`dlm justify`) before starting gated slots. If appending to a previously `done` or `paused` DLM Epic, run `dlm epic status <E> --set active` first.
4. **Apply Three-State Target Triage**:
   - **Net-new scope**: Append new task (`dlm task create` or `dispatch_hub.py manifest append --replan`).
   - **Hits an `unstarted` queued task**: Amend or reorder in place (`dlm task edit` / `manifest update --replan`) before any worker conversation starts it (DLM's interleaved topological reorder preserves locked active `S###` IDs while slotting unstarted tasks cleanly).
   - **Hits an `in_flight` (`active`) or `done` task**: For additive follow-ups on an `in_flight` slot, let it finish (or send a targeted follow-up via the host channel if supported and safe) and chain a downstream task (`--after <active>` / `--deps <active>`); interrupt/supersede an `in_flight` conversation (`session update --status interrupted` or `session bind --replace`) **only** if the user's new instruction directly invalidates its work. For changes to `done` work, append a delta task or run `dlm reopen --cause new-requirement|superseded --decision D#`.
5. **Execute Differential Replan (`live_sync`)**:
   - Run `python scripts/dispatch_hub.py plan` (or `--replan` on `manifest append|update`) and act on `live_sync` (`active_sessions`, `unbound_in_flight_task_ids`, `in_flight_warnings`) + per-slot `dispatch_action`:
     - `keep_running`: Leave in-flight top-level conversations undisturbed (in shared-worktree `default` waves, use refreshed `sibling_foreign_globs` for `--foreign` when closing concurrent peers);
     - `dispatch_now`: Hot-dispatch **strictly one by one** into new top-level conversations within available parallel capacity using the saved `worker_profile`—enforcing a **randomized 1.0–2.0s interval** between consecutive top-level launches (`dispatch_hub.py session pace`) and binding each via `dispatch_hub.py session bind` before launching the next (confirming incremental `aggressive` risk delta first if new overlapping worktree slots are introduced);
     - `wait_in_flight` / `wait_subwave` / `wait_wave`: Hold in queue and launch automatically as blocking slots converge.

## Hub Execution Workflow

1. **Mechanical Wave, Conflict, Profile & Session Scan**
   Run `python scripts/dispatch_hub.py plan [--strategy default|aggressive]` (`--epic <E>...` for specific DLM Epics, or `--manifest <tasks.json>` for generic manifests). Inspect `workspace_dirty_files` (protect as untouchable), `worker_carrier`, `requires_worker_profile_confirmation`, `live_sync` (`active_sessions`, `unbound_in_flight_task_ids`, `in_flight_warnings`), `pre_start_blocked_tasks`, `waves`, and `unresolved_handoffs`.
   `plan`, `profile show`, `session list`, `session show`, `session pace`, and `worktree inspect` are strictly read-only. They create nothing under `<cache_dir>` (the effective one, e.g. relocated by `dlm.config.local.json`), and they run git with optional locks disabled, so `git status` never rewrites the index while workers are active. Only `profile set`, `session bind` / `update` / `unbind`, `manifest append` / `update`, and `worktree create` / `cleanup` write.
2. **Channel Detection, Semantic Coupling Check & Combined User Confirmation**
   - Probe the active host's programmatic top-level conversation channel and list live workspace conversations/threads so in-flight work is coordinated rather than duplicated.
   - Promote hidden semantic/build-lock coupling to ordered sub-waves or upstream `:contract` / `investigation` slots; isolate tasks missing host authorization without stalling authorized waves.
   - Obtain user confirmation in **one concise turn** whenever `requires_worker_profile_confirmation` is `true` (worker carrier/channel + `model` + `thinking_depth`) or `strategy == "aggressive"` (concrete Dispatch Plan & Risk Matrix), then persist via `dispatch_hub.py profile set` (and `dlm decide` when applicable).
3. **Dispatch & Bind Self-Contained Top-Level Worker Conversations (One by One, Randomized 1–2s Stagger)**
   - **Never dispatch all `dispatch_now` slots at once** (no parallel burst of session-creation tool calls and no unpaced tight loop). Iterate through `dispatch_now` slots **strictly one by one**:
     1. Before launching each top-level conversation (after the first, or whenever another top-level conversation was recently launched), enforce a **randomized 1.0–2.0s interval** via:
        ```bash
        python scripts/dispatch_hub.py session pace [--min-seconds 1.0 --max-seconds 2.0] [--force]
        ```
        (Strictly read-only: checks the last bound top-level dispatch timestamp and sleeps only the remaining randomized `1.0–2.0s` gap; pass `--force` when pacing before binding, or pause `random.uniform(1.0, 2.0)` seconds between consecutive iterations in a single sequential dispatch script.)
     2. Build the slot's brief per [Cold-Start Worker Dispatch Brief Contract](references/worker-brief-and-merge.md#3-cold-start-worker-dispatch-brief-contract) and launch **one** top-level worker conversation applying its confirmed `effective_worker` (`model` + `thinking_depth`) through the confirmed top-level conversation channel (`top_level_session` default, or `manual_window` briefs when no API exists; never silently downgrade to subagents).
     3. Immediately bind that conversation via:
        ```bash
        python scripts/dispatch_hub.py session bind \
          --task-id "<task_id>" \
          --worker-session-id "<thread_or_conversation_id>" \
          [--backend "<channel_label>"] \
          [--title "<conversation_title>"] \
          [--cwd "<root_or_worktree>"] \
          [--worktree-run-id "<run_id>" --worktree-slot "<slot_id>"] \
          --require-worker-profile
        ```
        before moving to the next `dispatch_now` slot (`session bind` records `bound_timestamp` so the next `session pace` enforces the randomized 1–2s gap accurately).
   - Coordinate completion cleanly according to the channel (e.g., native `wait`/`read` where supported, or `GetConversation` + reactive `schedule` wakeup / user notification where push callbacks are unavailable—never shell `sleep` polling loops for completion monitoring; only the short randomized 1–2s dispatch stagger above is used between consecutive top-level launches), staying ready to intake live `追加` messages at any turn.
4. **Unified Audit, Merge, Session Retirement & Closeout (`统一收口`)**
   - Audit every completed top-level conversation before accepting (read its reply/transcript plus `git status` / `git diff` in `default`, or `dispatch_hub.py worktree inspect --run-id <id> --slot <slot> --allowed-write <glob>...` in `aggressive`).
   - In `aggressive`, merge verified branches in `suggested_merge_order` (lowest-overlap first), reconcile conflicts semantically, run unified integration tests, and run `worktree cleanup --run-id <id> --delete-branches`.
   - Retire each verified session binding via `dispatch_hub.py session update --task-id <id> --status completed [--commit-sha <sha>] [--result-summary "..."]`.
   - Update DLM (`dlm task start` pre-dispatch with `dlm_start_flags`, `--foreign` from `sibling_foreign_globs`, `evidence`, `checkpoint`, `close`, `_handoffs/` sweep) or `dispatch_hub.py manifest update --status done --replan` serially at the Hub, then immediately advance newly ready waves.

## Hard Red Lines

- **Never silently downgrade top-level conversation dispatch into child subagents** (`spawn_agent` on Codex, `invoke_subagent` / `run_workflow` / unprompted `/swarm` on Antigravity, `Agent` / `Task` tool on Claude Desktop/Code, or any in-turn child worker on other platforms)—default worker carrier is `top_level_session` (independent peer top-level conversations) or `manual_window` when no programmatic top-level creation API exists; `subagent` requires explicit user downgrade authorization recorded via `--carrier-downgrade-confirmation`.
- **Never abandon the Hub role to implement or debug tasks directly** in the Hub conversation when top-level conversation channels or manual window handoff exist—keep the Hub strictly on intake, scheduling, dispatch, coordination, audit, merge, and closeout.
- **Never hardcode or silently assume worker model IDs or thinking/reasoning depths**—confirm carrier/channel, model, and thinking depth with the user upfront and persist via `dispatch_hub.py profile set`.
- **Never burst-dispatch multiple top-level worker conversations simultaneously**—always dispatch top-level worker conversations **strictly one by one** with a **randomized 1.0–2.0s interval** between consecutive launches (`dispatch_hub.py session pace` or `random.uniform(1.0, 2.0)` inside a sequential dispatch loop) so wave launches and live-append hot-dispatches are not flagged as anomalous behavior.
- **Never duplicate-dispatch a task that already has an active bound top-level conversation**—always inspect `live_sync.active_sessions` and live workspace threads/conversations first, bind newly opened conversations via `session bind`, and use `--replace` only after intentionally superseding/interrupting an obsolete conversation.
- Never disrupt, overwrite, revert, `git checkout --`, or `git reset --hard` pre-existing dirty files or unaffected `in_flight` worker changes.
- Never run `aggressive` branch/worktree parallelism without presenting the concrete risk-calibrated wave plan and obtaining explicit user confirmation.
- Never allow workers to mutate `ledger.json`, `backlog.md`, task manifests, or shared registries outside their exclusive boundary, or to close tasks on the Hub's behalf.
- Never run `git submodule update --init --recursive` when creating or syncing temporary worktrees.
- Never force-delete (`--force`) an unmerged slot worktree or branch containing unique worker commits/edits unless integrated, superseded by explicit user instruction, or archived safely.

## Resources

- Strategy rubric, upfront confirmation templates, top-level channel adapters, worker brief contract, closeout & live append playbook: [references/worker-brief-and-merge.md](references/worker-brief-and-merge.md)
- Deterministic wave planner, worker profile & carrier guard, top-level session registry, manifest live-append tool & isolated git worktree manager: [scripts/dispatch_hub.py](scripts/dispatch_hub.py)
- Shared DLM CLI forwarding entrypoint: [scripts/dlm.py](scripts/dlm.py)
