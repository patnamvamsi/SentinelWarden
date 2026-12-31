# 0035. Post-incident reviews, drafted from the case record

- **Status:** accepted (2026-12-30, by the maintainer, with the three choices at the end)
- **Date:** 2026-12-30
- **Backlog:** BL-060
- **Release:** 1.1, after v1.0.0 (maintainer, 2026-12-30: reviews first, after v1.0.0)
- **Spec sections changed:** CAPABILITIES C5 and §4.1 (the review and the 24 h follow-up move from v0.2 to 1.1) and ARCHITECTURE §20. With the code: ARCHITECTURE §15 (one event kind), tech-spec 02 (routes, CLI, config) and 03 (three tables).
- **Builds on:** ADR-0024 (outcomes a person records), ADR-0027 (recorded recovery steps), ADR-0028 (what the audit report gathers), ADR-0033 (templates over case facts, never model text)

## Context

CAPABILITIES §4.1 promised, for v0.2, that the duty loop would draft a post-incident review at close and schedule a follow-up 24 hours later. ADR-0022 re-scoped v0.2 and neither was built; no backlog item recorded it.

Most of what a review needs is already stored with the case: the timeline, the RCA with its cited checks, proposals, approvals, sends, runbook steps with their verification, and the outcome with the recovery steps. The audit report (ADR-0028) already reads all of it. Three things are missing:

- **A document for the team.** The audit report is signed evidence for an auditor. It names people and lists every event. A review is read to learn from, and is edited.
- **What only a person knows:** customer impact and lessons.
- **Follow-up actions** with an owner, a date and a state.

Events are deleted after `retention.events_days`, so a review can't be a live view over them.

## Decision

### 1. What gets a review

- Every case that resolves gets a draft, ticket or no ticket, **except false alarms**. A case recorded as a drill gets one marked as a drill.
- `reviews.severities` narrows the automatic drafts (default: all four). `reviews.enabled` turns them off. A person can ask for a draft on any resolved case.
- One review per case. A case in a storm group links to the group's other cases.
- Drafting is a worker job that finds resolved cases without a review. It looks back 7 days, so an upgrade doesn't draft the whole history. It never delays or fails a resolution.

### 2. Facts from the record, and questions for the person

The first version uses **no model**. Each section is a fixed template over stored facts, and each line links to its evidence.

| Section | Source |
|---|---|
| Summary: service, label, severity, duration | the case and its outcome |
| Timeline: alert, triage, cause, proposal, approval, action, verification, resolution | events, proposals, approvals, runbook steps |
| Cause, with its verdict word unchanged | the RCA artifact; "confirmed" only when a person recorded it as right |
| Recovery | runbook steps carried out, and the steps a person recorded |
| What helped, what didn't | computed: time to each stage, checks that couldn't run, steps that failed verification, a label or cause a person corrected |
| Customer impact; lessons | **empty, asked as questions** |

- A missing fact is written as "not recorded", never inferred.
- When the only start time known is the case opening, the review says so. It doesn't present that as when the failure began.
- Reviews are blameless: they say "an approver", not a name. The audit report keeps the names.
- Every string passes the secret and card detectors before it is stored, as in ADR-0028.

A model-written summary is a later part (WP-403). It would cite the numbered facts, pass the same support check RCA claims do, and fall back to the template.

### 3. A person edits and publishes

- States: `draft`, then `published`. Publishing requires an answer to both questions; "none" is an answer.
- The facts are a snapshot taken when drafted, so the review outlives the events behind it. A person adds or corrects in their own text beside each section's facts, and the page shows which is which.
- A published version never changes. An edit makes the next version.
- If the case reopens, its review is marked out of date, and resolving again drafts a new version, with the person's text carried over.
- Analysts, approvers and admins edit; approvers and admins publish. Both are limited to their service scope through a new `EDIT_REVIEW` and `PUBLISH_REVIEW` permission.
- Export is Markdown, from the page and `sentinelwarden review export`.

### 4. Follow-up actions

- Each has a title, an owner (a user of the instance), a due date and a state: `open`, `done` or `dropped`. Dropping one needs a reason.
- People write them. The agent proposes none in this version.
- `/ui/stats` counts open and overdue ones and lists the overdue.
- **They stay inside the product.** No ticket is created and nobody is messaged. Creating a ticket is a new action kind, which needs its own ADR and the gate.

### 5. The check after 24 hours

24 hours after resolution, a job looks for another case with the same fingerprint opened in that time, and shows the answer on the review: "it came back", with the link, or "no repeat seen". This applies to alert cases only: a ticket's fingerprint is its own number, so it never matches another. It can't tell a quiet system from alerting that was down, so it never says "fixed".

### 6. What doesn't change

- INV-01 to INV-06, the gate, the action kinds and the outbox trigger. A review writes only to the product's own database.
- Nothing in a review reaches a customer, triage or RCA. Turning a review into knowledge the agent uses is C15, a separate decision.

## Data

- `incident_reviews`: tenant, case, version, state, facts, a person's text, who published and when. Unique on tenant, case and version. A trigger on both engines refuses changes to a published row.
- `review_actions`: tenant, case, title, owner, due date, state, reason. They belong to the case, because a published version never changes and an action must.
- `review_repeat_checks`: tenant, case, resolution, when it was checked, and the case that came back, if one did. Its own table for the same reason.
- One event kind, `review` (drafted, edited, published, action changed, repeat checked), added the way migration 0022 added `trace`.
- `retention.reviews_days`: optional. Unset keeps reviews.

## Work packages

| WP | What | Acceptance tests (minimum) |
|---|---|---|
| WP-401 | Draft, edit, publish, export | `test_review_drafted_on_resolution`, `test_false_alarm_gets_no_review`, `test_review_line_cites_its_evidence`, `test_review_missing_fact_says_not_recorded`, `test_review_names_no_person`, `test_review_publish_needs_both_answers`, `test_published_review_is_immutable`, `test_review_survives_event_retention`, `test_review_no_secrets`, `test_review_tenant_scoped` |
| WP-402 | Follow-up actions, overdue on stats, the 24 h check | `test_review_action_overdue_on_stats`, `test_dropped_action_needs_reason`, `test_repeat_check_links_the_new_case`, `test_repeat_check_never_says_fixed` |
| WP-403 | *(optional)* Model-written summary | `test_review_summary_sentence_needs_support`, `test_review_summary_falls_back_to_template` |

**Exit for 1.1:** the outage from the v1.0 exit demo gives a review the maintainer would publish after light editing, and System D's scenario produces one in CI.

## Consequences

- **Better:** what an incident taught is written down while it is fresh, from evidence, and its actions don't get lost.
- **Worse:**
  - a draft for every resolved case can pile up unread on a noisy system. `/ui/stats` shows how many drafts were never published, and `reviews.severities` narrows them;
  - without a model, the draft reads as a structured report, not prose;
  - teams that track work in Jira must copy follow-ups by hand until that action kind exists.
- **To watch:** the share of drafts published, and how much of the text people rewrite. If the share is low, narrow the default severities.

## Choices the maintainer accepted

1. No model text in the first version (§2).
2. Drafts for every resolved incident except false alarms, rather than only P1 and P2 (§1).
3. Follow-ups stay in the product, with no Jira or ServiceNow tickets yet (§4).
