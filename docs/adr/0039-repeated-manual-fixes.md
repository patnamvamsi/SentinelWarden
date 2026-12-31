# 0039. Repeated manual fixes: what people keep doing by hand

- **Status:** accepted (2026-12-31; the maintainer asked for the recommended choices to be taken without a separate review)
- **Date:** 2026-12-31
- **Backlog:** BL-063
- **Release:** 1.4, after the capacity forecasts of 1.3 (ADR-0038)
- **Spec sections changed:** ARCHITECTURE §20, tech-spec 02 (page, API, CLI). No table, migration, config or job.
- **Builds on:** ADR-0027 (recorded recovery steps, and runbooks distilled from them), ADR-0035 (facts from the record, never guessed)

## Context

SRE work includes reducing repetitive manual work ("toil"). The product already records what a person did to recover each incident, and distils a runbook once three real incidents with the same confirmed cause had the same recovery. Nobody can see, though, which fixes are repeated, how often, or why one of them has no runbook yet. A missing outcome or an unconfirmed cause stops the process silently.

## Decision

### 1. What counts

- The report covers **real incidents** resolved in a period (90 days by default). Drills and false alarms are left out and counted beside it.
- A fix is the ordered recovery steps recorded with the outcome. Incidents with the same steps in the same order are one fix, **whatever the cause**: it was the same work each time.
- It counts as done **by hand** unless verified runbook steps carried out every one of them. A runbook step that failed doesn't count as done by the runbook.
- A fix is listed once it was done by hand at least twice, the most frequent first.
- An incident without a recorded fix is counted as "no fix recorded". It is never guessed.

### 2. What it says about each fix

- How often it was done by hand and by a runbook, with links to the incidents.
- How long those incidents were open, in total and typically (the median). The page says that this isn't the time someone worked on them, which nobody records.
- What is left before a runbook can propose it:

| State | Meaning |
|---|---|
| live | a deployed runbook proposes it |
| ready | a draft passed its holdout check, and an administrator can deploy it |
| checking | a draft exists, with why it can't be deployed yet |
| counting | how many of the 3 incidents needed have the same confirmed cause |
| no cause | no alert incident with this fix has a cause a person confirmed, so nothing can be drafted |

The runbook state uses all incidents, as the miner does, not only those in the period. Ticket incidents don't count toward a runbook (ADR-0027).

### 3. Where

`/ui/repeated-fixes` and `GET /api/v1/stats/repeated-fixes` for any signed-in viewer, and `sentinelwarden repeated-fixes`.

### 4. What doesn't change

It only reads. There is no new action, model call, alert or table. ADR-0027's rules for drafting and deploying a runbook stay as they are.

One fault found while building this is fixed with it: a draft distilled from three incidents never picked up the fourth as its test, so it kept saying "no holdout case yet" until a fifth. The miner now updates the check of a draft nobody has deployed.

### Left out

- **Re-running failed jobs.** `job_rerun` exists as a name only (CAPABILITIES §4). It would be a new action on a live system, needs one with jobs to re-run, and gets its own ADR.
- Work done outside incidents, and an estimate of the hours it cost. Neither is recorded anywhere.
- Fixes other than the recovery kinds people can record: restarting, stopping and starting a service.

## Work package

| WP | What | Acceptance tests (minimum) |
|---|---|---|
| WP-431 | The report, its page, API and command | `test_repeated_fix_is_same_steps_any_cause`, `test_repeated_fix_ignores_drills_and_false_alarms`, `test_repeated_fix_done_by_runbook_is_not_manual`, `test_repeated_fix_says_what_a_runbook_needs`, `test_repeated_fix_tenant_scoped` |

**Exit for 1.4:** in CI, a fix recorded in several incidents is listed with the right count and the right next step, from its first repeat to a deployed runbook.

## Consequences

- **Better:** the fix most worth automating is visible, with the one thing that holds it back.
- **Worse:** the report is only as complete as the outcomes people record. The count of incidents without a recorded fix shows how much is missing.
