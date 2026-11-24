"""Honest capability descriptor for Indeed's official remote MCP server.

Verified 2026-11-24 via live metadata inspection:
  - Resource: ``https://mcp.indeed.com/claude/mcp``
  - Protected resource metadata:
    ``https://mcp.indeed.com/.well-known/oauth-protected-resource/claude/mcp``
  - Authorization server: ``https://secure.indeed.com`` (OAuth 2.1 + PKCE S256,
    ``client_id_metadata_document_supported: true``,
    ``registration_endpoint: https://secure.indeed.com/oauth/v2/register``)
  - Advertised scopes: ``job_seeker.jobs.search``, ``job_seeker.profile.read``,
    ``job_seeker.company.details.read``, ``offline_access`` (read-only — no
    application submission scope).

Independent local FastAPI client OAuth/CIMD enrollment is not authorized yet,
so this source explicitly reports ``access_unverified`` instead of returning
empty success or blocking healthy sources.
"""

from datetime import UTC, datetime

from app.plugins.base_board import (
    BaseDiscoverySource,
    DiscoveryResult,
    SourceCapabilities,
)


class IndeedMcpSource(BaseDiscoverySource):
    """Status-reporting placeholder until independent Indeed MCP OAuth is verified."""

    source_id = "indeed_mcp"
    capabilities = SourceCapabilities(
        can_discover=True,
        can_apply=False,
        requires_browser=False,
        requires_auth=True,
        attribution_required=True,
        attribution_label="Indeed",
    )

    async def discover(
        self,
        *,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        max_results: int = 25,
    ) -> DiscoveryResult:
        return DiscoveryResult(
            source=self.source_id,
            status="access_unverified",
            fetched_at=datetime.now(UTC).isoformat(),
            message=(
                "Indeed official MCP (https://mcp.indeed.com/claude/mcp) exposes "
                "read-only OAuth 2.1 scopes (job_seeker.jobs.search, "
                "job_seeker.profile.read, job_seeker.company.details.read) with "
                "no submission scope; independent local FastAPI client enrollment "
                "is not authorized."
            ),
        )
