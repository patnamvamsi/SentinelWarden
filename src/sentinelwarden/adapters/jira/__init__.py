"""Jira Service Management, the second ticket connector (ADR-0032)."""

from __future__ import annotations

from sentinelwarden.adapters.jira.connector import SYSTEM, JiraServiceManagement
from sentinelwarden.adapters.jira.errors import JiraError
from sentinelwarden.adapters.jira.http import JiraAuth, JiraHTTP, build_client
from sentinelwarden.adapters.jira.semantics import JIRA_MANIFEST, JiraSemantics

__all__ = [
    "JIRA_MANIFEST",
    "SYSTEM",
    "JiraAuth",
    "JiraError",
    "JiraHTTP",
    "JiraSemantics",
    "JiraServiceManagement",
    "build_client",
]
