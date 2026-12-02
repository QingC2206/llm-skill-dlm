# Ledger Schema & Deterministic Invariants

## Directory Layout

```text
<tasks>/E012_slug/
  ledger.json         # Sole source of truth (schema dlm.ledger/1); mutated via dlm CLI (includes prose & events[])
  README.md           # Generated single-page panoramic Chinese view for humans (sha256 header; LLMs do not parse)
  tasks/S001.md       # Generated per-subtask standalone Chinese view for humans (sha256 header; LLMs do not parse)
  references/         # Epic-scoped companion specs, interface contracts, hidden-trap analyses, per-item matrices, & lease queues
  evidence/           # Portable structured validation receipts, inventory reference tables, & summaries
<tasks>/_handoffs/X001_slug/
  handoff.json        # Isolated review handoff source of truth (schema dlm.handoff/1)
  README.md           # Generated Chinese human view for the handoff package (sha256 header)
  report.md           # Sanitized durable review specification (zero machine-local URIs)
  inventory.json      # Optional review inventory snapshot (total/pass/fail/gap/na/blocked/pending)
<tasks>/backlog.md    # v2 Epic index block maintained by dlm render
<cache_dir>/dlm/baselines/E012_S001.json  # Transient git dirty-tree baseline (cleared automatically on task close)
<cache_dir>/dlm/locks/*.lock              # Cross-process re-entrant mutex locks for concurrent ledger/handoff writes
```

Epic-specific companion specifications, deep architectural syntheses, framework trap checklists, and per-item contract matrices belong exclusively inside `<tasks>/Exxx_slug/references/` (never scattered into top-level `docs/Exxx_*.md` or left in machine-local/ephemeral session scratch directories). Cross-Epic project/domain docs live in `<knowledge_dir>/` or shared repository architecture docs.

(Adopted historical v1 Epics additionally preserve their original `epic.md` and `subtasks/S*.md` files read-only.)

## Entities in `ledger.json`

| Prefix | Entity | Key Fields |
|---|---|---|
| — | `epic` | `id` `title` `outcome` `status: active\|paused\|done` `created` `closed_at` `closed_git_heads` `background` `design` `scope` `route_card{Q1..Q7}` `relations[{kind: verifies\|artifact, target}]` `extra_gates[]` |
| — | `boundary` | `write` `generated` `read_only` `forbidden` (globs; most specific rule wins; on ties `forbidden > read_only > generated > write`) |
| — | `events` | `[{ts, cmd, detail}]` append-only audit log rendered as a collapsible section at the bottom of `README.md` |
| `P` | Principle | `text` `decision` |
| `D` | Decision | `source: user\|executor` `kind` `quote` `summary` `session` `supersedes[]` `affects[]` `basis[]` |
| `O` | Obligation | `text` `owner: S#\|epic` `coverage: single\|full\|sample` `population` `origin` `derives` `sample_decision` `preservers[]` `status: open\|transferred\|waived\|superseded` `transfer` `resolution` `reopens[]` |
| `N` | Population | `name` `reference` `target` `sources[]` `items[{id: N#.#, key, side, status, evidence[], reason, decision, manual}]` `sample` |
| `A` | Artifact | `text` `producer` `state: planned\|contract\|implemented\|verified` `locator` `version` |
| `H` | Hypothesis | `claim` `status: unverified\|confirmed\|refuted` `evidence[]` |
| `L` | Limit | `what` `kind: product\|budget\|resource-fact` `basis` `on_exceed` `dir_budget_bytes` (product only) |
| `V` | Evidence | `obligations[]` `items[]` `handoffs[]` `scope` `locator` `method` `answers` `gate` `duration` `task` `git_heads{}` `status: valid\|invalidated\|overclaimed\|unverifiable` |
| `J` | Justification | `task` `layer` `fields{}` `decision` |
| `S` | Subtask | `title` `file` `status: draft\|active\|blocked\|done\|dropped` `handoff_tail` `kind` `priority` `depth` `depth_reason` `owner_role` `forbidden_sink` `coupling_decision` `design` `entrypoints[]` `notes` `needs[{artifact, state}]` `boundary` `sources[{path, heading, intent}]` `started_git_heads{}` `checkpoint` `checkpoints[]` `review{lines, attributed_paths, uncommitted_paths, uncommitted_reason, git_heads}` `reviews[]` |

Obligation states `verified`, `implemented`, and `stale` are derived dynamically from `evidence` (`V`) and `populations` (`N`) rather than stored as static strings. Only `verified`, `waived`, and `superseded` count as terminal obligation states (`implemented` from `partial`/`sample`/`proxy` evidence is non-terminal).

## Deterministic Invariants

