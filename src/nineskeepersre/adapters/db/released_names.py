"""The old package name, for released migrations only (ADR-0036).

A released migration is immutable (06 §2, ``migrations/released.sha256``), and
some import ``supportagent.domain.*``. These names resolve to the same modules.
"""

from __future__ import annotations

import sys

import nineskeepersre
import nineskeepersre.domain.events
import nineskeepersre.domain.kinds

_MODULES = ("nineskeepersre", *(f"nineskeepersre.domain{m}" for m in ("", ".events", ".kinds")))


def alias_released_imports() -> None:
    """Make the imports in released migrations resolve; safe to call again."""
    for name in _MODULES:
        old = name.replace(nineskeepersre.__name__, "supportagent", 1)
        sys.modules.setdefault(old, sys.modules[name])
