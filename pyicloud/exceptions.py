"""Library exceptions."""

from typing import Any

from requests import Response

# Apple answers a withdrawn endpoint with 410 rather than 404, which makes it an
# unambiguous signal: the resource is permanently gone, not merely absent.
HTTP_GONE: int = 410


class PyiCloudException(Exception):
    """Generic iCloud exception."""


class PyiCloudPasswordException(PyiCloudException):
    """Password exception."""


class PyiCloudServiceUnavailable(PyiCloudException):
    """Service unavailable exception."""


class TokenException(PyiCloudException):
    """Token exception."""


# API
class PyiCloudAPIResponseException(PyiCloudException):
    """iCloud response exception."""

    def __init__(
        self,
        reason: str,
        code: int | str | None = None,
        response: Response | None = None,
    ) -> None:
        """Capture a normalized API error and the optional HTTP context."""
        self.reason: str = reason
        self.code: int | str | None = code
        self.response: Response | None = response
        message: str = reason or ""
        if code:
            message += f" ({code})"

        if response is not None and response.text and response.text != reason:
            message += f": {response.text}"

        super().__init__(message)


def is_server_error(error: PyiCloudAPIResponseException) -> bool:
    """Whether an API error carries an Apple HTTP 5xx response."""
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = error.code
    return isinstance(status, int) and 500 <= status < 600


class PyiCloudServiceNotActivatedException(PyiCloudAPIResponseException):
    """iCloud service not activated exception."""


class PyiCloudPCSTimeoutException(PyiCloudAPIResponseException):
    """Raised when PCS access could not be granted after all retries."""


class PyiCloudConnectionException(PyiCloudAPIResponseException):
    """Raised when iCloud could not be reached at all.

    A connection error, DNS failure or timeout says nothing about whether the
    caller's credentials or session are still good, only that no answer came
    back. Callers need to tell the two apart because the remedies are opposite:
    a rejected password is fixed by asking the user to log in again, while an
    unreachable service is fixed by waiting and retrying.

    Distinguishing it matters most during authentication, where every transport
    failure used to be reported as a failed login. A consumer acting on that
    asks the user to re-enter working credentials in the middle of an outage,
    and, if it stops polling until they do, stays down long after iCloud has
    come back.

    Subclasses the generic response error so existing handlers keep catching
    it, and carries no ``code`` because no HTTP response was received.
    """


class PyiCloudEndpointGoneException(PyiCloudAPIResponseException):
    """Raised when Apple reports an endpoint as permanently gone (HTTP 410).

    Apple withdraws endpoints without notice, and has done so more than once.
    A 410 means the endpoint this library calls no longer exists, so it signals
    that pyicloud needs updating rather than that the caller's request,
    credentials, or session were wrong.

    Distinguishing it matters because the alternative is expensive: when the
    Photos upload endpoint was withdrawn it surfaced as a generic response
    error, and the reporter ruled out a stale session, an outdated client, a
    missing PCS handshake, the wrong dsid, and the wrong partition before
    concluding the endpoint itself had gone.

    ``endpoint`` is a redacted host-and-path label safe to quote in a bug
    report; the full URL and the response body are available on ``response``
    when one was captured.
    """

    def __init__(self, endpoint: str, response: Response | None = None) -> None:
        """Describe a withdrawn endpoint and point at the issue tracker."""
        self.endpoint: str = endpoint
        super().__init__(
            f"Apple no longer serves {endpoint}. This endpoint appears to have "
            "been withdrawn, which means pyicloud needs updating rather than "
            "that your request was wrong. Please report it at "
            "https://github.com/timlaing/pyicloud/issues and quote this endpoint",
            HTTP_GONE,
        )
        # The response is deliberately withheld from the parent, which would
        # append ``response.text`` to the message. This message exists to be
        # pasted into a public issue, and Apple's error bodies can carry the
        # dsid and session identifiers that ``endpoint`` was redacted to keep
        # out of it. Attaching it here keeps the body reachable for debugging
        # without folding it into quotable text.
        self.response = response


