# Route Health: Detect a Wrong Route From Trends

Gates check whether one change follows the rules. Route health checks whether the project as a whole is drifting: it scans the full tree (not a diff), compares the result with the previous run, and reports trends. It never blocks a subtask and never adds gates by itself.

## When to Run

- Before closing an Epic, and before asking the user to start a final full validation.
- Right after a failure mode is added or tightened (the stock census step in [failure-modes.md](../../dlm-knowledge/references/failure-modes.md)).
- Whenever the user asks.

No fixed calendar schedule: reports nobody reads are process overhead.

## What It Measures

**Generic indicators** (derived from DLM records; no host code needed):

| Indicator | Computation | Default threshold |
|---|---|---|
| Correction density | User decisions that correct or reject a result, counted per obligation | ≥ 2 on one obligation |
| Pending age | Days since a subtask's latest `pending` checkpoint | > 7 days |
| Process-to-product ratio | Size of the Epic's task directory relative to source lines changed by its attributed commits | > 2× growth within one Epic |
| Reopen pressure | Substantive reopens per obligation (already bounded by the oscillation breaker) | ≥ 1, reported as context |

The CLI does not compute these yet. Until it does, derive them from `dlm status --json` and `dlm brief <E> <S> --json`, or let a host script read the ledgers read-only.

**Host indicators**: each host declares its own commands that print a number or a list. Typical categories are cross-layer duplicate capabilities, cross-repository verbatim duplication, downstream-to-upstream size ratio, deletion-to-addition ratio, tracked generated artifacts, largest single commit, and contract-gap staleness. The pack ships no host thresholds.

## Comparing With the Previous Run

- Use the most recent report as the baseline automatically; a run that cannot find one says so and starts a new baseline. Comparisons that silently fall back to "first run" every time make trend indicators meaningless.
- Record a definition signature (revision plus the parameters that affect the computation) for every indicator. When an indicator's signature differs from the baseline's, do not compare it this run: report it as redefined and let this run become its new baseline.
- Growth that the user has explicitly accepted, such as an archived evidence budget, is recorded as a product limit (`dlm limit --kind product --basis D# --dir-budget-mib N`); the process-to-product indicator then checks the budget instead of the growth ratio.

## What to Do With a Crossed Threshold

1. Name the indicator, its previous and current values, and the paths or obligations behind it.
2. Re-read the route card questions it maps to ([route-card.md](../../dlm-task/references/route-card.md)): correction density → Q1/Q7; duplication → Q4; deletion ratio → Q2/Q3; generated artifacts and process ratio → Q5.
3. Decide with the user: the route stands (record why), the route changes (replan and redo Q6), or a finding is handed off (`dlm handoff`).

Do not respond to a crossed threshold by adding new gates, waves, flags, or report fields.

## Output

A short report: run date, baseline commit(s), and each indicator with previous value, current value, threshold, and the items behind it. Keep the latest report under the Epic's directory when it supports a closure judgment; keep raw scan output in `cache_dir`.

## Reserved Host Policy Field

A future CLI version may read host indicators from `dlm.policy.json`; the field is reserved and not read today:

```json
{
  "route_health": [
    {
      "name": "cross-layer-duplicate-capability",
      "command": "<host command printing a number or a JSON list>",
      "threshold": {"op": ">", "value": 0, "compare": "new_since_last"},
      "maps_to": ["Q4"]
    }
  ]
}
```
