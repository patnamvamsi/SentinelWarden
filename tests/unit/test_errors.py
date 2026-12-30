"""WP-001: error taxonomy (01 §6) — hierarchy and typed fields."""

from __future__ import annotations

from sentinelwarden.domain.errors import (
    AuthorizationDenied,
    BudgetExhausted,
    ConcurrencyConflict,
    ConfigError,
    ConnectorError,
    DomainValidationError,
    ExternalServiceError,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
    NotFound,
    SentinelWardenError,
    ToolError,
)


def test_error_taxonomy_hierarchies() -> None:
    assert issubclass(ConfigError, SentinelWardenError)
    assert issubclass(DomainValidationError, SentinelWardenError)
    assert issubclass(AuthorizationDenied, SentinelWardenError)
    assert issubclass(ConcurrencyConflict, SentinelWardenError)
    assert issubclass(NotFound, SentinelWardenError)
    assert issubclass(ExternalServiceError, SentinelWardenError)
    assert issubclass(BudgetExhausted, SentinelWardenError)
    for llm_error in (ConnectorError, LLMUnavailable, LLMTimeout, LLMRateLimited, ToolError):
        assert issubclass(llm_error, ExternalServiceError)
    # 01 §6: the base is never raised directly — only its subclasses appear
    # in the taxonomy above.
    assert not issubclass(Exception, SentinelWardenError)


def test_authorization_denied_code() -> None:
    default = AuthorizationDenied("no valid authorization")
    assert default.code == "no_valid_authorization"
    self_approval = AuthorizationDenied("INV-01: self-approval", code="self_approval")
    assert self_approval.code == "self_approval"
    assert str(self_approval) == "INV-01: self-approval"


def test_external_service_error_retry_fields() -> None:
    retryable = ExternalServiceError("down", retryable=True, retry_after_s=30.0)
    assert retryable.retryable is True
    assert retryable.retry_after_s == 30.0
    assert ConnectorError("503").retryable is False
    assert LLMTimeout("timed out").retry_after_s is None
