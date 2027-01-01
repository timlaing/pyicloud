"""Library base file."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass
import getpass
import json
import logging
from os import chmod, environ, makedirs, path, umask
from tempfile import gettempdir
from threading import Event
import time
from typing import Any, NoReturn, Optional, cast
from urllib.parse import urlparse
from uuid import uuid1

from fido2.client import ClientError, DefaultClientDataCollector, Fido2Client
from fido2.hid import CtapHidDevice
from fido2.webauthn import (
    AuthenticationResponse,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialRequestOptions,
    PublicKeyCredentialType,
    UserVerificationRequirement,
)
from requests import HTTPError
from requests.models import Response
import srp

from pyicloud._auth_protocol import (
    accepted_security_code_conflict,
    accepted_security_code_repair,
    build_auth_headers,
    should_retry_signin_init,
)
from pyicloud.common.cloudkit.base import CloudKitExtraMode
from pyicloud.const import (
    ACCOUNT_NAME,
    CONTENT_TYPE_JSON,
    CONTENT_TYPE_TEXT,
    AppleAuthError,
)
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAcceptTermsException,
    PyiCloudAccountLockedException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudFailedLoginException,
    PyiCloudNoTrustedNumberAvailable,
    PyiCloudPasswordException,
    PyiCloudPCSTimeoutException,
    PyiCloudSecurityKeyException,
    PyiCloudSecurityKeyTimeoutException,
    PyiCloudServiceNotActivatedException,
    PyiCloudServiceUnavailable,
    PyiCloudTrustedDeviceChallengeRequiredException,
    PyiCloudTrustedDevicePromptException,
    PyiCloudTrustedDeviceVerificationException,
)
from pyicloud.hsa2_bridge import (
    Hsa2BootContext,
    TrustedDeviceBridgeBootstrapper,
    TrustedDeviceBridgeState,
    parse_boot_args_html,
)
from pyicloud.services import (
    AccountService,
    CalendarService,
    ContactsService,
    DriveService,
    FindMyiPhoneServiceManager,
    HideMyEmailService,
    PhotosService,
    RemindersService,
    UbiquityService,
)
from pyicloud.services.find_my import (
    DEFAULT_REFRESH_INTERVAL,
    AppleDevice,
)
from pyicloud.services.invites import InvitesService
from pyicloud.services.mail import MailService
from pyicloud.services.notes import NotesService
from pyicloud.services.photos import (
    UPLOAD_HYDRATION_INTERVAL,
    UPLOAD_HYDRATION_TIMEOUT,
)
from pyicloud.session import PyiCloudSession
from pyicloud.srp_password import SrpPassword, SrpProtocolType
from pyicloud.utils import (
    b64_encode,
    b64url_decode,
    get_password_from_keyring,
)

LOGGER: logging.Logger = logging.getLogger(__name__)


def _auth_error_status(error: BaseException) -> int | None:
    """Return an HTTP status carried by an API or HTTP error, if any."""
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(error, "status_code", None)
    return status if isinstance(status, int) else None


def _is_auth_server_error(error: BaseException) -> bool:
    """Whether an authentication failure came from an Apple 5xx response."""
    status = _auth_error_status(error)
    return status is not None and 500 <= status < 600


def _raise_auth_server_error(error: BaseException) -> NoReturn:
    """Surface an Apple 5xx during authentication without blaming the caller."""
    response = getattr(error, "response", None)
    status = _auth_error_status(error)
    raise PyiCloudAPIResponseException(
        f"Apple authentication service error (HTTP {status}).",
        status,
        response,
    ) from error


PCS_SLEEP_TIME: int = 5
PCS_MAX_RETRIES: int = 10
PCS_ACCESS_ERROR: str = "Unable to request PCS access!"
PCS_GRANT_TTL: int = 6 * 60 * 60

_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3.1 Safari/605.1.15"
    ),
}

_AUTH_HEADERS_JSON: dict[str, str] = {
    "Accept": f"{CONTENT_TYPE_JSON}, text/javascript",
    "Content-Type": CONTENT_TYPE_JSON,
    "X-Apple-OAuth-Client-Id": (
        "d39ba9916b7251055b22c7f910e2ea796ee65e98b2ddecea8f5dde8d9d1a815d"
    ),
    "X-Apple-OAuth-Client-Type": "firstPartyAuth",
    "X-Apple-OAuth-Redirect-URI": "https://www.icloud.com",
    "X-Apple-OAuth-Require-Grant-Code": "true",
    "X-Apple-OAuth-Response-Mode": "web_message",
    "X-Apple-OAuth-Response-Type": "code",
    "X-Apple-OAuth-State": "",
    "X-Apple-Widget-Key": (
        "d39ba9916b7251055b22c7f910e2ea796ee65e98b2ddecea8f5dde8d9d1a815d"
    ),
    "X-Apple-FD-Client-Info": json.dumps(
        {
            "U": _HEADERS["User-Agent"],
            "L": "en-US",
            "Z": "GMT+00:00",
            "V": "1.1",
            "F": "",
        },
        separators=(",", ":"),
    ),
}

_PARAMS: dict[str, str] = {
    "clientBuildNumber": "2534Project66",
    "clientMasteringNumber": "2534B22",
}


def resolve_cookie_directory(cookie_directory: str | None = None) -> str:
    """Resolve the directory used for persisted session and cookie data."""

    if cookie_directory:
        return path.normpath(path.expanduser(cookie_directory))

    topdir: str = path.join(gettempdir(), "pyicloud")
    return path.join(topdir, getpass.getuser())


@dataclass(frozen=True)
class TrustedPhoneNumber:
    """Typed view of Apple's trusted-phone metadata."""

    device_id: int | str
    non_fteu: bool | None = None
    push_mode: str | None = None

    @classmethod
    def from_mapping(
        cls, value: Mapping[str, Any] | None
    ) -> Optional["TrustedPhoneNumber"]:
        """Return a typed phone record when Apple's payload includes one."""

        if not isinstance(value, Mapping):
            return None
        device_id = value.get("id")
        if not isinstance(device_id, (int, str)):
            return None

        non_fteu = value.get("nonFTEU")
        if not isinstance(non_fteu, bool):
            non_fteu = None

        push_mode = value.get("pushMode")
        if push_mode is not None:
            push_mode = str(push_mode)

        return cls(
            device_id=device_id,
            non_fteu=non_fteu,
            push_mode=push_mode,
        )

    def as_phone_number_payload(self) -> dict[str, Any]:
        """Return the nested phoneNumber payload expected by Apple's SMS endpoints."""

        payload: dict[str, Any] = {"id": self.device_id}
        if self.non_fteu is not None:
            payload["nonFTEU"] = self.non_fteu
        return payload


@dataclass(frozen=True)
class PhoneNumberVerification:
    """Typed view of Apple's phone verification wrapper payload."""

    trusted_phone_number: TrustedPhoneNumber | None = None
    trusted_phone_numbers: tuple[TrustedPhoneNumber, ...] = ()

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "PhoneNumberVerification":
        """Return the parsed phone verification payload when Apple exposes one."""

        if not isinstance(value, Mapping):
            return cls()

        trusted_phone_number = TrustedPhoneNumber.from_mapping(
            value.get("trustedPhoneNumber")
        )

        trusted_phone_numbers_raw = value.get("trustedPhoneNumbers")
        trusted_phone_numbers: list[TrustedPhoneNumber] = []
        if isinstance(trusted_phone_numbers_raw, list):
            for entry in trusted_phone_numbers_raw:
                phone_number = TrustedPhoneNumber.from_mapping(entry)
                if phone_number is not None:
                    trusted_phone_numbers.append(phone_number)

        return cls(
            trusted_phone_number=trusted_phone_number,
            trusted_phone_numbers=tuple(trusted_phone_numbers),
        )

    def best_trusted_phone_number(self) -> TrustedPhoneNumber | None:
        """Return the first usable trusted phone number from Apple's payload."""

        if self.trusted_phone_number is not None:
            return self.trusted_phone_number
        if self.trusted_phone_numbers:
            return self.trusted_phone_numbers[0]
        return None


def _is_server_error(error: Exception) -> bool:
    """Return True if the error represents an HTTP 5xx server failure."""
    if isinstance(error, PyiCloudServiceUnavailable):
        return True
    if isinstance(error, PyiCloudAPIResponseException):
        if isinstance(error.code, int) and error.code >= 500:
            return True
        if (
            isinstance(error.code, str)
            and error.code.isdigit()
            and int(error.code) >= 500
        ):
            return True
        if (
            error.response is not None
            and getattr(error.response, "status_code", 0) >= 500
        ):
            return True
    return bool(
        isinstance(error, HTTPError)
        and error.response is not None
        and getattr(error.response, "status_code", 0) >= 500
    )


