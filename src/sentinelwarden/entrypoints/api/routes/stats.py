"""``GET /api/v1/stats?mode=shadow&window=30d`` (02 §2): the mode-separated report."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends

from sentinelwarden.app.setup import SessionUser
from sentinelwarden.app.stats import parse_window
from sentinelwarden.domain.errors import NotFound
from sentinelwarden.domain.rbac import Permission
from sentinelwarden.entrypoints.api.context import ApiContext
from sentinelwarden.entrypoints.api.deps import context, require_permission

router = APIRouter(prefix="/api/v1/stats")
_viewer = require_permission(Permission.VIEW)


@router.get("")
def stats(
    mode: Literal["shadow", "assisted"] = "shadow",
    window: str = "30d",
    _user: SessionUser = Depends(_viewer),  # noqa: B008
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> dict[str, object]:
    return ctx.stats().report(window=parse_window(window), mode=mode).as_dict()


@router.get("/promotion")
def promotion(
    window: str = "all",
    _user: SessionUser = Depends(_viewer),  # noqa: B008
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> dict[str, object]:
    """CAP §4.7 promotion gate plus approval fatigue (11-wp WP-115)."""
    stats = ctx.stats()
    span = parse_window(window)
    return {
        "promotion": stats.promotion(ctx.promotion_gate, window=span).as_dict(),
        "approval_fatigue": stats.fatigue(window=span).as_dict(),
    }


@router.get("/repeated-fixes")
def repeated_fixes(
    window: str = "90d",
    _user: SessionUser = Depends(_viewer),  # noqa: B008
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> dict[str, object]:
    """ADR-0039: the fixes people keep doing by hand."""
    if ctx.toil is None:
        raise NotFound("the report isn't available here")  # noqa: TRY003
    return {"window": window, **ctx.toil().report(window=parse_window(window)).as_dict()}


@router.get("/noise")
def noise(
    window: str = "30d",
    _user: SessionUser = Depends(_viewer),  # noqa: B008
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> dict[str, object]:
    """WP-215: noise per alert rule and service (re-fires, flaps, outcomes)."""
    rows = ctx.stats().alert_noise(window=parse_window(window))
    return {"window": window, "alerts": [n.as_dict() for n in rows]}
