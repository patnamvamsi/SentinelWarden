# 0037. Reliability targets and error budgets, measured from the system's own metrics

- **Status:** accepted (2026-12-31, by the maintainer merging PR 266, with the three choices at the end as recommended)
- **Date:** 2026-12-31
- **Backlog:** BL-061
- **Release:** 1.2, after the post-incident reviews of 1.1 (ADR-0035)
- **Spec sections changed:** on acceptance, ARCHITECTURE §20. With the code: ARCHITECTURE §15 (two tables), tech-spec 02 (pages, CLI, config, jobs) and 03 (tables).
- **Builds on:** ADR-0022 §3 (measured, never guessed), ADR-0023 §2 and §4 (a person enables a detector; the instance evaluates it), ADR-0024 (alerts-only systems)

## Context

The product finds and explains incidents. It can't say whether a service is reliable enough, or how much failure it can still afford this month. That needs three things:

- **SLO (service level objective):** a target, such as "good 99.5% of the time over 28 days".
- **Error budget:** what the target allows to go wrong. 99.5% over 28 days allows 3 h 22 min of bad time.
- **Burn rate:** how fast the budget is being used. At rate 1 it lasts exactly 28 days.

Three facts shape the design:

- **Prometheus forgets.** The bundled stack keeps 7 days, or 30 with the exporters. A 28-day budget can't be a live query.
- **Many systems expose no request metrics.** Uptime and freshness are often all there is.
- **Missing data isn't good or bad.** On one host, an outage of the host also stops the monitoring. `domain/signal_detectors.py` already treats a step with no sample as unknown.

## Decision

### 1. What is measured

An SLO belongs to one service and has one measure:

| Measure | A minute (or request) is good when | Source |
|---|---|---|
| Availability | the HTTP probe succeeded | blackbox-exporter, for targets that carry a `service` label |
| Running | the container was seen in the last two minutes | cAdvisor |
| Freshness | the last progress is no older than the limit | Kafka offsets, or log lines in Loki |
| Requests | the request succeeded, or finished within the limit | two counters: good, and all |

- **"Running" is never called availability.** A container can run and serve nothing. It is proposed only where there is no probe, and the page says what it can't see.
- Freshness limits come from the measured quiet runs the silence detectors use. A signal that is normally quiet for hours gets no freshness target, with the reason listed.
- A freshness target belongs to a topic's producer, so a topic is measured only where the reviewed graph names exactly one. Its minute is bad only when the whole limit was measured and silent.
- **Log lines are never proposed**, because counting every line each day loads Loki. A person adds them (`sentinelwarden slo add <service> logs`), and the log silence detector alerts on them instead of a burn alert.
- The request queries are two counters with their labels; the product adds the arithmetic. It proposes them only for counter names it knows (`http_requests_total` and the two `..._duration_seconds_count` ones), where good is any answer but a 5xx. A person can name their own, also for latency (`slo add`). Anything but one counter and its labels is refused.
- At least 1,000 requests (prov.) are needed before a request target is proposed.
- Time measures use one-minute steps, so a target above 99.95% (20 minutes in 28 days) is refused: it can't be measured honestly.

### 2. A person sets the target

- Once a day the instance measures what each service achieved, and proposes a target from a fixed ladder: 99.9, 99.5, 99, 98, 95, 90. It takes the highest one the measured history met. With less than 5 days measured it proposes none (7 would never be reached on the bundled Prometheus, which keeps exactly 7).
- The proposal shows how long the history was and what it contained, because a quiet week flatters a service and an outage punishes it.
- Nothing counts until an admin sets the target and enables it, on the page or with `sentinelwarden slo`. Each decision is an `onboarding` event, as for a detector.
- Changing the **target** recalculates the budget from the stored totals. Changing the **measure** (the query or the limit) starts a new SLO, because the old totals answer a different question. A freshness limit is therefore fixed once its target was enabled.

### 3. The budget

- The window is a rolling 28 days, which always holds four of each weekday.
- A job stores hourly totals (good, bad and unknown) in the product, once each hour is over, with the minutes that were bad. It catches up after downtime for as long as Prometheus still has the data. When an SLO is enabled it reads back as far as Prometheus goes.
- For time measures the budget is (100% − target) × 28 days. For requests it is (100% − target) × the requests seen.
- **Unknown time is never counted as good.** The page gives the budget left as measured and, beside it, what would be left if all the unknown time had been bad. Until 28 days have been measured it says how many days the figure covers.
- A stopped container leaves no sample, so a missing one is bad while cAdvisor still reports other containers, and unknown when it reports none. A failed probe is an explicit 0, so a missing probe sample is always unknown.
- Time before a service first appeared doesn't count.
- Every figure is calculated. No model is involved.

### 4. What a person sees

- `/ui/slos` lists each SLO: target, what was achieved, budget left, days covered and the current burn rate.
- An SLO's page lists the bad periods with the cases open on that service at the time, and the minutes that match no case. Those are failures nobody was told about.
- A case overlapping a bad period is shown as "open at the time", never as the cause of it.

