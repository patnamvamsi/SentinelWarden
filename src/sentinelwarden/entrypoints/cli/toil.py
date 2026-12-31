"""``sentinelwarden repeated-fixes [--window 90d] [--json]`` (ADR-0039).

Exit codes: 0 ok, 1 database, 2 config or argument problem.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from sentinelwarden.app.review_facts import duration
from sentinelwarden.app.stats import parse_window
from sentinelwarden.bootstrap import build_toil
from sentinelwarden.config.loader import load_config_default
from sentinelwarden.domain.errors import ConfigError, DomainValidationError, ExternalServiceError
from sentinelwarden.domain.toil import ToilReport


def _lines(r: ToilReport, window: str) -> list[str]:
    out = [
        f"window {window}  incidents {r.incidents}  fixed by hand {r.by_hand}  "
        f"by a runbook {r.by_runbook}  no fix recorded {r.not_recorded}"
    ]
    for f in r.fixes:
        out.append(
            f"{f.by_hand}x  {f.what}  (incidents open {duration(f.open_total_s)} in total, "
            f"typically {duration(f.open_typical_s)})"
        )
        out.append(f"    {f.why}")
    return out if r.fixes else [*out, "no fix was done by hand more than once"]


def repeated_fixes(
    window: str = typer.Option("90d", "--window", help="e.g. 90d, 12h, or all."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON."),
    config: Path = typer.Option(  # noqa: B008
        "sentinelwarden.yaml", "--config", help="Path to sentinelwarden.yaml (02 §1)."
    ),
) -> None:
    """Fixes people keep doing by hand, and what each needs to become a runbook."""
    try:
        report = build_toil(load_config_default(config)).report(window=parse_window(window))
    except (ConfigError, DomainValidationError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    except ExternalServiceError as exc:
        typer.echo(f"database error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        typer.echo("\n".join(_lines(report, window)))
