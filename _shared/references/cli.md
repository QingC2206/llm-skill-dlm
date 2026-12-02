# `dlm` CLI Reference

Single entrypoint: run `python scripts/dlm.py <command>` from any DLM skill directory (all forward to `_shared/scripts/dlm.py`). Pass the global flag `--dry-run` before the subcommand to validate and preview without writing to disk.

Exit codes: `0` pass; `1` deterministic invariant failure or `UNKNOWN` at a gate; `2` invalid arguments or target.

Every mutating command runs the shared invariant suite first (see [ledger.md](ledger.md)); any mutation that introduces a new blocking violation is refused. Successful writes automatically regenerate the human-only Markdown views (`README.md`, `tasks/Sxxx.md`, and `backlog.md`) from `ledger.json` using the host locale (`zh-CN` by default).

## Epic Commands

| Command | Purpose |
|---|---|
| `epic create <title> --outcome T --acceptance T... --principle T... --confirmation "<verbatim user quote>" [--id Exxx] [--session S] [--write G...] [--generated G...] [--read-only G...] [--forbidden G...] [--relation verifies:Exxx\|artifact:Exxx/Ay] [--background T] [--design T] [--scope T] [--route Qn=T...]` | Create an Epic; concrete principles, verbatim user confirmation quote, observable outcome, and Epic-level acceptance are all mandatory; `--route Q1..Q7=answer` records the route card confirmed together with the principles (all seven are mandatory when host policy `route_card.required` is true); substantive `--background`, `--design`, `--scope`, and boundary globs are mandatory when host policy `cold_start.required` is true (`I16`); `--id` picks an unused number with the existing width (for example to skip ids taken on other branches), otherwise the next number after the highest existing Epic |
| `epic route <E> --route Qn=T... [--decision D#] [--note T]` | Fill in or update route card answers (redo Q6 when replanning); `--decision` links a user decision when the change affects goals, trade-offs, or acceptance |
| `epic edit <E> [--title T] [--outcome T --decision D#] [--background T] [--design T] [--scope T] [--domain D...]` | Update Epic prose fields or title in `ledger.json` (changing `outcome` requires a user decision) |
| `epic relate <E> --verifies Exxx \| --artifact Exxx/Ay [--note T]` | Register an Epic relation (`verifies` or named `artifact`) |
| `epic boundary <E> [--add-write G] [--add-generated G] [--add-read-only G] [--add-forbidden G] [--remove G] [--decision D#]` | Update Epic write boundary; expanding write/generated scope or removing restrictions requires a user decision |
| `epic gate <E> --name N [--command C] --decision D#` | Add an Epic-level validation gate (requires user decision) |
| `epic status <E> --set active\|paused [--note T]` | Pause or resume an Epic |
| `epic close <E>` | Close an Epic once all subtasks are `done`/`dropped`, all obligations are terminal, no referenced hypothesis remains `unverified`, and no unresolved blocking `_handoffs/` items target or match `<E>` (`H1`) |

## Subtask Commands

| Command | Purpose |
|---|---|
| `task create <E> <title> --depth Ultra\|Max\|High\|Medium\|Lite --depth-reason T [--oblige T...] [--owns O#...] [--coverage single\|full\|sample] [--population N#] [--origin D# \| --derives O#] [--needs A#[:state]...] [--produces A#...] [--before S#...] [--after S#...] [--write G...] [--generated G...] [--source path[#heading]::intent...] [--kind deliver\|investigation --question T --stop T] [--priority P#] [--design T] [--entrypoint P...] [--notes T] [--owner-role T] [--forbidden-sink T] [--coupling-decision D#]` | Create a subtask in `ledger.json`, automatically forward-shift reorder unstarted subtasks into topological execution order, and render `tasks/Sxxx.md` (`--source references/spec.md#Heading::intent` automatically resolves Epic-local `references/` and `evidence/` paths) |
| `task edit <E> <S> [--title T] [--priority P#] [--depth D] [--depth-reason T] [--design T] [--notes T] [--owner-role T] [--forbidden-sink T] [--coupling-decision D#] [--produces A#...] [--before S#...] [--add-after S#...] [--add-entrypoint P...] [--remove-entrypoint P...] [...]` | Edit subtask fields, dependencies, ownership contract, or write boundary in `ledger.json` (auto-reorders unstarted subtasks by default) |
| `task topo-sort <E>` | Explicitly run demand-driven forward-shift topological reordering across all unstarted subtasks while keeping started/completed IDs locked (unstarted `handoff_tail` / `J#`-bound tasks keep their IDs but move after their prerequisites; drafts interleaved between parallel active tasks are renumbered into free IDs) |
| `task start <E> <S> [--json] [--allow-out-of-order R] [--allow-parallel R]` | Verify public-layer pre-admission, single-active worktree lock, monotonic topological readiness order, and prerequisite artifacts; set status to `active`, capture baseline + `started_git_heads`, and print the task brief |
| `task block <E> <S> --on T` | Mark a subtask `blocked` on a specific missing prerequisite or external blocker |
| `task drop <E> <S> --decision D# [--reason T]` | Drop an obsolete subtask per a user decision; all owned obligations must first be `superseded`, `waived`, or `transferred` |

