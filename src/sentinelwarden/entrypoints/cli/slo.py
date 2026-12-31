"""``sentinelwarden slo`` (ADR-0037, WP-411): reliability targets from the command line.

``list`` shows every measured service, its target and the budget left.
``add <service> logs|requests|latency`` measures what is never proposed.
``measure`` reads Prometheus now instead of waiting for the daily run.
``set <service> <target>`` enables a target or changes it, and ``off
<service>`` stops counting. ``rules`` prints the burn alerts for a Prometheus
of your own. Exit codes: 0 ok, 1 a database or Prometheus
problem, 2 a config problem, 4 no such service, 5 a refused value.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import typer

from sentinelwarden.app.slos import Addable, SloService, SloView
from sentinelwarden.bootstrap import resolve_master_key, slo_command, slo_rules
from sentinelwarden.config.loader import load_config_default
from sentinelwarden.domain.errors import (
    ConfigError,
    DomainValidationError,
    ExternalServiceError,
    NotFound,
)

app = typer.Typer(help="Reliability targets and error budgets (ADR-0037).", no_args_is_help=True)

_CONFIG = typer.Option("sentinelwarden.yaml", "--config", help="Path to sentinelwarden.yaml.")
_MEASURE = typer.Option(
    None, "--measure", help="Which one, when a service has several (list's second column)."
)
_WHAT = typer.Argument(help="logs, requests or latency.")
_GOOD = typer.Option("", "--good", help="The counter of good requests, with its labels.")
_TOTAL = typer.Option("", "--total", help="The counter of all requests, with its labels.")
_BY = typer.Option(..., "--by", help="Who decides, for the audit trail.")


def _run[T](config: Path, use: Callable[[SloService], T]) -> T:
    try:
        return slo_command(load_config_default(config), resolve_master_key(), use)
    except ConfigError as exc:
        typer.echo(f"config error: {exc}", err=True)
        raise typer.Exit(2) from exc
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(4) from exc
    except DomainValidationError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(5) from exc
    except ExternalServiceError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _line(view: SloView) -> str:
    slo, budget = view.slo, view.budget
    head = f"{slo.service}  {slo.measure}  {slo.state}"
    if slo.state != "enabled":
        offer = f"proposed {slo.proposed}" if slo.proposed else f"no proposal: {slo.reason}"
        return f"{head}  achieved {slo.achieved or '-'}  {offer}"
    if budget is None:
        return f"{head}  target {slo.target}  nothing measured yet"
    unit = "failures" if budget.counted else "min"
    return (
        f"{head}  target {slo.target}  achieved {budget.achieved or '-'}  "
        f"{budget.left:.0f} of {budget.allowed:.0f} {unit} left  "
        f"{budget.unknown} min unknown  "
        f"{budget.days:.1f} of 28 days"
    )


@app.command("list")
def list_(config: Path = _CONFIG) -> None:
    """Every measured service, its target and the budget left."""
    views = _run(config, lambda s: s.views())
    for view in views:
        typer.echo(_line(view))
    if not views:
        typer.echo("nothing measured yet")


@app.command("measure")
def measure(config: Path = _CONFIG) -> None:
    """Read what each service without a target achieved, and refresh the proposals."""
    typer.echo(f"measured {_run(config, lambda s: s.measure())} without a target")


@app.command("add")
def add(  # noqa: PLR0913, PLR0917 — the options
    service: str,
    what: Addable = _WHAT,
    by: str = _BY,
    good: str = _GOOD,
    total: str = _TOTAL,
    config: Path = _CONFIG,
) -> None:
    """Measure a service's log lines, or the requests your own counters count.

    Nothing counts until ``set`` gives it a target.
    """
    slo = _run(config, lambda s: s.add(service, what, good=good, total=total, actor=by))
    offer = f"proposed {slo.proposed}" if slo.proposed else f"no proposal: {slo.reason}"
    typer.echo(f"{service}: {what} measured, achieved {slo.achieved or '-'}, {offer}")


@app.command("set")
def set_(
    service: str,
    target: str = typer.Argument(help="A percentage, such as 99.5."),
    by: str = _BY,
    measure_name: str | None = _MEASURE,
    config: Path = _CONFIG,
) -> None:
    """Enable a service's target, or change it."""
    _run(config, lambda s: s.enable(s.find(service, measure_name).id, target, actor=by))
    typer.echo(f"{service}: target {target.removesuffix('%')}% enabled")


@app.command("rules")
def rules(config: Path = _CONFIG) -> None:
    """The burn alerts as a Prometheus rule file (``slos.burn_alerts: exported``)."""
    try:
        text = slo_rules(load_config_default(config), resolve_master_key())
    except ConfigError as exc:
        typer.echo(f"config error: {exc}", err=True)
        raise typer.Exit(2) from exc
    except ExternalServiceError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(text, nl=False)


@app.command("off")
def off(
    service: str,
    by: str = _BY,
    measure_name: str | None = _MEASURE,
    config: Path = _CONFIG,
) -> None:
    """Stop counting a service. What was measured stays."""
    _run(config, lambda s: s.turn_off(s.find(service, measure_name).id, actor=by))
    typer.echo(f"{service}: off")
