"""Explicit minimized Contacts registration; this service has no write adapter."""

# cspell:words mcpserver

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ..additional import AdditionalReads
from ..reads import ReadResult


def register(
    server: MCPServer,
    _context: Any,
    _reads: Any,
    additional: AdditionalReads,
    _content: Any,
) -> None:
    """Register name search and individually selected contact detail fields."""
    annotations = ToolAnnotations(read_only_hint=True, open_world_hint=True)

    @server.tool(name="icloud_contacts_list", annotations=annotations)
    async def contacts(query: str = "", limit: int = 50) -> ReadResult:
        """Search person/company names; phone and email fields are omitted.

        The returned handle is the only selector for `icloud_contact_details`.
        It lives at most 10 minutes and cannot survive a restart, but the
        shared 1,000-entry handle cache can evict it earlier when another
        discovery tool that uses that cache stores more handles; re-run this
        search on `expired_or_unknown_handle`.
        """
        return await additional.contacts(query, limit)

    @server.tool(name="icloud_contact_details", annotations=annotations)
    async def contact_details(
        handle: str,
        include_emails: bool = False,
        include_phones: bool = False,
        offset: int = 0,
        limit: int = 20,
    ) -> ReadResult:
        """Read selected email/phone fields from a recent discovery snapshot.

        Only a handle returned by `icloud_contacts_list` is accepted. Handles
        live at most 10 minutes, are not persisted across restarts, and can be
        evicted earlier from the shared 1,000-entry cache by another discovery
        tool that uses it; there is no stable contact id or id-based lookup.
        Re-run the search on `expired_or_unknown_handle`.
        """
        return await additional.contact_details(
            handle, include_emails, include_phones, offset, limit
        )
