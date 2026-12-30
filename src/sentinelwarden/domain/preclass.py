"""The pre-classifier: ordered ``when``/``label`` rules (ARCH §4).

The ``DomainModel`` subclasses are defined in
:mod:`sentinelwarden.domain.model.preclass` (mypy convention: pydantic models
live in the ``domain.model`` package). This module preserves the public
``sentinelwarden.domain.preclass`` import path.
"""

from sentinelwarden.domain.model.preclass import PreclassRule, RuleSet

__all__ = ["PreclassRule", "RuleSet"]
