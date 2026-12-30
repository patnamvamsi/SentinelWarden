"""The pre-classifier: ordered ``when``/``label`` rules (ARCH §4).

The ``DomainModel`` subclasses are defined in
:mod:`nineskeepersre.domain.model.preclass` (mypy convention: pydantic models
live in the ``domain.model`` package). This module preserves the public
``nineskeepersre.domain.preclass`` import path.
"""

from nineskeepersre.domain.model.preclass import PreclassRule, RuleSet

__all__ = ["PreclassRule", "RuleSet"]
