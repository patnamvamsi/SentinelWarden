# 0038. Capacity forecasts: a warning before something runs out

- **Status:** accepted (2026-12-31, by the maintainer merging PR 269, with the three choices at the end as recommended)
- **Date:** 2026-12-31
- **Backlog:** BL-062
- **Release:** 1.3, after the reliability targets of 1.2 (ADR-0037)
- **Spec sections changed:** on acceptance, ARCHITECTURE §20. With the code: ARCHITECTURE §15 (two tables), tech-spec 02 (page, CLI, config, job) and 03 (tables).
- **Builds on:** ADR-0022 §3 (measured, never guessed), ADR-0023 §2 and §4 (a person enables a detector; the instance evaluates it), ADR-0037 §3 (history kept in the product)

## Context

A full disk or an exhausted connection pool is an outage that announced itself days earlier. The product finds the cause once it has happened, but doesn't warn before.

Three facts shape the design:

- **Many resources go up and down on purpose.** A disk fills until old files are deleted, and memory follows the day. A straight line through the last few hours (`predict_linear`) warns about all of them.
- **Prometheus forgets.** The bundled stack keeps 7 days, or 30 with the exporters, so whether a level is normal has to be remembered by the product.
- **A single date is false precision.** Growth varies, so the answer is a range.

## Decision

### 1. What is measured

Each resource is one number: the share used of a real limit.

| Resource | Used | Limit | Source |
|---|---|---|---|
| Disk | bytes used on a mounted file system | its size | node-exporter |
| Database connections | open connections | `max_connections` | postgres-exporter |
| Container memory | working set | the container's memory limit | cAdvisor |
| Redis memory | memory used | `maxmemory` | redis-exporter |
| Kafka backlog | messages a consumer group hasn't read | messages the topic still holds | kafka-exporter |

- **No limit, no forecast.** A container without a memory limit, or a Redis without `maxmemory`, is listed with that reason.
- Kafka's backlog has no size limit, but it does have an end: when it reaches everything the topic still holds, unread messages are deleted. That is what the share measures.
- Temporary and read-only file systems are left out. A device mounted at several places is one disk.
- An exporter's address changes when its container is made again, so the host is named only when more than one exporter of a kind reports. When a second one joins, the resources are listed again with their host, and a person enables their warnings again. The page and the CLI say when an enabled resource is no longer measured.
- A Kafka topic that has never deleted anything has no end, so it isn't listed.
- A day counts when at least half of it was measured. A resource nobody decided about is forgotten after 7 days without being seen.

### 2. The forecast

Calculated each day, by code. No model is involved.

- The product stores each resource's **highest value per day**, so a daily rhythm doesn't look like growth. It fills in the days Prometheus still has at the start, and keeps the values after Prometheus forgets them.
- Growth per day is the median of the slopes between every pair of the last 7 daily values (the Theil-Sen method). One odd day hardly moves it. The 10th and 90th percentile of the same slopes give the latest and the earliest date.
- **There is a forecast only when all of these hold.** Otherwise the page gives the reason:
  - at least 5 days are measured;
  - even the slow end of the range is growing;
  - today is the highest day of the last 28, so it isn't a cycle seen before;
  - the last 3 days grew at least half as fast as the week, so it hasn't stopped.

### 3. The warnings

| Warning | When | Severity |
|---|---|---|
| Running out | on two days in a row, the middle of the range is within 14 days | P3 |
| Filling now | over 80% used, at least 5 points above anything in the last 7 days, and full within 24 h at the pace of the last 6 h | P2 |

- They are detectors like today's: they enter through the same inbox and open cases the same way, with the measured values, the growth and the date range as evidence.
- **A person enables the warning for each resource**, as for every detector. The forecast itself is shown without that.
- A warning stays the same case until it ends: at the week's pace the date is beyond 21 days, or it no longer grows. While at least 95% is used it doesn't end. A day a little lower doesn't end it either.
- While "filling now" is firing, "running out" waits, so one problem doesn't open two cases.
- The disk belongs to the host, so its case names the host and the mount, not a service.

### 4. What a person sees

