"""Typed exception hierarchy shared across daemon, API client, guardrails, and CLI."""

from __future__ import annotations


class GrafanaConnectorError(Exception):
    """Base error for grafana-connector."""


class BadRequest(GrafanaConnectorError):
    """Invalid user/client input (HTTP 400)."""


class AuthError(GrafanaConnectorError):
    """Browser proxy disconnected, domain unauthorized, or Grafana/SSO login expired (HTTP 401)."""


class ForbiddenError(GrafanaConnectorError):
    """Blocked by security policy, denylist, read-only mode, or human rejection (HTTP 403)."""


class NotFoundError(GrafanaConnectorError):
    """Requested resource or instance does not exist (HTTP 404)."""


class UpstreamError(GrafanaConnectorError):
    """Error returned by Grafana or upstream datasource (HTTP 502 / 504)."""

    def __init__(self, status: int, message: str):
        super().__init__(f"upstream HTTP {status}: {message}")
        self.status = status
        self.message = message


class ClientError(GrafanaConnectorError):
    """Error raised by the local CLI / MCP client talking to the daemon."""
