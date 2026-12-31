# 0040. Resilience drills: a person causes the failure, the product times it

- **Status:** accepted (2026-12-31; the maintainer asked for the recommended choices to be taken without a separate review)
- **Date:** 2026-12-31
- **Backlog:** BL-064
- **Release:** 1.5, after the repeated-fixes report of 1.4 (ADR-0039)
- **Spec sections changed:** ARCHITECTURE §15 (one table) and §20, tech-spec 02 (page, CLI) and 03 (table, migration).
- **Builds on:** ADR-0024 (outcomes, and drills marked as such), ADR-0027 (drills never teach a runbook)

## Context

Most outcomes on the proving ground are drills: someone stops a container and checks by hand whether the right case opens. That is the only proof that detection works on a real system, but nothing records what was expected, when the failure really began, or that **no** case opened. A missed failure leaves no trace at all.

Tools that inject failures exist. Doing the same here would give the agent the power to break production, which contradicts "every change to a live system needs a person's approval".

## Decision

### 1. A person causes the failure

**The product never causes, stops or repairs one.** Starting a drill starts a clock, and ending it stops the clock. There is no new action kind, credential or outbox row.

- A person picks a catalog service, the label triage should give the failure, and how quickly it should be noticed (15 minutes unless changed, 120 at most).
- They start the clock just before causing it, and end it when everything works again. A drill that was never carried out is cancelled and counts for nothing.
- Starting and ending need the permission to record an outcome for that service.
- Only one drill runs on a service at a time, and none starts while the service has an open case: a new alert could join that case, and the drill would look missed.

### 2. The alerts are treated as real

Nothing is suppressed or handled differently, because the drill tests the real path. Alerts go to people as usual, a deployed runbook still proposes its steps for approval, and the outage uses the service's error budget. The page says so before the start.

### 3. The score

It is read from the case that opened on the service during the drill (the first with the expected label, or else the first).

| Check | Passes when |
|---|---|
| Noticed | a case opened within the limit |
| Label | triage gave exactly the expected label |
| Cause | a person recorded that the RCA's cause was the real one |

- The drill passes when no check failed, and waits while one can't be judged yet. A check nobody can judge is shown as that and doesn't count.
- With no case, the drill failed once the limit has passed, even when it ended earlier: an alert waits before it fires.
- How long the failure lasted is shown, by the person's own start and end. It isn't judged.
- Cases that other services opened meanwhile are listed beside it.
- The score isn't stored, so it follows an outcome recorded or corrected later.
- Catalog services that never had a drill are listed.

### 4. The case

Its outcome form has "a drill" ticked already, because a drill recorded as a real incident would count toward a runbook. If it is recorded as real anyway, the drill says so.

### Left out

- Causing failures, schedules and automatic repair. Each would act on a live system and needs its own decision.
- Drills across several services at once.

## Data

`drills`: tenant, service, expected label, limit, state (running, ended, cancelled), start and end with who. Kept, as cases are. Each start, end and cancellation is an `onboarding` event.

## Work package

| WP | What | Acceptance tests (minimum) |
|---|---|---|
| WP-441 | The clock, the score, the page and the command | `test_drill_passes_when_noticed_named_and_explained`, `test_drill_nobody_noticed_fails`, `test_drill_noticed_late_or_misread_fails`, `test_drill_one_at_a_time_and_never_beside_an_open_case`, `test_drill_changes_nothing_but_its_own_clock`, `test_drill_tenant_scoped` |

**Exit for 1.5:** in CI, a noticed drill passes and an unnoticed one fails. On the proving ground, one drill run by a person is scored correctly.

## Consequences

- **Better:** a failure nobody noticed is now on record, and detection has a measured time from the real start.
- **Worse:** the start is as exact as the person pressing the button.