## Semantic Object Commands

| Command | Purpose |
|---|---|
| `decide <E> --source user\|executor --kind K [--quote T] [--summary T] [--session S] [--supersedes D#] [--affects ID...] [--basis H#...]` | Record a decision; `user` decisions require `--quote` |
| `principle <E> (--text T \| --edit P# --text T \| --remove P#) --decision D#` | Add, edit, or remove an Epic principle (requires user decision) |
| `oblige <E> <text> --owner S#\|epic (--origin D# \| --derives O#) [--coverage ...] [--population N#] [--sample-decision D#] [--preservers S#...]` | Register an obligation (provenance `--origin` or `--derives` is mandatory) |
| `obligation <E> <O#> [--text T] [--owner S#] [--coverage C] [--population N#] [--derives O#] [--add-preserver S#] [--decision D#]` | Edit an obligation; rewriting text, downgrading `full` coverage, or swapping an already bound `--population` requires a user decision (upgrading to `full` and binding a first population do not) |
| `artifact <E> --text T [--producer S#] [--state S] [--locator L]` / `artifact <E> --set A# [--state S] [--producer S#]` | Register or advance a named artifact (`planned → contract → implemented → verified`); `--set` can also name the producing subtask later |
| `hypo <E> --claim T` / `hypo <E> --set H# --status confirmed\|refuted --evidence L` | Register or resolve a hypothesis |
| `limit <E> <what> --kind product\|budget\|resource-fact --on-exceed chunk\|degrade-with-record\|unmet\|reject [--basis D#\|T] [--dir-budget-mib N]` | Register a product limit, implementation budget, or resource fact; `--dir-budget-mib` (product only, user-decision basis) records an Epic task-directory size budget that route health uses instead of the growth ratio |
| `evidence <E> --scope full\|partial\|sample\|proxy --locator L [--obligations O#...] [--items N#.#...] [--handoffs X###/F#...] [--item-status S] [--gate N] [--task S#] [--answers T] [--method T] [--duration T]` | Register validation evidence (use `--handoffs` to explicitly verify accepted review handoff items) |
| `transfer <E> <O#> --to S# --entry T` / `accept <E> <O#>` | Transfer an unfulfilled obligation to a named unfinished task / accept a transferred obligation |
| `waive <E> <O#> --decision D#` / `supersede <E> <O#> --decision D# [--text T --owner S#]` | Waive or supersede an obligation (requires user decision) |
| `reopen <E> <O#> --cause regression\|omission\|new-requirement\|superseded\|evidence-lost [--by S#] [--evidence V#] [--items N#.#] [--decision D#] [--text T --owner S#] [--note T]` | Reopen or reclassify an obligation by deterministic cause |
| `justify <E> <S#> --layer G --field name=value... --decision D#` | Record public-layer responsibility justification (required fields defined by host policy) |

## Checkpoints & Views

