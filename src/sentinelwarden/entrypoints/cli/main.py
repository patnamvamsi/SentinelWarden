"""``sentinelwarden`` CLI (typer). v0.0 surface: ``--version`` (WP-000),
``migrate`` (WP-003), ``replay`` (WP-004), ``grants request`` (WP-012),
``serve`` (WP-013), ``stats`` / ``shadow import`` (WP-014), ``worker`` /
``run``, ``doctor`` (WP-015), ``eval run`` (WP-016); ``pack``, ``tool`` and
``scenario`` generators (WP-M09).
"""

from __future__ import annotations

import typer

import sentinelwarden
from sentinelwarden.entrypoints.cli import audit as audit_command
from sentinelwarden.entrypoints.cli import capacity as capacity_command
from sentinelwarden.entrypoints.cli import control as control_command
from sentinelwarden.entrypoints.cli import demo_servicenow as demo_sn_command
from sentinelwarden.entrypoints.cli import doctor as doctor_command
from sentinelwarden.entrypoints.cli import drill as drill_command
from sentinelwarden.entrypoints.cli import eval as eval_command
from sentinelwarden.entrypoints.cli import extend as extend_command
from sentinelwarden.entrypoints.cli import grants as grants_command
from sentinelwarden.entrypoints.cli import init as init_command
from sentinelwarden.entrypoints.cli import migrate as migrate_command
from sentinelwarden.entrypoints.cli import plugin as plugin_command
from sentinelwarden.entrypoints.cli import replay as replay_command
from sentinelwarden.entrypoints.cli import review as review_command
from sentinelwarden.entrypoints.cli import serve as serve_command
from sentinelwarden.entrypoints.cli import shadow as shadow_command
from sentinelwarden.entrypoints.cli import slo as slo_command
from sentinelwarden.entrypoints.cli import sop as sop_command
from sentinelwarden.entrypoints.cli import stats as stats_command
from sentinelwarden.entrypoints.cli import toil as toil_command
from sentinelwarden.entrypoints.cli import trace as trace_command
from sentinelwarden.entrypoints.cli import worker as worker_command


def _print_version(value: bool) -> None:
    if value:
        typer.echo(sentinelwarden.__version__)
        raise typer.Exit()


app = typer.Typer(
    name="sentinelwarden",
    help="SentinelWarden — an application support analyst.",
    no_args_is_help=True,
)

# 02 §4: ``sentinelwarden migrate [--to head]`` — a single command on the root
# app (not a sub-command group), so the spec's invocation is the real one.
app.command("migrate")(migrate_command.migrate)
# 02 §4: ``sentinelwarden replay <trace-id> [--json]`` (WP-004).
app.command("replay")(replay_command.replay)
# 02 §4: ``sentinelwarden doctor`` (WP-015).
app.command("doctor")(doctor_command.doctor)
# The local installer (./install.sh): the setup wizard and the demo ServiceNow.
app.command("init")(init_command.init)
app.command("demo-servicenow")(demo_sn_command.demo_servicenow)
# 02 §4: ``sentinelwarden serve`` — the API + admin UI (WP-013).
app.command("serve")(serve_command.serve)
# 02 §4: ``sentinelwarden worker`` (jobs only) and ``run`` (API + worker).
app.command("worker")(worker_command.worker)
app.command("run")(worker_command.run)
# 02 §4: ``sentinelwarden stats`` and ``shadow import`` (WP-014).
app.command("stats")(stats_command.stats)
# ADR-0039: ``sentinelwarden repeated-fixes``.
app.command("repeated-fixes")(toil_command.repeated_fixes)
app.add_typer(shadow_command.app, name="shadow")
# 02 §4: ``sentinelwarden eval run --suite smoke|invariants`` (WP-016).
app.add_typer(eval_command.app, name="eval")
# 02 §4: ``sentinelwarden grants request --from config`` (WP-012).
app.add_typer(grants_command.app, name="grants")
# WP-M09: analyst extensions (``pack new|validate``, ``tool new``, ``scenario new``).
app.add_typer(extend_command.pack_app, name="pack")
app.add_typer(extend_command.tool_app, name="tool")
app.add_typer(extend_command.scenario_app, name="scenario")
app.add_typer(extend_command.runbook_app, name="runbook")
# ADR-0027 §4 (WP-218): the container control credential.
app.add_typer(control_command.app, name="control")
# WP-304: ``sentinelwarden audit report|verify|key``.
app.add_typer(audit_command.app, name="audit")
# ADR-0035: ``sentinelwarden review export``.
app.add_typer(review_command.app, name="review")
# ADR-0037: ``sentinelwarden slo list | measure | set | off``.
app.add_typer(slo_command.app, name="slo")
# ADR-0040: ``sentinelwarden drill list | start | stop``.
app.add_typer(drill_command.app, name="drill")
# ADR-0038: ``sentinelwarden capacity list | measure | on | off``.
app.add_typer(capacity_command.app, name="capacity")
# ADR-0014 part 2 (BL-054): ``sop list`` and ``sop auto``.
app.add_typer(sop_command.app, name="sop")
# ADR-0021: transaction tracing.
app.command("trace")(trace_command.trace)
app.add_typer(trace_command.flow_app, name="flow")
# ADR-0015 (WP-O1): ``plugin list|show|validate|index`` and ``onboard detect``.
app.add_typer(plugin_command.plugin_app, name="plugin")
app.add_typer(plugin_command.onboard_app, name="onboard")


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_print_version,
        is_eager=True,
        help="Print the version and exit.",
    ),
) -> None:
    """SentinelWarden — an application support analyst."""


def main() -> None:
    app()


if __name__ == "__main__":
    main()