### 5. Burn alerts

Each enabled SLO gets up to three alerts, from the multiwindow method in Google's SRE Workbook ([Alerting on SLOs](https://sre.google/workbook/alerting-on-slos/)). The two fast rates are recalculated for 28 days instead of 30:

| Alert | Long window | Short window | Burn rate | Budget used by then | Severity |
|---|---|---|---|---|---|
| Fast | 1 h | 5 min | 13.4 | 2% | P2 |
| Medium | 6 h | 30 min | 5.6 | 5% | P2 |
| Slow | 3 days | 6 h | 1 | 10.7% | P3 |

- Both windows must be over the rate, so an alert ends soon after the burning does.
- They are detectors like today's: evaluated by the instance, or exported as rule files for the team's own Alertmanager. They enter through the same inbox and open cases the same way.
- **One outage shouldn't open two cases.** While the service has an unresolved P1 or P2 case, the instance holds its burn alerts back and the page says which case it is waiting for. Once that case resolves, the alert fires only if the service has been bad again since, because the outage it covered is still inside the alert's windows. Burn alerts also wait until they have held for 5 minutes, so a detector of the same failure opens its case first. Exported alerts can't be held back, so there one outage can open two cases.
- An alert is left out when it could never fire. At a 90% target even a total outage burns at rate 10, so the fast alert can't trigger, and the page says so.
- A window needs data for at least half its length. Request alerts also need at least 100 requests (prov.) in the long window, so one failure on a quiet service doesn't alert.

### 6. What doesn't change

- INV-01 to INV-06, the gate, the action kinds and the outbox trigger. Prometheus and Loki are only read.
- The agent still pages nobody.
- **A spent budget blocks nothing.** The product reports it and people decide.

### Left out of this version

- Expected hours ("only while the market is open"). A service that should be quiet at weekends can use "running" or an availability probe until then.
- Targets across several services, calendar-month windows, and importing OpenSLO files.
- Planned maintenance. It counts as bad time in this version.

## Data

- `slos`: tenant, service, measure, target, state (proposed, enabled, off), what was last measured, who decided and when. WP-413 added the limit and the two counters.
- `slo_hours`: tenant, SLO, hour, good, unknown, and the bad minutes or the number of failed requests. Unique on tenant, SLO and hour. 672 rows per SLO for a window.
- Config `slos: {enabled, burn_alerts}` (`internal`, `exported` or `off`) and `retention.slo_days` (default 395, at least 35).
- Jobs `slos.collect` (hourly totals, and the daily measurement) and the existing `detectors.evaluate` for burn alerts.

## Work packages

| WP | What | Acceptance tests (minimum) |
|---|---|---|
| WP-411 | Availability and running: measure, propose, enable, hourly totals, budget, pages, CLI | `test_slo_nothing_counts_until_enabled`, `test_slo_target_never_above_measured`, `test_slo_short_history_proposes_none`, `test_slo_unknown_time_is_not_good`, `test_slo_source_down_is_unknown`, `test_slo_missing_component_is_bad`, `test_slo_budget_outlives_prometheus`, `test_slo_collect_catches_up_once`, `test_slo_target_change_keeps_history`, `test_slo_tenant_scoped` |
| WP-412 | Burn alerts, held back behind an open case | `test_burn_needs_both_windows`, `test_burn_alert_held_while_case_open`, `test_burn_fires_after_case_if_still_burning`, `test_burn_impossible_alert_left_out`, `test_burn_sparse_window_is_silent` |
| WP-413 | Freshness and requests | `test_freshness_limit_from_measured_quiet`, `test_request_budget_counts_requests`, `test_request_counter_reset_is_not_failure`, `test_low_traffic_does_not_alert` |

**Exit for 1.2:** one service on the proving ground has a target the maintainer enabled, and an induced outage of known length reduces its budget by that length, within 2 minutes. A synthetic system shows the same in CI.

## Consequences

- **Better:** "is it reliable enough?" gets a number with its evidence, and slow failures that never trip a detector open a case.
- **Worse:**
  - if one machine runs both the system and its monitoring, an outage of that machine shows as unknown time, not bad time. A probe from outside is the only cure;
  - "running" flatters a service that is up but broken;
  - a budget starts mostly empty of history, and needs 28 days to mean what it says.
- **To watch:** the share of unknown time, bad minutes that match no case, and how many burn alerts were held back or closed as noise. The provisional numbers are set again from those.

## Choices the maintainer accepted

1. **Start with uptime** (§1, WP-411), and add freshness and requests last. Recommended, because every container system has it. The cost is that the first version says little about how well a service works.
2. **Hold a burn alert back while a P1 or P2 case is open** on that service (§5). Recommended, to avoid two cases for one outage. The cost is that an unrelated open case can delay a burn alert.
3. **Report only** (§6). Recommended: a spent budget changes nothing by itself.
