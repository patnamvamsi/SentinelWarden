"""``sentinelwarden drill`` (ADR-0040): time a failure you cause on purpose.

``start <service> <label>`` starts the clock just before you cause it, ``stop
<service>`` ends it once everything works again, and ``list`` shows how each
one went. Nothing here causes or repairs a failure. Exit codes: 0 ok, 1 a
database problem, 2 a config problem, 4 no such drill, 5 a refused value.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import typer

from sentinelwarden.app.drills import Drills, DrillView
from sentinelwarden.app.review_facts import duration
from sentinelwarden.bootstrap import drill_command, resolve_master_key
from sentinelwarden.config.loader import load_config_default
from sentinelwarden.domain.drills import DEFAULT_LIMIT_MIN
from sentinelwarden.domain.errors import (
    ConcurrencyConflict,
    ConfigError,
    DomainValidationError,
    ExternalServiceError,
    NotFound,
)
from sentinelwarden.domain.rbac import RoleGrant
from sentinelwarden.domain.roles import Role

app = typer.Typer(help="Drills: time a failure you cause (ADR-0040).", no_args_is_help=True)

_CONFIG = typer.Option("sentinelwarden.yaml", "--config", help="Path to sentinelwarden.yaml.")
_BY = typer.Option(..., "--by", help="Who runs the drill, for the audit trail.")
_SERVICE = typer.Argument(help="A catalog service.")
#: Whoever has the instance's config and key is its operator.
_OPERATOR = (RoleGrant(Role.ADMIN),)


def _run[T](config: Path, use: Callable[[Drills], T]) -> T:
    try:
        return drill_command(load_config_default(config), resolve_master_key(), use)
    except ConfigError as exc:
        typer.echo(f"config error: {exc}", err=True)
        raise typer.Exit(2) from exc
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(4) from exc
    except (DomainValidationError, ConcurrencyConflict) as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(5) from exc
    except ExternalServiceError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _lines(v: DrillView) -> list[str]:
    d, s = v.drill, v.score
    head = f"{d.service}  {d.label}  {'running' if d.state == 'running' else s.result}"
    if s.lasted_s is not None:
        head += f"  lasted {duration(s.lasted_s)}"
    return [head, *(f"    {c.name}: {c.text}" for c in s.checks)]


@app.command("list")
def list_(config: Path = _CONFIG) -> None:
    """How each drill went, running ones first."""
    found = _run(config, lambda d: d.recent())
    for v in found:
        typer.echo("\n".join(_lines(v)))
    if not found:
        typer.echo("no drill yet")


@app.command("start")
def start(
    service: str = _SERVICE,
    label: str = typer.Argument(help="What triage should call it, such as runtime/down."),
    by: str = _BY,
    within: int = typer.Option(
        DEFAULT_LIMIT_MIN, "--within", help="Minutes in which it should be noticed."
    ),
    config: Path = _CONFIG,
) -> None:
    """Start the clock, then cause the failure yourself."""
    _run(config, lambda d: d.start(service, label, actor=by, grants=_OPERATOR, limit_min=within))
    typer.echo(f"{service}: the clock is running; cause the failure now")


@app.command("stop")
def stop(
    service: str = _SERVICE,
    by: str = _BY,
    cancel: bool = typer.Option(False, "--cancel", help="Nothing was caused after all."),
    config: Path = _CONFIG,
) -> None:
    """The failure is over: stop the clock."""

    def end(d: Drills) -> None:
        running = [v.drill.id for v in d.recent() if v.drill.state == "running"
                   and v.drill.service == service]  # fmt: skip
        if not running:
            raise NotFound(f"no drill is running on {service}")  # noqa: TRY003
        (d.cancel if cancel else d.stop)(running[0], actor=by, grants=_OPERATOR)

    _run(config, end)
    typer.echo(f"{service}: {'cancelled' if cancel else 'ended'}")