| Command | Purpose |
|---|---|
| `checkpoint <E> <S> --verdict aligned\|deviated\|pending [--note T] [--changed P...] [--foreign G...]` | End-of-turn check (`--note` is mandatory when `deviated` or `pending`; `aligned` is refused on boundary conflicts); appends to `checkpoints[]` and records obligation deltas and attributed scope |
| `close <E> <S> [--line ID=judgment...] [--review file.json] [--changed P...] [--foreign G...] [--allow-uncommitted T] [--print-checklist]` | Close a subtask once obligations are terminal/transferred, latest checkpoint is `aligned`, scope has no conflicts, triggered gates and public layers are satisfied, and every checklist item (`P#`, owned `O#`, plus `Q` for `investigation` tasks) has a judgment (appends to `reviews[]` with `git_heads` SHA provenance). Attribution covers both uncommitted worktree changes and in-scope changes committed since `started_git_heads`, so committing before close never skips gate, public-layer, or boundary checks. Attributed changes that are still uncommitted are warned (`COMMIT`) and recorded as `uncommitted_paths`; when host policy `close.require_committed` is true they block (`I15`) unless `--allow-uncommitted "<reason>"` is given |
| `brief <E> <S> [--json]` | Output the self-contained task brief from `ledger.json` including verbatim user origin quotes and auto-mounted module `AGENTS.md` / Domain `L0/L2` guardrails (`--json` outputs structured JSON for direct LLM consumption) |
| `next <E> [--json]` | Output the currently active subtask or the next ready subtask in topological wave order, plus waiting subtasks and unmet prerequisites |
| `status [E...] [--json]` | Output Epic and subtask status overview (`--json` outputs structured JSON for direct LLM consumption) |
| `paths [--json]` | Print the resolved host root, `knowledge_dir`, `tasks_dir`, effective `cache_dir` (honoring `DLM_CACHE_DIR` and `dlm.config.local.json`), `policy_path`, and `locale` |
| `scope <E> <S> [--changed P...] [--foreign G...] [--json]` | Compute attributed changes, boundary conflicts, and triggered gates |
| `plan-check <E>` / `plan-check --draft plan.json` | Run structural invariants and Epic granularity signals (`--draft` is read-only) |
| `check [E...]` | Read-only check of all or specified v2 Epics (including SHA-256 hand-edit detection on generated `README.md` and `tasks/Sxxx.md` views) |
| `render [E...] [--all]` | Regenerate human-readable `README.md`, `tasks/Sxxx.md`, and `backlog.md` views from `ledger.json` |

Changed paths are collected from `git status` across the host root and nested git repositories; in-scope files unchanged since the task's `baseline` are excluded. Dirty paths outside `write`/`generated` that already existed before `task start` remain `unattributed`, whereas newly dirtied out-of-scope paths created after `task start` are flagged as boundary conflicts unless exempted via `--foreign <glob>`. `--changed` adds explicit paths (and serves as the sole source when `git` is unavailable; passing `--changed` with no values declares zero changed files).

## Inventory (`dlm inv`)

| Command | Purpose |
|---|---|
| `inv new <name> --reference T [--target T] [--epic E] [--items a,b] [--sample-quote T \| --sample-decision D#]` | Create a standalone or Epic-bound inventory |
| `inv source <name> [--epic E] --side ref\|target --kind glob\|grep\|cmd\|list --spec S [--in G] [--key REGEX]` | Enumerate items mechanically from a source |
| `inv add <name> <key...> [--epic E] --reason T [--side ...]` | Add manual items (flagged `manual=true` for review) |
| `inv diff <name> [--epic E]` | Compute parity diff between `ref` and `target` |
| `inv mark <name> [--epic E] (--ids 1,2 \| --filter REGEX) --status pass\|fail\|gap\|na\|blocked [--evidence L] [--reason T] [--decision D#]` | Update item statuses; marking a reference item `na` in a `coverage=full` population requires a user decision |
| `inv report <name> [--epic E] [--gate] [--limit N]` | Print status counts and unclosed items; `--gate` exits `1` if not closed |
| `inv export-lease <name> [--epic E] [--work-items P] [--runtime P] [--task S###] [--sop-ref P] [--priority-order A,B,C] [--priority-rule TIER=REGEX...] [--remark KEY=TEXT...]` | Export an inventory population (`N#`) into `work_items.md` (with mandatory `备注` column) and `work_item_runtime.json` for `dlm-multi-llm-lease` |
| `inv sync-lease <name> [--epic E] [--work-items P] [--runtime P] [--evidence L] [--require-zero-active] [--gate] [--task S###]` | Sync completed/blocked/reopened states from `work_items.md` back into inventory population `N#` and register `V#` evidence |

