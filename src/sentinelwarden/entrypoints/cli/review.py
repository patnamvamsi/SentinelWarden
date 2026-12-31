"""``sentinelwarden review export`` (ADR-0035, WP-401): a post-incident review as Markdown.

``export <case-or-review>`` writes a case's newest version (or ``--version``),
or the review with that id, to stdout or ``--out``. It says whether the
version is published. Exit codes: 0 ok, 1 a database problem, 2 a config
problem, 4 no such review.
"""

from __future__ import annotations

from pathlib import Path

import typer

from sentinelwarden.bootstrap import export_review, resolve_master_key
from sentinelwarden.config.loader import load_config_default
from sentinelwarden.domain.errors import ConfigError, ExternalServiceError, NotFound

app = typer.Typer(help="Post-incident reviews (ADR-0035).", no_args_is_help=True)


@app.callback()
def _group() -> None:
    """Keeps ``export`` a named subcommand while it is the only one."""


@app.command("export")
def export(
    ref: str = typer.Argument(help="A case id or a review id."),
    version: int | None = typer.Option(None, "--version", help="A case's version (newest)."),
    out: Path | None = typer.Option(None, "--out", help="Write here instead of stdout."),  # noqa: B008
    config: Path = typer.Option(  # noqa: B008
        "sentinelwarden.yaml", "--config", help="Path to sentinelwarden.yaml (02 §1)."
    ),
) -> None:
    """A post-incident review as Markdown."""
    try:
        view, text = export_review(
            load_config_default(config), resolve_master_key(), ref, version=version
        )
    except ConfigError as exc:
        typer.echo(f"config error: {exc}", err=True)
        raise typer.Exit(2) from exc
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(4) from exc
    except ExternalServiceError as exc:
        typer.echo(f"database error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if out is None:
        typer.echo(text, nl=False)
    else:
        out.write_text(text, encoding="utf-8")
        typer.echo(f"wrote {out} (version {view.version}, {view.state})")
