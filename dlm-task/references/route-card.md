# Route Card: Check Direction Before Committing to a Plan

A route card is a one-page answer to seven questions that expose wrong directions before work starts. It is not a new approval stage: present it together with the Epic principles the user already confirms (`dlm epic create --confirmation`), and redo the affected questions whenever the plan changes.

## When to Fill It

| Moment | Questions | How |
|---|---|---|
| Creating an Epic | All seven | Shown with the principles; the user's confirmation quote covers both |
| Replanning: inserting, replacing, splitting, or re-scoping subtasks, or changing the acceptance object | Q6 always; others whose answers changed | Before any affected subtask starts |
| Starting a subtask that crosses layers or touches a host `public_layers` path | Q1, Q2, Q4 | Record in the subtask `--design` |
| User says the result is not what they asked for | Q1 and Q7 | Stop batch work first; see Q7 |

Localized work outside any Epic does not need a route card. Subtasks that stay inside one layer and touch no public layer do not need one either.

## The Seven Questions

1. **Deliverable vs. verification.** State separately: the deliverable level (what artifact must exist), the verification method (which evidence layers are allowed), external actions (what may be launched or written at runtime), and the parallel strategy. A restriction on verification or external actions must never silently lower the deliverable level.
2. **Consumer and default route.** Who consumes the result, and which single route each intent takes by default. If another entry already offers the same capability, say which one wins and when the other retires.
3. **Foundation readiness.** Which upstream foundations this work depends on, and whether each is already stable in isolation. Integrating into the main application before its foundation is stable is a route risk; say why it is acceptable or defer the integration.
4. **Reuse lookup.** Before introducing a new mechanism, type, service, or serializer, query the host's upstream capability index (or public headers and contracts when none exists) and paste the result. "Upstream already has it" means use it; "upstream lacks it or keeps it private" means report the gap upstream rather than building a downstream copy.
5. **Denominator and work units.** Where the item set comes from (it must be derivable from the current contract, not from historical counts), and which unit each kind of work uses (shared implementation, representative scenario, machine batch, live campaign, per-item receipt, stable snapshot).
6. **Supersession.** What this plan replaces, and how the old tasks, contracts, and code exit: removed from the active mainline, dependencies, auto-admission, and hot context; every old acceptance criterion migrated, retired with a reason, or explicitly kept. History may stay; authority may not.
7. **Wrong-route signals.** Which observable signals would mean this route is wrong, and where work stops and which question it returns to when they appear. A second user correction on the same obligation is always such a signal.

An unanswerable question is itself a finding: either run an `investigation` subtask first or ask the user to decide.

## Recording

- Epic: pass the answers to `dlm epic create ... --route Q1=... --route Q7=...` together with the principles; they are stored in `ledger.json` (`epic.route_card`) and rendered in `README.md`. Fill in or update later answers with `dlm epic route <E> --route Qn=...` (always redo Q6 this way when replanning). When host policy sets `route_card.required`, creation is refused until all seven are answered; active Epics with missing answers get a `ROUTE` signal.
- Subtask: put the relevant answers in the subtask `--design`.
- A changed answer that affects goals, trade-offs, or acceptance is a user decision (`dlm decide`).

## Counterexamples

- A verification limit ("do not launch the application yet") was translated into "deliver only definitions"; after several user corrections the work still closed at the wrong level. Q1 and Q7 stop this at the start and at the second correction.
- New subtasks were inserted in front of an old chain without retiring the old ones; the old tasks kept their acceptance authority and squeezed the new ones. Q6 forbids starting until the old authority is cut over.
- A downstream module wrote its own copy of a mechanism the upstream module had published the day before. Q4 makes the lookup explicit before the first line is written.
