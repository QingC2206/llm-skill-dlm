# Strategy Calibration, Top-Level Session Adapters, Worker Briefs, Unified Closeout & Live Append Playbook

## 1. Strategy Calibration Matrix

Use `python scripts/dispatch_hub.py plan` for deterministic DAG/glob/live-sync facts, then apply semantic judgment using the matrix below:

| Pairwise Relationship | Example | `default` Strategy | `aggressive` Strategy | Rationale |
|---|---|---|---|---|
| **Hard DAG Prerequisite** | Task B consumes artifact, shared SDK control, or diagnostic finding produced by Task A | **Serial across waves** (`Wave 1 → Wave 2`) | **Serial across waves** (`Wave 1 → Wave 2`) | Downstream code cannot be verified truthfully before its prerequisite exists |
| **Unsettled Contract Coupling** | Task A defines or alters a shared ABI/API/control/schema that Task B calls | **Serial** (or extract `:contract` step first) | **Serial contract first**, then parallel worktree consumers | Parallel branches guessing an unsettled contract guarantee semantic mismatch and rewrite |
| **Same-Symbol / Same-Widget Structural Contention** | Multiple bullets reshape the same context menu, toolbar, dialog, or state machine | **Consolidate into 1 cohesive slot** or **serial sub-waves** (`Wave 1.1 → Wave 1.2`) | **Consolidate into 1 slot** or **keep serial** (`High` conflict risk) | 3-way git merge cannot reconcile competing structural rewrites of one UI surface or state machine |
| **Additive / Distinct-Region File Overlap** | Both tasks register entries in a shared manifest/project file/router, or edit distinct functions in one file | **Serial sub-waves** (or split shared registration into Hub closeout) | **Parallel isolated worktrees** (`Low`–`Medium` risk, Hub merges) | Isolated branches avoid edit races; additive hunks reconcile cleanly at Hub closeout |
| **Disjoint Files + Shared Stateful Build/Lock** | Disjoint source directories sharing one mutable build cache or DB port | **Parallel code + serialized/Hub build**, or **serial** | **Parallel isolated worktrees** (isolated per-slot build dir) | Worktree isolation eliminates filesystem and build-output contention |
| **Fully Disjoint & Semantically Independent** | Separate modules/tests or read-only diagnostic probes with settled contracts | **Parallel in shared worktree** | **Parallel** (shared worktree if conflict-free, or isolated worktree if requested) | Zero merge overhead and zero semantic coupling |

## 2. Upfront Worker Profile & Aggressive Plan Templates

### A. Worker Carrier, Model & Thinking-Depth Confirmation (Mandatory Before First Dispatch)

Never hardcode model names or reasoning-depth values, and **never silently default to subagents**. Probe the active harness's top-level conversation channel first, surface any objective channel API constraints transparently, and present a concise confirmation in the user's language whenever `requires_worker_profile_confirmation` is `true`:

```markdown
**并行 Worker 主对话载体、模型与思考深度确认（待确认）**
- **默认 Worker 载体**：`top_level_session`（独立顶层主对话 / Peer Root Session；默认不开子代理，如需降级为子代理请显式说明）
- **当前探测到的主对话调度通道**：`<例如：Codex Desktop (codex-desktop-dispatch) / Antigravity (conversations / ConversationService) / Claude Desktop (Local Sessions + ListAgents/SendMessage 或 manual_window) / 其他宿主原生顶层会话 API 或 Manual Top-Level Windows>`（如实说明通道能力边界，例如是否支持编程新建侧边栏主对话、是否支持按主对话传 `thinking_depth`、是否支持跨对话追发/中断或采用定时巡检 + transcript/diff 验真）
- **拟议 Worker 执行配置**（请确认或直接指定目标模型与思考深度）：
  - 默认执行槽位（常规实现 / 局部修复）：模型 `<待用户指定或继承宿主>` + 思考深度 `<待用户指定或通道默认>`
  - 高复杂 / 跨层排查槽位（可选分层 `--tier`）：模型 `<待用户指定>` + 思考深度 `<待用户指定>`
- **策略模式**：`<default / aggressive>`（确认后本会话后续波次与中途追加任务自动复用该配置）
```

Persist immediately once confirmed:

```bash
python scripts/dispatch_hub.py profile set \
  --carrier top_level_session \
  [--carrier-backend "<detected_channel_label>"] \
  --model "<user_confirmed_model>" \
  --thinking-depth "<user_confirmed_depth>" \
  [--tier high=<model>@<depth> --tier investigation=<model>@<depth>] \
  --confirmation "<verbatim user quote>"
```

