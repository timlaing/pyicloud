"""Private Drive representation identity from an ordinary download token."""

import base64
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit


def _opaque_value(value: Any, minimum: int, maximum: int) -> str | None:
    """Accept bounded visible ASCII values without interpreting opaque signatures."""
    if (
        isinstance(value, str)
        and minimum <= len(value) <= maximum
        and all(33 <= ord(character) <= 126 for character in value)
    ):
        return value
    return None


def _route_has_signature(path: str, signature: str) -> bool:
    """Match the literal content signature or its canonical URL-safe encoding."""
    segments = tuple(unquote(segment) for segment in path.split("/")[:-1])
    if any(segment.startswith(signature) for segment in segments):
        return True
    # Apple has been observed to substitute the URL-safe Base64 alphabet in
    # content paths. Accept only equivalent bytes, not arbitrary normalization
    # or a signature that merely occurs in the filename or query.
    try:
        raw = base64.b64decode(signature + "=" * (-len(signature) % 4), validate=True)
    except ValueError:
        return False
    canonical = base64.b64encode(raw).decode("ascii")
    if len(raw) < 12 or signature not in {canonical, canonical.rstrip("=")}:
        return False
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    return any(
        segment.startswith((encoded, encoded.rstrip("="))) for segment in segments
    )


@dataclass(frozen=True, repr=False)
class DriveDownloadVersion:
    """Observed content identity, not a local cryptographic digest or signed URL."""

    document_id: str
    revision: str
    signature: str
    reference_signature: str
    host: str
    path: str

    @classmethod
    def from_token(
        cls,
        document_id: str,
        discovery: dict[str, Any],
        token: dict[str, Any],
        url: str,
    ) -> "DriveDownloadVersion | None":
        """Require complete discovery evidence tied to the exact content route."""
        if (
            _opaque_value(document_id, 1, 512) is None
            or discovery.get("document_id") != document_id
            or token.get("url") != url
            or _opaque_value(url, 1, 32768) is None
        ):
            return None
        revision = _opaque_value(discovery.get("double_etag"), 1, 512)
        signature = _opaque_value(token.get("signature"), 16, 512)
        reference = _opaque_value(token.get("reference_signature"), 1, 1024)
        if revision is None or signature is None or reference is None:
            return None
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
            or parsed.fragment
            or len(parsed.path) > 4096
        ):
            return None
        # The observed URL addresses the content signature in a route segment,
        # not merely in its filename or volatile query credentials.
        if not _route_has_signature(parsed.path, signature):
            return None
        return cls(
            document_id, revision, signature, reference, parsed.hostname, parsed.path
        )