class PyiCloudUploadSizeException(PyiCloudException):
    """Raised when a streamed upload does not match its declared size.

    The upload was abandoned before it was committed, so no file was created.
    """


# Login
class PyiCloudFailedLoginException(PyiCloudException):
    """iCloud failed login exception."""

    def __init__(
        self,
        msg: str,
        *args: Any,
        response: Response | None = None,
        code: int | str | None = None,
    ) -> None:
        """Initialize a login failure with optional HTTP response details.

        ``code`` and ``response`` preserve Apple's failure context (HTTP status
        or Apple error code, plus the response when available) so callers can
        map a rejected sign-in to a distinct user-facing error without parsing
        the message.
        """
        self.response: Response | None = response
        self.code: int | str | None = (
            code if code is not None else getattr(response, "status_code", None)
        )
        super().__init__(msg or "Failed login to iCloud", *args)


# Keep the recovery URL whole so its query parameters are unambiguous.
# pylint: disable=line-too-long
class PyiCloudAccountLockedException(PyiCloudFailedLoginException):
    """Apple rejected authentication because the account is locked.

    The iCloud sign-in flow directs locked accounts to this unlock URL. Apple
    determines the required verification steps. Replace
    ``{url_encoded_apple_account}`` with the URL-encoded Apple Account:
    ``https://iforgot.apple.com/password/verify/appleid?returnUrl=https%3A%2F%2Fwww.icloud.com%2F&prs_account_nm={url_encoded_apple_account}&unlock=true``.
    """

    def __init__(self, code: int | str, response: Response) -> None:
        """Keep the service error and response available without logging its body."""
        super().__init__(
            "Apple Account is locked for security reasons",
            code=code,
            response=response,
        )


# pylint: enable=line-too-long


class PyiCloudAcceptTermsException(PyiCloudException):
    """iCloud accept terms exception."""


class PyiCloud2FARequiredException(PyiCloudException):
    """iCloud 2FA required exception."""

    def __init__(self, apple_id: str, response: Response) -> None:
        """Initialize a 2FA-required error for an HSA2 login challenge."""
        message: str = f"2FA authentication required for account: {apple_id} (HSA2)"
        super().__init__(message)
        self.response: Response = response


class PyiCloud2SARequiredException(PyiCloudException):
    """iCloud 2SA required exception."""

    def __init__(self, apple_id: str) -> None:
        """Initialize a 2SA-required error for a legacy login challenge."""
        message: str = f"Two-step authentication required for account: {apple_id}"
        super().__init__(message)


class PyiCloudAuthRequiredException(PyiCloudException):
    """iCloud re-authentication required exception."""

    def __init__(self, apple_id: str, response: Response) -> None:
        """Initialize a reauthentication-required error with the triggering response."""
        message: str = f"Re-authentication required for account: {apple_id}"
        super().__init__(message)
        self.response: Response = response


class PyiCloudNoTrustedNumberAvailable(PyiCloudException):
    """iCloud no trusted number exception."""


class PyiCloudTrustedDevicePromptException(PyiCloudAPIResponseException):
    """Trusted-device prompt bootstrap exception."""


class PyiCloudTrustedDeviceVerificationException(PyiCloudAPIResponseException):
    """Trusted-device bridge verification exception."""


class PyiCloudTrustedDeviceChallengeRequiredException(
    PyiCloudTrustedDeviceVerificationException
):
    """The active 2FA challenge is unusable and a replacement must be requested.

    Raised when a trusted-device bridge challenge has been consumed or cannot be
    verified. Retrying without a fresh challenge would silently fall back to the
    legacy verifier, so callers should request and deliver a new code first.
    """


class PyiCloudSecurityKeyException(PyiCloudException):
    """Security key confirmation exception."""


class PyiCloudSecurityKeyTimeoutException(PyiCloudSecurityKeyException):
    """Security key confirmation cancelled or timed out before the key was touched."""


class PyiCloudNoStoredPasswordAvailableException(PyiCloudException):
    """iCloud no stored password exception."""


# Webservice specific
class PyiCloudNoDevicesException(PyiCloudException):
    """iCloud no device exception."""