Only if the user **explicitly** requests downgrading to subagents:

```bash
python scripts/dispatch_hub.py profile set \
  --carrier subagent \
  --carrier-downgrade-confirmation "<verbatim user quote authorizing subagent downgrade>" \
  --model "<user_confirmed_model>" \
  --thinking-depth "<user_confirmed_depth>" \
  --confirmation "<verbatim user quote>"
```

### B. Aggressive Dispatch Plan Proposal Template

When proposing `aggressive` mode (or adding new overlapping worktrees during a live append), combine or present the concrete risk-calibrated wave matrix for explicit user confirmation:

```markdown
**激进并行调度方案与风险评估（待确认）**
- **基线仓库 / 分支 / Commit**：`<repo>` @ `<branch>` (`<short_sha>`)
- **Worker 载体与配置**：`top_level_session` (`<channel_backend>`) · `<model>` @ `<thinking_depth>`（如有分层一并列出）
- **最大并发独立工作区数 (`max_parallel`)**：`<N>`（路径：`<cache_dir>/dispatch_worktrees/<run_id>/slots/`）

| 波次 | 槽位 / 任务 | 执行形态 | 潜在重叠面 | 冲突/返工风险 | 统一收口合入策略 |
|---|---|---|---|---|---|
| Wave 1 | `T001`, `T002`, `T003` | 独立主对话 + 独立分支 Worktree 并行 | `src/registry.py`（尾部独立注册） | Low | 按 `T001 -> T002 -> T003` 顺序合入并保留三方注册项 |
| Wave 1 (串行后置) | `T004` | 独立主对话（主工作区串行） | 与 `T001` 共享同一菜单/状态机结构调整 | High（保留串行） | 待 `T001` 合入验真后再派发，避免双倍重写 |
| Wave 2 | `T005` | 独立主对话（收口验证） | 依赖 Wave 1 公共组件产物 + 集成验证 | — | 统一回归、账本收口、会话退场与临时分支清理 |
```

When operating inside a DLM Epic, record the user's confirmation verbatim via `dlm decide <E> --source user --quote "<verbatim user quote>"` before provisioning worktrees.

## 3. Cold-Start Worker Dispatch Brief Contract

### Canonical Terminology: Peer Top-Level Conversation vs. Child Subagent

Across every AI coding platform, distinguish the required execution unit from prohibited silent substitutes using these exact terms:

- **Independent Top-Level Conversation / Peer Root Session (`top_level_session` — Required Default)**:
  A peer root conversation with its own top-level session/thread ID (`parent_id == null / ""`), independent context window, and independent lifecycle, surfaced directly in the user's primary conversation list/sidebar (or standalone window/tab) so the user can inspect, switch to, and intervene in each worker directly without the worker dying when a Hub turn ends.
- **Child Subagent / In-Turn Delegated Worker (`subagent` — Prohibited Without Explicit User Downgrade)**:
  Any child execution context spawned inside the Hub's active turn/tool-call tree (e.g., `spawn_agent`, `invoke_subagent`, `Agent` / `Task` tool, internal workflow fan-out, or ephemeral child helper worker) that is owned by the parent turn, excluded from the user's primary top-level conversation list, or returns solely as a tool output into the Hub context.

### Cross-Platform Top-Level Session Adapters

Keep the Hub strictly as orchestrator and closeout authority, and dispatch workers through the active platform's top-level session channel (`top_level_session` default; `manual_window` fallback when no programmatic creation RPC exists; `subagent` only on explicit user downgrade):

> **Mandatory Sequential Staggered Launch Rule (Anti-Burst Pacing)**: Across **every** programmatic top-level channel below (Codex, Antigravity, Claude Desktop, or any other harness), **never launch multiple top-level worker conversations simultaneously** (never batch multiple `create_thread` / `CreateConversation` / `SendMessage` tool calls in one parallel turn, and never loop with zero delay), as sudden bulk creation can be flagged as anomalous behavior or trigger rate limits. Always dispatch `dispatch_now` slots **strictly one by one**: before each subsequent top-level launch, run `python scripts/dispatch_hub.py session pace` (which enforces a randomized **1.0–2.0s** gap from the previous bound launch; pass `--force` if spacing before binding, or sleep a freshly sampled `random.uniform(1.0, 2.0)` seconds between consecutive iterations in a single sequential dispatch script), launch **one** conversation, and immediately run `dispatch_hub.py session bind` before moving to the next slot. Workers still execute in parallel once launched; only their launch calls are serialized and staggered. (Do not confuse this short 1–2s launch stagger with forbidden shell `sleep` polling loops for completion monitoring.)

