# Failure Modes: Turn Incidents Into Detectors

A rule that only lives in prose relies on the executor reading it at the right moment, and eventually fails. A failure mode is a rule that also states where it is checked, how it is detected, and when it may be deleted.

## Format

Every entry has exactly six fields:

| Field | Content |
|---|---|
| Leading signal | What is observable before damage is done |
| Detection | A script check when mechanically decidable; otherwise a question a reviewer must answer |
| Trigger point | The decision moment where the check runs (a route card question, a gate, a review step, a route health indicator) |
| Exit | The single correct action when it fires |
| Source | The concrete incident(s) that justify it |
| Retirement | The condition under which the entry is deleted |

Hosts keep two separate families: **ownership** failure modes (something placed in the wrong layer) and **route** failure modes (direction, order, or scope going wrong). Each family lives in exactly one host location; the pack only defines the format and lifecycle.

## Lifecycle

```text
incident or drift found
  → classify: which existing failure mode, or a new one
  → census: run its detection over the full stock (not a diff); fix, hand off, or waive every hit
  → move left: attach the detection to its trigger point
  → escape check: at the next route health run, look for instances the detector missed;
                  a miss means the entry is worded or detected wrongly — rewrite it
  → retire: delete when it stayed silent across consecutive runs and is structurally impossible
```

The census step is mandatory when an entry is added or tightened. A new rule that is only applied to future diffs leaves every existing instance in place.

## Granularity

Word entries at the level of the capability or decision, not the symptom. "Do not keep a second copy of the state" lets a second implementation of the same capability pass; "one capability has one implementation" does not.

Never write a contract or an entry by describing the current code as the standard ("the existing N implementations are canonical"). Current code is evidence; check each existing instance against the rule and record the mismatches as gaps.

## Keeping the Library Small

- Prefer tightening or replacing an existing entry over adding a new one.
- An entry without a concrete source incident is not added.
- Retired entries are removed from the live library; their history stays in version control only.