class PyiCloudService:
    """
    A base authentication class for the iCloud service. Handles the
    authentication required to access iCloud services.

    Usage:
        from pyicloud import PyiCloudService
        pyicloud = PyiCloudService('username@apple.com', 'password')
        pyicloud.iphone.location()
    """

    def _setup_endpoints(self) -> None:
        """Set up the endpoints for the service."""
        # If the country or region setting of your Apple ID is China mainland.
        # See https://support.apple.com/en-us/HT208351
        icloud_china: str = ".cn" if self._is_china_mainland else ""
        self._idmsa_endpoint: str = "https://idmsa.apple.com"
        self._auth_endpoint: str = f"{self._idmsa_endpoint}/appleauth/auth"
        self._home_endpoint: str = f"https://www.icloud.com{icloud_china}"
        self._setup_endpoint: str = f"https://setup.icloud.com{icloud_china}/setup/ws/1"

    def _setup_cookie_directory(self, cookie_directory: str | None = None) -> str:
        """Set up the cookie directory for the service."""
        _cookie_directory = resolve_cookie_directory(cookie_directory)
        if not cookie_directory:
            topdir = path.dirname(_cookie_directory)
            makedirs(topdir, exist_ok=True)
            chmod(topdir, 0o1777)  # noqa: S2612

        old_umask = umask(0o077)
        try:
            makedirs(_cookie_directory, exist_ok=True)
        finally:
            umask(old_umask)
        return _cookie_directory

    def __init__(
        self,  # noqa: S107 - public entry point intentionally exposes many options
        apple_id: str,
        password: str | None = None,
        cookie_directory: str | None = None,
        verify: bool = True,
        client_id: str | None = None,
        with_family: bool = True,
        china_mainland: bool | None = None,
        accept_terms: bool = False,
        refresh_interval: float | None = DEFAULT_REFRESH_INTERVAL,
        family_poll_delay: float = 0.5,
        family_poll_max_retries: int = 5,
        locate: bool = False,
        *,
        authenticate: bool = True,
        cloudkit_validation_extra: CloudKitExtraMode | None = None,
        pause_2fa: bool = False,
        upload_hydration_timeout: float = UPLOAD_HYDRATION_TIMEOUT,
        upload_hydration_interval: float = UPLOAD_HYDRATION_INTERVAL,
    ) -> None:
        """Initialize a service session for one Apple ID account."""
        # Apple Account identifiers are case-insensitive and may be pasted with
        # surrounding whitespace; use one canonical form for authentication. The
        # identifier as given is kept so existing session files still resolve.
        self._apple_id_input: str = apple_id
        apple_id = apple_id.strip().lower()
        self._is_china_mainland: bool = (
            environ.get("ICLOUD_CHINA", "0") == "1"
            if china_mainland is None
            else china_mainland
        )
        self._setup_endpoints()

        self._password_raw: str | None = password

        self._apple_id: str = apple_id
        self._accept_terms: bool = accept_terms
        self._refresh_interval: float | None = refresh_interval
        self._upload_hydration_timeout: float = upload_hydration_timeout
        self._upload_hydration_interval: float = upload_hydration_interval

        if self._password_raw is None and authenticate:
            self._password_raw = get_password_from_keyring(apple_id)

        self.data: dict[str, Any] = {}
        self._auth_data: dict[str, Any] = {}
        self._hsa2_boot_context: Hsa2BootContext | None = None
        self._trusted_device_bridge_state: TrustedDeviceBridgeState | None = None
        self._trusted_device_bridge = TrustedDeviceBridgeBootstrapper()
        self._two_factor_delivery_method: str = "unknown"
        self._two_factor_delivery_notice: str | None = None

        self.params: dict[str, Any] = {}
        self._client_id: str = client_id or str(uuid1()).lower()
        self._with_family: bool = with_family
        self._family_poll_delay: float = family_poll_delay
        self._family_poll_max_retries: int = family_poll_max_retries
        self._locate: bool = locate
        self._cloudkit_validation_extra = cloudkit_validation_extra

        _cookie_directory: str = self._setup_cookie_directory(cookie_directory)
        _headers: dict[str, str] = _HEADERS.copy()
        _headers.update({
            "Origin": self._home_endpoint,
            "Referer": f"{self._home_endpoint}/",
        })

        self._session: PyiCloudSession = PyiCloudSession(
            self,
            verify=verify,
            headers=_headers,
            client_id=self._client_id,
            cookie_directory=_cookie_directory,
        )

        self._client_id = self.session.data.get("client_id", self._client_id)

        _params: dict[str, str] = _PARAMS.copy()
        _params.update({
            "clientId": self._client_id,
        })
        self.params = _params

        self._webservices: dict[str, dict[str, Any]] | None = None
        self._pcs_granted: dict[str, float] = {}

        self._account: AccountService | None = None
        self._calendar: CalendarService | None = None
        self._contacts: ContactsService | None = None
        self._devices: FindMyiPhoneServiceManager | None = None
        self._drive: DriveService | None = None
        self._files: UbiquityService | None = None
        self._hidemyemail: HideMyEmailService | None = None
        self._photos: PhotosService | None = None
        self._reminders: RemindersService | None = None
        self._notes: NotesService | None = None
        self._invites: InvitesService | None = None
        self._mail: MailService | None = None

        self._requires_mfa: bool = False
        self._two_factor_code_requested: bool = False
        self._pause_2fa: bool = pause_2fa

        if authenticate:
            self.authenticate(pause_2fa=pause_2fa)

    @property
    def is_china_mainland(self) -> bool:
        """Return whether the current service uses China mainland endpoints."""

        return self._is_china_mainland

    def authenticate(
        self,
        force_refresh: bool = False,
        service: str | None = None,
        pause_2fa: bool | None = None,
    ) -> None:
        """
        Handles authentication, and persists cookies so that
        subsequent logins will not cause additional e-mails from Apple.
        """

        if pause_2fa is None:
            pause_2fa = self._pause_2fa

        self._pcs_granted.clear()
        login_successful = False
        if self._try_reuse_cached_session(force_refresh, pause_2fa):
            login_successful = True

        if not login_successful and self._try_service_one_factor_login(service):
            login_successful = True

        if not login_successful:
            try:
                self._authenticate(pause_2fa=pause_2fa)
                LOGGER.debug("Authentication completed successfully")
            except PyiCloud2FARequiredException:
                self._requires_mfa = True
                LOGGER.debug("2FA is required")

        self._update_state()

    def _try_reuse_cached_session(self, force_refresh: bool, pause_2fa: bool) -> bool:
        """Validate and reuse a cached session token when it is allowed.

        An intentionally untrusted (paused) session is only reused when the
        caller explicitly opted into a paused 2FA flow; a trusted session is
        always reusable so cookie/session persistence keeps working.
        """
        if not self.session.data.get("session_token") or force_refresh:
            return False
        try:
            self.data = self._validate_token()
        except PyiCloudConnectionException:
            # No answer says nothing about the cached token; let it through as itself.
            LOGGER.debug("Could not reach iCloud; keeping the cached session.")
            raise
        except PyiCloudAPIResponseException as error:
            # A 5xx from /validate says nothing about the cached token. Reusing
            # it after an outage is preferable to a full reauthentication storm.
            if _is_auth_server_error(error):
                _raise_auth_server_error(error)
            LOGGER.debug("Invalid authentication token, will log in from scratch.")
            return False
        except PyiCloudAuthRequiredException:
            LOGGER.debug("Invalid authentication token, will log in from scratch.")
            return False
        if not self.is_trusted_session and not pause_2fa:
            LOGGER.debug("Cached session is untrusted; requiring full authentication.")
            return False
        return True

    def _try_service_one_factor_login(self, service: str | None) -> bool:
        """Attempt a one-factor login for the requested service."""
        if (
            service is None
            or not self.data.get("apps")
            or service not in self.data["apps"]
        ):
            return False
        app: dict[str, Any] = self.data["apps"][service]
        if "canLaunchWithOneFactor" not in app or not app["canLaunchWithOneFactor"]:
            return False
        LOGGER.debug("Authenticating as %s for %s", self.account_name, service)
        try:
            self._authenticate_with_credentials_service(service)
            return True
        except PyiCloudAccountLockedException:
            raise
        except PyiCloudFailedLoginException:
            LOGGER.debug("Could not log into service. Attempting brand new login.")
            return False

    def _handle_accept_terms(self, login_data: dict[str, Any]) -> None:
        """Handle accepting updated terms of service."""
        if self.data.get("termsUpdateNeeded"):
            if not self._accept_terms:
                raise PyiCloudAcceptTermsException(
                    "You must accept the updated terms of service to continue. "
                    "Set --accept-terms to accept them."
                )
            resp: Response = self.session.get(
                f"{self._setup_endpoint}/getTerms",
                params=self.params,
                json={
                    "locale": self.data.get("dsInfo", {}).get("languageCode", "en_US")
                },
            )
            resp.raise_for_status()
            terms_info: dict[str, Any] = resp.json()
            version: int | None = terms_info.get("iCloudTerms", {}).get("version")
            if version is None:
                raise PyiCloudAcceptTermsException("Could not get terms version")
            resp = self.session.get(
                f"{self._setup_endpoint}/repairDone",
                params=self.params,
                json={"acceptedICloudTerms": version},
            )
            resp.raise_for_status()

            resp = self.session.post(
                f"{self._setup_endpoint}/accountLogin", json=login_data
            )
            resp.raise_for_status()

            self.data = resp.json()

    def _update_state(self) -> None:
        """Update the state of the service."""
        if (
            "dsInfo" in self.data
            and isinstance(self.data["dsInfo"], dict)
            and "dsid" in self.data["dsInfo"]
        ):
            self.params.update({"dsid": self.data["dsInfo"]["dsid"]})

        if "webservices" in self.data:
            self._webservices = self.data["webservices"]

    def _clear_authenticated_state(self) -> None:
        """Clear in-memory auth-derived state."""

        self.data = {}
        self._auth_data = {}
        self._hsa2_boot_context = None
        self._clear_trusted_device_bridge_state()
        self._two_factor_delivery_method = "unknown"
        self._two_factor_delivery_notice = None
        self._webservices = None
        self._pcs_granted.clear()
        self._account = None
        self._calendar = None
        self._contacts = None
        self._devices = None
        self._drive = None
        self._files = None
        self._hidemyemail = None
        self._mail = None
        self._photos = None
        self._reminders = None
        self._invites = None
        self._requires_mfa = False
        self._two_factor_code_requested = False
        self.params.pop("dsid", None)

    def _clear_trusted_device_bridge_state(self) -> None:
        """Close any active trusted-device bridge session and clear in-memory state."""

        self._two_factor_code_requested = False
        if self._trusted_device_bridge_state is not None:
            state = self._trusted_device_bridge_state
            self._trusted_device_bridge_state = None
            self._trusted_device_bridge.close(state)
        self._trusted_device_bridge_state = None

    def get_auth_status(self) -> dict[str, Any]:
        """Probe current authentication state without prompting for login.

        Raises PyiCloudConnectionException when iCloud cannot be reached, leaving
        the state as it was: no answer does not mean the session is invalid.
        """

        status: dict[str, Any] = {
            "authenticated": False,
            "trusted_session": False,
            "requires_2fa": False,
            "requires_2sa": False,
        }

        if not self.session.data.get("session_token"):
            self._clear_authenticated_state()
            return status

        if not self.session.cookies.get("X-APPLE-WEBAUTH-TOKEN"):
            self._clear_authenticated_state()
            return status

        try:
            self.data = self._validate_token()
            self._update_state()
        except PyiCloudConnectionException:
            raise
        except PyiCloudAPIResponseException:
            self._clear_authenticated_state()
            return status

        status.update({
            "authenticated": True,
            "trusted_session": self.is_trusted_session,
            "requires_2fa": self.requires_2fa,
            "requires_2sa": self.requires_2sa,
        })
        return status

    def logout(
        self,
        *,
        keep_trusted: bool = False,
        all_sessions: bool = False,
        clear_local_session: bool = True,
    ) -> dict[str, Any]:
        """Log out of the current session and optionally clear local persistence."""

        payload: dict[str, bool] = {
            "trustBrowser": keep_trusted,
            "allBrowsers": all_sessions,
        }
        remote_logout_confirmed = False

        if self.params.get("dsid") and self.session.cookies.get(
            "X-APPLE-WEBAUTH-TOKEN"
        ):
            try:
                response = self.session.post(
                    f"{self._setup_endpoint}/logout",
                    params=dict(self.params),
                    data=json.dumps(payload),
                    headers={"Content-Type": "text/plain;charset=UTF-8"},
                )
                remote_logout_confirmed = bool(response.json().get("success"))
            except (PyiCloudAPIResponseException, ValueError):
                LOGGER.debug("Remote logout was not confirmed.", exc_info=True)

        local_session_cleared = False
        if clear_local_session:
            self.session.clear_persistence(remove_files=True)
            self._clear_authenticated_state()
            local_session_cleared = True

        return {
            "payload": payload,
            "remote_logout_confirmed": remote_logout_confirmed,
            "local_session_cleared": local_session_cleared,
        }

    def _authenticate(self, pause_2fa: bool = False) -> None:
        """Authenticate with either the cached session token or fresh credentials."""
        LOGGER.debug("Authenticating as %s", self.account_name)

        try:
            self._authenticate_with_token()
        except PyiCloudAccountLockedException:
            raise
        except (
            PyiCloudFailedLoginException,
            PyiCloud2FARequiredException,
            PyiCloudAuthRequiredException,
        ):
            paused_login_succeeded = self._srp_authentication(pause_2fa=pause_2fa)
            if self._requires_mfa:
                LOGGER.debug(
                    "MFA is required; session-token authentication is deferred "
                    "until the 2FA challenge is completed."
                )
                return
            if not pause_2fa or not paused_login_succeeded:
                self._authenticate_with_token(require_trust=not pause_2fa)

    def _srp_authentication(self, pause_2fa: bool = False) -> bool:
        """SRP authentication; returns True when a paused token login succeeded."""
        if self._password_raw is None:
            raise PyiCloudFailedLoginException("No password set")

        srp_password: SrpPassword = SrpPassword(self._password_raw)
        usr, uname, data, response = self._srp_begin(srp_password)

        body: dict[str, Any] = response.json()
        salt: bytes = base64.b64decode(body["salt"])
        b: bytes = base64.b64decode(body["b"])
        c: Any = body["c"]
        iterations: int = body["iteration"]
        protocol: SrpProtocolType = SrpProtocolType(body["protocol"])
        key_length: int = 32

        srp_password.set_encrypt_info(salt, iterations, key_length, protocol)

        m1: None | Any = usr.process_challenge(salt, b)
        m2: None | bytes = usr.H_AMK
        if m1 and m2:
            data = {
                ACCOUNT_NAME: uname,
                "c": c,
                "m1": b64_encode(m1),
                "m2": b64_encode(m2),
                "rememberMe": True,
                "trustTokens": [],
            }
        if self.session.data.get("trust_token"):
            data["trustTokens"] = [self.session.data.get("trust_token")]
        if pause_2fa:
            data["pause2FA"] = True

        return self._srp_complete(data, pause_2fa)

    def _srp_begin(
        self, srp_password: SrpPassword
    ) -> tuple[Any, str, dict[str, Any], Response]:
        """Open the SRP exchange and return the init payload and response."""
        auth_headers = self._get_auth_headers()

        response: Response = self.session.get(
            f"{self._auth_endpoint}/authorize/signin",
            params={
                "frame_id": auth_headers["X-Apple-OAuth-State"],
                "skVersion": "7",
                "iframeid": auth_headers["X-Apple-OAuth-State"],
                "client_id": auth_headers["X-Apple-Widget-Key"],
                "response_type": auth_headers["X-Apple-OAuth-Response-Type"],
                "redirect_uri": auth_headers["X-Apple-OAuth-Redirect-URI"],
                "response_mode": auth_headers["X-Apple-OAuth-Response-Mode"],
                "state": auth_headers["X-Apple-OAuth-State"],
                "authVersion": "latest",
            },
        )
        response.raise_for_status()

        srp.rfc5054_enable()
        srp.no_username_in_x()
        try:
            try:
                return self._srp_init(srp_password)
            except (PyiCloudAPIResponseException, HTTPError) as error:
                if not should_retry_signin_init(error.response):
                    raise
                # Start once more with a fresh client and the updated session headers.
                return self._srp_init(srp_password)
        except PyiCloudConnectionException:
            # Not a credentials problem; let it through as itself.
            raise
        except (
            PyiCloudAPIResponseException,
            HTTPError,
            PyiCloudPasswordException,
        ) as error:
            if _is_server_error(error):
                raise
            msg = "Failed to initiate srp authentication."
            raise PyiCloudFailedLoginException(msg, error) from error

    def _srp_init(
        self, srp_password: SrpPassword
    ) -> tuple[Any, str, dict[str, Any], Response]:
        """Send a single sign-in initialization request."""
        usr = srp.User(
            self.account_name,
            srp_password,
            hash_alg=srp.SHA256,
            ng_type=srp.NG_2048,
        )
        uname, a_public = usr.start_authentication()
        data: dict[str, Any] = {
            "a": b64_encode(a_public),
            ACCOUNT_NAME: uname,
            "protocols": [protocol.value for protocol in SrpProtocolType],
        }
        response = self.session.post(
            f"{self._auth_endpoint}/signin/init",
            json=data,
            headers=self._get_auth_headers(),
        )
        response.raise_for_status()
        return usr, uname, data, response

    def _srp_complete(self, data: dict[str, Any], pause_2fa: bool) -> bool:
        """Post the SRP proof and handle 2FA, returning a paused-login result."""
        try:
            self.session.post(
                f"{self._auth_endpoint}/signin/complete",
                params={
                    "isRememberMeEnabled": "true",
                },
                json=data,
                headers=self._get_auth_headers(),
            )
        except PyiCloud2FARequiredException:
            if (
                pause_2fa
                and self.session.data.get("session_token")
                and self._login_with_paused_token()
            ):
                LOGGER.debug("Paused session-token login succeeded.")
                return True
            LOGGER.debug("2FA required to complete authentication.")
            self._requires_mfa = True
            self._auth_data = self._get_mfa_auth_options()
            try:
                self.request_2fa_code()
            except (
                PyiCloudAPIResponseException,
                PyiCloudNoTrustedNumberAvailable,
            ) as error:
                LOGGER.debug("Automatic 2FA code delivery failed: %s", error)
        except PyiCloudConnectionException:
            # Not a credentials problem; let it through as itself.
            raise
        except (PyiCloudAPIResponseException, HTTPError) as error:
            if _is_server_error(error):
                raise
            response = getattr(error, "response", None)
            code = getattr(error, "code", None)
            if code is None and response is not None:
                code = response.status_code
            raise PyiCloudFailedLoginException(
                "Invalid email/password combination.", code=code, response=response
            ) from error
        return False

    def _login_with_paused_token(self) -> bool:
        """Attempt an untrusted session-token login for a paused 2FA session."""
        if not self.session.data.get("session_token"):
            return False
        LOGGER.debug(
            "2FA required but pause2FA is enabled; attempting session-token login."
        )
        try:
            self._authenticate_with_token(require_trust=False)
        except PyiCloudAccountLockedException:
            raise
        except PyiCloudAPIResponseException as error:
            if _is_auth_server_error(error):
                _raise_auth_server_error(error)
            LOGGER.debug("Paused session-token login failed; falling back to MFA flow.")
            return False
        except PyiCloudFailedLoginException:
            LOGGER.debug("Paused session-token login failed; falling back to MFA flow.")
            return False
        return True

    def _authenticate_with_token(self, require_trust: bool = True) -> None:
        """Authenticate using session token."""
        self._pcs_granted.clear()
        if not self.session.data.get("session_token"):
            raise PyiCloudFailedLoginException("No session token available")

        try:
            login_data: dict[str, Any] = {
                "accountCountryCode": self.session.data.get("account_country"),
                "dsWebAuthToken": self.session.data.get("session_token"),
                "extended_login": True,
                "trustToken": self.session.data.get("trust_token", ""),
            }

            resp: Response = self.session.post(
                f"{self._setup_endpoint}/accountLogin", json=login_data
            )
            resp.raise_for_status()

            self.data = resp.json()

            self._handle_accept_terms(login_data)

            if require_trust and not self.is_trusted_session:
                raise PyiCloud2FARequiredException(self.account_name, resp)

            # accountLogin returns a fresh webservices map, so derived state has
            # to be refreshed here rather than only in authenticate(). Reached
            # via trust_session() after 2FA, which otherwise leaves
            # `_webservices` holding the reduced map from the pre-2FA login and
            # makes get_webservice_url() raise for services that are present in
            # `self.data`. Deliberately after the trust check, so the paths that
            # raise keep deferring to authenticate()'s own _update_state() and
            # this stays a no-op for them.
            self._update_state()

            self._auth_data = {}
            self._hsa2_boot_context = None
            self._clear_trusted_device_bridge_state()
            self._set_two_factor_delivery_state("unknown")
        except PyiCloudConnectionException:
            # Not a credentials problem; let it through as itself.
            raise
        except (PyiCloudAPIResponseException, HTTPError) as error:
            if _is_auth_server_error(error):
                _raise_auth_server_error(error)
            msg = "Invalid authentication token."
            raise PyiCloudFailedLoginException(msg, error) from error

    def _authenticate_with_credentials_service(self, service: str | None) -> None:
        """Authenticate to a specific service using credentials."""
        login_data: dict[str, Any] = {
            "appName": service,
            "apple_id": self.account_name,
            "password": self._password_raw,
        }

        try:
            self.session.post(f"{self._setup_endpoint}/accountLogin", json=login_data)

            self._handle_accept_terms(login_data)

            self.data = self._validate_token()
        except PyiCloudConnectionException:
            # Not a credentials problem; let it through as itself.
            raise
        except PyiCloudAPIResponseException as error:
            if _is_auth_server_error(error):
                _raise_auth_server_error(error)
            msg = "Invalid email/password combination."
            raise PyiCloudFailedLoginException(msg, error) from error

    def _validate_token(self) -> Any:
        """Checks if the current access token is still valid."""
        LOGGER.debug("Checking session token validity")
        if not self.session.cookies.get("X-APPLE-WEBAUTH-TOKEN"):
            raise PyiCloudAPIResponseException(
                "Missing X-APPLE-WEBAUTH-TOKEN cookie", None
            )
        try:
            req: Response = self.session.post(
                f"{self._setup_endpoint}/validate", data="null"
            )
            LOGGER.debug("Session token is still valid")
            return req.json()
        except PyiCloudConnectionException:
            LOGGER.debug("Could not reach iCloud to check the session token")
            raise
        except PyiCloudAPIResponseException:
            LOGGER.debug("Invalid authentication token")
            raise

    def _get_auth_headers(
        self, overrides: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Build Apple auth headers for IDMS, bridge, and verification requests."""
        return build_auth_headers(
            _AUTH_HEADERS_JSON,
            self._idmsa_endpoint,
            self._home_endpoint,
            self._client_id,
            self.session.data,
            overrides,
        )

    @property
    def session(self) -> PyiCloudSession:
        """Return the session."""
        return self._session

    def _is_mfa_required(self) -> bool:
        """Return whether the current auth state still requires MFA completion."""
        return (
            self.data.get("hsaChallengeRequired", False)
            or not self.is_trusted_session
            or self._requires_mfa
        )

    @property
    def requires_2sa(self) -> bool:
        """Returns True if two-step authentication is required."""
        return (
            self._is_mfa_required()
            and self.data.get("dsInfo", {}).get("hsaVersion", 0) >= 1
        )

    @property
    def requires_2fa(self) -> bool:
        """Returns True if two-factor authentication is required."""
        return self._is_mfa_required() and (
            self.data.get("dsInfo", {}).get("hsaVersion", 0) == 2
            or self._requires_mfa
            or bool(self._auth_data)
        )

    @property
    def is_trusted_session(self) -> bool:
        """Returns True if the session is trusted."""
        return cast(bool, self.data.get("hsaTrustedBrowser", False))

    @property
    def trusted_devices(self) -> list[dict[str, Any]]:
        """Returns devices trusted for two-step authentication."""
        request: Response = self.session.get(
            f"{self._setup_endpoint}/listDevices", params=self.params
        )
        return cast(list[dict[str, Any]], request.json().get("devices"))

    def send_verification_code(self, device: dict[str, Any]) -> bool:
        """Requests that a verification code is sent to the given device."""
        request: Response = self.session.post(
            f"{self._setup_endpoint}/sendVerificationCode",
            params=self.params,
            json=device,
        )
        return cast(bool, request.json().get("success", False))

    def validate_verification_code(self, device: dict[str, Any], code: str) -> bool:
        """Verifies a verification code received on a trusted device."""

        device.update({"verificationCode": code, "trustBrowser": True})

        try:
            self.session.post(
                f"{self._setup_endpoint}/validateVerificationCode",
                params=self.params,
                json=device,
            )
        except PyiCloudAPIResponseException as error:
            if error.code == -21669:
                # Wrong verification code
                return False
            raise

        self.trust_session()

        return not self.requires_2sa

    def _get_mfa_auth_options(self) -> dict[str, Any]:
        """Retrieve auth request options for assertion."""
        # Apple exposes the HSA2 bridge bootstrap in the HTML auth shell.
        # Requesting JSON here tends to collapse the response to the SMS-oriented shape.
        headers = self._get_auth_headers({"Accept": "text/html"})
        try:
            response = self.session.get(self._auth_endpoint, headers=headers)
        except PyiCloudAPIResponseException as error:
            if (
                error.code != AppleAuthError.TWO_FACTOR_REQUIRED
                or error.response is None
                or error.response.headers
                .get("Content-Type", "")
                .split(";")[0]
                .strip()
                .lower()
                != "text/html"
            ):
                raise
            # Apple can return the MFA bootstrap HTML with a challenge status.
            response = error.response

        auth_options: dict[str, Any] = {}
        try:
            response_json = response.json()
        except (AttributeError, TypeError, ValueError):
            response_json = None

        if isinstance(response_json, dict):
            auth_options.update(response_json)
            boot_context = Hsa2BootContext.from_auth_options(auth_options)
        else:
            boot_context = parse_boot_args_html(getattr(response, "text", ""))

        boot_auth_data = boot_context.as_auth_data()
        auth_options.update(boot_auth_data)
        self._hsa2_boot_context = boot_context
        self._clear_trusted_device_bridge_state()
        self._set_two_factor_delivery_state("unknown")

        self._augment_auth_options_from_json(auth_options)

        return auth_options

    def _augment_auth_options_from_json(self, auth_options: dict[str, Any]) -> None:
        """Probe the JSON endpoint for options the HTML shell omitted.

        The probe is skipped when complete WebAuthn options are already present,
        since security-key challenges never use SMS delivery. Otherwise the JSON
        response supplies the WebAuthn options and, when the HTML exposed no
        usable trusted phone number (accounts without trusted devices), the SMS
        options. Phone data from the HTML is never overwritten.
        """
        fsa_challenge = auth_options.get("fsaChallenge")
        if (
            isinstance(fsa_challenge, dict)
            and all(
                fsa_challenge.get(key) for key in ("challenge", "keyHandles", "rpId")
            )
            and auth_options.get("keyNames")
        ):
            return

        try:
            json_response = self.session.get(
                self._auth_endpoint,
                headers=self._get_auth_headers({"Accept": CONTENT_TYPE_JSON}),
            ).json()
        except (
            PyiCloudAPIResponseException,
            PyiCloud2FARequiredException,
            PyiCloudAuthRequiredException,
            TypeError,
            ValueError,
        ):
            return

        if not isinstance(json_response, dict):
            return

        for webauthn_key in ("fsaChallenge", "keyNames"):
            if webauthn_key in json_response:
                auth_options[webauthn_key] = json_response[webauthn_key]

        if self._best_trusted_phone_number(auth_options) is not None:
            return

        # The guard above confirms the HTML shell exposed no usable phone, so
        # JSON phone data can fill the gap without displacing a working number.
        for sms_key in (
            "trustedPhoneNumber",
            "trustedPhoneNumbers",
            "phoneNumberVerification",
        ):
            sms_value = json_response.get(sms_key)
            if sms_value is not None:
                auth_options[sms_key] = sms_value

        if auth_options.get("mode") is None:
            json_mode = json_response.get("mode")
            if json_mode is not None:
                auth_options["mode"] = json_mode

    def _set_two_factor_delivery_state(
        self, method: str, notice: str | None = None
    ) -> None:
        """Track the active MFA delivery route for the current auth challenge."""

        self._two_factor_delivery_method = method
        self._two_factor_delivery_notice = notice
        if method == "unknown":
            self._two_factor_code_requested = False

    def use_existing_trusted_device_code(self) -> None:
        """Validate the next 2FA code as one already shown on a trusted device."""

        self._two_factor_code_requested = False
        self._clear_trusted_device_bridge_state()
        self._set_two_factor_delivery_state("trusted_device")

    def _current_hsa2_boot_context(self) -> Hsa2BootContext:
        """Return the best available HSA2 boot context for the active challenge."""

        if self._hsa2_boot_context is not None:
            return self._hsa2_boot_context

        boot_context = Hsa2BootContext.from_auth_options(self._auth_data)
        self._hsa2_boot_context = boot_context
        return boot_context

    def _supports_trusted_device_bridge(self) -> bool:
        """Return whether Apple's HSA2 boot data prefers the bridge flow."""

        boot_context = self._current_hsa2_boot_context()
        return (
            boot_context.auth_initial_route == "auth/bridge/step"
            and boot_context.has_trusted_devices
            and bool(boot_context.bridge_initiate_data)
        )

    def _can_request_sms_2fa_code(self) -> bool:
        """Return whether SMS delivery is currently available."""

        return (
            self._two_factor_mode() == "sms"
            and self._trusted_phone_number() is not None
        )

    def _request_sms_2fa_code(self, notice: str | None = None) -> bool:
        """Trigger SMS delivery for the current HSA2 challenge."""

        trusted_phone_number = self._trusted_phone_number()
        if not trusted_phone_number:
            raise PyiCloudNoTrustedNumberAvailable()

        data: dict[str, Any] = {
            "phoneNumber": trusted_phone_number.as_phone_number_payload(),
            "mode": "sms",
        }
        headers = self._get_auth_headers({"Accept": CONTENT_TYPE_JSON})

        self.session.put(
            f"{self._auth_endpoint}/verify/phone",
            json=data,
            headers=headers,
        )
        self._clear_trusted_device_bridge_state()
        self._set_two_factor_delivery_state("sms", notice)
        self._two_factor_code_requested = True
        return True

    @property
    def two_factor_delivery_method(self) -> str:
        """Return the current HSA2 delivery method without exposing auth internals."""

        if self._two_factor_delivery_method != "unknown":
            return self._two_factor_delivery_method

        if self._auth_data.get("fsaChallenge") or self.security_key_names:
            return "security_key"

        if self._supports_trusted_device_bridge():
            return "trusted_device"

        if self._two_factor_mode() == "sms":
            return "sms"

        return "unknown"

    @property
    def two_factor_delivery_notice(self) -> str | None:
        """Return an optional user-facing note about the active 2FA delivery path."""

        return self._two_factor_delivery_notice

    @property
    def security_key_names(self) -> list[str] | None:
        """Security key names which can be used for the WebAuthn assertion."""
        return self._auth_data.get("keyNames")

    def _submit_webauthn_assertion_response(self, data: dict[str, Any]) -> None:
        """Submit the WebAuthn assertion response for authentication."""
        headers = self._get_auth_headers({"Accept": CONTENT_TYPE_JSON})

        self.session.post(
            f"{self._auth_endpoint}/verify/security/key", json=data, headers=headers
        )

    def _trusted_phone_number(self) -> TrustedPhoneNumber | None:
        """Return the best available trusted phone number description."""

        return self._best_trusted_phone_number(self._auth_data)

    @staticmethod
    def _best_trusted_phone_number(
        auth_options: Mapping[str, Any],
    ) -> TrustedPhoneNumber | None:
        """Return the best trusted phone number described by auth options."""

        trusted_phone_number = TrustedPhoneNumber.from_mapping(
            auth_options.get("trustedPhoneNumber")
        )
        if trusted_phone_number is not None:
            return trusted_phone_number

        verification_number = PhoneNumberVerification.from_mapping(
            auth_options.get("phoneNumberVerification")
        ).best_trusted_phone_number()
        if verification_number is not None:
            return verification_number

        trusted_phone_numbers = auth_options.get("trustedPhoneNumbers")
        if isinstance(trusted_phone_numbers, list):
            for entry in trusted_phone_numbers:
                phone_number = TrustedPhoneNumber.from_mapping(entry)
                if phone_number is not None:
                    return phone_number
        return None

    def _two_factor_mode(self) -> str | None:
        """Return the current 2FA delivery mode reported by Apple."""

        mode = self._auth_data.get("mode")
        if isinstance(mode, str):
            return mode

        trusted_phone_number = self._trusted_phone_number()
        if trusted_phone_number is None:
            return None

        return trusted_phone_number.push_mode

    def request_2fa_code(self) -> bool:
        """Trigger the active HSA2 delivery route for the current challenge."""

        if self._auth_data.get("fsaChallenge") or self.security_key_names:
            self._set_two_factor_delivery_state("security_key")
            return False

        if self._two_factor_code_requested:
            LOGGER.debug(
                "2FA code delivery for the current challenge is already in flight."
            )
            return True

        self._clear_trusted_device_bridge_state()

        if self._supports_trusted_device_bridge():
            self._two_factor_code_requested = True
            try:
                self._trusted_device_bridge_state = self._trusted_device_bridge.start(
                    session=self.session,
                    auth_endpoint=self._auth_endpoint,
                    headers=self._get_auth_headers({"Accept": CONTENT_TYPE_JSON}),
                    boot_context=self._current_hsa2_boot_context(),
                    user_agent=cast(
                        str,
                        self.session.headers.get("User-Agent", _HEADERS["User-Agent"]),
                    ),
                )
                self._set_two_factor_delivery_state("trusted_device")
                return True
            except PyiCloudTrustedDevicePromptException:
                self._two_factor_code_requested = False
                LOGGER.debug(
                    "Trusted-device bridge bootstrap failed; falling back to "
                    "SMS when available.",
                    exc_info=True,
                )
                if self._can_request_sms_2fa_code():
                    return self._request_sms_2fa_code(
                        notice="Trusted-device prompt failed; falling back to SMS."
                    )
                raise
            except BaseException:
                self._two_factor_code_requested = False
                raise

        if self._can_request_sms_2fa_code():
            return self._request_sms_2fa_code()

        return False

    @property
    def fido2_devices(self) -> list[CtapHidDevice]:
        """List the available FIDO2 devices."""
        return list(CtapHidDevice.list_devices())

    def confirm_security_key(
        self,
        device: CtapHidDevice | None = None,
        *,
        event: Event | None = None,
    ) -> None:
        """Conduct the WebAuthn assertion ceremony with user's FIDO2 device.

        The call blocks until the security key is touched. Set ``event`` from
        another thread to stop waiting; when the wait is aborted through it, a
        ``PyiCloudSecurityKeyTimeoutException`` is raised. Missing challenge
        data raises ``PyiCloudAPIResponseException``; no available device or
        any other failure of the ceremony raises
        ``PyiCloudSecurityKeyException``. The security key exceptions derive
        from ``PyiCloudException``, with the underlying fido2 error chained
        as ``__cause__``.
        """
        fsa: dict[str, Any] = self._auth_data.get("fsaChallenge", {})
        try:
            challenge = fsa["challenge"]
            allowed_credentials = fsa["keyHandles"]
            rp_id = fsa["rpId"]
        except KeyError as error:
            raise PyiCloudAPIResponseException(
                "Missing WebAuthn challenge data"
            ) from error

        if not device:
            devices: list[CtapHidDevice] = list(CtapHidDevice.list_devices())

            if not devices:
                raise PyiCloudSecurityKeyException("No FIDO2 devices found")

            device = devices[0]

        client = Fido2Client(
            device,
            client_data_collector=DefaultClientDataCollector("https://apple.com"),
        )
        credentials: list[PublicKeyCredentialDescriptor] = [
            PublicKeyCredentialDescriptor(
                id=b64url_decode(cred_id), type=PublicKeyCredentialType("public-key")
            )
            for cred_id in allowed_credentials
        ]
        assertion_options = PublicKeyCredentialRequestOptions(
            challenge=b64url_decode(challenge),
            rp_id=rp_id,
            allow_credentials=credentials,
            user_verification=UserVerificationRequirement("discouraged"),
        )
        try:
            result: AuthenticationResponse = client.get_assertion(
                assertion_options, event=event
            ).get_response(0)
        except ClientError as error:
            if (
                error.code == ClientError.ERR.TIMEOUT
                and event is not None
                and event.is_set()
            ):
                raise PyiCloudSecurityKeyTimeoutException(
                    "Security key confirmation was cancelled or timed out "
                    "before the key was touched"
                ) from error
            raise PyiCloudSecurityKeyException(
                "Security key confirmation failed"
            ) from error

        self._submit_webauthn_assertion_response({
            "challenge": challenge,
            "clientData": b64_encode(result.response.client_data),
            "signatureData": b64_encode(result.response.signature),
            "authenticatorData": b64_encode(result.response.authenticator_data),
            "userHandle": b64_encode(result.response.user_handle)
            if result.response.user_handle
            else None,
            "credentialID": b64_encode(result.raw_id),
            "rpId": rp_id,
        })

        self.trust_session()

    def _check_pcs_consent(self) -> dict[str, Any]:
        """Check if the user has consented to PCS access."""
        LOGGER.debug("Querying web access state")
        resp = self.session.post(
            f"{self._setup_endpoint}/requestWebAccessState", params=self.params
        ).json()

        return cast(dict[str, Any], resp)

    def _send_pcs_request(
        self, app_name: str, derived_from_user_action: bool
    ) -> dict[str, Any]:
        """Send a request to the PCS endpoint to check the status of PCS access."""
        LOGGER.debug("Querying PCS status")

        return cast(
            dict[str, Any],
            self.session.post(
                f"{self._setup_endpoint}/requestPCS",
                json={
                    "appName": app_name,
                    "derivedFromUserAction": derived_from_user_action,
                },
                params=self.params,
            ).json(),
        )

    def _request_pcs_for_service(self, app_name: str) -> None:
        """Reuse successful PCS queries for a service for up to six hours."""
        granted_at = self._pcs_granted.get(app_name)
        if granted_at is not None and time.monotonic() - granted_at < PCS_GRANT_TTL:
            return
        self._pcs_granted.pop(app_name, None)
        _check_pcs_resp: dict[str, Any] = self._check_pcs_consent()

        if not _check_pcs_resp.get("isICDRSDisabled", False):
            LOGGER.debug("Skipping PCS request because Apple reports ICDRS is enabled")
            self._pcs_granted[app_name] = time.monotonic()
            return

        if not _check_pcs_resp.get("isDeviceConsentedForPCS", True):
            LOGGER.debug("Requesting PCS consent")

            consent_resp = self.session.post(
                f"{self._setup_endpoint}/enableDeviceConsentForPCS", params=self.params
            ).json()

            if not consent_resp.get("isDeviceConsentNotificationSent"):
                raise PyiCloudAPIResponseException(PCS_ACCESS_ERROR)

        LOGGER.debug("Waiting for PCS consent")
        for _ in range(PCS_MAX_RETRIES):
            if _check_pcs_resp.get("isDeviceConsentedForPCS", True):
                LOGGER.debug("PCS consent granted")
                break

            LOGGER.debug("PCS consent not granted yet, waiting...")
            time.sleep(PCS_SLEEP_TIME)
            _check_pcs_resp = self._check_pcs_consent()

        for attempt in range(PCS_MAX_RETRIES):
            resp: dict[str, Any] = self._send_pcs_request(
                app_name,
                derived_from_user_action=attempt == 0,
            )

            if resp["status"] == "success":
                LOGGER.debug("PCS access was granted")
                self._pcs_granted[app_name] = time.monotonic()
                return

            if resp["message"] in (
                "Requested the device to upload cookies.",
                "Cookies not available yet on server.",
            ):
                LOGGER.debug("PCS access couldn't be obtained: %s", resp["message"])
                time.sleep(PCS_SLEEP_TIME)
            else:
                LOGGER.error("Unknown PCS state: %s", resp["message"])
                raise PyiCloudAPIResponseException(PCS_ACCESS_ERROR)

        LOGGER.error("PCS retries exhausted: %s", resp["message"])
        raise PyiCloudPCSTimeoutException(PCS_ACCESS_ERROR)

    def validate_2fa_code(self, code: str) -> bool:
        """Verifies a verification code received via Apple's 2FA system (HSA2).

        A bridge challenge is single-use: a rejected code, a consumed
        challenge, or an ambiguous transport failure retires it and raises
        ``PyiCloudTrustedDeviceChallengeRequiredException`` so callers request
        a fresh code instead of falling back to the legacy verifier.
        """
        bridge_state = self._trusted_device_bridge_state
        bridge_active = (
            bridge_state is not None
            and not bridge_state.uses_legacy_trusted_device_verifier
        )
        if not bridge_active:
            # SMS and deliberately selected legacy routes do not keep a
            # reusable bridge challenge.
            self._two_factor_code_requested = False
        try:
            if self.two_factor_delivery_method == "sms":
                self._validate_sms_code(code)
            elif bridge_active:
                assert bridge_state is not None
                self._validate_bridge_code(code, bridge_state)
            else:
                self._validate_trusted_device_code(code)
        except KeyboardInterrupt:
            # The interrupt may have landed after Apple accepted the step-2
            # POST, so the captured challenge is not safe to replay.
            self._discard_bridge_challenge(bridge_state)
            raise
        except (
            PyiCloudTrustedDeviceVerificationException,
            PyiCloudConnectionException,
        ):
            # A legacy-routed bridge POST can fail at transport while its
            # websocket is still open; retire the challenge instead of
            # leaking it. Bridge-path exits above already cleared the state.
            self._clear_trusted_device_bridge_state()
            raise
        except (PyiCloudAPIResponseException, PyiCloud2FARequiredException):
            # A legacy-routed bridge challenge is spent once the verifier
            # rejects the code; close it instead of leaking the socket.
            self._discard_bridge_challenge(bridge_state)
            LOGGER.error("Code verification failed.")
            return False
        except Exception:
            # Unexpected failures (e.g. a malformed push frame decoding to a
            # ValueError) can escape after Apple accepted the step-2 POST.
            # Retire the challenge instead of leaking the websocket or let
            # request_2fa_code() skip the replacement it would report.
            self._discard_bridge_challenge(bridge_state)
            raise

        if bridge_state is not None:
            self._clear_trusted_device_bridge_state()
        self._two_factor_code_requested = False
        LOGGER.debug("Code verification successful.")

        self.trust_session()
        return not self.requires_2sa

    def _validate_bridge_code(
        self, code: str, bridge_state: TrustedDeviceBridgeState
    ) -> None:
        """Verify a code against one single-use bridge challenge."""

        try:
            verified = self._trusted_device_bridge.validate_code(
                session=self.session,
                auth_endpoint=self._auth_endpoint,
                headers=self._get_auth_headers({"Accept": CONTENT_TYPE_JSON}),
                bridge_state=bridge_state,
                code=code,
            )
        except (
            PyiCloudAPIResponseException,
            PyiCloud2FARequiredException,
        ) as error:
            # The challenge cannot be reused: it was consumed, the rejected
            # code advanced the protocol, or a transport failure leaves it
            # ambiguous whether Apple accepted the step-2 POST. request_raw()
            # also raises a plain API exception for non-connection transport
            # faults, and answering False would let the next retry fall back
            # to the legacy verifier. Retire the challenge and ask the caller
            # for a fresh code instead of replaying it. Preserving retries for
            # proven pre-transmission failures is tracked in issue #557.
            self._clear_trusted_device_bridge_state()
            raise PyiCloudTrustedDeviceChallengeRequiredException(
                f"{error}; request a new verification code"
            ) from error
        if not verified:
            # The rejected code consumed the challenge: the bridge has
            # advanced past step 2 and cannot verify another code.
            self._clear_trusted_device_bridge_state()
            raise PyiCloudTrustedDeviceChallengeRequiredException(
                "Code verification failed; request a new verification code"
            )

    def _discard_bridge_challenge(
        self, bridge_state: TrustedDeviceBridgeState | None
    ) -> None:
        """Close the captured bridge challenge when one is still held."""

        if bridge_state is None:
            return
        if self._trusted_device_bridge_state is bridge_state:
            self._clear_trusted_device_bridge_state()
        else:
            self._trusted_device_bridge.close(bridge_state)

    def _validate_trusted_device_code(self, code: str) -> None:
        """Verifies a verification code received via Apple's legacy device endpoint."""

        data: dict[str, Any] = {"securityCode": {"code": code}}
        headers: dict[str, Any] = self._get_auth_headers({"Accept": CONTENT_TYPE_JSON})
        try:
            self.session.post(
                f"{self._auth_endpoint}/verify/trusteddevice/securitycode",
                json=data,
                headers=headers,
            )
        except (PyiCloudAPIResponseException, PyiCloud2FARequiredException) as error:
            # For `_W` bridge challenges Apple accepts the code but still answers
            # 409; the body's `securityCode.valid` flag is the real verdict. The
            # session raises an HSA2 409 as PyiCloud2FARequiredException.
            if not self._is_accepted_security_code_conflict(error.response):
                raise
            LOGGER.debug(
                "Apple accepted the trusted-device code with a 409 response; "
                "continuing to session trust."
            )

    @staticmethod
    def _is_accepted_security_code_conflict(response: Response | None) -> bool:
        """Return whether a 409 verify response reports the code as valid."""

        return accepted_security_code_conflict(response)

    @staticmethod
    def _is_accepted_security_code_repair(response: Response | None) -> bool:
        """Return whether a 412 verify response opened a repair session."""

        return accepted_security_code_repair(response)

    def _validate_sms_code(self, code: str) -> None:
        """Verifies a verification code received via Apple's SMS system."""
        trusted_phone_number = self._trusted_phone_number()
        if not trusted_phone_number:
            raise PyiCloudNoTrustedNumberAvailable()

        data: dict[str, Any] = {
            "phoneNumber": trusted_phone_number.as_phone_number_payload(),
            "securityCode": {"code": code},
            "mode": trusted_phone_number.push_mode or "sms",
        }
        headers: dict[str, Any] = self._get_auth_headers({
            "Accept": f"{CONTENT_TYPE_JSON}, {CONTENT_TYPE_TEXT}"
        })

        try:
            self.session.post(
                f"{self._auth_endpoint}/verify/phone/securitycode",
                json=data,
                headers=headers,
            )
        except (PyiCloudAPIResponseException, PyiCloud2FARequiredException) as error:
            # Apple accepts the SMS code but still answers 409; the body's
            # `securityCode.valid` flag is the real verdict. The session raises
            # an HSA2 409 as PyiCloud2FARequiredException. With pending account
            # repair it answers 412 instead.
            if not (
                self._is_accepted_security_code_conflict(error.response)
                or self._is_accepted_security_code_repair(error.response)
            ):
                raise
            LOGGER.debug(
                "Apple accepted the SMS code with a 409 or 412 response; "
                "continuing to session trust."
            )

    def trust_session(self) -> bool:
        """Request session trust to avoid user log in going forward."""
        self._requires_mfa = False

        headers: dict[str, Any] = self._get_auth_headers()

        try:
            self.session.get(
                f"{self._auth_endpoint}/2sv/trust",
                headers=headers,
            )
            self._authenticate_with_token()
            LOGGER.debug("Session trust successful.")
            return True
        except PyiCloudConnectionException:
            # Apple never answered, so the session was not refused.
            raise
        except PyiCloudAPIResponseException as error:
            if _is_auth_server_error(error):
                _raise_auth_server_error(error)
            LOGGER.error("Session trust failed.")
            return False
        except PyiCloud2FARequiredException:
            LOGGER.error("Session trust failed.")
            return False

    @property
    def webservices(self) -> dict[str, dict[str, Any]] | None:
        """Return the webservices map resolved during authentication."""
        return self._webservices

    @webservices.setter
    def webservices(self, value: dict[str, dict[str, Any]]) -> None:
        """Set the webservices map (used when hydrating from session probes)."""
        self._webservices = value

    def _optional_webservice_url(self, ws_key: str) -> str | None:
        """Return a webservice URL, or None when the account does not offer it.

        Apple adds and withdraws hosts over time, so a service that can work
        without a particular endpoint should degrade that feature rather than
        fail to construct at all.
        """

        try:
            return self.get_webservice_url(ws_key)
        except PyiCloudServiceNotActivatedException:
            return None

    def get_webservice_url(self, ws_key: str) -> str:
        """Get webservice URL, raise an exception if not exists."""
        # The map is Apple's JSON, and the `webservices` setter takes it
        # unvalidated, so nothing guarantees either level is really a mapping.
        # Checking rather than trusting the annotation keeps every shape
        # arriving here as one library exception instead of an AttributeError.
        webservices: Any = self._webservices
        entry: Any = (
            webservices.get(ws_key) if isinstance(webservices, Mapping) else None
        )
        if entry is None:
            raise PyiCloudServiceNotActivatedException(
                f"Webservice not available: {ws_key}"
            )

        # Apple sometimes advertises a key with an empty entry -- `schoolwork:
        # {}` is a live example. Indexing ["url"] there raised a bare
        # KeyError('url'), which is not a PyiCloudException and names neither
        # the service nor the reason, so callers could not handle it and users
        # could not act on it. An entry without a usable url means the same
        # thing to a caller as one that was never advertised.
        url: Any = entry.get("url") if isinstance(entry, Mapping) else None
        if not isinstance(url, str) or not url.strip():
            raise PyiCloudServiceNotActivatedException(
                f"Webservice not available: {ws_key} "
                "(Apple advertised it without a usable url)"
            )

        try:
            endpoint = urlparse(url)
            secure = endpoint.scheme.lower() == "https" and bool(endpoint.hostname)
        except ValueError:
            secure = False
        if not secure:
            raise PyiCloudServiceNotActivatedException(
                f"Webservice not available: {ws_key} (expected an HTTPS endpoint)"
            )
        return url

    @property
    def devices(self) -> FindMyiPhoneServiceManager:
        """Returns all devices.

        The manager is built lazily from this account's Find My webservice.
        It starts a background monitor only when ``refresh_interval`` is a
        positive number; ``locate`` decides whether its automatic refreshes
        ask the devices to report their location.
        """
        if not self._devices:
            try:
                self._devices = FindMyiPhoneServiceManager(
                    service_root=self.get_webservice_url("findme"),
                    token_endpoint=self._setup_endpoint,
                    session=self.session,
                    params=self.params,
                    with_family=self._with_family,
                    refresh_interval=self._refresh_interval,
                    family_poll_delay=self._family_poll_delay,
                    family_poll_max_retries=self._family_poll_max_retries,
                    locate=self._locate,
                )
            except PyiCloudServiceNotActivatedException as error:
                raise PyiCloudServiceUnavailable(
                    "Find My iPhone service not available"
                ) from error
        return self._devices

    def stop_monitoring(self) -> None:
        """Stop the Find My background monitor, if the manager exists.

        This never builds the manager or makes a request, so it is safe during
        cleanup of a rejected session. Repeated calls are harmless.
        """
        if self._devices is None:
            return

        self._devices.monitor.stop()

    def start_monitoring(self) -> None:
        """Start the Find My background monitor."""
        if self._devices is None:
            return

        self._devices.monitor.start()

    def is_monitoring(self) -> bool:
        """Check if the Find My background monitor is currently running."""

        if self._devices is None:
            return False

        return self._devices.monitor.is_running()

    @property
    def hidemyemail(self) -> HideMyEmailService:
        """Gets the 'HME' service."""
        if not self._hidemyemail:
            service_root: str = self.get_webservice_url("premiummailsettings")
            try:
                self._hidemyemail = HideMyEmailService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Hide My Email service not available"
                ) from error
        return self._hidemyemail

    @property
    def iphone(self) -> AppleDevice:
        """Returns the iPhone."""
        return self.devices[0]

    @property
    def account(self) -> AccountService:
        """Gets the 'Account' service."""
        if not self._account:
            service_root: str = self.get_webservice_url("account")
            try:
                self._account = AccountService(
                    service_root=service_root,
                    session=self.session,
                    china_mainland=self._is_china_mainland,
                    params=self.params,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Account service not available"
                ) from error
        return self._account

    @property
    def files(self) -> UbiquityService:
        """Gets the 'File' service."""
        if not self._files:
            service_root: str = self.get_webservice_url("ubiquity")
            try:
                self._files = UbiquityService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                )
            except PyiCloudAPIResponseException as error:
                if error.reason == "Account migrated":
                    raise PyiCloudServiceUnavailable(
                        "Files service not available use `api.drive` instead"
                    ) from error
                raise PyiCloudServiceUnavailable(
                    "Files service not available"
                ) from error
        return self._files

    @property
    def photos(self) -> PhotosService:
        """Gets the 'Photo' service."""
        self._request_pcs_for_service("photos")

        if not self._photos:
            service_root: str = self.get_webservice_url("ckdatabasews")
            # Only ckdatabasews is load-bearing here. The upload hosts and the
            # legacy shared-streams host each power one feature, so a missing
            # one disables that feature rather than the whole service: Apple has
            # already withdrawn what uploadimagews points at and may stop
            # advertising it, and not every account advertises the others.
            shared_streams_url: str | None = self._optional_webservice_url(
                "sharedstreams"
            )
            upload_url: str | None = self._optional_webservice_url("uploadimagews")
            photos_upload_url: str | None = self._optional_webservice_url(
                "photosupload"
            )
            self.params["dsid"] = self.data["dsInfo"]["dsid"]

            try:
                self._photos = PhotosService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                    upload_url=upload_url,
                    shared_streams_url=shared_streams_url,
                    photos_upload_url=photos_upload_url,
                    upload_hydration_timeout=self._upload_hydration_timeout,
                    upload_hydration_interval=self._upload_hydration_interval,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Photos service not available"
                ) from error
        return self._photos

    @property
    def calendar(self) -> CalendarService:
        """Gets the 'Calendar' service."""
        if not self._calendar:
            service_root: str = self.get_webservice_url("calendar")
            try:
                self._calendar = CalendarService(
                    service_root=service_root, session=self.session, params=self.params
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Calendar service not available"
                ) from error
        return self._calendar

    @property
    def contacts(self) -> ContactsService:
        """Gets the 'Contacts' service."""
        if not self._contacts:
            service_root: str = self.get_webservice_url("contacts")
            try:
                self._contacts = ContactsService(
                    service_root=service_root, session=self.session, params=self.params
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Contacts service not available"
                ) from error
        return self._contacts

    @property
    def reminders(self) -> RemindersService:
        """Gets the 'Reminders' service."""
        self._request_pcs_for_service("reminders")

        if not self._reminders:
            try:
                service_root: str = self.get_webservice_url("ckdatabasews")
                self._reminders = RemindersService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                    cloudkit_validation_extra=self._cloudkit_validation_extra,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Reminders service not available"
                ) from error
        return self._reminders

    @property
    def drive(self) -> DriveService:
        """Gets the 'Drive' service."""
        self._request_pcs_for_service("iclouddrive")

        if not self._drive:
            try:
                self._drive = DriveService(
                    service_root=self.get_webservice_url("drivews"),
                    document_root=self.get_webservice_url("docws"),
                    session=self.session,
                    params=self.params,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Drive service not available"
                ) from error
        return self._drive

    @property
    def notes(self) -> NotesService:
        """Gets the 'Notes' service."""
        # The PCS appName for Notes is "notes3"; "notes" is rejected by the
        # server with "Unknown app requested".
        self._request_pcs_for_service("notes3")

        if not self._notes:
            try:
                service_root: str = self.get_webservice_url("ckdatabasews")
                self._notes = NotesService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                    cloudkit_validation_extra=self._cloudkit_validation_extra,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Notes service not available"
                ) from error
        return self._notes

    @property
    def invites(self) -> InvitesService:
        """Gets the 'Invites' service."""
        if not self._invites:
            try:
                service_root: str = self.get_webservice_url("ckdatabasews")
                self._invites = InvitesService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                    cloudkit_validation_extra=self._cloudkit_validation_extra,
                )
            except PyiCloudAPIResponseException as error:
                raise PyiCloudServiceUnavailable(
                    "Invites service not available"
                ) from error
        return self._invites

    @property
    def mail(self) -> MailService:
        """Experimental Mail reads and explicit writes via the discovered gateway."""
        if self._mail is None:
            service_root: str = self.get_webservice_url("mccgateway")
            settings_root = self._optional_webservice_url("mcc")
            try:
                self._mail = MailService(
                    service_root=service_root,
                    session=self.session,
                    params=self.params,
                    settings_root=settings_root,
                )
            except ValueError as error:
                # A discovered URL Mail's stricter validation rejects (query,
                # fragment, or credentials) is an unusable endpoint, not a
                # caller error: surface it as the library's own exception.
                raise PyiCloudServiceUnavailable(
                    "Mail service not available"
                ) from error
        return self._mail

    @property
    def account_name(self) -> str:
        """Retrieves the account name associated with the Apple ID."""

        return self._apple_id

    def __str__(self) -> str:
        """Return a concise human-readable service description."""
        return f"iCloud API: {self.account_name}"

    def __repr__(self) -> str:
        """Mirror ``__str__`` for interactive inspection."""
        return f"<{self}>"
