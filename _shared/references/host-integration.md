# Host Integration

Place the DLM skills (`dlm-task`, `dlm-review`, `dlm-load`, `dlm-knowledge`, `dlm-multi-llm-lease`, `dlm-dispatch-hub`) alongside `_shared/` inside the host repository's skills directory. The pack depends only on the Python 3.10+ standard library and `git` (when `git` is unavailable, changed-path scope reports `UNKNOWN` unless `--changed` is provided).

## Host Root Discovery & Directory Layout

`dlm` locates the host root in the following order (skipping paths inside `.agents/skills/`): environment variable `DLM_PROJECT_ROOT` → upward search for `dlm.config.json` or `dlm.config.local.json` → upward search for any existing known knowledge directory (`docs-llm/`, `doc_llm/`, `docs_llm/`, or `docs_task/`).

Within the resolved host root, `dlm` resolves the active knowledge directory (`<knowledge_dir>`) in priority order:
1. Explicit `"knowledge_dir"` in `dlm.config.json`
2. `DLM_DOC_LLM_DIR` environment variable
3. Existing directory on disk among `docs-llm/`, `doc_llm/`, `docs_llm/`, and `docs_task/`
4. Default **`docs-llm`** (`DEFAULT_KNOWLEDGE_DIR = "docs-llm"`)

To bootstrap a brand-new repository, create `docs-llm/` (or run `dlm kb scaffold init-project <title>`). Existing repositories that use `doc_llm/`, `docs_llm/`, or `docs_task/` continue to work with zero configuration, or may commit `dlm.config.json` at the host root:

```json
{
  "knowledge_dir": "docs_task",
  "tasks_dir": "docs_task/Tasks",
  "cache_dir": "out",
  "locale": "zh-CN",
  "policy": "docs_task/dlm.policy.json"
}
```

Per-machine cache relocation is configured in an optional, gitignored `dlm.config.local.json` at the host root (`cache_dir` resolves in priority order: `DLM_CACHE_DIR` → `dlm.config.local.json` → `dlm.config.json` → `out`; unknown keys or attempts to override shared contract fields in `dlm.config.local.json` fail fast):

```json
{
  "cache_dir": "E:/dlm-cache/my-project"
}
```

Query all resolved host paths via `python scripts/dlm.py paths --json`.

`locale` controls the language of generated views (`README.md`, `backlog.md`, `epic.md`, `tasks/Sxxx.md`, `dlm brief`). It defaults to **`zh-CN`** so `<knowledge_dir>/` outputs (`docs-llm/` by default, or `doc_llm/`) are generated in Chinese; `en` is also built in.

## Submodule & Link Integration

When mounting this pack as a submodule at `.agents/skills/skill-dlm-pack`, expose the skills and `_shared/` to the host workspace by running:

```bash
python -X utf8 .agents/skills/skill-dlm-pack/scripts/link_workspace.py --workspace .
```

Pass `--check` for read-only verification. On Windows, directory junctions are created; on macOS/Linux, relative symlinks are created. Add the generated links (`.agents/skills/dlm-*`, `.agents/skills/_shared`, `.claude/skills`) and `/dlm.config.local.json` to the host `.gitignore`. Hosts using Antigravity may also register `.agents/skills/skill-dlm-pack` in `.agents/skills.json`.

## Host Policy (Optional)

Default location: `<knowledge_dir>/dlm.policy.json`. Missing fields fall back to:

```json
{
  "public_layers": [],
  "public_layer_justification": ["phenomenon", "why_here", "files", "how", "risk", "boundary"],
  "layer_coupling_rules": [],
  "gates": [],
  "forbid_cache_evidence": false,
  "inventory_triggers_extra": [],
  "route_card": {"required": false},
  "cold_start": {
    "required": false,
    "min_epic_field_chars": 20,
    "min_epic_scope_chars": 15,
    "min_task_design_chars": 24
  },
  "close": {"require_committed": false},
  "epic": {
    "max_subtasks": 10,
    "max_chain_depth": 4,
    "max_external_epics": 2,
    "max_task_owner_roots": 3,
    "max_task_obligations": 5,
    "max_task_body_lines": 200,
    "max_dated_lines": 12
  }
}
```