- `/ui/capacity` lists every resource, the fullest date first: used now, growth per day, the date range or why there is none, and whether its warning is on.
- `sentinelwarden capacity` lists the same and turns warnings on or off. Each decision is an `onboarding` event.

### 5. What doesn't change

- INV-01 to INV-06, the gate, the action kinds and the outbox trigger. Prometheus is only read.
- The agent pages nobody, and **nothing is scaled, extended or deleted automatically**.

### Left out of this version

- CPU and network: they slow things down rather than run out, and a reliability target sees that.
- Limits and custom resources a person writes, cloud quotas, certificates that expire, and cost.
- Yearly or monthly seasons: 28 days can't show them.

## Evidence

The rules were tried on simulated hourly data, 200 random runs per shape, before writing this. The thresholds come from that, not from a real system.

| Shape, over 60 days | Result |
|---|---|
| Steady, daily cycle, weekly cycle, daily cycle up to 90% | no warnings |
| Grows and is emptied every day or every 30 days; a sudden step | no warnings |
| Grows 30 points and is emptied every 7 days | 60 of 200 warned, before two full cycles were seen; none after |
| The same every 14 days | 14 of 200 warned; 5 of 200 after two cycles |
| Drifts at random | 19 of 200 warned |
| A copy of 24 points within 8 hours | 3 of 200 warned |
| Fills in 30 days | all warned, usually 12 days before (at worst 10) |
| Fills in 14 days | all warned, usually 8 days before (at worst 7) |
| Fills in 7 days | all warned, usually 2 days before (at worst 20 hours) |
| Fills in 2 days | all warned by "filling now", usually 16 hours before (at worst 7) |
| Fills in 12 hours | all warned by "filling now", usually 4 hours before (at worst 3) |

For the three slow fills (7, 14 and 30 days) the date range held the real date in at least 199 of 200 runs. With three times the noise it did in 193 of 197, and 3 of 200 slow fills got no warning.

## Data

- `capacity`: tenant, resource kind, subject (mount, service, or topic and group), warning state (proposed, on, off), the last forecast or why there is none, who decided and when.
- `capacity_days`: tenant, resource, day, highest share used. One row a day for each resource, kept 395 days.
- Config `capacity: {enabled}` and `retention.capacity_days`.
- Job `capacity.collect`, hourly; the daily value is stored once the day has ended.

## Work packages

| WP | What | Acceptance tests (minimum) |
|---|---|---|
| WP-421 | Measure the five resources, store daily values, forecast, page, CLI | `test_capacity_no_limit_no_forecast`, `test_capacity_cycle_is_not_growth`, `test_capacity_short_history_gives_reason`, `test_capacity_range_holds_real_date`, `test_capacity_outlives_prometheus`, `test_capacity_tenant_scoped` |
| WP-422 | The two warnings, enabled by a person | `test_capacity_warning_needs_two_days`, `test_capacity_filling_now`, `test_capacity_steady_never_warns`, `test_capacity_one_case_until_it_ends`, `test_capacity_nothing_warns_until_enabled` |

**Exit for 1.3:** in CI, a simulated filling disk is flagged at least 7 days before it is full, and steady services raise no warning over the same period. On the proving ground, every resource it has is listed with a forecast or a reason.

## Consequences

- **Better:** the slow kind of outage gets a case while there is still time to act.
- **Worse:**
  - a resource that is emptied less often than it has been watched can warn once or twice before its cycle is known;
  - something that fills within about 4 hours is often missed (74 of 200 runs), and caught only an hour before otherwise;
  - without exporters there is nothing to measure.
- **To watch:** warnings closed as noise, resources that ran out without a warning, and how often the real date fell inside the range. The provisional numbers are set again from those.

## Choices the maintainer accepted

1. **What to measure first** (§1). Recommended: all five, because they share one method and differ only in the query. The alternative is disk and database connections only, which is smaller but misses container memory.
2. **When to warn** (§3). Recommended: 14 days before, as P3, and P2 when full within 24 hours. An earlier warning gives more time, but the date is less certain and more cycles are mistaken for growth.
3. **Who turns a warning on** (§3). Recommended: a person, per resource, as for every detector. The alternative is on by default, which protects from the first day but opens cases nobody asked for.