## Handoff Commands

| Command | Purpose |
|---|---|
| `handoff create [title] [--id X###] [--slug S] [--kind review\|audit\|qa\|other] [--reviewer-context T] [--report-file P] [--inventory-file P] [--from-json P]` | Create an isolated review handoff package under `<tasks_dir>/_handoffs/X###_slug/` (`handoff.json`, generated `README.md`, sanitized `report.md`, optional `inventory.json`) without touching any `Exxx/ledger.json` or `backlog.md` |
| `handoff add <X###> <title> --severity P0\|P1\|P2 [--code T] [--category ...] [--path G...] [--summary T] [--fix-hint T] [--report-heading H] [--source-epic Exxx] [--target-epic Exxx] [--wait-for W...]` | Append a finding to a handoff package (validating target Epic status and write boundary) |
| `handoff split <X###> <F#> (--part '{...}'... \| --from-json parts.json)` | Split a cross-layer finding into single-layer children `F#.1`, `F#.2` (chained via `wait_for` when needed) |
| `handoff route <X###> <F#,...> (--target Exxx \| --clear-target) [--wait-for W...] [--decision Exxx/D# \| --user-quote T]` | Route findings to an unfinished Epic whose write boundary covers `F.paths`, or clear target (clearing a blocking item's target requires user authorization) |
| `handoff defer <X###> <F#,...> --reason T [--wait-for W...] [--decision Exxx/D# \| --user-quote T]` / `handoff dismiss <X###> <F#,...> --reason T [...]` | Defer or dismiss findings; blocking (`P0`/`P1`) items require `--decision Exxx/D#` or `--user-quote` (`I8`) |
| `handoff accept <X###> <F#,...> --into <E###> (--new-task [--start] \| --task S### [--obligation O#]) [...]` | Absorb handoff items at the tail of target Epic `<E###>` (appending `S_{k+1}` without reopening `S001..S00k`, auto-splitting coupled layers, mounting `report.md#Heading` sources, and shifting exit artifact producers) |
| `handoff list [--epic E] [--status S] [--blocking-only] [--gate] [--json]` | List handoff items with dynamically derived statuses (`open`, `in_progress`, `verified`, `deferred`, `dismissed`) and live `wait_for` readiness |
| `handoff show <X###> [F#] [--json]` / `handoff render [X###...] [--all]` / `handoff check [X###...]` | Inspect, regenerate `README.md` views, or check structural invariants of `_handoffs/` packages |

## Knowledge Base & Legacy

| Command | Purpose |
|---|---|
| `kb check [paths...] [--json]` | Validate knowledge base structure (does not check task records) |
| `kb route (<domain_dir>... \| --all) [--preview]` | Compile `L1` route tables from `L2` and `Reference` YAML front-matter |
| `kb scaffold init-project <title> \| init-domain <domain_key> [--domain-title T] [--root-path P] \| create-l2 <domain_key> <module_key> [--module-title T] [--match-glob G...] [--status S] \| create-reference <domain_key> <topic_key> [...] \| create-sop <sop_key> [...] [--dry-run] [--force] [--json]` | Generate Chinese `<knowledge_dir>/` (`docs-llm/` by default, or `doc_llm/`) scaffolds from `dlm-knowledge/templates/` |
| `kb map <target> [--json]` | Report `L2` size, changelog-bloat, layer-leak, and overlap signals |
| `kb stale [domain]` | List `L2` docs whose matched source files changed after `last_updated` |
| `kb sediment [paths...]` | List candidate `L2`/`Reference`/`SOP` docs matching changed paths |
| `legacy check <path> [--strict]` | Read-only validation report for v1 task records (non-blocking by default) |
| `adopt <E> [--outcome T] [--acceptance T...] [--confirmation T] [--resume-quote T]` | Mechanically import a resumed v1 Epic into a v2 `ledger.json` (renames v1 `README.md` to `epic.md`, generates v2 `README.md`, and preserves existing `subtasks/Sxxx.md` files). Completed history requires an explicit user continuation quote via `--resume-quote`; existing completed subtask states are preserved. |