| Code | Invariant |
|---|---|
| `E1` | Epic has a non-blank `title`, observable `outcome`, and at least one `owner=epic` acceptance obligation |
| `E2` | Epic relations use only `verifies` (target Epic exists) or `artifact` (resolves to an existing named artifact `Exxx/Ay`) |
| `E3` | Deliverable subtasks own at least one obligation; `investigation` subtasks state non-blank `question` and `stop` |
| `I1` | Every ID reference resolves (including cross-Epic `Exxx/Ay`); required source files and Markdown headings exist (a source inside a submodule that is not checked out on this device is `AVAIL`, not `I1`) |
| `I2` | Every obligation's `owner` is either `epic` or a subtask in the same Epic |
| `I3` | Obligations owned by a `done` subtask must be terminal, `transferred`, or `stale`; transfer targets must exist, be unfinished, and state an entry condition; `dropped` subtasks cannot retain active obligations |
| `I4` | `coverage=full` obligations bind to an existing population `N#`; `pass` items have evidence; obligation status is derived from item states; marking a reference-side item `na` in a full population requires a user decision |
| `I5` | A `done` Epic has all subtasks `done`/`dropped`, all obligations terminal, and no referenced `unverified` hypothesis |
| `I6` | Task prerequisites (`needs`) cannot reference hypotheses (`H#`), form dependency cycles, or invert monotonic topological order on unstarted/active tasks; `scope` / `gate` / `limit` decisions cannot rely on unverified hypotheses |
| `I8` | Principles, waivers, supersessions, extra Epic gates, product limits, task drops, sampling, and ≥ 2 substantive reopens (`regression`/`omission`) on the same obligation all reference a user decision (`source=user`) with a verbatim `quote` |
| `I9` | Subtask write/generated globs are subsets of Epic write/generated globs, are not overridden by more specific Epic `read_only` / `forbidden` rules, do not violate `layer_coupling_rules` without a user `coupling_decision`, and maintain at most one concurrent `active` subtask in a shared worktree; public-layer tasks require `dlm justify` before `task start` and on `close` |
| `I10` | `product` limits cite a user decision; `budget` limits cannot set `on_exceed=reject`; `resource-fact` limits state a factual basis |
| `I12` | Every obligation has provenance (`origin D#` or `derives O#`); evidence gate names exist in host policy or Epic `extra_gates` |
| `I13` | Generated human views (`README.md`, `tasks/Sxxx.md`) are not hand-edited; files marked `dlm: historical` cannot be cited as required sources; Epic-specific companion documents (`Exxx_*.md` / `Exxx_*.tsv`) cannot be placed outside `<tasks>/Exxx_slug/` (such as top-level `docs/`); active Epic/Subtask prose and sources cannot reference machine-local user/temp/session-brain paths; active Epic/Subtask prose and `<tasks>/Exxx_slug/references/*.md` cannot contain out-of-scope repository clone/pull/sync or cross-device checkout instructions |
| `I15` | When host policy `close.require_committed` is true, `close` refuses while attributed changes are still uncommitted unless an explicit `--allow-uncommitted` reason is recorded |
| `I16` | When host policy `cold_start.required` is true, non-`done`, non-`adopted` Epics must state substantive `background`, `design`, `scope`, and an explicit boundary (`write`/`generated`/`read_only`); unfinished non-`adopted` `deliver` subtasks across all depths must state `write`/`generated` globs, at least one `entrypoint`, substantive `design`, non-stub `notes` (if set), and an `<Epic>/references/*.md#Heading` source (or detailed contract prose) on ≥ 10-item `coverage=full` populations; `investigation` subtasks must state at least one `entrypoint` or `source` |
| `I14` | Any `UNKNOWN` at a gate (unresolvable reference, missing evidence file on disk, unavailable git scope without `--changed`) is treated as a blocking failure; evidence inside a submodule that is not checked out on this device is `AVAIL`, not missing |
| `H1` | `epic close` is refused when `<tasks>/_handoffs/` contains unresolved blocking items targeted at, accepted into, originated from, verified by, or colliding with persisted `attributed_paths` of that Epic |
| `H2` | Closing a subtask that accepted `_handoffs/` items requires a valid `scope=full` evidence entry listing `X###/F#` in `handoffs[]` plus a completion review judgment line; only then does the handoff item derive `verified` |

Additional checks on `dlm close`: obligations transferred to the closing subtask have been accepted (`dlm accept`); evidence files proving owned obligations exist on disk; latest `checkpoint` is `aligned`; attributed scope has no boundary conflicts (unrelated git worktree changes outside the task's write/generated scope remain `unattributed`); triggered host/Epic gates have valid evidence; touched public layers have `dlm justify` records; and every principle and owned obligation has a non-blank review judgment.

## Device-Unavailable Paths (`AVAIL`)

An aggregate checkout may leave registered submodules deinitialized on some devices (optional workspace profiles). A path is *unavailable on this device* when it lies inside a submodule registered in a containing repository's `.gitmodules` whose directory has no `.git` (nested registrations are followed only through checked-out submodules). This is a different fact from *missing*, and no check may ask the user to fetch that repository:

- Required sources and recorded evidence in such submodules produce a non-blocking `AVAIL` warning in `check`, `plan-check`, and `close`; the brief marks the source as unreadable here. A path outside every absent submodule (including a missing file inside a checked-out submodule) still fails `I1` / `I14`.
- `dlm evidence` refuses a locator that is unavailable on this device: register it on the device that produced it, or cite it with `note:`.
- `inv source --kind glob|grep` refuses a source that lies entirely inside an absent submodule (an enumeration here would be a false empty set); a broader source records the absent submodules it skipped as `unavailable` on the source entry, and `check` keeps an `AVAIL` warning so coverage of them is never implied.

## Advisory Signals (`SIGNAL` / `WARN`)

Subtask count over limit, disconnected task graph components, excessive dependency chain depth, phase/group markers, single-subtask Epic, excessive external Epic dependencies, cross-Epic dependency web (majority of Epics depending on ≥ 2 other Epics), single subtask spanning too many top-level module roots, single subtask owning too many obligations, duplicated prose paragraphs across files, accumulated dated log lines in task bodies, overly long task body, boilerplate `notes` that merely repeat `entrypoints` without anti-drift guardrails, high-risk (`Max`/`Ultra`) subtasks lacking both `design` and `sources`, multi-item (`≥ 10`) `coverage=full` subtasks lacking an Epic-local `references/*.md` per-item specification or detailed design, ≥ 3 full-scope validations on the same obligation, obligations derived from > 2 distinct decisions, executor decision used as obligation origin, and coverage trigger words used on a `single`-coverage obligation without a population.