| Platform / Carrier | Top-Level Unit & Sanctioned Channel | Prohibited Silent Substitutes | Dispatch, Binding, Coordination & Objective Limits |
|---|---|---|---|
| **1. Codex (Codex Desktop / Codex CLI)** | **Sidebar Desktop Thread** (`codex_app` project-bound top-level thread with independent `CODEX_THREAD_ID`).<br>Channel: installed `codex-desktop-dispatch` skill or native Desktop App-Tools IPC (`create_thread`, `list_threads`, `read_thread`, `wait_threads`) + follower IPC / Windows background queue (`send`, `interrupt`). | `spawn_agent` child subagents; standalone `codex exec` or ad-hoc `codex app-server --stdio` (which write outside Desktop's live memory state and project index). | 1. Run `doctor`, `projects`, `threads` + `dispatch_hub.py session list` before dispatch.<br>2. Iterate through `dispatch_now` slots **strictly one by one** (never burst-calling `create_thread`/`create` in parallel): before each subsequent launch, run `dispatch_hub.py session pace` (randomized 1.0–2.0s interval), then launch **one** slot with `create --cwd <root_or_worktree> --title "<title>" --prompt "<8-item brief>" --model "<model>" --thinking "<depth>" --no-navigate`.<br>3. Bind immediately after each launch: `dispatch_hub.py session bind --task-id <id> --worker-session-id <thread_id> --backend codex_desktop --title "<title>" --cwd "<cwd>" --require-worker-profile` (records `bound_timestamp` for the next slot's `session pace`).<br>4. Coordinate via `wait` / `read` / `send` / `interrupt`; audit git diff / `worktree inspect`; retire via `session update --status completed`.<br>5. **No Desktop IPC (e.g., headless Codex CLI)**: fall back to `manual_window` briefs rather than silently switching to `spawn_agent`. |
| **2. Antigravity (IDE / 2.0)** | **Independent Top-Level Conversation** in the primary sidebar (`parentConversationId == ""`).<br>Channel: built-in `conversations` skill (`ConversationService` Connect HTTP+JSON via `ANTIGRAVITY_LS_ADDRESS` + `ANTIGRAVITY_CSRF_TOKEN`: `ListConversations`, `CreateConversation`, `GetConversation`, `UpdateConversation`). | `invoke_subagent` (`self` / `research` / custom), `run_workflow` internal agent fan-out, and unprompted `/swarm` workers. | **Explicit Override Rule**: The built-in `conversations` skill notes not to replace ordinary subagents with `ConversationService`. Under `$dlm-dispatch-hub` (`carrier=top_level_session`), the user explicitly requests user-visible independent top-level conversations—call `CreateConversation` and **never** silently substitute `invoke_subagent`.<br>1. Inspect `ListConversations` (`parentConversationId: ""`, `projectId: "$ANTIGRAVITY_PROJECT_ID"`) + `dispatch_hub.py session list`.<br>2. Iterate through `dispatch_now` slots **strictly one by one** (never firing multiple `CreateConversation` requests concurrently or in a zero-delay loop): before each subsequent launch, run `dispatch_hub.py session pace` (or pause `random.uniform(1.0, 2.0)` seconds inside a single sequential Python dispatch loop), then call `CreateConversation` with `projectId` (`$ANTIGRAVITY_PROJECT_ID`), optional `environmentId`, `title`, `tags` (e.g. `["dispatch-hub", "<task_id>"]`), confirmed `model`, and 8-item `prompt`.<br>3. Bind immediately after each launch via `dispatch_hub.py session bind --backend antigravity_conversations` before dispatching the next slot.<br>4. Monitor `GetConversation` (`state.runState`: `RUN_STATE_RUNNING` → `RUN_STATE_IDLE`) via reactive `schedule` wakeup or user notification (never shell `sleep` polling loops for completion monitoring), then verify `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` + git diff / `worktree inspect`.<br>5. **Disclose channel limits upfront**: `CreateConversation` exposes `model` without a separate `thinking_depth` field, and `ConversationService` currently has no cross-conversation `SendMessage` or cancel RPC (follow-ups happen directly in that window or via a new top-level conversation). |
| **3. Claude Desktop (Code Tab / Local Sessions & Claude Code)** | **Independent Local Session** in the Claude Desktop sidebar / Code tab (each with its own context window and optional Git worktree) or standalone peer top-level Claude Code session.<br>Channel: Cross-Session Messaging (`ListAgents` / `/list-agents` / `/peers` + `SendMessage`) for live peer coordination, plus any sanctioned session-creation bridge or user-opened Code-tab Local Sessions (`Ctrl+N` / `Cmd+N`). | Internal `Agent` / `Task` subagent tool (`Explore`, `Plan`, custom child subagents spawned inside a single conversation). | 1. Inspect reachable top-level peers via `ListAgents` + `dispatch_hub.py session list` first.<br>2. **If a sanctioned programmatic top-level session creation channel is available** (e.g., desktop bridge/MCP/skill or user-authorized standalone top-level `claude` peer sessions—not child subagents): launch each slot **strictly one by one** in `<workspace>` or `<worktree_path>` with a randomized 1.0–2.0s pause (`dispatch_hub.py session pace`) between consecutive launches, bind each immediately via `dispatch_hub.py session bind --backend claude_desktop`, and coordinate via `ListAgents` + `SendMessage`.<br>3. **In standard Claude Desktop UI without a programmatic create-session RPC**: do **not** silently fall back to the `Agent` / `Task` subagent tool! First check `ListAgents` for idle user-opened peer Local Sessions (if present, dispatch briefs **one by one** with a randomized 1.0–2.0s interval via `session pace` + `SendMessage` and bind with `--backend claude_desktop_peer`); otherwise fall back to `manual_window` (`--carrier manual_window --carrier-backend claude_desktop_manual`) emitting self-contained 8-item briefs (and pre-created `<worktree_path>` if `aggressive`) for the user to launch new Code-tab Local Sessions (`Ctrl+N` / `Cmd+N`), then coordinate them via `ListAgents` + `SendMessage` (if enabled) and Hub git/worktree audit. |
| **4. Other Platforms / Harnesses (Universal Specification)** | Any **peer root conversation / independent top-level session** (independent root session ID, independent context window, visible in the host's primary session list/sidebar or standalone window, surviving independently of the Hub turn) created or coordinated via a **sanctioned** host session API, local IPC/RPC, MCP bridge, or CLI. | Any **child subagent / in-turn delegated worker** spawned inside the parent turn's tool-call tree, hidden from the primary session list, or collapsing into a parent tool return; undocumented endpoint probing or sandbox/permission bypasses. | Apply the **Universal 4-Step Probe & Selection Sequence**:<br>1. **Probe**: Check only documented host tools, skills, local IPC/HTTP APIs, or sanctioned CLIs for peer top-level session creation/discovery/messaging.<br>2. **Native Top-Level (`top_level_session`)**: If a sanctioned creation/dispatch interface exists, audit live sessions, launch peer top-level conversations **strictly one by one** with a randomized 1.0–2.0s stagger (`dispatch_hub.py session pace`) between consecutive launches, bind each immediately via `dispatch_hub.py session bind --backend <harness_label>`, and disclose objective API limits upfront (e.g., missing thinking-depth field, push callback, or cross-session follow-up/interrupt RPC).<br>3. **Manual Top-Level Fallback (`manual_window`)**: If no sanctioned programmatic creation interface exists (or it is unavailable), reuse user-opened peer sessions one by one (staggered 1.0–2.0s) if discoverable, or emit self-contained 8-item cold-start briefs (with `<worktree_path>` in `aggressive` mode) for user-launched top-level windows and bind with `--carrier manual_window`.<br>4. **Opt-In Subagent Downgrade (`subagent`)**: Permitted **only** after reporting the missing top-level capability to the user and persisting explicit downgrade consent via `profile set --carrier subagent --carrier-downgrade-confirmation "<verbatim user quote>"`. |

### Slot-to-Conversation Session Registry Lifecycle

Every dispatched top-level conversation must be paced sequentially (`session pace`) and tracked via `dispatch_hub.py session` so cross-turn `plan` (`live_sync.active_sessions`) prevents duplicate windows and records clean provenance:

```bash
# 0. Before launching each top-level worker conversation (strictly read-only;
#    first launch returns immediately, subsequent launches wait the remaining randomized 1.0-2.0s gap;
#    pass --force to wait a full freshly sampled 1.0-2.0s interval unconditionally):
python scripts/dispatch_hub.py session pace [--min-seconds 1.0 --max-seconds 2.0] [--force]

# 1. Immediately after creating a top-level worker conversation (before pacing/launching the next slot):
python scripts/dispatch_hub.py session bind \
  --task-id "<task_id>" \
  --worker-session-id "<external_thread_or_conversation_id>" \
  [--backend "<channel_backend>"] \
  [--title "<conversation_title>"] \
  [--cwd "<workspace_or_worktree_path>"] \
  [--worktree-run-id "<run_id>" --worktree-slot "<slot_id>"] \
  --require-worker-profile

# 2. Inspect active bindings (strictly read-only; creates nothing in cache_dir):
python scripts/dispatch_hub.py session list [--include-history]
python scripts/dispatch_hub.py session show --task-id "<task_id>"

# 3. Record progress transitions during monitoring:
python scripts/dispatch_hub.py session update --task-id "<task_id>" --status idle|awaiting_review|paused --notes "..."

# 4. Retire cleanly on closeout (or interrupt/supersede if invalidated by live append):
python scripts/dispatch_hub.py session update --task-id "<task_id>" --status completed \
  [--commit-sha "<sha>"] [--result-summary "<verified outcome>"]
# Or replace an obsolete binding when re-dispatching a fresh top-level conversation:
python scripts/dispatch_hub.py session bind --task-id "<task_id>" --worker-session-id "<new_id>" --replace
```

### Mandatory Eight-Item Brief Contract

Worker top-level conversations start with zero prior Hub context. Every worker brief dispatched by the Hub must specify all eight items explicitly:

1. **Task Identity, Worker Role, Slot Kind & Observable Goal**: Exact task ID (`E001/S008` or `T008`), explicit statement that this conversation is an **assigned Worker Top-Level Session orchestrated by the Dispatch Hub** (must not self-close ledgers/manifests or spawn a nested dispatch hub), slot kind (`deliver` vs. read-only `investigation`), concrete behavior or diagnostic question to answer, and confirmed principles/trade-offs.
2. **Confirmed Worker Profile**: Resolved `effective_worker` (`model` + `thinking_depth`) applied to the top-level conversation call (or documented for user-launched windows).
3. **Execution Root & Git Mode**:
   - `default`: Primary workspace root; **do not** run `git commit`, `git checkout`, `git stash`, or branch switches unless explicitly instructed by the Hub.
   - `aggressive`: Exact `<worktree_path>` and `<branch>`; **all** file reads, edits, builds, and commits must stay strictly inside `<worktree_path>` (never touch the primary workspace root!). Commit verified changes cleanly on `<branch>` before finishing.
4. **Authorized Write Scope (`authorized_write_paths`)**: Explicit list of allowed file paths/globs (empty `[]` for read-only `investigation` slots).
5. **Forbidden & Sibling Paths (`forbidden_paths`)**: Pre-existing dirty paths in the workspace, concurrent sibling write globs, `ledger.json` / `backlog.md` / `_handoffs/` / manifest JSON, and host-restricted public layers.
6. **Settled Upstream Contracts & Entrypoints**: Exact function/type signatures, resource/localization conventions (such as embedded resource files vs. hardcoded strings), fixture locations, and anti-drift traps so the worker never guesses settled architecture.
7. **Targeted Verification Commands**: Exact build/test/check commands safe to run concurrently in that slot (avoiding global full-suite runs or shared mutable build-dir collisions when siblings are active).
8. **Required Return Summary**:
   - Exact files modified/created/deleted (or confirmed root-cause/layer facts for `investigation` slots);
   - Commit SHA (in `aggressive` mode);
   - Exact commands executed and pass/fail counts;
   - Any upstream contract gap or missing host authorization encountered (report immediately without compensating in the wrong layer).

**Independent Post-Wave Review (When Required)**: If host rules or task risk require an independent review (see [`dlm-review`](../../dlm-review/SKILL.md)), launch a clean read-only reviewer top-level conversation (or user-authorized read-only reviewer when explicitly specified by contract) *after* freezing the candidate diff/worktree snapshot; reviewers never edit files, merge branches, or mutate DLM/manifest state.

## 4. Unified Merge & Closeout Playbook

### A. `default` Mode (Shared Worktree + DLM `I6`/`I9` Interop)

When advancing $k > 1$ disjoint DLM subtasks concurrently in a shared worktree (`B = [S_a, S_b, ...]`):

1. **Serial Pre-Dispatch `task start` & Top-Level Conversation Binding at the Hub**:
   - Start the earliest task normally: `python scripts/dlm.py task start <E> <S_a> --json`
   - Start each subsequent concurrent peer (including hot-dispatched mid-wave peers) with explicit provenance from `dlm_start_flags`:
     ```bash
     python scripts/dlm.py task start <E> <S_b> \
       --allow-parallel "Hub Wave 1 disjoint write scope with S_a" \
       --allow-out-of-order "Hub Wave 1 zero dependency on S_a" --json
     ```
   - Open independent top-level conversations **strictly one by one** (running `dispatch_hub.py session pace` before each subsequent launch to enforce a randomized 1.0–2.0s interval—never burst-launching simultaneously) and bind each immediately via `dispatch_hub.py session bind` before launching the next slot.
2. **Audit Worker Outputs**:
   - Read each completed top-level conversation's reply/transcript, run `git status --porcelain=v1 -uall`, and confirm every newly dirtied path belongs strictly to one active wave task's `write`/`generated` boundary.
3. **Close Each Completed Task Using Refreshed `sibling_foreign_globs` & Retire Session Binding**:
   - Pass `sibling_foreign_globs` from the latest `dispatch_hub.py plan` (including any hot-joined mid-wave peers) via `--foreign` so `dlm` attributes only `<S_a>`'s own paths while keeping `I9` active against unauthorized paths, then retire the slot's session binding:
     ```bash
     python scripts/dlm.py evidence <E> --task <S_a> --obligations <O#> --scope full --locator <loc>
     python scripts/dlm.py checkpoint <E> <S_a> --verdict aligned --foreign "<S_b_glob>"
     python scripts/dlm.py close <E> <S_a> --foreign "<S_b_glob>" --print-checklist
     python scripts/dlm.py close <E> <S_a> --foreign "<S_b_glob>" --line P1=... --line O1=...
     python scripts/dispatch_hub.py session update --task-id "<E>/<S_a>" --status completed --result-summary "..."
     ```

### B. `aggressive` Mode (Isolated Git Worktrees + Unified Hub Merge)

1. **Pre-Dispatch DLM `task start`, Provision Isolated Slots & Bind Top-Level Conversations (After User Confirmation)**:
   - Run `dlm task start` serially on the primary workspace **before** merging any slot commits (recording `started_git_heads` at the pre-wave baseline so `dlm_scope.committed_since` enforces every `I12` policy gate, `I9` public-layer check, and `K4` `auto_preserved_obligations` guard at `dlm close`).
   - Provision isolated worktrees (`--require-worker-profile` enforces confirmed carrier + model + depth; pass `--task-id <task_id>` when `--slot` differs from the task ID so mid-flight `live_sync` recognizes the slot's isolation; pass `--allow-dirty-base` when `dlm task start`, `manifest update`, or disjoint shared-worktree peers leave intentional uncommitted files in `<repo>`):
     ```bash
     python scripts/dispatch_hub.py worktree create --run-id <run_id> --slot <slot_id> [--task-id <task_id>] [--repo <subrepo>] [--allow-dirty-base] --require-worker-profile
     ```
   - Open top-level conversations targeting each `<worktree_path>` **strictly one by one** (enforcing a randomized 1.0–2.0s interval between consecutive launches via `dispatch_hub.py session pace`—never burst-launching simultaneously) and immediately run `dispatch_hub.py session bind --task-id <task_id> --worker-session-id <id> --cwd <worktree_path> --worktree-run-id <run_id> --worktree-slot <slot_id>` before moving to the next slot.
2. **Audit Slot Boundaries Before Merging**:
   ```bash
   python scripts/dispatch_hub.py worktree inspect --run-id <run_id> \
     --slot <slot_id> --allowed-write "<glob1>" --allowed-write "<glob2>"
   ```
   - Verify `ok` is `true`, `boundary_violations` is empty, `dirty_files` is empty, and `commits_ahead > 0`.
3. **Converge Branches One Slot at a Time (`suggested_merge_order`)**:
   - Integrate in ascending conflict-risk order (`git merge --no-ff <branch>`, `git cherry-pick <base_sha>..<head_sha>`, or `git merge --squash <branch>`); inspect conflict hunks semantically (never blindly pass `-X ours` or `-X theirs` on shared registries/code!) and re-run targeted tests immediately after conflict resolution.
4. **Unified Integration Verification, Ledger Closeout, Session Retirement & Cleanup**:
   - Run cross-task integration regression checks, record DLM `evidence` / `checkpoint` / `close` (or `manifest update --status done`) serially, retire each bound session (`session update --task-id <id> --status completed --commit-sha <sha>`), and clean up safely:
     ```bash
     python scripts/dispatch_hub.py worktree cleanup --run-id <run_id> --delete-branches
     ```

## 5. Live Append Mode & Mid-Flight Replanning Playbook

In real remote/long-running sessions, users stream follow-up requirements across multiple rounds while earlier waves are actively running:
- **Round A**: Initial 7 UI/workflow restoration & symptom items;
- **Round B (mid-flight)**: Inline authorization + cross-cutting build/doc/module removal ("grant auth and remove legacy comparison plugin across build chain, docs, and mechanisms as item #8");
- **Round C (mid-flight, numbering restarted `1..7`)**: Coupled viewport menu + top-bar removal items, shared SDK path-control extraction + consumer coordinate fix, and graph context-menu/dialog adjustments;
- **Round D (mid-flight, numbering restarted `1..4`)**: Layer-attributed warning localization via embedded resource files, license status icon, 5-second stop-button threshold gated on core capability check, and status-bar elapsed time.

Handle every live append round through five deterministic steps while keeping the Hub strictly in orchestrator mode:

### Step 1: De-Fragment Raw Bullets Before Registering Tasks

Do **not** blindly map $N$ raw user bullets into $N$ uncoordinated parallel conversations:
- **Consolidate same-surface structural edits**: When two bullets reshape the same widget (e.g., aligning a viewport's context menu *and* removing its top bar so controls move into that context menu, or two items editing the same graph context menu), combine them into **one cohesive worker slot** owning multiple obligations (`O#`) or chain them explicitly (`after` / `deps`).
- **Separate producer SDK contracts from consumers**: When a bullet standardizes a reusable control in a shared SDK (`sdk/controls/**` / `shared/ui/**`) and sibling bullets modify specific consumer nodes/views, schedule the shared SDK control as an upstream producer slot (`--produces A#` / `deps`)—and verify host public-layer authorization gates first!
- **Dispatch diagnostic/capability probes as `investigation` worker top-level conversations**: When a bullet reports a symptom ("clicking create button does nothing", "check persisted startup error logs", "check which layer emits warning X", "verify whether core engine supports mid-run stop before adding 5s stop button"), create a fast read-only `investigation` worker slot (`--kind investigation` in DLM or `"kind": "investigation", "write": []` in manifests, which `dispatch_hub.py plan` schedules in parallel with `read_only: true` and zero unknown-scope serialization) instead of investigating inside the Hub or silently spawning a subagent. Once the probe returns verified facts, bind the exact root cause and target layer into the downstream `deliver` slot's brief/design.

### Step 2: Register Appended Items & Inline Authorizations Atomically

#### A. In DLM Workspaces (`ledger.json`)

1. If the target Epic was previously `done` or `paused`, reactivate it first so new `open` obligations do not violate `I5`:
   ```bash
   python scripts/dlm.py epic status <E> --set active --note "承接用户追加任务批次"
   ```
2. Record the user's verbatim append/authorization message:
   ```bash
   python scripts/dlm.py decide <E> --source user --kind scope \
     --quote "<verbatim user append/auth message>" --summary "追加新一批需求及编译链授权"
   ```
3. If the message authorizes new write paths (e.g., build configuration or docs) or unblocks a public layer:
   ```bash
   python scripts/dlm.py epic boundary <E> --add-write "<glob>" --decision <D#>
   # When host policy requires public-layer justification, present required fields, obtain user decision, and record:
   python scripts/dlm.py justify <E> <S#> --layer "<public_glob>" --field ... --decision <D#>
   ```
4. Append or amend subtasks (`dlm_order` keeps all `active`/`done` `S###` IDs locked even when an out-of-order parallel wave is currently running, while topologically slotting unstarted subtasks):
   ```bash
   python scripts/dlm.py task create <E> "<title>" --depth Medium --depth-reason "..." \
     --oblige "<observable outcome>" --origin <D#> --write "<glob>" [--after <S#>] [--before <unstarted_S#>]
   ```

#### B. In Generic Manifest Workspaces (`--manifest <tasks.json>`)

1. Append new batches with automatic collision-free monotonic IDs (`T001..T007` → `T008` → `T009..T015` → `T016..T019`), cycle/glob validation, and immediate replanning:
   ```bash
   python scripts/dispatch_hub.py manifest append \
     --manifest <tasks.json> \
     --from-json <new_batch.json> \
     --origin-round "append-round-2" \
     --replan --strategy default
   ```
2. Apply live worker state transitions, inline authorization grants, or dependency updates mid-flight:
   ```bash
   # Mark dispatched wave slots active so subsequent live appends treat them as in-flight (`keep_running`):
   python scripts/dispatch_hub.py manifest update --manifest <tasks.json> --id T001 --id T003 --status active

   # Unblock a gated task when user grants authorization mid-flight (the verbatim quote is mandatory
   # and is stored as `public_layer_confirmation`; `plan` echoes it on the task for traceability):
   python scripts/dispatch_hub.py manifest update --manifest <tasks.json> \
     --id T008 --add-write "build/**" --public-layer-justified true \
     --public-layer-confirmation "<verbatim user authorization quote>" --clear-blocked --replan
   ```
   - In manifest JSON, `"public_layer_justified": true` without a non-empty `"public_layer_confirmation"` is rejected by `append`, `update`, and `plan`.
   - Inside a DLM workspace, prefer DLM-native records (`dlm decide --source user` + `dlm justify`) so host gates such as `I9` stay authoritative; the manifest flag never substitutes for host-required justification fields.

### Step 3: Triage Collisions Against Existing Tasks (`3-State Rule`)

| Target State When Append Arrives | Hub Action |
|---|---|
| **1. Net-New Target** | Append directly (`dlm task create` / `manifest append`); let `dispatch_hub.py plan` assign its wave and `dispatch_action`. |
| **2. Unstarted Queued Task (`draft` / `ready` / `blocked`)** | Amend scope, contract notes, or dependencies in place (`dlm task edit` / `manifest update`) before any top-level worker conversation starts it. |
| **3. In-Flight (`active`) or Completed (`done`) Task** | **Additive / refinement on `active`**: Let the active top-level conversation finish undisturbed (or send a non-conflicting follow-up via the host channel if supported); append a downstream follow-up (`--after <active>` / `--deps <active>`) for the next wave.<br>**Contradicts / invalidates `active`**: Interrupt/stop *only* that obsolete top-level conversation/branch per user decision (`dlm decide`), retire its binding (`session update --status interrupted` or `session bind --replace`), and leave all sibling `in_flight` conversations running.<br>**Modifies `done` task**: Append a delta task for net-new behavior, or run `dlm reopen <E> <O#> --cause new-requirement\|superseded --decision <D#>` when an already-closed obligation changes. |

### Step 4: Act on `live_sync` Differential Actions

Every `dispatch_hub.py plan` output includes `live_sync` (`completed_task_ids`, `in_flight_task_ids`, `dispatch_now_task_ids`, `wait_in_flight_task_ids`, `wait_subwave_task_ids`, `wait_wave_task_ids`, `in_flight_warnings`, `active_worktree_slots`, `active_sessions`, `unbound_in_flight_task_ids`) and per-slot `dispatch_action` + `bound_session`:

- `keep_running`: Currently `active` in-flight top-level conversation—do not re-dispatch or disturb. If a newly appended conflict-free task hot-joins `Wave 1.1` in `default` shared-worktree mode, remember to pass the refreshed `sibling_foreign_globs` via `--foreign` when closing each peer.
- `dispatch_now`: Conflict-free with all `in_flight` slots and within `max_parallel`—open independent top-level worker conversations **strictly one by one** using the saved session `worker_profile` (`effective_worker`), pausing a **randomized 1.0–2.0s interval** (`dispatch_hub.py session pace`) between consecutive launches and binding each immediately via `dispatch_hub.py session bind` before launching the next, without waiting for the entire active wave to drain! (If `strategy == "aggressive"` and new overlapping worktrees are introduced, confirm the incremental risk table with the user before `worktree create`.)
- `wait_in_flight` / `wait_subwave` / `wait_wave`: Report concisely in the Hub status table as queued behind specific in-flight or upstream slots, and launch automatically upon slot completion.

### Step 5: Concise Live-Sync Status Receipt to the User

After absorbing a live append round, reply with a compact Hub control-plane table (never dumping source diffs or drifting into implementation):
- **In-Flight (`keep_running`)**: Active bound top-level conversations (`task_id` + `worker_session_id` + status) continuing undisturbed;
- **Hot-Dispatched Now (`dispatch_now`)**: Newly appended/unblocked conflict-free slots just launched as independent top-level conversations (with `worker_session_id`, carrier/channel, and `effective_worker` model @ depth);
- **Queued Next (`wait_in_flight` / `wait_wave`)**: Coupled or dependent items scheduled for subsequent waves and why;
- **Awaiting User Input (`pre_start_blocked`)**: Only items genuinely needing missing host authorization or product clarification.
