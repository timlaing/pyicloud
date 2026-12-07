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

        The returned handle is the only selector for `icloud_contact_details`;
        it expires 10 minutes after this call and cannot survive a restart.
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
        expire after 10 minutes, are not persisted across restarts, and there
        is no stable contact id or id-based lookup; re-run the search instead.
        """
        return await additional.contact_details(
            handle, include_emails, include_phones, offset, limit
        )
