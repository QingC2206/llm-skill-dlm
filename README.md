# DLM Skill Pack

Portable knowledge-base and persistent task workflow skills (`dlm-task`, `dlm-review`, `dlm-load`, `dlm-knowledge`, `dlm-multi-llm-lease`, `dlm-dispatch-hub`) backed by a deterministic Python CLI (`_shared/scripts/dlm.py`).

## Contents

| Path | Description |
|---|---|
| [dlm-task](dlm-task/SKILL.md) | Persistent Epic/Subtask lifecycle (`ledger.json`), obligations, checkpoints, closure, and full-set inventory routing (`dlm inv`) |
| [dlm-review](dlm-review/SKILL.md) | Goal-oriented independent review and parity verification |
| [dlm-load](dlm-load/SKILL.md) | Targeted loading of task briefs and domain L0/L1/L2 knowledge |
| [dlm-knowledge](dlm-knowledge/SKILL.md) | Knowledge-base scaffolding, route compilation, write-back (`sediment`), and L2 density/staleness audits |
| [dlm-multi-llm-lease](dlm-multi-llm-lease/SKILL.md) | User-orchestrated top-level-task claim/lease queue across decoupled modules |
| [dlm-dispatch-hub](dlm-dispatch-hub/SKILL.md) | User-invoked (never auto-selected) sticky Global Dispatch & Closeout Hub orchestrating independent top-level conversations (`top_level_session` default, zero silent subagent downgrade) dispatched one by one with a randomized 1–2s stagger (`session pace`) across DLM or generic harness tasks with slot-to-session tracking (`session bind/list/update`), live mid-flight task append (`live_sync`), user-confirmed worker carrier/model/thinking depth, and `default` / `aggressive` (git worktree) wave strategies |
| [_shared](_shared/README.md) | Shared `dlm` CLI, ledger invariants, locales, and [Host Integration Reference](_shared/references/host-integration.md) |
| [scripts/link_workspace.py](scripts/link_workspace.py) | Idempotent workspace linker (Windows junctions / Unix relative symlinks) and optional copy installer |

## Workspace Integration

### 1. Submodule + Link Mode (Recommended)

Mount this repository at `.agents/skills/skill-dlm-pack`, then run from the host workspace root:

```bash
python -X utf8 .agents/skills/skill-dlm-pack/scripts/link_workspace.py --workspace .
```

- Creates `.agents/skills/{dlm-task,dlm-load,dlm-review,dlm-knowledge,dlm-multi-llm-lease,dlm-dispatch-hub,_shared}` and `.claude/skills` (append `--check` for read-only verification).
- Windows uses directory junctions; macOS and Linux use relative symlinks. Existing regular directories or conflicting links are never overwritten.
- Add the generated links and `/dlm.config.local.json` to the host `.gitignore`.
- For Antigravity on Windows (where top-level directory scanning skips NTFS junctions), also declare `.agents/skills/skill-dlm-pack` in the host `.agents/skills.json`:
  ```json
  {
    "entries": [
      {
        "path": ".agents/skills/skill-dlm-pack",
        "include_only": [
          "dlm-task",
          "dlm-load",
          "dlm-review",
          "dlm-knowledge",
          "dlm-multi-llm-lease",
          "dlm-dispatch-hub"
        ]
      }
    ]
  }
  ```

### 2. Copy Mode (Standalone Repositories)

```bash
python -X utf8 path/to/llm-skill-dlm/scripts/link_workspace.py --workspace . --copy
```

### 3. Host Configuration & Per-Machine Cache Relocation

Commit `dlm.config.json` at the host workspace root for shared repository conventions:

```json
{
  "knowledge_dir": "docs_task",
  "tasks_dir": "docs_task/Tasks",
  "cache_dir": "out",
  "locale": "zh-CN",
  "policy": "docs_task/dlm.policy.json"
}
```

Machines that store ephemeral task caches on another drive can add an optional, gitignored `dlm.config.local.json` at the host root:

```json
{
  "cache_dir": "E:/dlm-cache/my-project"
}
```

Query active paths from any directory inside the host workspace:

```bash
python -X utf8 .agents/skills/dlm-task/scripts/dlm.py paths --json
```

## Running Tests

```bash
python -B -X utf8 -m unittest discover -s _shared/scripts -p "test_*.py"
python -B -X utf8 -m unittest discover -s dlm-multi-llm-lease/scripts -p "test_*.py"
python -B -X utf8 -m unittest discover -s dlm-dispatch-hub/scripts -p "test_*.py"
```
