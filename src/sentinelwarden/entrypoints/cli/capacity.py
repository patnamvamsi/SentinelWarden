"""``sentinelwarden capacity`` (ADR-0038): capacity forecasts from the command line.

``list`` shows every resource with its use and when it runs out. ``measure``
reads Prometheus now instead of waiting for the hourly run. ``on <kind>
[name]`` and ``off <kind> [name]`` decide whether it warns. Exit codes: 0 ok, 1
a database or Prometheus problem, 2 a config problem, 4 no such resource, 5 a
refused value.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import typer

from sentinelwarden.adapters.system.clock import SystemClock
from sentinelwarden.app.capacity import CapacityService, Resource
from sentinelwarden.bootstrap import capacity_command, resolve_master_key
from sentinelwarden.config.loader import load_config_default
from sentinelwarden.domain.capacity import day_name
from sentinelwarden.domain.errors import (
    ConfigError,
    DomainValidationError,
    ExternalServiceError,
    NotFound,
)

app = typer.Typer(help="Capacity forecasts and warnings (ADR-0038).", no_args_is_help=True)

_CONFIG = typer.Option("sentinelwarden.yaml", "--config", help="Path to sentinelwarden.yaml.")
_BY = typer.Option(..., "--by", help="Who decides, for the audit trail.")
_KIND = typer.Argument(help="disk, connections, memory, redis or kafka.")
_NAME = typer.Argument(None, help="Which one, such as /data; needed when there are several.")
_HOST = typer.Option(None, "--host", help="Whose, when several hosts report.")


#: Two hourly runs missed it.
_STALE_S = 7200


def _run[T](config: Path, use: Callable[[CapacityService], T]) -> T:
    try:
        return capacity_command(load_config_default(config), resolve_master_key(), use)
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


def _line(r: Resource, now: float) -> str:
    head = f"{r.kind}  {r.name}" + (f"  {r.host}" if r.host else "")
    if r.share is None:
        return f"{head}  no limit: {r.reason}"
    state = "firing" if r.fired_ts else ("on" if r.state == "on" else "off")
    when = f"no forecast: {r.reason}"
    if r.early_ts is not None and r.late_ts is not None:
        when = f"full between {day_name(r.early_ts)} and {day_name(r.late_ts)}"
    stale = "  not measured lately, so it can't warn" if now - r.seen_ts > _STALE_S else ""
    return f"{head}  {r.share * 100:.1f}% used  {when}  warning {state}{stale}"


@app.command("list")
def list_(config: Path = _CONFIG) -> None:
    """Every resource, its use and when it runs out."""
    found = _run(config, lambda s: s.resources())
    now = SystemClock().now().timestamp()
    for r in found:
        typer.echo(_line(r, now))
    if not found:
        typer.echo("nothing measured yet")


@app.command("measure")
def measure(config: Path = _CONFIG) -> None:
    """Measure now, forecast, and send the warnings that came due."""
    typer.echo(f"measured {_run(config, lambda s: s.run_once())}")


@app.command("on")
def on(
    kind: str = _KIND,
    name: str | None = _NAME,
    by: str = _BY,
    host: str | None = _HOST,
    config: Path = _CONFIG,
) -> None:
    """Open a case when this resource is about to run out."""

    def turn(s: CapacityService) -> str:
        found = s.find(kind, name, host)
        s.turn_on(found.id, actor=by)
        return found.title

    typer.echo(f"{_run(config, turn)}: warning on")


@app.command("off")
def off(
    kind: str = _KIND,
    name: str | None = _NAME,
    by: str = _BY,
    host: str | None = _HOST,
    config: Path = _CONFIG,
) -> None:
    """Stop warning. What was measured stays."""

    def turn(s: CapacityService) -> str:
        found = s.find(kind, name, host)
        s.turn_off(found.id, actor=by)
        return found.title

    typer.echo(f"{_run(config, turn)}: warning off")