- `public_layers`: Glob patterns for shared/public layers. When a subtask's write scope touches a public layer, `dlm task start` and `dlm close` both require a `dlm justify` record backed by a user decision.
- `layer_coupling_rules`: `[{"name": "...", "sides": [["plugins/**"], ["shared/sdk/**"]], "message": "..."}]`. Prevents a single subtask from writing across coupled architectural layers unless authorized by `--coupling-decision D#` (user decision).
- `gates`: `[{"name": "...", "paths": ["glob/**"], "command": "how to run (informational)"}]`. When a task's attributed changes match `paths`, `dlm close` requires valid gate evidence (`dlm evidence --gate <name>`).
- `forbid_cache_evidence`: When `true`, persisted Epic `ledger.json` evidence locators may not point into `cache_dir` (requiring durable receipts to live under `<tasks_dir>/<Epic>/` or `note:`). Machine-local absolute paths and `<cache_dir>/...` locators are always rejected in `ledger.json`.
- `inventory_triggers_extra`: Additional host-specific coverage/parity trigger keywords.
- `close.require_committed`: When `true`, `dlm close` refuses while the subtask's attributed changes are still uncommitted (commit locally first; pushing is not required), unless `--allow-uncommitted "<reason>"` is given and recorded. Regardless of this flag, attribution includes in-scope changes committed since the subtask started, so gates and boundary checks still apply after committing.
- `route_card.required`: When `true`, `dlm epic create` refuses an Epic unless all seven route card answers (`--route Q1..Q7=...`) are given. Existing Epics are never blocked; active Epics missing answers get an advisory `ROUTE` signal in `dlm check` / `plan-check` and can be completed with `dlm epic route`.
- `cold_start.required`: When `true`, `dlm` enforces invariant `I16` on `epic create`, `task create`, `task edit`, `task start`, `plan-check`, and `check` (and marks incomplete subtasks `pre_start_blocked` in `dispatch_hub.py plan`): active/paused non-adopted Epics must carry substantive `background`, `design`, `scope`, and an explicit boundary (`write` / `generated` / `read_only`); unfinished `deliver` subtasks across all depths (`Lite`–`Ultra`) must carry `write`/`generated` globs, at least one `--entrypoint`, substantive `--design`, non-boilerplate `--notes` (when provided), and a bound `<Epic>/references/*.md#Heading` source (or ≥ 300 chars of contract prose) for ≥ 10-item `coverage=full` populations; `investigation` subtasks must carry at least one `--entrypoint` or `--source`. Closed (`done`) and imported (`adopted`) historical records are exempt.

## Host Rule Snippet (Optional)

The skill descriptions in `SKILL.md` are sufficient to trigger DLM automatically. If a host repository wishes to reference DLM explicitly in its root `AGENTS.md`, include the following points:

- Maintain persistent tasks through the `dlm` CLI; task states transition only via `dlm` commands, end each turn with `dlm checkpoint`, and treat passing `dlm close` as a necessary (not sufficient) condition for completion.
- Creating an Epic, changing principles, expanding write boundaries, waiving/superseding obligations, adding Epic gates, or replacing full coverage with sampling all require an explicit user decision (`dlm decide --source user`).
- Size each Epic as one medium-sized, independently acceptable outcome; Epics have no prerequisite dependencies by default (only `verifies` and named `artifact` relations).
- When the user uses coverage/parity keywords or names a concrete modification subject, enumerate the full object set via `dlm inv` first, execute item by item, and report status counts in the final response.

## Historical (v1) Records

Existing v1 task directories remain read-only: `dlm legacy check` reports findings without blocking, and `dlm adopt` mechanically imports a v1 Epic when persistent resumption is required.
