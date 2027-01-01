"""
Test the PyiCloudService and PyiCloudSession classes."""

# pylint: disable=protected-access

import base64
import json
import logging
from pathlib import Path
import secrets
import tempfile
from threading import Event
from typing import Any, cast
from unittest.mock import MagicMock, mock_open, patch

from fido2.client import ClientError
from fido2.hid import CtapHidDevice
import pytest
import requests
from requests import HTTPError, Response

from pyicloud import PyiCloudService
import pyicloud.base
from pyicloud.const import AppleAuthError
from pyicloud.cookie_jar import PyiCloudCookieJar
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAcceptTermsException,
    PyiCloudAccountLockedException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudEndpointGoneException,
    PyiCloudFailedLoginException,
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
    TrustedDeviceBridgeBootstrapper,
    TrustedDeviceBridgeState,
    _hex_to_b64,
)
from pyicloud.services.calendar import CalendarService
from pyicloud.services.contacts import ContactsService
from pyicloud.services.hidemyemail import HideMyEmailService
from pyicloud.services.notes import NotesService
from pyicloud.services.photos import (
    UPLOAD_HYDRATION_INTERVAL,
    UPLOAD_HYDRATION_TIMEOUT,
    PhotosService,
)
from pyicloud.services.reminders import RemindersService
from pyicloud.services.ubiquity import UbiquityService
from pyicloud.session import PyiCloudSession, describe_endpoint
from pyicloud.utils import b64_encode
from tests.const import LOGIN_2FA, LOGIN_WORKING
from tests.test_hsa2_bridge import (
    _boot_context,
    _encode_channel_subscription_response,
    _encode_connection_response,
    _encode_push_message,
    _FakePrivateKey,
    _FakeWebSocket,
    _response,
)


def test_authenticate_with_force_refresh(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the authenticate method with force_refresh=True."""
    with (
        patch("pyicloud.base.PyiCloudSession.post") as mock_post_response,
        patch("pyicloud.base.PyiCloudService._validate_token") as validate_token,
    ):
        pyicloud_service.session._data = {"session_token": "valid_token"}
        mock_post_response.json.return_value = {
            "apps": {"test_service": {"canLaunchWithOneFactor": True}},
            "status": "success",
        }
        pyicloud_service.data = {
            "apps": {"test_service": {"canLaunchWithOneFactor": True}}
        }
        validate_token = MagicMock(
            return_value={
                "status": "success",
                "dsInfo": {"hsaVersion": 1},
                "webservices": "TestWebservices",
            }
        )
        monkeypatch.setattr(pyicloud_service, "_validate_token", validate_token)
        pyicloud_service.authenticate(force_refresh=True, service="test_service")
        mock_post_response.assert_called_once()
        validate_token.assert_called_once()


def test_constructor_accepts_positional_refresh_interval() -> None:
    """refresh_interval stays positional-compatible with upstream."""
    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch("pyicloud.PyiCloudService._setup_cookie_directory") as mock_setup_dir,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        mock_authenticate.return_value = None
        mock_setup_dir.return_value = "/tmp/pyicloud/cookies"

        service = PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            None,
            True,
            None,
            True,
            False,
            False,
            30.0,
        )

        assert service._refresh_interval == 30.0


def test_constructor_skips_authentication_when_requested() -> None:
    """authenticate=False should not trigger login during construction."""
    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch("pyicloud.base.get_password_from_keyring") as get_from_keyring,
        patch("pyicloud.PyiCloudService._setup_cookie_directory") as mock_setup_dir,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        mock_setup_dir.return_value = "/tmp/pyicloud/cookies"

        PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            authenticate=False,
        )

        mock_authenticate.assert_not_called()
        get_from_keyring.assert_not_called()


def test_constructor_normalizes_account_name() -> None:
    """Whitespace and case are stripped from the Apple Account identifier."""
    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch(
            "pyicloud.base.get_password_from_keyring", return_value="secret"
        ) as get_from_keyring,
        patch(
            "pyicloud.PyiCloudService._setup_cookie_directory",
            return_value="/tmp/pyicloud/cookies",
        ),
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        service = PyiCloudService("  Tim@Example.COM ")

    assert service.account_name == "tim@example.com"
    get_from_keyring.assert_called_once_with("tim@example.com")
    mock_authenticate.assert_called_once()


def test_china_mainland_uses_global_idmsa_and_cn_icloud_endpoints() -> None:
    """China mainland accounts use global IDMS auth and China iCloud services."""
    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch("pyicloud.PyiCloudService._setup_cookie_directory") as mock_setup_dir,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        mock_setup_dir.return_value = "/tmp/pyicloud/cookies"

        service = PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            china_mainland=True,
            authenticate=False,
        )

    assert service._idmsa_endpoint == "https://idmsa.apple.com"
    assert service._auth_endpoint == "https://idmsa.apple.com/appleauth/auth"
    assert service._home_endpoint == "https://www.icloud.com.cn"
    assert service._setup_endpoint == "https://setup.icloud.com.cn/setup/ws/1"
    assert (
        service._get_auth_headers()["X-Apple-OAuth-Redirect-URI"]
        == "https://www.icloud.com.cn"
    )
    mock_authenticate.assert_not_called()


def test_constructor_accepts_keyword_only_cloudkit_validation_extra() -> None:
    """cloudkit_validation_extra remains a keyword-only escape hatch."""
    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch("pyicloud.PyiCloudService._setup_cookie_directory") as mock_setup_dir,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        mock_authenticate.return_value = None
        mock_setup_dir.return_value = "/tmp/pyicloud/cookies"

        service = PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            cloudkit_validation_extra="ignore",
        )

        assert service._cloudkit_validation_extra == "ignore"


def test_constructor_stores_locate_for_findmyiphone() -> None:
    """locate defaults to a passive manager and honors overrides."""
    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch("pyicloud.PyiCloudService._setup_cookie_directory") as mock_setup_dir,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        mock_authenticate.return_value = None
        mock_setup_dir.return_value = "/tmp/pyicloud/cookies"

        default_service = PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            authenticate=False,
        )
        locating_service = PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            authenticate=False,
            locate=True,
        )

    assert default_service._locate is False
    assert locating_service._locate is True


def test_authenticate_with_missing_token(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the authenticate method with missing session_token."""
    with (
        patch("pyicloud.base.PyiCloudSession.get") as mock_get_response,
        patch("pyicloud.base.PyiCloudSession.post") as mock_post_response,
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=[PyiCloudFailedLoginException("a"), None],
        ) as mock_authenticate_with_token,
    ):
        mock_post_response.return_value.json.side_effect = [
            {
                "salt": "U29tZVNhbHQ=",
                "b": "U29tZUJ5dGVz",
                "c": "TestC",
                "protocol": "s2k",
                "iteration": 1000,
                "dsInfo": {"hsaVersion": 1},
                "hsaChallengeRequired": False,
                "webservices": "TestWebservices",
            },
            None,
        ]
        monkeypatch.setattr(pyicloud_service.session, "post", mock_post_response)
        pyicloud_service.session._data = {}
        pyicloud_service.params = {}
        pyicloud_service.authenticate()
        assert mock_get_response.call_count == 1
        assert mock_post_response.call_count == 2
        assert mock_authenticate_with_token.call_count == 2


def test_authenticate_retries_srp_when_cached_session_requires_reauth(
    pyicloud_service: PyiCloudService,
) -> None:
    """A rejected cached session should fall back to the password flow."""
    reauth_required = PyiCloudAuthRequiredException("test@example.com", MagicMock())

    with (
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=[reauth_required, None],
        ) as mock_authenticate_with_token,
        patch.object(
            pyicloud_service, "_srp_authentication"
        ) as mock_srp_authentication,
    ):
        pyicloud_service._authenticate()

    mock_srp_authentication.assert_called_once_with(pause_2fa=False)
    assert mock_authenticate_with_token.call_count == 2


def test_cached_session_reauth_is_treated_as_cache_miss(
    pyicloud_service: PyiCloudService,
) -> None:
    """A cached session requiring reauth should fall back to fresh login."""
    pyicloud_service.session._data = {"session_token": "cached-token"}
    reauth_required = PyiCloudAuthRequiredException("test@example.com", MagicMock())

    with patch.object(pyicloud_service, "_validate_token", side_effect=reauth_required):
        assert pyicloud_service._try_reuse_cached_session(False, False) is False


def _auth_5xx(status: int = 503) -> PyiCloudAPIResponseException:
    """Build an Apple 5xx API error with its HTTP response attached."""
    response = MagicMock(spec=Response)
    response.status_code = status
    response.text = f"server error {status}"
    return PyiCloudAPIResponseException("upstream error", status, response)


def test_cached_session_server_error_is_not_a_cache_miss(
    pyicloud_service: PyiCloudService,
) -> None:
    """A 5xx from /validate must not trigger a full reauthentication storm."""
    pyicloud_service.session._data = {"session_token": "cached-token"}
    error = _auth_5xx()

    with (
        patch.object(pyicloud_service, "_validate_token", side_effect=error),
        pytest.raises(PyiCloudAPIResponseException) as excinfo,
    ):
        pyicloud_service._try_reuse_cached_session(False, False)
    assert excinfo.value.code == 503
    assert excinfo.value.__cause__ is error


def test_unreachable_icloud_does_not_discard_cached_session(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage during /validate must not start a new login.

    No answer came back, so the cached session may still be good. Signing in
    again could make Apple ask for a verification code.
    """
    pyicloud_service.session._data = {"session_token": "cached-token"}
    error = PyiCloudConnectionException("Request failed to iCloud")
    login = MagicMock()
    monkeypatch.setattr(
        pyicloud_service, "_validate_token", MagicMock(side_effect=error)
    )
    monkeypatch.setattr(pyicloud_service, "_authenticate", login)

    with pytest.raises(PyiCloudConnectionException) as excinfo:
        pyicloud_service.authenticate()
    assert excinfo.value is error
    login.assert_not_called()
    assert pyicloud_service.session.data["session_token"] == "cached-token"


def test_cached_session_connection_error_is_not_a_cache_miss(
    pyicloud_service: PyiCloudService, caplog: pytest.LogCaptureFixture
) -> None:
    """A connection failure during /validate must reach the caller unchanged."""
    pyicloud_service.session._data = {"session_token": "cached-token"}
    error = PyiCloudConnectionException("Request failed to iCloud")

    with (
        caplog.at_level(logging.DEBUG, logger="pyicloud.base"),
        patch.object(pyicloud_service, "_validate_token", side_effect=error),
        pytest.raises(PyiCloudConnectionException) as excinfo,
    ):
        pyicloud_service._try_reuse_cached_session(False, False)
    assert excinfo.value is error
    assert "keeping the cached session" in caplog.text
    assert "will log in from scratch" not in caplog.text


@pytest.mark.parametrize("status", [500, 502, 503])
def test_account_login_server_error_is_not_failed_token(
    pyicloud_service: PyiCloudService, status: int
) -> None:
    """An Apple outage on /accountLogin is not an invalid cached token."""
    pyicloud_service.session._data = {"session_token": "cached-token"}
    error = _auth_5xx(status)

    with (
        patch.object(pyicloud_service.session, "post", side_effect=error),
        pytest.raises(PyiCloudAPIResponseException) as excinfo,
    ):
        pyicloud_service._authenticate_with_token()
    assert not isinstance(excinfo.value, PyiCloudFailedLoginException)
    assert excinfo.value.code == status
    assert excinfo.value.__cause__ is error


@pytest.mark.parametrize("status", [500, 502, 503])
def test_service_login_server_error_is_not_bad_credentials(
    pyicloud_service: PyiCloudService, status: int
) -> None:
    """An Apple outage on service login is not a rejected password."""
    pyicloud_service._password_raw = "password"
    error = _auth_5xx(status)

    with (
        patch.object(pyicloud_service.session, "post", side_effect=error),
        pytest.raises(PyiCloudAPIResponseException) as excinfo,
    ):
        pyicloud_service._authenticate_with_credentials_service("photos")
    assert not isinstance(excinfo.value, PyiCloudFailedLoginException)
    assert excinfo.value.code == status
    assert excinfo.value.__cause__ is error


def test_account_login_400_remains_failed_token(
    pyicloud_service: PyiCloudService,
) -> None:
    """A 400 on /accountLogin is still a rejected token, not an outage."""
    pyicloud_service.session._data = {"session_token": "cached-token"}
    response = MagicMock(spec=Response)
    response.status_code = 400
    response.text = "bad token"
    error = PyiCloudAPIResponseException("bad request", 400, response)

    with (
        patch.object(pyicloud_service.session, "post", side_effect=error),
        pytest.raises(PyiCloudFailedLoginException) as excinfo,
    ):
        pyicloud_service._authenticate_with_token()
    assert excinfo.value.__cause__ is error


def test_paused_token_login_propagates_server_error(
    pyicloud_service: PyiCloudService,
) -> None:
    """A 5xx during a paused token login must not force the MFA flow."""
    pyicloud_service.session._data = {"session_token": "cached-token"}
    error = _auth_5xx(503)

    with (
        patch.object(pyicloud_service, "_authenticate_with_token", side_effect=error),
        pytest.raises(PyiCloudAPIResponseException) as excinfo,
    ):
        pyicloud_service._login_with_paused_token()
    assert excinfo.value.code == 503
    assert excinfo.value.__cause__ is error


def test_trust_session_propagates_server_error(
    pyicloud_service: PyiCloudService,
) -> None:
    """A 5xx while trusting a session must not be reported as trust refusal."""
    error = _auth_5xx(502)

    with (
        patch.object(pyicloud_service.session, "get", return_value=MagicMock()),
        patch.object(pyicloud_service, "_authenticate_with_token", side_effect=error),
        pytest.raises(PyiCloudAPIResponseException) as excinfo,
    ):
        pyicloud_service.trust_session()
    assert excinfo.value.code == 502
    assert excinfo.value.__cause__ is error


def test_get_auth_status_without_session_token(
    pyicloud_service: PyiCloudService,
) -> None:
    """Auth status should report unauthenticated when no token is present."""

    pyicloud_service.session._data = {}
    result = pyicloud_service.get_auth_status()

    assert result == {
        "authenticated": False,
        "trusted_session": False,
        "requires_2fa": False,
        "requires_2sa": False,
    }


def test_get_auth_status_with_valid_session(
    pyicloud_service: PyiCloudService,
) -> None:
    """Auth status should validate a persisted session token without logging in."""

    pyicloud_service.session._data = {"session_token": "token"}
    pyicloud_service.session.cookies = MagicMock()
    pyicloud_service.session.cookies.get.return_value = "cookie"

    with patch.object(
        pyicloud_service,
        "_validate_token",
        return_value={
            "dsInfo": {"dsid": "123", "hsaVersion": 2},
            "hsaTrustedBrowser": True,
            "webservices": {"findme": {"url": "https://example.com"}},
        },
    ):
        result = pyicloud_service.get_auth_status()

    assert result == {
        "authenticated": True,
        "trusted_session": True,
        "requires_2fa": False,
        "requires_2sa": False,
    }
    assert pyicloud_service.params["dsid"] == "123"


def test_get_auth_status_keeps_state_when_icloud_is_unreachable(
    pyicloud_service: PyiCloudService,
) -> None:
    """An outage must not clear state or be reported as being logged out."""

    pyicloud_service.session._data = {"session_token": "token"}
    pyicloud_service.session.cookies = MagicMock()
    pyicloud_service.session.cookies.get.return_value = "cookie"
    pyicloud_service.data = {"hsaTrustedBrowser": True}
    pyicloud_service.params["dsid"] = "123"
    error = PyiCloudConnectionException("Request failed to iCloud")

    with (
        patch.object(pyicloud_service, "_validate_token", side_effect=error),
        pytest.raises(PyiCloudConnectionException) as excinfo,
    ):
        pyicloud_service.get_auth_status()

    assert excinfo.value is error
    assert pyicloud_service.data == {"hsaTrustedBrowser": True}
    assert pyicloud_service.params["dsid"] == "123"


def test_get_auth_status_invalid_token_does_not_fallback_to_login(
    pyicloud_service: PyiCloudService,
) -> None:
    """Auth status should not attempt a password-based login on invalid tokens."""

    pyicloud_service.session._data = {"session_token": "token"}
    pyicloud_service.session.cookies = MagicMock()
    pyicloud_service.session.cookies.get.return_value = "cookie"
    pyicloud_service.data = {"hsaTrustedBrowser": True}
    pyicloud_service.params["dsid"] = "123"
    pyicloud_service._devices = MagicMock()

    with (
        patch.object(
            pyicloud_service,
            "_validate_token",
            side_effect=PyiCloudAPIResponseException("Invalid token"),
        ),
        patch.object(pyicloud_service, "_authenticate") as mock_authenticate,
    ):
        result = pyicloud_service.get_auth_status()

    assert result == {
        "authenticated": False,
        "trusted_session": False,
        "requires_2fa": False,
        "requires_2sa": False,
    }
    assert "dsid" not in pyicloud_service.params
    assert pyicloud_service._devices is None
    mock_authenticate.assert_not_called()


def test_validate_2fa_code(pyicloud_service: PyiCloudService) -> None:
    """Test the validate_2fa_code method with a valid code."""

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 1}, "hsaChallengeRequired": False}

    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        pyicloud_service._session = mock_session
        mock_session.data = {
            "scnt": "test_scnt",
            "session_id": "test_session_id",
            "session_token": "test_session_token",
        }

        mock_post_response = MagicMock()
        mock_post_response.status_code = 200
        mock_post_response.json.return_value = {"success": True}
        mock_session.post.return_value = mock_post_response

        assert pyicloud_service.validate_2fa_code("123456")


def test_validate_2fa_code_uses_bridge_verifier_for_step2_state(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bridge-backed trusted-device prompts should use the bridge verifier.

    Instead of the legacy endpoint.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    bridge_state = MagicMock(uses_legacy_trusted_device_verifier=False)
    pyicloud_service._trusted_device_bridge_state = bridge_state
    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service._trusted_device_bridge.validate_code.return_value = True
    monkeypatch.setattr(
        pyicloud_service,
        "trust_session",
        MagicMock(
            side_effect=lambda: (
                pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
            )
        ),
    )
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    assert pyicloud_service.validate_2fa_code("123456") is True

    pyicloud_service._trusted_device_bridge.validate_code.assert_called_once()
    cast(Any, pyicloud_service.session).post.assert_not_called()
    pyicloud_service._trusted_device_bridge.close.assert_called_once_with(bridge_state)
    cast(Any, pyicloud_service.trust_session).assert_called_once_with()


def test_validate_2fa_code_keeps_legacy_endpoint_for_bridge_w_subtype(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apple's `_W` bridge subtype should keep using the legacy.

    Trusted-device verifier.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    bridge_state = MagicMock(uses_legacy_trusted_device_verifier=True)
    pyicloud_service._trusted_device_bridge_state = bridge_state
    pyicloud_service._trusted_device_bridge = MagicMock()
    monkeypatch.setattr(
        pyicloud_service,
        "trust_session",
        MagicMock(
            side_effect=lambda: (
                pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
            )
        ),
    )
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }
    cast(Any, pyicloud_service.session).post.return_value = MagicMock(status_code=200)

    assert pyicloud_service.validate_2fa_code("123456") is True

    pyicloud_service._trusted_device_bridge.validate_code.assert_not_called()
    args = cast(Any, pyicloud_service.session).post.call_args.args
    assert args[0] == (
        f"{pyicloud_service._auth_endpoint}/verify/trusteddevice/securitycode"
    )
    pyicloud_service._trusted_device_bridge.close.assert_called_once_with(bridge_state)


def _security_code_conflict(body: Any) -> PyiCloudAPIResponseException:
    """Build the 409 error the session raises for a trusted-device verify call."""

    response = MagicMock(spec=Response)
    response.status_code = AppleAuthError.TWO_FACTOR_REQUIRED
    if isinstance(body, Exception):
        response.json.side_effect = body
    else:
        response.json.return_value = body
    return PyiCloudAPIResponseException(
        "Authentication required for Account.",
        AppleAuthError.TWO_FACTOR_REQUIRED,
        response,
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            {"securityCode": {"code": "123456", "valid": True}}, True, id="valid"
        ),
        pytest.param({"securityCode": {"valid": False}}, False, id="invalid"),
        pytest.param({"securityCode": "nope"}, False, id="malformed-security-code"),
        pytest.param({}, False, id="missing-security-code"),
        pytest.param([], False, id="non-object-body"),
        pytest.param(ValueError("bad json"), False, id="undecodable-body"),
    ],
)
def test_validate_2fa_code_legacy_409_uses_security_code_verdict(
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
    body: Any,
    expected: bool,
) -> None:
    """Apple answers `_W` legacy verification with 409 even when the code is valid.

    The body's ``securityCode.valid`` flag decides whether to continue to trust.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    pyicloud_service._trusted_device_bridge_state = MagicMock(
        uses_legacy_trusted_device_verifier=True
    )
    pyicloud_service._trusted_device_bridge = MagicMock()
    trust_session = MagicMock(
        side_effect=lambda: (
            pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
        )
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }
    cast(Any, pyicloud_service.session).post.side_effect = _security_code_conflict(body)

    assert pyicloud_service.validate_2fa_code("123456") is expected

    assert trust_session.called is expected
    pyicloud_service._trusted_device_bridge.validate_code.assert_not_called()


def test_legacy_route_rejection_closes_bridge_socket(
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy-routed bridge challenge is closed once its code is rejected.

    The legacy endpoint rejects the code without the bridge ever seeing it, so
    the retained websocket must still be closed instead of leaked.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    state = MagicMock(uses_legacy_trusted_device_verifier=True)
    bridge = MagicMock()
    pyicloud_service._trusted_device_bridge_state = state
    pyicloud_service._trusted_device_bridge = bridge
    trust_session = MagicMock()
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }
    cast(Any, pyicloud_service.session).post.side_effect = PyiCloudAPIResponseException(
        "Bad request", 400
    )

    assert pyicloud_service.validate_2fa_code("123456") is False

    assert pyicloud_service._trusted_device_bridge_state is None
    bridge.close.assert_called_once_with(state)
    bridge.validate_code.assert_not_called()
    trust_session.assert_not_called()


def test_legacy_route_connection_error_closes_bridge_socket(
    pyicloud_service: PyiCloudService,
) -> None:
    """A legacy-routed bridge POST failing at transport must not leak.

    PyiCloudConnectionException propagates to the caller unchanged, but the
    retained websocket is retired first so the spent challenge cannot
    outlive the failed verification.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    state = MagicMock(uses_legacy_trusted_device_verifier=True)
    bridge = MagicMock()
    pyicloud_service._trusted_device_bridge_state = state
    pyicloud_service._trusted_device_bridge = bridge
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }
    cast(Any, pyicloud_service.session).post.side_effect = PyiCloudConnectionException(
        "offline"
    )

    with pytest.raises(PyiCloudConnectionException, match="offline"):
        pyicloud_service.validate_2fa_code("123456")

    assert pyicloud_service._trusted_device_bridge_state is None
    bridge.close.assert_called_once_with(state)
    bridge.validate_code.assert_not_called()


@pytest.mark.parametrize(
    ("valid", "expected"),
    [pytest.param(True, True, id="valid"), pytest.param(False, False, id="invalid")],
)
def test_validate_2fa_code_legacy_hsa2_409_through_session(
    _mock_atomic_paths: None,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
    valid: bool,
    expected: bool,
) -> None:
    """A real HSA2 409 body is classified by the session as 2FA-required.

    The ``securityCode.valid`` verdict must still decide the outcome rather than
    the session's PyiCloud2FARequiredException escaping validate_2fa_code.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    pyicloud_service._trusted_device_bridge_state = MagicMock(
        uses_legacy_trusted_device_verifier=True
    )
    pyicloud_service._trusted_device_bridge = MagicMock()
    trust_session = MagicMock(
        side_effect=lambda: (
            pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
        )
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)

    response = MagicMock(spec=Response)
    response.status_code = AppleAuthError.TWO_FACTOR_REQUIRED
    response.ok = False
    response.reason = "Conflict"
    response.headers = {"Content-Type": "application/json"}
    response.json.return_value = {
        "securityCode": {"code": "123456", "valid": valid},
        "authenticationType": "hsa2",
    }

    with (
        patch("requests.Session.request", return_value=response),
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
        patch("http.cookiejar.LWPCookieJar.save"),
    ):
        pyicloud_service._session = PyiCloudSession(
            pyicloud_service, "", cookie_directory=""
        )
        assert pyicloud_service.validate_2fa_code("123456") is expected

    assert trust_session.called is expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            {"securityCode": {"code": "123456", "valid": True}}, True, id="valid"
        ),
        pytest.param({"securityCode": {"valid": False}}, False, id="invalid"),
        pytest.param({"securityCode": "nope"}, False, id="malformed-security-code"),
        pytest.param({}, False, id="missing-security-code"),
        pytest.param([], False, id="non-object-body"),
        pytest.param(ValueError("bad json"), False, id="undecodable-body"),
    ],
)
def test_validate_2fa_code_sms_409_uses_security_code_verdict(
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
    body: Any,
    expected: bool,
) -> None:
    """Apple answers SMS verification with 409 even when the code is valid.

    The ``securityCode.valid`` verdict decides whether to continue to trust
    rather than reporting an invalid code.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._auth_data = {
        "phoneNumberVerification": {
            "trustedPhoneNumber": {"id": 3, "nonFTEU": False, "pushMode": "sms"}
        }
    }
    pyicloud_service._two_factor_delivery_method = "sms"
    trust_session = MagicMock(
        side_effect=lambda: (
            pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
        )
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }
    cast(Any, pyicloud_service.session).post.side_effect = _security_code_conflict(body)

    assert pyicloud_service.validate_2fa_code("123456") is expected

    assert trust_session.called is expected


@pytest.mark.parametrize(
    ("valid", "expected"),
    [pytest.param(True, True, id="valid"), pytest.param(False, False, id="invalid")],
)
def test_validate_2fa_code_sms_hsa2_409_through_session(
    _mock_atomic_paths: None,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
    valid: bool,
    expected: bool,
) -> None:
    """A real HSA2 409 SMS body is classified by the session as 2FA-required.

    The ``securityCode.valid`` verdict must still decide the outcome rather
    than the session's PyiCloud2FARequiredException escaping validate_2fa_code.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._auth_data = {
        "phoneNumberVerification": {
            "trustedPhoneNumber": {"id": 3, "nonFTEU": False, "pushMode": "sms"}
        }
    }
    pyicloud_service._two_factor_delivery_method = "sms"
    trust_session = MagicMock(
        side_effect=lambda: (
            pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
        )
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)

    response = MagicMock(spec=Response)
    response.status_code = AppleAuthError.TWO_FACTOR_REQUIRED
    response.ok = False
    response.reason = "Conflict"
    response.headers = {"Content-Type": "application/json"}
    response.json.return_value = {
        "securityCode": {"code": "123456", "valid": valid},
        "authenticationType": "hsa2",
    }

    with (
        patch("requests.Session.request", return_value=response),
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
        patch("http.cookiejar.LWPCookieJar.save"),
    ):
        pyicloud_service._session = PyiCloudSession(
            pyicloud_service, "", cookie_directory=""
        )
        assert pyicloud_service.validate_2fa_code("123456") is expected

    assert trust_session.called is expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param({"X-Apple-Repair-Session-Token": "repair"}, True, id="repair"),
        pytest.param({}, False, id="no-repair-session"),
    ],
)
def test_validate_2fa_code_sms_412_repair_through_session(
    _mock_atomic_paths: None,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    expected: bool,
) -> None:
    """Apple answers a valid SMS code with 412 when the account needs repair.

    Only a 412 that opens a repair session counts as accepted.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._auth_data = {
        "phoneNumberVerification": {
            "trustedPhoneNumber": {"id": 3, "nonFTEU": False, "pushMode": "sms"}
        }
    }
    pyicloud_service._two_factor_delivery_method = "sms"
    trust_session = MagicMock(
        side_effect=lambda: (
            pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
        )
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)

    response = MagicMock(spec=Response)
    response.status_code = AppleAuthError.REPAIR_REQUIRED
    response.ok = False
    response.reason = "Precondition Failed"
    response.headers = {"Content-Type": "application/json", **headers}
    response.json.return_value = {"securityCode": {"securityCodeLocked": False}}

    with (
        patch("requests.Session.request", return_value=response),
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
        patch("http.cookiejar.LWPCookieJar.save"),
    ):
        pyicloud_service._session = PyiCloudSession(
            pyicloud_service, "", cookie_directory=""
        )
        assert pyicloud_service.validate_2fa_code("123456") is expected

    assert trust_session.called is expected


def test_validate_2fa_code_legacy_non_409_error_is_invalid_code(
    pyicloud_service: PyiCloudService,
) -> None:
    """Non-409 verify failures should still report an invalid code."""

    pyicloud_service._two_factor_delivery_method = "trusted_device"
    pyicloud_service._trusted_device_bridge_state = None
    response = MagicMock(spec=Response)
    response.status_code = 400
    response.json.return_value = {"securityCode": {"valid": True}}
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {}
    cast(Any, pyicloud_service.session).post.side_effect = PyiCloudAPIResponseException(
        "Bad request", 400, response
    )

    assert pyicloud_service.validate_2fa_code("123456") is False


def test_validate_2fa_code_bridge_verification_exception_propagates(
    pyicloud_service: PyiCloudService,
) -> None:
    """Bridge verification failures should not be downgraded.

    To generic invalid-code results.
    """

    pyicloud_service._two_factor_delivery_method = "trusted_device"
    bridge_state = MagicMock(uses_legacy_trusted_device_verifier=False)
    pyicloud_service._trusted_device_bridge_state = bridge_state
    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service._trusted_device_bridge.validate_code.side_effect = (
        PyiCloudTrustedDeviceVerificationException("bridge verification failed")
    )

    with pytest.raises(
        PyiCloudTrustedDeviceVerificationException,
        match="bridge verification failed",
    ):
        pyicloud_service.validate_2fa_code("123456")

    pyicloud_service._trusted_device_bridge.close.assert_called_once_with(bridge_state)


def _bridge_state_fixture(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, Any]:
    """Set up a non-legacy bridge challenge for retry tests."""
    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"
    state = MagicMock(uses_legacy_trusted_device_verifier=False)
    bridge = MagicMock()
    pyicloud_service._trusted_device_bridge_state = state
    pyicloud_service._trusted_device_bridge = bridge
    pyicloud_service._two_factor_code_requested = True
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).data = {}
    trust_session = MagicMock(
        side_effect=lambda: pyicloud_service.data.update({"hsaTrustedBrowser": True})
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)
    return state, bridge, trust_session


def test_rejected_code_requires_replacement_challenge(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected code must not switch a later retry to the legacy verifier.

    The rejected attempt consumes the bridge challenge, so the caller must
    request a replacement before retrying. The bridge maps its HTTP 412
    rejection to validate_code() returning False (see
    test_trusted_device_bridge_validate_code_returns_false_on_412 in
    tests/test_hsa2_bridge.py).
    """

    state, bridge, trust_session = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.side_effect = [False, True]

    with pytest.raises(
        PyiCloudTrustedDeviceChallengeRequiredException,
        match="request a new verification code",
    ):
        pyicloud_service.validate_2fa_code("123456")

    # The consumed challenge is retired and closed, never handed back to the
    # legacy verifier.
    assert pyicloud_service._trusted_device_bridge_state is None
    assert pyicloud_service._two_factor_code_requested is False
    bridge.close.assert_called_once_with(state)
    trust_session.assert_not_called()

    # A replacement request starts a fresh bridge challenge.
    monkeypatch.setattr(
        pyicloud_service, "_supports_trusted_device_bridge", lambda: True
    )
    replacement = MagicMock(uses_legacy_trusted_device_verifier=False)
    bridge.start.return_value = replacement
    assert pyicloud_service.request_2fa_code() is True
    assert pyicloud_service._trusted_device_bridge_state is replacement

    # The retry stays on the bridge route and succeeds.
    assert pyicloud_service.validate_2fa_code("123456") is True
    retry_call = bridge.validate_code.call_args_list[-1]
    assert retry_call.kwargs["bridge_state"] is replacement
    assert retry_call.kwargs["code"] == "123456"
    assert pyicloud_service._trusted_device_bridge_state is None
    bridge.close.assert_called_with(replacement)
    trust_session.assert_called_once_with()
    cast(Any, pyicloud_service.session).post.assert_not_called()


def test_bridge_connection_failure_requires_replacement(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transport failure leaves the challenge ambiguous, so retire it.

    The step-2 POST may already have reached Apple, so the challenge must not
    be replayed; the caller requests a fresh code instead.
    """
    state, bridge, _ = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.side_effect = PyiCloudConnectionException("offline")

    with pytest.raises(
        PyiCloudTrustedDeviceChallengeRequiredException,
        match="request a new verification code",
    ):
        pyicloud_service.validate_2fa_code("123456")

    assert pyicloud_service._trusted_device_bridge_state is None
    assert pyicloud_service._two_factor_code_requested is False
    bridge.close.assert_called_once_with(state)


def test_trust_outage_after_accepted_code_propagates(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed session trust must not look like a rejected verification code."""

    _, bridge, trust_session = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.return_value = True
    trust_session.side_effect = PyiCloudConnectionException("offline")

    with pytest.raises(PyiCloudConnectionException, match="offline"):
        pyicloud_service.validate_2fa_code("123456")

    bridge.validate_code.assert_called_once()
    trust_session.assert_called_once_with()
    assert pyicloud_service._trusted_device_bridge_state is None


@pytest.mark.parametrize(
    "error",
    [
        PyiCloudAPIResponseException("Request failed to iCloud"),
        PyiCloud2FARequiredException("test@example.com", MagicMock()),
    ],
    ids=["api-response", "2fa-required"],
)
def test_transport_api_fault_requires_replacement_challenge(
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """A plain API fault after step 2 must not answer "wrong code".

    session.request_raw() raises PyiCloudAPIResponseException for transport
    faults other than connection failures, so returning False here would let
    the next retry fall through to the legacy verifier without a fresh
    challenge.
    """

    state, bridge, _ = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.side_effect = error

    with pytest.raises(
        PyiCloudTrustedDeviceChallengeRequiredException,
        match="request a new verification code",
    ):
        pyicloud_service.validate_2fa_code("123456")

    assert pyicloud_service._trusted_device_bridge_state is None
    assert pyicloud_service._two_factor_code_requested is False
    bridge.close.assert_called_once_with(state)


def test_unexpected_verification_error_retires_challenge(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed push frame must not leak the retained websocket.

    The real bridge verifier raises ValueError while decoding a malformed
    push-ack after the step-2 POST, so this exercises the decode failure
    end to end: validate_2fa_code() must retire the consumed challenge and
    close its socket before re-raising, and a replacement request must
    verify successfully afterwards.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}, "hsaChallengeRequired": False}
    pyicloud_service._two_factor_delivery_method = "trusted_device"

    topic = "com.apple.idmsauthwidget"
    websocket = _FakeWebSocket([
        _encode_connection_response(b"push-token"),
        _encode_channel_subscription_response(topic),
        _encode_push_message(
            topic,
            {
                "sessionUUID": "bridge-session",
                "nextStep": "2",
                "txnid": "2300_282820214_S",
                "salt": base64.b64encode(b"0123456789abcdef").decode("ascii"),
                "idmsdata": "initial-idms",
                "akdata": {"lat": 49.52},
            },
            2300,
        ),
        # Push-ack (field 7) whose message id (field 2) is not numeric.
        b"\x3a\x03\x12\x01x",
    ])
    retry_websocket = _FakeWebSocket([
        _encode_connection_response(b"push-token"),
        _encode_channel_subscription_response(topic),
        _encode_push_message(
            topic,
            {
                "sessionUUID": "bridge-session",
                "nextStep": "2",
                "txnid": "2300_282820214_S",
                "salt": base64.b64encode(b"0123456789abcdef").decode("ascii"),
                "idmsdata": "initial-idms",
                "akdata": {"lat": 49.52},
            },
            2300,
        ),
        _encode_push_message(
            topic,
            {
                "sessionUUID": "bridge-session",
                "nextStep": "4",
                "txnid": "2300_282820214_S",
                "data": base64.b64encode(
                    (_hex_to_b64("aa01") + "_" + _hex_to_b64("bb02")).encode("utf-8")
                ).decode("ascii"),
                "idmsdata": "step4-idms",
                "akdata": {"step": 4},
            },
            2301,
        ),
        _encode_push_message(
            topic,
            {
                "sessionUUID": "bridge-session",
                "nextStep": "6",
                "txnid": "2300_282820214_S",
                "encryptedCode": "ciphertext",
                "idmsdata": "step6-idms",
                "akdata": {"step": 6},
            },
            2302,
        ),
    ])
    sockets = iter([websocket, retry_websocket])
    prover = MagicMock()
    prover.get_message1.return_value = "abcd"
    prover.process_message1.return_value = "ef01"
    prover.process_message2.return_value = {"isVerified": True, "key": "deadbeef"}
    prover.decrypt_message.return_value = "derived-device-code"
    bootstrapper = TrustedDeviceBridgeBootstrapper(
        timeout=1.0,
        websocket_factory=lambda *_args: next(sockets),
        prover_factory=lambda: prover,
    )
    monkeypatch.setattr(
        bootstrapper,
        "_generate_keypair",
        MagicMock(return_value=(b"\x04public-key", _FakePrivateKey())),
    )
    monkeypatch.setattr(
        bootstrapper,
        "_generate_session_uuid",
        MagicMock(return_value="bridge-session"),
    )
    session = MagicMock()
    session.data = {}
    session.request_raw.side_effect = [
        _response(200),  # initial challenge boot
        _response(200),  # step-2 POST before the malformed frame
        _response(200),  # replacement challenge boot
        _response(200),  # replacement step 2
        _response(200),  # replacement step 4
        _response(200),  # replacement code validate
        _response(204),  # replacement completion
    ]
    state = bootstrapper.start(
        session=session,
        auth_endpoint="https://idmsa.apple.com/appleauth/auth",
        headers={"scnt": "test-scnt"},
        boot_context=_boot_context(topic),
        user_agent="test-agent",
    )
    pyicloud_service._trusted_device_bridge_state = state
    pyicloud_service._trusted_device_bridge = bootstrapper
    pyicloud_service._two_factor_code_requested = True
    pyicloud_service._session = session

    with pytest.raises(
        PyiCloudTrustedDeviceVerificationException,
        match="Trusted-device bridge verification failed",
    ):
        pyicloud_service.validate_2fa_code("050044")

    # The step-2 POST already went out before the frame failed to decode.
    assert session.request_raw.call_count == 2
    assert pyicloud_service._trusted_device_bridge_state is None
    assert pyicloud_service._two_factor_code_requested is False
    # The service closes the socket through the challenge lifecycle, not the
    # bootstrapper directly.
    assert websocket.closed is True

    # Cleanup is followed by a working replacement challenge; supply the
    # boot context the real bridge needs to start a fresh challenge.
    monkeypatch.setattr(
        pyicloud_service, "_current_hsa2_boot_context", lambda: _boot_context(topic)
    )
    trust_session = MagicMock(
        side_effect=lambda: pyicloud_service.data.update({"hsaTrustedBrowser": True})
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", trust_session)

    assert pyicloud_service.request_2fa_code() is True
    replacement = pyicloud_service._trusted_device_bridge_state
    assert replacement is not None
    assert replacement is not state
    assert pyicloud_service.validate_2fa_code("050044") is True

    trust_session.assert_called_once_with()
    # Success retires the replacement challenge and closes its socket too.
    assert pyicloud_service._trusted_device_bridge_state is None
    assert pyicloud_service._two_factor_code_requested is False
    assert retry_websocket.closed is True


def test_consumed_challenge_reports_replacement_required(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unusable bridge challenge must be retired, not silently reused."""
    state, bridge, trust_session = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.side_effect = PyiCloudTrustedDeviceVerificationException(
        "bridge verification failed"
    )

    with pytest.raises(
        PyiCloudTrustedDeviceChallengeRequiredException,
        match="request a new verification code",
    ):
        pyicloud_service.validate_2fa_code("123456")

    assert pyicloud_service._trusted_device_bridge_state is None
    # The caller closes the websocket when it abandons the challenge.
    bridge.close.assert_called_once_with(state)
    trust_session.assert_not_called()


def test_spent_challenge_allows_fresh_bridge_request(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retiring a spent challenge lets request_2fa_code start a new bridge."""
    _, bridge, _ = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.side_effect = PyiCloudTrustedDeviceVerificationException(
        "challenge consumed"
    )

    with pytest.raises(PyiCloudTrustedDeviceChallengeRequiredException):
        pyicloud_service.validate_2fa_code("123456")

    assert pyicloud_service._two_factor_code_requested is False
    monkeypatch.setattr(
        pyicloud_service, "_supports_trusted_device_bridge", lambda: True
    )
    bridge.start.return_value = MagicMock()
    assert pyicloud_service.request_2fa_code() is True
    bridge.start.assert_called_once()
    assert pyicloud_service._trusted_device_bridge_state is bridge.start.return_value


def test_interrupt_retires_bridge_challenge(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled verification must not leave a reusable challenge."""
    state, bridge, _ = _bridge_state_fixture(pyicloud_service, monkeypatch)
    bridge.validate_code.side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        pyicloud_service.validate_2fa_code("123456")

    assert pyicloud_service._trusted_device_bridge_state is None
    assert pyicloud_service._two_factor_code_requested is False
    bridge.close.assert_called_once_with(state)


def test_interrupt_does_not_clobber_concurrent_replacement_bridge(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation must not clobber a concurrently installed replacement."""
    state, bridge, _ = _bridge_state_fixture(pyicloud_service, monkeypatch)
    replacement_state = MagicMock(spec=TrustedDeviceBridgeState)

    def simulate_interrupt(*_args: Any, **_kwargs: Any) -> Any:
        pyicloud_service._trusted_device_bridge_state = replacement_state
        pyicloud_service._two_factor_code_requested = True
        raise KeyboardInterrupt

    bridge.validate_code.side_effect = simulate_interrupt

    with pytest.raises(KeyboardInterrupt):
        pyicloud_service.validate_2fa_code("123456")

    bridge.close.assert_called_once_with(state)
    assert pyicloud_service._trusted_device_bridge_state is replacement_state
    assert pyicloud_service._two_factor_code_requested is True


def test_request_2fa_code_reserves_in_flight_flag_before_start(
    pyicloud_service: PyiCloudService,
) -> None:
    """Reserve the in-flight flag before start() to block overlap."""

    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
    }
    bridge = MagicMock()
    in_flight_during_start: list[bool] = []

    def fake_start(*_args: Any, **_kwargs: Any) -> Any:
        in_flight_during_start.append(pyicloud_service._two_factor_code_requested)
        return MagicMock(spec=TrustedDeviceBridgeState)

    bridge.start.side_effect = fake_start
    pyicloud_service._trusted_device_bridge = bridge
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    assert pyicloud_service.request_2fa_code() is True
    assert in_flight_during_start == [True]
    assert pyicloud_service._two_factor_code_requested is True


def test_request_2fa_code_releases_in_flight_flag_on_start_failure(
    pyicloud_service: PyiCloudService,
) -> None:
    """Release the in-flight flag when start() raises."""

    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
    }
    bridge = MagicMock()
    bridge.start.side_effect = RuntimeError("unexpected start crash")
    pyicloud_service._trusted_device_bridge = bridge
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    with pytest.raises(RuntimeError, match="unexpected start crash"):
        pyicloud_service.request_2fa_code()

    assert pyicloud_service._two_factor_code_requested is False


def test_request_2fa_code_releases_in_flight_flag_on_keyboard_interrupt(
    pyicloud_service: PyiCloudService,
) -> None:
    """In-flight flag must be released when bridge.start() raises KeyboardInterrupt."""

    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
    }
    bridge = MagicMock()
    bridge.start.side_effect = KeyboardInterrupt
    pyicloud_service._trusted_device_bridge = bridge
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    with pytest.raises(KeyboardInterrupt):
        pyicloud_service.request_2fa_code()

    assert pyicloud_service._two_factor_code_requested is False

    # A later request_2fa_code() attempts a new delivery instead of reusing the flag
    bridge.start.side_effect = None
    bridge.start.return_value = MagicMock(spec=TrustedDeviceBridgeState)
    assert pyicloud_service.request_2fa_code() is True
    assert pyicloud_service._two_factor_code_requested is True


def test_request_2fa_code_requests_sms_delivery(
    pyicloud_service: PyiCloudService,
) -> None:
    """Nested phone verification data should trigger SMS delivery."""

    pyicloud_service._auth_data = {
        "phoneNumberVerification": {
            "trustedPhoneNumber": {
                "id": 3,
                "nonFTEU": False,
                "pushMode": "sms",
            }
        }
    }

    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        pyicloud_service._session = mock_session
        mock_session.data = {
            "scnt": "test_scnt",
            "session_id": "test_session_id",
        }

        assert pyicloud_service.request_2fa_code() is True

        args = mock_session.put.call_args.args
        kwargs = mock_session.put.call_args.kwargs
        assert args[0] == f"{pyicloud_service._auth_endpoint}/verify/phone"
        assert kwargs["json"] == {
            "phoneNumber": {"id": 3, "nonFTEU": False},
            "mode": "sms",
        }
        assert kwargs["headers"]["Accept"] == "application/json"


@pytest.mark.parametrize(
    "status",
    [pytest.param(200, id="ok"), pytest.param(409, id="mfa_challenge")],
)
@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param("text/html; charset=UTF-8", id="html"),
        pytest.param("Text/HTML; charset=UTF-8", id="mixed-case"),
        pytest.param("text/html ;charset=utf-8", id="whitespace"),
        pytest.param("Text/HTML ;charset=utf-8", id="mixed-case-whitespace"),
    ],
)
def test_get_mfa_auth_options_parses_hsa2_boot_html(
    pyicloud_service: PyiCloudService,
    status: int,
    content_type: str,
) -> None:
    """GET /appleauth/auth HTML should populate the HSA2 boot context."""

    response = Response()
    response.status_code = status
    response.headers["Content-Type"] = content_type
    response._content = b"""
    <html>
      <script type="application/json" class="boot_args">
        {
          "direct": {
            "authInitialRoute": "auth/bridge/step",
            "hasTrustedDevices": true,
            "twoSV": {
              "authFactors": ["web_piggybacking", "sms"],
              "sourceAppId": 1159,
              "bridgeInitiateData": {
                "apnsTopic": "com.apple.idmsauthwidget",
                "apnsEnvironment": "prod",
                "webSocketUrl": "websocket.push.apple.com",
                "phoneNumberVerification": {
                  "trustedPhoneNumber": {
                    "id": 3,
                    "nonFTEU": false,
                    "pushMode": "sms"
                  }
                }
              }
            }
          }
        }
      </script>
    </html>
    """
    with patch.object(PyiCloudSession, "_load_session_data"):
        pyicloud_service._session = PyiCloudSession(
            pyicloud_service, "", cookie_directory=""
        )

    with (
        patch("requests.Session.request", return_value=response) as mock_request,
        patch.object(pyicloud_service.session, "_save_session_data"),
    ):
        auth_options = pyicloud_service._get_mfa_auth_options()

    _, kwargs = mock_request.call_args_list[0]
    assert kwargs["headers"]["Accept"] == "text/html"
    assert auth_options["authInitialRoute"] == "auth/bridge/step"
    assert auth_options["hasTrustedDevices"] is True
    assert auth_options["authFactors"] == ["web_piggybacking", "sms"]
    assert auth_options["bridgeInitiateData"]["webSocketUrl"] == (
        "websocket.push.apple.com"
    )
    assert auth_options["phoneNumberVerification"]["trustedPhoneNumber"]["id"] == 3
    assert auth_options["sourceAppId"] == "1159"
    assert pyicloud_service._hsa2_boot_context is not None
    assert pyicloud_service._hsa2_boot_context.auth_initial_route == (
        "auth/bridge/step"
    )
    assert pyicloud_service._hsa2_boot_context.has_trusted_devices is True


@pytest.mark.parametrize(
    ("status", "content_type"),
    [
        pytest.param(401, "text/html", id="unauthorized"),
        pytest.param(421, "text/html", id="expired_token"),
        pytest.param(503, "text/html", id="service_unavailable"),
        pytest.param(409, "application/json", id="json_conflict"),
    ],
)
def test_get_mfa_auth_options_preserves_other_errors(
    pyicloud_service: PyiCloudService,
    status: int,
    content_type: str,
) -> None:
    """Only an HTML 409 from the MFA-options request can be parsed as boot data."""
    response = Response()
    response.status_code = status
    response.headers["Content-Type"] = content_type
    response._content = b'{"error": "unavailable"}'
    error = PyiCloudAPIResponseException("Request failed", status, response)
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).get.side_effect = error

    with pytest.raises(PyiCloudAPIResponseException) as excinfo:
        pyicloud_service._get_mfa_auth_options()

    assert excinfo.value is error


def test_get_mfa_auth_options_preserves_error_without_response(
    pyicloud_service: PyiCloudService,
) -> None:
    """A 409 without a response has no boot data to recover."""
    error = PyiCloudAPIResponseException("Conflict", 409)
    pyicloud_service._session = MagicMock()
    cast(Any, pyicloud_service.session).get.side_effect = error

    with pytest.raises(PyiCloudAPIResponseException) as excinfo:
        pyicloud_service._get_mfa_auth_options()

    assert excinfo.value is error


def test_get_mfa_auth_options_falls_back_to_json_for_security_key(
    pyicloud_service: PyiCloudService,
) -> None:
    """Security-key challenges should use JSON when the HTML shell omits WebAuthn."""

    html_response = MagicMock()
    html_response.json.side_effect = ValueError("not json")
    html_response.text = """
    <html>
      <script type="application/json" class="boot_args">
        {"direct": {"authInitialRoute": "auth/bridge/step"}}
      </script>
    </html>
    """
    json_response = MagicMock()
    json_response.json.return_value = {
        "keyNames": ["Security Key"],
        "fsaChallenge": {
            "challenge": "challenge",
            "keyHandles": ["credential"],
            "rpId": "apple.com",
        },
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [html_response, json_response]

    auth_options = pyicloud_service._get_mfa_auth_options()

    assert auth_options["keyNames"] == ["Security Key"]
    assert auth_options["fsaChallenge"]["challenge"] == "challenge"
    assert mock_session.get.call_count == 2
    assert mock_session.get.call_args_list[0].kwargs["headers"]["Accept"] == "text/html"
    assert (
        mock_session.get.call_args_list[1].kwargs["headers"]["Accept"]
        == "application/json"
    )


def test_get_mfa_auth_options_falls_back_to_json_for_security_key_names(
    pyicloud_service: PyiCloudService,
) -> None:
    """Security-key challenges should fetch JSON when names are absent."""

    html_response = MagicMock()
    html_response.json.return_value = {
        "fsaChallenge": {
            "challenge": "challenge",
            "keyHandles": ["credential"],
            "rpId": "apple.com",
        }
    }
    json_response = MagicMock()
    json_response.json.return_value = {"keyNames": ["Security Key"]}
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [html_response, json_response]

    auth_options = pyicloud_service._get_mfa_auth_options()

    assert auth_options["keyNames"] == ["Security Key"]
    assert mock_session.get.call_count == 2
    assert (
        mock_session.get.call_args_list[1].kwargs["headers"]["Accept"]
        == "application/json"
    )


def test_get_mfa_auth_options_json_fallback_keeps_hsa2_boot_data(
    pyicloud_service: PyiCloudService,
) -> None:
    """The SMS-shaped JSON response must not overwrite HSA2 bridge data."""

    html_response = MagicMock()
    html_response.json.side_effect = ValueError("not json")
    html_response.text = """
    <html>
      <script type="application/json" class="boot_args">
        {
"direct": {
              "authInitialRoute": "auth/bridge/step",
              "hasTrustedDevices": true,
              "twoSV": {
                "authFactors": ["web_piggybacking", "sms"],
                "bridgeInitiateData": {
                  "phoneNumberVerification": {
                    "trustedPhoneNumber": {"number": "****21"}
                  }
                }
              }
            }
        }
      </script>
    </html>
    """
    json_response = MagicMock()
    json_response.json.return_value = {
        "authType": "auth",
        "hasTrustedDevices": False,
        "trustedPhoneNumber": None,
        "keyNames": ["Security Key"],
        "fsaChallenge": {
            "challenge": "challenge",
            "keyHandles": ["credential"],
            "rpId": "apple.com",
        },
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [html_response, json_response]

    auth_options = pyicloud_service._get_mfa_auth_options()

    assert auth_options["keyNames"] == ["Security Key"]
    assert auth_options["fsaChallenge"]["rpId"] == "apple.com"
    assert auth_options["authInitialRoute"] == "auth/bridge/step"
    assert auth_options["hasTrustedDevices"] is True
    assert auth_options["trustedPhoneNumber"] == {"number": "****21"}


def test_get_mfa_auth_options_json_fallback_survives_pending_hsa2_challenge(
    pyicloud_service: PyiCloudService,
) -> None:
    """A pending-challenge response on the JSON probe must not abort login."""

    html_response = MagicMock()
    html_response.json.side_effect = ValueError("not json")
    html_response.text = """
    <html>
      <script type="application/json" class="boot_args">
        {"direct": {"authInitialRoute": "auth/bridge/step"}}
      </script>
    </html>
    """
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [
        html_response,
        PyiCloud2FARequiredException("test@example.com", MagicMock()),
    ]

    auth_options = pyicloud_service._get_mfa_auth_options()

    assert auth_options["authInitialRoute"] == "auth/bridge/step"
    assert "keyNames" not in auth_options
    assert "fsaChallenge" not in auth_options


def _no_trusted_device_html_response() -> MagicMock:
    """HTML auth shell for an HSA2 account without trusted devices or phones."""

    html_response = MagicMock()
    html_response.json.side_effect = ValueError("not json")
    html_response.text = """
    <html>
      <script type="application/json" class="boot_args">
        {
          "direct": {
            "authInitialRoute": "auth/verify/phone/securitycode",
            "hasTrustedDevices": false,
            "twoSV": {
              "authFactors": ["robocall", "sms"],
              "sourceAppId": 1159
            }
          }
        }
      </script>
    </html>
    """
    return html_response


def _sms_json_phone_number(phone_id: int) -> dict[str, Any]:
    """Return a fake trusted phone entry in Apple's JSON auth-options shape."""

    return {
        "id": phone_id,
        "nonFTEU": False,
        "pushMode": "sms",
        "obfuscatedNumber": "********12",
        "numberWithDialCode": "+00 ********12",
    }


@pytest.mark.parametrize(
    "json_options",
    [
        pytest.param(
            {
                "mode": "sms",
                "authenticationType": "hsa2",
                "trustedPhoneNumber": _sms_json_phone_number(1),
                "trustedPhoneNumbers": [_sms_json_phone_number(1)],
                "securityCode": {"length": 6, "tooManyCodesSent": False},
            },
            id="top-level",
        ),
        pytest.param(
            {
                "phoneNumberVerification": {
                    "trustedPhoneNumbers": [_sms_json_phone_number(1)],
                },
            },
            id="phone-number-verification",
        ),
        pytest.param(
            {
                "mode": "sms",
                "trustedPhoneNumbers": [_sms_json_phone_number(1)],
            },
            id="top-level-list-only",
        ),
    ],
)
def test_request_2fa_code_sms_from_json_when_html_has_no_phone(
    pyicloud_service: PyiCloudService,
    json_options: dict[str, Any],
) -> None:
    """Accounts without trusted devices take SMS options from the JSON probe."""

    json_response = MagicMock()
    json_response.json.return_value = json_options
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [_no_trusted_device_html_response(), json_response]
    mock_session.headers = {"User-Agent": "test-agent"}
    mock_session.data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    pyicloud_service._auth_data = pyicloud_service._get_mfa_auth_options()

    assert mock_session.get.call_count == 2
    assert pyicloud_service._auth_data["authInitialRoute"] == (
        "auth/verify/phone/securitycode"
    )
    assert pyicloud_service._auth_data["hasTrustedDevices"] is False
    assert "securityCode" not in pyicloud_service._auth_data
    assert pyicloud_service._trusted_phone_number() == (
        pyicloud.base.TrustedPhoneNumber(device_id=1, non_fteu=False, push_mode="sms")
    )
    assert pyicloud_service.two_factor_delivery_method == "sms"

    assert pyicloud_service.request_2fa_code() is True

    args = mock_session.put.call_args.args
    kwargs = mock_session.put.call_args.kwargs
    assert args[0] == f"{pyicloud_service._auth_endpoint}/verify/phone"
    assert kwargs["json"] == {
        "phoneNumber": {"id": 1, "nonFTEU": False},
        "mode": "sms",
    }
    assert pyicloud_service.two_factor_delivery_method == "sms"


def test_get_mfa_auth_options_json_phone_used_when_html_wrapper_unusable(
    pyicloud_service: PyiCloudService,
) -> None:
    """JSON phone data fills in when the HTML wrapper carries no usable phone."""

    html_response = MagicMock()
    html_response.json.side_effect = ValueError("not json")
    html_response.text = """
    <html>
      <script type="application/json" class="boot_args">
        {
          "direct": {
            "authInitialRoute": "auth/verify/phone/securitycode",
            "hasTrustedDevices": false,
            "twoSV": {
              "authFactors": ["sms"],
              "sourceAppId": 1159,
              "bridgeInitiateData": {
                "phoneNumberVerification": {"placeholder": true}
              }
            }
          }
        }
      </script>
    </html>
    """
    json_response = MagicMock()
    json_response.json.return_value = {
        "mode": "sms",
        "phoneNumberVerification": {
            "trustedPhoneNumbers": [_sms_json_phone_number(1)],
        },
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [html_response, json_response]
    mock_session.headers = {"User-Agent": "test-agent"}
    mock_session.data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    pyicloud_service._auth_data = pyicloud_service._get_mfa_auth_options()

    assert mock_session.get.call_count == 2
    assert pyicloud_service._trusted_phone_number() == (
        pyicloud.base.TrustedPhoneNumber(device_id=1, non_fteu=False, push_mode="sms")
    )
    assert pyicloud_service.two_factor_delivery_method == "sms"
    assert pyicloud_service.request_2fa_code() is True


def test_get_mfa_auth_options_json_phone_does_not_override_html_phone(
    pyicloud_service: PyiCloudService,
) -> None:
    """Phone data from the HTML shell wins over the JSON probe's SMS options."""

    html_response = MagicMock()
    html_response.json.side_effect = ValueError("not json")
    html_response.text = """
    <html>
      <script type="application/json" class="boot_args">
        {
          "direct": {
            "authInitialRoute": "auth/bridge/step",
            "hasTrustedDevices": true,
            "twoSV": {
              "authFactors": ["web_piggybacking", "sms"],
              "bridgeInitiateData": {
                "webSocketUrl": "websocket.push.apple.com",
                "phoneNumberVerification": {
                  "trustedPhoneNumber": {
                    "id": 3,
                    "nonFTEU": false,
                    "pushMode": "sms"
                  }
                }
              }
            }
          }
        }
      </script>
    </html>
    """
    json_response = MagicMock()
    json_response.json.return_value = {
        "mode": "voice",
        "trustedPhoneNumber": _sms_json_phone_number(1),
        "trustedPhoneNumbers": [_sms_json_phone_number(1)],
        "phoneNumberVerification": {
            "trustedPhoneNumber": _sms_json_phone_number(1),
        },
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [html_response, json_response]

    pyicloud_service._auth_data = pyicloud_service._get_mfa_auth_options()

    assert mock_session.get.call_count == 2
    assert pyicloud_service._auth_data["trustedPhoneNumber"]["id"] == 3
    assert (
        pyicloud_service._auth_data["phoneNumberVerification"]["trustedPhoneNumber"][
            "id"
        ]
        == 3
    )
    assert "trustedPhoneNumbers" not in pyicloud_service._auth_data
    assert "mode" not in pyicloud_service._auth_data
    assert pyicloud_service._trusted_phone_number() == (
        pyicloud.base.TrustedPhoneNumber(device_id=3, non_fteu=False, push_mode="sms")
    )
    assert pyicloud_service.two_factor_delivery_method == "trusted_device"


def test_get_mfa_auth_options_skips_json_probe_for_complete_security_key(
    pyicloud_service: PyiCloudService,
) -> None:
    """Complete WebAuthn options in the first response need no JSON probe."""

    response = MagicMock()
    response.json.return_value = {
        "keyNames": ["Security Key"],
        "fsaChallenge": {
            "challenge": "challenge",
            "keyHandles": ["credential"],
            "rpId": "apple.com",
        },
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.return_value = response

    pyicloud_service._auth_data = pyicloud_service._get_mfa_auth_options()

    assert mock_session.get.call_count == 1
    assert "trustedPhoneNumber" not in pyicloud_service._auth_data
    assert pyicloud_service.two_factor_delivery_method == "security_key"


def test_get_mfa_auth_options_ignores_non_object_json_probe(
    pyicloud_service: PyiCloudService,
) -> None:
    """A JSON probe that is not an object leaves the HTML options untouched."""

    json_response = MagicMock()
    json_response.json.return_value = [_sms_json_phone_number(1)]
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.side_effect = [_no_trusted_device_html_response(), json_response]

    pyicloud_service._auth_data = pyicloud_service._get_mfa_auth_options()

    assert mock_session.get.call_count == 2
    assert "trustedPhoneNumber" not in pyicloud_service._auth_data
    assert "mode" not in pyicloud_service._auth_data
    assert pyicloud_service.two_factor_delivery_method == "unknown"


def test_get_mfa_auth_options_parses_nested_json_boot_context(
    pyicloud_service: PyiCloudService,
) -> None:
    """JSON GET /appleauth/auth unfolds nested direct.twoSV bridge data.

    The returned auth_options should merge the nested bridge data so callers
    see the top-level keys.
    """

    response = MagicMock()
    response.json.return_value = {
        "direct": {
            "authInitialRoute": "auth/bridge/step",
            "hasTrustedDevices": True,
            "twoSV": {
                "authFactors": ["web_piggybacking", "sms"],
                "sourceAppId": 1159,
                "bridgeInitiateData": {
                    "apnsTopic": "com.apple.idmsauthwidget",
                    "apnsEnvironment": "prod",
                    "webSocketUrl": "websocket.push.apple.com",
                    "phoneNumberVerification": {
                        "trustedPhoneNumber": {
                            "id": 3,
                            "nonFTEU": False,
                            "pushMode": "sms",
                        }
                    },
                },
            },
        }
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.return_value = response

    auth_options = pyicloud_service._get_mfa_auth_options()

    assert auth_options["authInitialRoute"] == "auth/bridge/step"
    assert auth_options["hasTrustedDevices"] is True
    assert auth_options["authFactors"] == ["web_piggybacking", "sms"]
    assert auth_options["bridgeInitiateData"]["webSocketUrl"] == (
        "websocket.push.apple.com"
    )
    assert auth_options["phoneNumberVerification"]["trustedPhoneNumber"]["id"] == 3
    assert auth_options["trustedPhoneNumber"]["id"] == 3
    assert auth_options["sourceAppId"] == "1159"
    assert pyicloud_service._hsa2_boot_context is not None
    assert pyicloud_service._hsa2_boot_context.auth_initial_route == (
        "auth/bridge/step"
    )
    assert pyicloud_service._hsa2_boot_context.has_trusted_devices is True
    assert pyicloud_service.two_factor_delivery_method == "trusted_device"


def test_request_2fa_code_sms_with_nested_json_boot_options(
    pyicloud_service: PyiCloudService,
) -> None:
    """SMS-only accounts deliver codes when JSON boot data nests phones."""

    response = MagicMock()
    response.json.return_value = {
        "direct": {
            "authInitialRoute": "auth/bridge/step",
            "hasTrustedDevices": False,
            "twoSV": {
                "authFactors": ["web_piggybacking", "sms"],
                "sourceAppId": 1159,
                "bridgeInitiateData": {
                    "apnsTopic": "com.apple.idmsauthwidget",
                    "apnsEnvironment": "prod",
                    "webSocketUrl": "websocket.push.apple.com",
                    "phoneNumberVerification": {
                        "trustedPhoneNumber": {
                            "id": 3,
                            "nonFTEU": False,
                            "pushMode": "sms",
                        }
                    },
                },
            },
        }
    }
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.get.return_value = response
    mock_session.headers = {"User-Agent": "test-agent"}
    mock_session.data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    pyicloud_service._auth_data = pyicloud_service._get_mfa_auth_options()
    assert pyicloud_service._auth_data["trustedPhoneNumber"]["id"] == 3

    assert pyicloud_service.request_2fa_code() is True

    args = mock_session.put.call_args.args
    kwargs = mock_session.put.call_args.kwargs
    assert args[0] == f"{pyicloud_service._auth_endpoint}/verify/phone"
    assert kwargs["json"] == {
        "phoneNumber": {"id": 3, "nonFTEU": False},
        "mode": "sms",
    }
    assert pyicloud_service.two_factor_delivery_method == "sms"


def test_request_2fa_code_prefers_trusted_device_bridge(
    pyicloud_service: PyiCloudService,
) -> None:
    """Request-7 style HSA2 challenges should start the bridge before SMS."""

    pyicloud_service.data = {
        "dsInfo": {"hsaVersion": 2},
        "hsaChallengeRequired": True,
        "hsaTrustedBrowser": False,
    }
    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "authFactors": ["web_piggybacking", "sms"],
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
        "phoneNumberVerification": {
            "trustedPhoneNumber": {
                "id": 3,
                "nonFTEU": False,
                "pushMode": "sms",
            }
        },
    }

    bridge_state = MagicMock()
    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service._trusted_device_bridge.start.return_value = bridge_state
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    assert pyicloud_service.request_2fa_code() is True

    pyicloud_service._trusted_device_bridge.start.assert_called_once()
    cast(Any, pyicloud_service.session).put.assert_not_called()
    assert pyicloud_service.two_factor_delivery_method == "trusted_device"
    assert pyicloud_service._trusted_device_bridge_state is bridge_state


def test_request_2fa_code_replaces_existing_bridge_state_before_restart(
    pyicloud_service: PyiCloudService,
) -> None:
    """Starting a new bridge prompt should close any previous.

    In-memory bridge session.
    """

    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
    }

    previous_bridge_state = MagicMock()
    next_bridge_state = MagicMock()
    pyicloud_service._trusted_device_bridge_state = previous_bridge_state
    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service._trusted_device_bridge.start.return_value = next_bridge_state
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    assert pyicloud_service.request_2fa_code() is True

    pyicloud_service._trusted_device_bridge.close.assert_called_once_with(
        previous_bridge_state
    )
    assert pyicloud_service._trusted_device_bridge_state is next_bridge_state


def test_request_2fa_code_falls_back_to_sms_when_bridge_fails(
    pyicloud_service: PyiCloudService,
) -> None:
    """Bridge bootstrap failures should fall back to SMS when Apple exposes it."""

    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
        "phoneNumberVerification": {
            "trustedPhoneNumber": {
                "id": 3,
                "nonFTEU": False,
                "pushMode": "sms",
            }
        },
    }

    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service._trusted_device_bridge.start.side_effect = (
        PyiCloudTrustedDevicePromptException("bridge failed")
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}
    cast(Any, pyicloud_service.session).data = {
        "scnt": "test_scnt",
        "session_id": "test_session_id",
    }

    assert pyicloud_service.request_2fa_code() is True

    args = cast(Any, pyicloud_service.session).put.call_args.args
    kwargs = cast(Any, pyicloud_service.session).put.call_args.kwargs
    assert args[0] == f"{pyicloud_service._auth_endpoint}/verify/phone"
    assert kwargs["json"] == {
        "phoneNumber": {"id": 3, "nonFTEU": False},
        "mode": "sms",
    }
    assert pyicloud_service.two_factor_delivery_method == "sms"
    assert pyicloud_service.two_factor_delivery_notice == (
        "Trusted-device prompt failed; falling back to SMS."
    )


def test_request_2fa_code_keeps_security_key_path_separate(
    pyicloud_service: PyiCloudService,
) -> None:
    """Security-key challenges should not start the bridge or SMS flows."""

    pyicloud_service._auth_data = {
        "fsaChallenge": {"challenge": "abc"},
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
        "phoneNumberVerification": {
            "trustedPhoneNumber": {
                "id": 3,
                "nonFTEU": False,
                "pushMode": "sms",
            }
        },
    }

    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service._session = MagicMock()
    pyicloud_service.session.headers = {"User-Agent": "test-agent"}

    assert pyicloud_service.request_2fa_code() is False

    pyicloud_service._trusted_device_bridge.start.assert_not_called()
    cast(Any, pyicloud_service.session).put.assert_not_called()
    assert pyicloud_service.two_factor_delivery_method == "security_key"


def test_validate_2fa_code_uses_nested_sms_phone_number(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested phone verification data should validate via the SMS endpoint."""

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 1}, "hsaChallengeRequired": False}
    pyicloud_service._auth_data = {
        "phoneNumberVerification": {
            "trustedPhoneNumber": {
                "id": 3,
                "nonFTEU": False,
                "pushMode": "sms",
            }
        }
    }
    monkeypatch.setattr(
        pyicloud_service,
        "trust_session",
        MagicMock(
            side_effect=lambda: (
                pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
            )
        ),
    )

    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        pyicloud_service._session = mock_session
        mock_session.data = {
            "scnt": "test_scnt",
            "session_id": "test_session_id",
            "session_token": "test_session_token",
        }

        mock_post_response = MagicMock()
        mock_post_response.status_code = 200
        mock_post_response.json.return_value = {"success": True}
        mock_session.post.return_value = mock_post_response

        assert pyicloud_service.validate_2fa_code("123456")

        args = mock_session.post.call_args.args
        kwargs = mock_session.post.call_args.kwargs
        assert args[0] == f"{pyicloud_service._auth_endpoint}/verify/phone/securitycode"
        assert kwargs["json"] == {
            "phoneNumber": {"id": 3, "nonFTEU": False},
            "securityCode": {"code": "123456"},
            "mode": "sms",
        }


def test_validate_2fa_code_defaults_sms_mode_when_push_mode_missing(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing SMS pushMode should still validate using the delivery.

    Mode used to trigger SMS.
    """

    pyicloud_service.data = {"dsInfo": {"hsaVersion": 1}, "hsaChallengeRequired": False}
    pyicloud_service._auth_data = {
        "phoneNumberVerification": {
            "trustedPhoneNumber": {
                "id": 3,
                "nonFTEU": False,
                "pushMode": None,
            }
        }
    }
    pyicloud_service._two_factor_delivery_method = "sms"
    monkeypatch.setattr(
        pyicloud_service,
        "trust_session",
        MagicMock(
            side_effect=lambda: (
                pyicloud_service.data.update({"hsaTrustedBrowser": True}) or True
            )
        ),
    )

    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        pyicloud_service._session = mock_session
        mock_session.data = {
            "scnt": "test_scnt",
            "session_id": "test_session_id",
            "session_token": "test_session_token",
        }

        mock_post_response = MagicMock()
        mock_post_response.status_code = 200
        mock_post_response.json.return_value = {"success": True}
        mock_session.post.return_value = mock_post_response

        assert pyicloud_service.validate_2fa_code("123456")

        kwargs = mock_session.post.call_args.kwargs
        assert kwargs["json"]["mode"] == "sms"


def test_validate_2fa_code_failure(pyicloud_service: PyiCloudService) -> None:
    """Test the validate_2fa_code method with an invalid code."""
    exception = PyiCloudAPIResponseException("Invalid code")
    exception.code = -21669
    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        mock_session.post.side_effect = exception
        pyicloud_service._session = mock_session
        assert not pyicloud_service.validate_2fa_code("000000")


@patch("pyicloud.base.CtapHidDevice.list_devices", return_value=[MagicMock()])
@patch("pyicloud.base.Fido2Client")
def test_confirm_security_key_success(
    mock_fido2_client_cls: MagicMock,
    mock_list_devices: MagicMock,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the FIDO2 WebAuthn flow works"""
    rp_id = "example.com"
    challenge = "ZmFrZV9jaGFsbGVuZ2U"

    # Arrange
    monkeypatch.setattr(
        pyicloud_service, "_submit_webauthn_assertion_response", MagicMock()
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", MagicMock())

    # Simulated WebAuthn options returned from backend
    pyicloud_service._auth_data = {
        "fsaChallenge": {
            "challenge": challenge,  # base64url(fake_challenge)
            "keyHandles": ["a2V5MQ", "a2V5Mg"],  # base64url(fake_key_ids)
            "rpId": rp_id,
        }
    }

    # Simulated FIDO2 response
    mock_response = MagicMock()
    mock_response.response = MagicMock()
    mock_response.response.client_data = b"client_data"
    mock_response.response.signature = b"signature"
    mock_response.response.authenticator_data = b"auth_data"
    mock_response.response.user_handle = b"user_handle"
    mock_response.raw_id = b"cred_id"

    mock_fido2_client = MagicMock()
    mock_fido2_client.get_assertion.return_value.get_response.return_value = (
        mock_response
    )
    mock_fido2_client_cls.return_value = mock_fido2_client

    # Act
    pyicloud_service.confirm_security_key()

    # Assert
    mock_list_devices.assert_called_once()
    mock_fido2_client.get_assertion.assert_called_once()

    # Check if data was submitted correctly
    cast(
        Any, pyicloud_service._submit_webauthn_assertion_response
    ).assert_called_once_with({
        "challenge": challenge,
        "rpId": rp_id,
        "clientData": b64_encode(mock_response.response.client_data),
        "signatureData": b64_encode(mock_response.response.signature),
        "authenticatorData": b64_encode(mock_response.response.authenticator_data),
        "userHandle": b64_encode(mock_response.response.user_handle),
        "credentialID": b64_encode(mock_response.raw_id),
    })

    cast(Any, pyicloud_service.trust_session).assert_called_once()


def _arrange_security_key_ceremony(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Arrange a pending WebAuthn challenge for confirm_security_key()."""
    monkeypatch.setattr(
        pyicloud_service, "_submit_webauthn_assertion_response", MagicMock()
    )
    monkeypatch.setattr(pyicloud_service, "trust_session", MagicMock())
    pyicloud_service._auth_data = {
        "fsaChallenge": {
            "challenge": "ZmFrZV9jaGFsbGVuZ2U",
            "keyHandles": ["a2V5MQ"],
            "rpId": "example.com",
        }
    }


@patch("pyicloud.base.Fido2Client")
def test_confirm_security_key_passes_cancel_event(
    mock_fido2_client_cls: MagicMock,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a cancel event is passed to the FIDO2 assertion."""
    _arrange_security_key_ceremony(pyicloud_service, monkeypatch)
    mock_response = MagicMock()
    mock_response.response.client_data = b"client_data"
    mock_response.response.signature = b"signature"
    mock_response.response.authenticator_data = b"auth_data"
    mock_response.response.user_handle = None
    mock_response.raw_id = b"cred_id"
    mock_fido2_client = mock_fido2_client_cls.return_value
    mock_fido2_client.get_assertion.return_value.get_response.return_value = (
        mock_response
    )
    cancel = Event()

    pyicloud_service.confirm_security_key(MagicMock(), event=cancel)

    assert mock_fido2_client.get_assertion.call_args.kwargs["event"] is cancel


@patch("pyicloud.base.Fido2Client")
def test_confirm_security_key_cancel_event_raises_timeout(
    mock_fido2_client_cls: MagicMock,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a set cancel event surfaces as a pyicloud timeout exception."""
    _arrange_security_key_ceremony(pyicloud_service, monkeypatch)
    # fido2 leaves the ClientError constructor unannotated.
    client_error = ClientError(ClientError.ERR.TIMEOUT)  # type: ignore[no-untyped-call]
    mock_fido2_client_cls.return_value.get_assertion.side_effect = client_error
    device = MagicMock()
    cancel = Event()
    cancel.set()

    with pytest.raises(PyiCloudSecurityKeyTimeoutException):
        pyicloud_service.confirm_security_key(device, event=cancel)


@patch("pyicloud.base.Fido2Client")
def test_confirm_security_key_wraps_client_error(
    mock_fido2_client_cls: MagicMock,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that fido2 client errors are wrapped in a pyicloud exception."""
    _arrange_security_key_ceremony(pyicloud_service, monkeypatch)
    # fido2 leaves the ClientError constructor unannotated.
    client_error = ClientError(  # type: ignore[no-untyped-call]
        ClientError.ERR.OTHER_ERROR
    )
    mock_fido2_client_cls.return_value.get_assertion.side_effect = client_error
    device = MagicMock()
    cancel = Event()

    with pytest.raises(PyiCloudSecurityKeyException) as exc_info:
        pyicloud_service.confirm_security_key(device, event=cancel)

    assert exc_info.value.__cause__ is client_error


@patch("pyicloud.base.Fido2Client")
def test_confirm_security_key_reports_failure_not_timeout_when_event_set_late(
    mock_fido2_client_cls: MagicMock,
    pyicloud_service: PyiCloudService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test a non-timeout failure is not masked by an event set afterwards."""
    _arrange_security_key_ceremony(pyicloud_service, monkeypatch)
    # A genuine ceremony failure can race with the caller setting the cancel
    # event, and must still be reported as a failure rather than a timeout.
    # fido2 leaves the ClientError constructor unannotated.
    client_error = ClientError(  # type: ignore[no-untyped-call]
        ClientError.ERR.DEVICE_INELIGIBLE
    )
    mock_fido2_client_cls.return_value.get_assertion.side_effect = client_error
    device = MagicMock()
    cancel = Event()
    cancel.set()

    with pytest.raises(PyiCloudSecurityKeyException) as exc_info:
        pyicloud_service.confirm_security_key(device, event=cancel)

    assert not isinstance(exc_info.value, PyiCloudSecurityKeyTimeoutException)
    assert exc_info.value.__cause__ is client_error


def test_get_webservice_url_success(pyicloud_service: PyiCloudService) -> None:
    """Test the get_webservice_url method with a valid key."""
    pyicloud_service._webservices = {"test_key": {"url": "https://example.com"}}
    url: str = pyicloud_service.get_webservice_url("test_key")
    assert url == "https://example.com"


def test_get_webservice_url_failure(pyicloud_service: PyiCloudService) -> None:
    """Test the get_webservice_url method with an invalid key."""
    pyicloud_service._webservices = {}
    with pytest.raises(PyiCloudServiceNotActivatedException):
        pyicloud_service.get_webservice_url("invalid_key")


@pytest.mark.parametrize(
    "entry",
    [
        # The shape a live account actually returns for `schoolwork`.
        pytest.param({}, id="empty-entry"),
        pytest.param({"url": None}, id="null-url"),
        pytest.param({"url": ""}, id="empty-url"),
        pytest.param({"url": "   "}, id="blank-url"),
        pytest.param({"status": "active"}, id="status-but-no-url"),
    ],
)
def test_get_webservice_url_rejects_an_entry_without_a_url(
    pyicloud_service: PyiCloudService, entry: dict[str, Any]
) -> None:
    """An advertised key with no usable url must not raise a bare KeyError.

    Apple advertises `schoolwork: {}` on real accounts. Indexing ["url"] there
    raised KeyError('url'), which is not a PyiCloudException, so callers could
    not catch it alongside the not-activated case it is equivalent to.
    """

    pyicloud_service._webservices = {"schoolwork": entry}

    with pytest.raises(PyiCloudServiceNotActivatedException) as excinfo:
        pyicloud_service.get_webservice_url("schoolwork")

    message = str(excinfo.value)
    assert "schoolwork" in message
    assert "without a usable url" in message


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("https://p51-schoolwork.icloud.com", id="entry-is-a-string"),
        pytest.param([], id="entry-is-a-list"),
        pytest.param(42, id="entry-is-a-number"),
        pytest.param(True, id="entry-is-a-bool"),
    ],
)
def test_get_webservice_url_rejects_an_entry_that_is_not_a_mapping(
    pyicloud_service: PyiCloudService, entry: Any
) -> None:
    """A malformed entry must not escape as an AttributeError.

    The map is Apple's JSON and the `webservices` setter takes it unvalidated,
    so the annotation is not a guarantee. `.get` on a non-mapping raised
    AttributeError, which callers catching this library's own errors miss --
    the same failure mode as the KeyError this exception replaced.
    """

    pyicloud_service._webservices = {"schoolwork": entry}

    with pytest.raises(PyiCloudServiceNotActivatedException):
        pyicloud_service.get_webservice_url("schoolwork")


@pytest.mark.parametrize(
    "webservices",
    [
        pytest.param("not-a-map", id="map-is-a-string"),
        pytest.param(["drivews"], id="map-is-a-list"),
        pytest.param(0, id="map-is-a-number"),
    ],
)
def test_get_webservice_url_rejects_a_map_that_is_not_a_mapping(
    pyicloud_service: PyiCloudService, webservices: Any
) -> None:
    """The same guard applies one level up, where the setter can also be fed."""

    pyicloud_service._webservices = webservices

    with pytest.raises(PyiCloudServiceNotActivatedException):
        pyicloud_service.get_webservice_url("drivews")


def test_get_webservice_url_distinguishes_absent_from_malformed(
    pyicloud_service: PyiCloudService,
) -> None:
    """Both raise the same type, but the message says which happened.

    The distinction is upstream state worth quoting in a bug report: Apple not
    advertising a key at all is a different event from advertising it broken.
    """

    pyicloud_service._webservices = {"schoolwork": {}}

    with pytest.raises(PyiCloudServiceNotActivatedException) as malformed:
        pyicloud_service.get_webservice_url("schoolwork")
    with pytest.raises(PyiCloudServiceNotActivatedException) as absent:
        pyicloud_service.get_webservice_url("never-advertised")

    assert "without a usable url" in str(malformed.value)
    assert "without a usable url" not in str(absent.value)


def test_get_webservice_url_without_any_map(
    pyicloud_service: PyiCloudService,
) -> None:
    """Resolving before authentication reports the service as unavailable."""

    pyicloud_service._webservices = None

    with pytest.raises(PyiCloudServiceNotActivatedException):
        pyicloud_service.get_webservice_url("drivews")


def test_trust_session_success(pyicloud_service: PyiCloudService) -> None:
    """Test the trust_session method with a successful response."""

    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        mock_session.data = {
            "scnt": "test_scnt",
            "session_id": "test_session_id",
            "session_token": "test_session_token",
        }
        mock_session.post.return_value.json.return_value = {
            "termsUpdateNeeded": False,
            "hsaTrustedBrowser": True,
        }
        pyicloud_service._session = mock_session
        assert pyicloud_service.trust_session()


def test_trust_session_refreshes_webservices(
    pyicloud_service: PyiCloudService,
) -> None:
    """Trusting a session must refresh the webservices map, not just the data.

    Apple's pre-2FA accountLogin response carries a reduced webservices map.
    trust_session() re-authenticates with the session token and receives the
    complete one, so `_webservices` has to be refreshed alongside `data`;
    otherwise get_webservice_url() raises for a service that is present in
    `data["webservices"]`.
    """

    pyicloud_service.data = {
        "webservices": {"ckdatabasews": {"url": "https://p51-ckdatabasews.example"}}
    }
    pyicloud_service._update_state()
    assert "drivews" not in (pyicloud_service.webservices or {})

    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        mock_session.data = {
            "session_token": "test_session_token",
            "account_country": "GBR",
        }
        mock_session.post.return_value.json.return_value = {
            "dsInfo": {"dsid": "12345"},
            "hsaTrustedBrowser": True,
            "webservices": {
                "ckdatabasews": {"url": "https://p51-ckdatabasews.example"},
                "drivews": {"pcsRequired": True, "url": "https://p51-drivews.example"},
            },
        }
        pyicloud_service._session = mock_session
        assert pyicloud_service.trust_session()

    assert (
        pyicloud_service.get_webservice_url("drivews") == "https://p51-drivews.example"
    )


def test_trust_session_failure(pyicloud_service: PyiCloudService) -> None:
    """Test the trust_session method with a failed response."""
    with patch("pyicloud.base.PyiCloudSession") as mock_session:
        pyicloud_service._session = mock_session
        mock_session.get.side_effect = PyiCloudAPIResponseException("Trust failed")
        assert not pyicloud_service.trust_session()


@pytest.mark.parametrize(
    ("keep_trusted", "all_sessions", "expected_payload"),
    [
        (False, False, {"trustBrowser": False, "allBrowsers": False}),
        (True, False, {"trustBrowser": True, "allBrowsers": False}),
        (False, True, {"trustBrowser": False, "allBrowsers": True}),
        (True, True, {"trustBrowser": True, "allBrowsers": True}),
    ],
)
def test_logout_payload_mappings(
    pyicloud_service: PyiCloudService,
    keep_trusted: bool,
    all_sessions: bool,
    expected_payload: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Logout should map CLI semantics to Apple's payload exactly."""

    pyicloud_service.params["dsid"] = "123"
    pyicloud_service.session.cookies = MagicMock()
    pyicloud_service.session.cookies.get.return_value = "cookie"
    monkeypatch.setattr(pyicloud_service.session, "clear_persistence", MagicMock())
    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(
            return_value=MagicMock(json=MagicMock(return_value={"success": True}))
        ),
    )

    result = pyicloud_service.logout(
        keep_trusted=keep_trusted,
        all_sessions=all_sessions,
    )

    kwargs = cast(Any, pyicloud_service.session).post.call_args.kwargs
    assert kwargs["params"]["dsid"] == "123"
    assert kwargs["headers"] == {"Content-Type": "text/plain;charset=UTF-8"}
    assert json.loads(kwargs["data"]) == expected_payload
    assert result["payload"] == expected_payload
    assert result["remote_logout_confirmed"] is True


def test_logout_clears_authenticated_state(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logout should clear in-memory auth state and persisted session data."""

    pyicloud_service.data = {"dsInfo": {"dsid": "123"}}
    pyicloud_service.params["dsid"] = "123"
    pyicloud_service._devices = MagicMock()
    pyicloud_service.session.cookies = MagicMock()
    pyicloud_service.session.cookies.get.return_value = "cookie"
    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(side_effect=PyiCloudAPIResponseException("logout failed")),
    )
    monkeypatch.setattr(pyicloud_service.session, "clear_persistence", MagicMock())

    result = pyicloud_service.logout()

    assert result["remote_logout_confirmed"] is False
    assert result["local_session_cleared"] is True
    cast(Any, pyicloud_service.session).clear_persistence.assert_called_once_with(
        remove_files=True
    )
    assert pyicloud_service.data == {}
    assert "dsid" not in pyicloud_service.params
    assert pyicloud_service._devices is None


def test_logout_closes_active_trusted_device_bridge_state(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logout should close any active trusted-device bridge session.

    Before clearing state.
    """

    bridge_state = MagicMock()
    pyicloud_service._trusted_device_bridge_state = bridge_state
    pyicloud_service._trusted_device_bridge = MagicMock()
    pyicloud_service.session.cookies = MagicMock()
    pyicloud_service.session.cookies.get.return_value = None
    monkeypatch.setattr(pyicloud_service.session, "clear_persistence", MagicMock())

    pyicloud_service.logout()

    pyicloud_service._trusted_device_bridge.close.assert_called_once_with(bridge_state)
    assert pyicloud_service._trusted_device_bridge_state is None


def test_cookiejar_path_property(pyicloud_session: PyiCloudSession) -> None:
    """Test the cookiejar_path property."""
    path: str = pyicloud_session.cookiejar_path
    assert isinstance(path, str)


def test_session_path_property(pyicloud_session: PyiCloudSession) -> None:
    """Test the session_path property."""
    path: str = pyicloud_session.session_path
    assert isinstance(path, str)


def test_clear_persistence_removes_session_and_cookie_files(
    pyicloud_session: PyiCloudSession,
) -> None:
    """Session persistence cleanup should clear cookies and remove persisted files."""

    pyicloud_session._data = {"session_token": "token"}
    with patch("pyicloud.session.os.remove") as mock_remove:
        pyicloud_session.clear_persistence()

    cast(Any, pyicloud_session.cookies).clear.assert_called_once_with()
    assert pyicloud_session.data == {}
    assert mock_remove.call_count == 2
    removed_paths = {call.args[0] for call in mock_remove.call_args_list}
    assert removed_paths == {
        pyicloud_session.cookiejar_path,
        pyicloud_session.session_path,
    }


def test_clear_persistence_replaces_cookiejar_after_clear_failure(
    pyicloud_session: PyiCloudSession,
) -> None:
    """Cookie clear failures should reset the in-memory jar before cleanup continues."""

    broken_cookie_jar = MagicMock()
    broken_cookie_jar.clear.side_effect = RuntimeError("boom")
    pyicloud_session.cookies = broken_cookie_jar

    with patch("pyicloud.session.os.remove"):
        pyicloud_session.clear_persistence()

    broken_cookie_jar.clear.assert_called_once_with()
    assert isinstance(pyicloud_session.cookies, PyiCloudCookieJar)
    assert pyicloud_session.cookies.filename == pyicloud_session.cookiejar_path


def test_requires_2sa_property(pyicloud_service: PyiCloudService) -> None:
    """Test the requires_2sa property."""
    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}}
    assert pyicloud_service.requires_2sa


def test_requires_2fa_property(pyicloud_service: PyiCloudService) -> None:
    """Test the requires_2fa property."""
    pyicloud_service.data = LOGIN_2FA
    assert pyicloud_service.requires_2fa


def test_is_trusted_session_property(pyicloud_service: PyiCloudService) -> None:
    """Test the is_trusted_session property."""
    pyicloud_service.data = {"dsInfo": {"hsaVersion": 2}}
    assert not pyicloud_service.is_trusted_session


def test_request_success(
    _mock_atomic_paths: None, pyicloud_service_working: PyiCloudService
) -> None:
    """Test the request method with a successful response."""
    with (
        patch("requests.Session.request") as mock_request,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=True),
        patch("http.cookiejar.LWPCookieJar.save") as mock_save,
        patch("http.cookiejar.LWPCookieJar.load") as mock_load,
        patch("pyicloud.cookie_jar.PyiCloudCookieJar.copy") as mock_copy,
    ):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"success": True}
        mock_response.headers.get.return_value = "application/json"
        mock_request.return_value = mock_response

        mock_copy.return_value = MagicMock()

        pyicloud_session = PyiCloudSession(
            service=pyicloud_service_working,
            client_id="",
            cookie_directory="",
        )

        response: Response = pyicloud_session.request(
            "POST", "https://example.com", data={"key": "value"}
        )
        assert response.json() == {"success": True}
        assert response.headers.get("Content-Type") == "application/json"
        mock_request.assert_called_once_with(
            method="POST",
            url="https://example.com",
            data={"key": "value"},
            params=None,
            headers=None,
            cookies=None,
            files=None,
            auth=None,
            timeout=None,
            allow_redirects=True,
            proxies=None,
            hooks=None,
            stream=None,
            verify=None,
            cert=None,
            json=None,
        )
        mock_save.assert_called_once_with(
            mock_copy.return_value,
            filename="testexamplecom.cookiejar",
            ignore_discard=True,
            ignore_expires=False,
        )
        mock_load.assert_called_once_with(
            filename="testexamplecom.cookiejar",
            ignore_discard=True,
            ignore_expires=False,
        )


def test_session_persistence_excludes_trusted_device_bridge_state(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Bridge-only state should remain in memory and never be written.

    To persisted session files.
    """

    test_base = Path(tempfile.gettempdir()) / "python-test-results"
    test_base.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(prefix="bridge-auth-", dir=test_base))
    session = PyiCloudSession(
        service=pyicloud_service_working,
        client_id="",
        cookie_directory=str(temp_root),
    )
    pyicloud_service_working._session = session
    bridge_state = MagicMock(
        push_token="bridge-ptkn",
        session_uuid="bridge-session-uuid",
        idmsdata="bridge-idmsdata",
        encrypted_code="bridge-encrypted-code",
    )
    pyicloud_service_working._trusted_device_bridge_state = bridge_state
    session._data = {
        "session_token": "valid-token",
        "session_id": "persisted-session-id",
        "push_token": bridge_state.push_token,
        "session_uuid": bridge_state.session_uuid,
        "idmsdata": bridge_state.idmsdata,
        "encrypted_code": bridge_state.encrypted_code,
    }

    session._save_session_data()

    persisted_session = Path(session.session_path).read_text(encoding="utf-8")
    for secret_value in (
        "bridge-ptkn",
        "bridge-session-uuid",
        "bridge-idmsdata",
        "bridge-encrypted-code",
    ):
        assert secret_value not in persisted_session

    cookiejar_path = Path(session.cookiejar_path)
    if cookiejar_path.exists():
        persisted_cookiejar = cookiejar_path.read_text(encoding="utf-8")
        for secret_value in (
            "bridge-ptkn",
            "bridge-session-uuid",
            "bridge-idmsdata",
            "bridge-encrypted-code",
        ):
            assert secret_value not in persisted_cookiejar


def test_request_failure(
    _mock_atomic_paths: None, pyicloud_service_working: PyiCloudService
) -> None:
    """Test the request method with a failure response."""

    with (
        patch("requests.Session.request") as mock_request,
        patch("builtins.open", new_callable=mock_open) as open_mock,
        patch("http.cookiejar.LWPCookieJar.save") as mock_save,
        patch("os.path.exists", return_value=False),
    ):
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.ok = False
        mock_response.json.return_value = {"error": "Bad Request"}
        mock_response.headers.get.return_value = "application/json"
        mock_request.return_value = mock_response
        pyicloud_session = PyiCloudSession(
            pyicloud_service_working, "", cookie_directory=""
        )
        with pytest.raises(PyiCloudAPIResponseException):
            pyicloud_session.request(
                "POST", "https://example.com", data={"key": "value"}
            )

        mock_request.assert_called_once_with(
            method="POST",
            url="https://example.com",
            data={"key": "value"},
            params=None,
            headers=None,
            cookies=None,
            files=None,
            auth=None,
            timeout=None,
            allow_redirects=True,
            proxies=None,
            hooks=None,
            stream=None,
            verify=None,
            cert=None,
            json=None,
        )
        mock_save.assert_called_once()
        assert open_mock.call_count == 2


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # Query strings carry the dsid and client identifiers.
        (
            "https://p31-uploadimagews.icloud.com/upload?f=a.jpg&dsid=108580123",
            "p31-uploadimagews.icloud.com/upload",
        ),
        # Content hosts put the dsid in the path instead.
        (
            "https://cws.icloud-content.com:443/108580123/singleFileUpload?tk=secret",
            "cws.icloud-content.com:443/<id>/singleFileUpload",
        ),
        # Credentials in the netloc are dropped with the userinfo.
        (
            "https://user:pw@p51-drivews.icloud.com/ws/com.apple.CloudDocs",
            "p51-drivews.icloud.com/ws/com.apple.CloudDocs",
        ),
        # Short numeric segments are route structure, not identifiers.
        (
            "https://p51-ckdatabasews.icloud.com/database/1/com.apple.photos/records",
            "p51-ckdatabasews.icloud.com/database/1/com.apple.photos/records",
        ),
        (b"https://example.com/path?token=secret", "example.com/path"),
    ],
)
def test_describe_endpoint_is_safe_to_quote(url: str | bytes, expected: str) -> None:
    """The endpoint label identifies the route without leaking identifiers."""

    label = describe_endpoint(url)
    assert label == expected
    assert "secret" not in label
    assert "108580123" not in label


@pytest.mark.parametrize("json_body", [True, False])
def test_request_reports_a_withdrawn_endpoint(
    _mock_atomic_paths: None,
    pyicloud_service_working: PyiCloudService,
    json_body: bool,
) -> None:
    """A 410 identifies itself as a withdrawn endpoint, body or no body.

    Apple sent a JSON body when it withdrew the Photos upload endpoint, but
    nothing guarantees that, so the signal is taken from the status code.

    Both bodies here are non-empty and carry an identifier, because
    ``PyiCloudAPIResponseException`` appends ``response.text`` to the message
    and an empty body would let that leak past the assertions below.
    """

    dsid = "108580123"

    with (
        patch("requests.Session.request") as mock_request,
        patch("builtins.open", new_callable=mock_open),
        patch("http.cookiejar.LWPCookieJar.save"),
        patch("os.path.exists", return_value=False),
    ):
        mock_response = MagicMock()
        mock_response.status_code = 410
        mock_response.ok = False
        if json_body:
            body = f'{{"errorReason": "Gone", "errorCode": 410, "dsid": "{dsid}"}}'
            mock_response.json.return_value = {"errorReason": "Gone", "errorCode": 410}
            mock_response.headers.get.return_value = "application/json"
        else:
            body = f"<html><body>Gone (dsid {dsid})</body></html>"
            mock_response.json.side_effect = ValueError("not json")
            mock_response.headers.get.return_value = "text/html"
        mock_response.text = body
        mock_request.return_value = mock_response
        pyicloud_session = PyiCloudSession(
            pyicloud_service_working, "", cookie_directory=""
        )

        with pytest.raises(PyiCloudEndpointGoneException) as excinfo:
            pyicloud_session.request(
                "POST",
                "https://p31-uploadimagews.icloud.com:443/upload"
                "?filename=cat.jpg&dsid=108580123",
            )

    error = excinfo.value
    assert error.code == 410
    assert error.endpoint == "p31-uploadimagews.icloud.com:443/upload"
    # The message is meant to be pasted into a bug report, so neither the URL
    # nor the response body may contribute an identifier to it.
    assert "dsid" not in str(error)
    assert dsid not in str(error)
    assert body not in str(error)
    assert "github.com/timlaing/pyicloud/issues" in str(error)
    # Withheld from the message, not discarded: the whole response, body
    # included, is still attached for debugging.
    assert error.response is mock_response
    # Existing handlers must keep catching it.
    assert isinstance(error, PyiCloudAPIResponseException)


def test_request_raw_normalizes_transport_failure(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Raw requests should keep the session's normalized transport failure contract."""

    with patch("requests.Session.request") as mock_request:
        mock_request.side_effect = requests.exceptions.Timeout("timed out")
        test_base = Path(tempfile.gettempdir()) / "python-test-results"
        test_base.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix="request-raw-", dir=test_base))
        pyicloud_session = PyiCloudSession(
            pyicloud_service_working, "", cookie_directory=str(temp_root)
        )

        with pytest.raises(
            PyiCloudAPIResponseException, match="Request failed to iCloud"
        ):
            pyicloud_session.request_raw("GET", "https://example.com")


def test_request_with_custom_headers(
    _mock_atomic_paths: None, pyicloud_service_working: PyiCloudService
) -> None:
    """Test the request method with custom headers."""
    with (
        patch("requests.Session.request") as mock_request,
        patch("builtins.open", new_callable=mock_open),
        patch("http.cookiejar.LWPCookieJar.save") as mock_save,
        patch("os.path.exists", return_value=False),
    ):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": "header test"}
        mock_response.headers.get.return_value = "application/json"
        mock_request.return_value = mock_response
        pyicloud_session = PyiCloudSession(
            pyicloud_service_working, "", cookie_directory=""
        )

        response: Response = pyicloud_session.request(
            "GET",
            "https://example.com",
            headers={"Custom-Header": "Value"},
        )
        assert response.json() == {"data": "header test"}
        assert response.headers.get("Content-Type") == "application/json"
        mock_request.assert_called_once_with(
            method="GET",
            url="https://example.com",
            data=None,
            headers={"Custom-Header": "Value"},
            params=None,
            cookies=None,
            files=None,
            auth=None,
            timeout=None,
            allow_redirects=True,
            proxies=None,
            hooks=None,
            stream=None,
            verify=None,
            cert=None,
            json=None,
        )
        mock_save.assert_called_once()


def test_request_error_handling_for_response_conditions(
    _mock_atomic_paths: None,
) -> None:
    """Mock the get_webservice_url to return a valid fmip_url."""
    pyicloud_service = MagicMock(spec=PyiCloudService)
    with (  # noqa: S5778
        pytest.raises(PyiCloudAPIResponseException),
        patch("requests.Session.request") as mock_request,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
        patch("http.cookiejar.LWPCookieJar.save"),
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://fmip.example.com",
        ),
    ):
        # Mock the response with conditions that cause an error.
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.ok = False
        mock_response.json.return_value = {"error": "Server Error"}
        mock_response.headers.get.return_value = "application/json"
        mock_request.return_value = mock_response

        pyicloud_session = PyiCloudSession(pyicloud_service, "", cookie_directory="")
        pyicloud_service.data = {"session_token": "valid_token"}

        # Use the mocked fmip_url in the request.
        pyicloud_session.request("GET", "https://fmip.example.com/path")


def test_raise_error_2sa_required(pyicloud_session: PyiCloudSession) -> None:
    """Test the _raise_error method with a 2SA required exception."""
    response = MagicMock()
    with (  # noqa: S5778
        pytest.raises(PyiCloud2SARequiredException),
        patch("pyicloud.base.PyiCloudService.requires_2sa", return_value=True),
    ):
        pyicloud_session._raise_error(
            code=401,
            reason="Missing X-APPLE-WEBAUTH-TOKEN cookie",
            response=response,
        )


def test_raise_error_service_not_activated(pyicloud_session: PyiCloudSession) -> None:
    """Test the _raise_error method with a service not activated exception."""
    response = MagicMock()
    with pytest.raises(PyiCloudServiceNotActivatedException):
        pyicloud_session._raise_error(
            code="ZONE_NOT_FOUND", reason="ServiceNotActivated", response=response
        )


def test_raise_error_access_denied(pyicloud_session: PyiCloudSession) -> None:
    """Test the _raise_error method with an access denied exception."""
    response = MagicMock()
    with pytest.raises(PyiCloudAPIResponseException):
        pyicloud_session._raise_error(
            code="ACCESS_DENIED", reason="ACCESS_DENIED", response=response
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"authType": "hsa2"},
        {"authenticationType": "hsa2"},
        {"authType": "other", "authenticationType": "hsa2"},
    ],
)
def test_handle_request_error_two_factor(
    pyicloud_session: PyiCloudSession, payload: dict[str, str]
) -> None:
    """2FA is detected via either response key.

    Covers apple's alternate 'authenticationType' key, and the case where both
    keys are present but 'authType' carries a non-hsa2 (truthy) value.
    """
    response = MagicMock()
    response.json.return_value = payload
    response.headers = {"Content-Type": "application/json"}
    with pytest.raises(PyiCloud2FARequiredException):
        pyicloud_session._handle_request_error(
            status_code=AppleAuthError.TWO_FACTOR_REQUIRED,
            response=response,
        )


@pytest.mark.parametrize(
    "json_result",
    [
        None,
        "not a dict",
        [],
    ],
)
def test_handle_request_error_two_factor_invalid_json_body(
    pyicloud_session: PyiCloudSession, json_result: object
) -> None:
    """A non-object/invalid 409 body falls through to the generic error path.

    The HSA2 detector must not raise a JSON parsing or attribute error that
    masks the intended PyiCloudAPIResponseException.
    """
    response = MagicMock()
    response.json.return_value = json_result
    response.headers = {"Content-Type": "application/json"}
    response.reason = "Conflict"
    response.text = ""
    with pytest.raises(PyiCloudAPIResponseException):
        pyicloud_session._handle_request_error(
            status_code=AppleAuthError.TWO_FACTOR_REQUIRED,
            response=response,
        )


def test_handle_request_error_two_factor_json_decode_error(
    pyicloud_session: PyiCloudSession,
) -> None:
    """A 409 whose JSON body fails to decode falls through to the generic path."""
    response = MagicMock()
    response.json.side_effect = ValueError("bad json")
    response.headers = {"Content-Type": "application/json"}
    response.reason = "Conflict"
    response.text = ""
    with pytest.raises(PyiCloudAPIResponseException):
        pyicloud_session._handle_request_error(
            status_code=AppleAuthError.TWO_FACTOR_REQUIRED,
            response=response,
        )


@pytest.mark.parametrize("code", [-20209, "-20209"])
@pytest.mark.parametrize(
    "content_type", ["application/json;charset=UTF-8", "text/plain"]
)
def test_request_account_locked(
    pyicloud_service_working: PyiCloudService,
    code: int | str,
    content_type: str,
) -> None:
    """A nested Apple service error identifies a lock through the request path."""
    response = MagicMock()
    response.status_code = AppleAuthError.FORBIDDEN
    response.ok = False
    response.reason = "Forbidden"
    response.headers = {"Content-Type": content_type}
    response.json.return_value = {
        "serviceErrors": [
            {
                "code": code,
                "message": "This Apple Account has been locked for security reasons.",
                "private": "session-identifier",
            }
        ]
    }
    response.text = "response containing session-identifier"
    response.raise_for_status.side_effect = HTTPError(response=response)

    with patch.object(PyiCloudSession, "_load_session_data"):
        pyicloud_session = PyiCloudSession(
            pyicloud_service_working, "", cookie_directory=""
        )

    with (
        patch("requests.Session.request", return_value=response),
        patch.object(pyicloud_session, "_save_session_data"),
        pytest.raises(PyiCloudAccountLockedException) as excinfo,
    ):
        pyicloud_session.request(
            "POST", "https://idmsa.apple.com/appleauth/auth/signin/complete"
        )

    error = excinfo.value
    assert error.code == code
    assert error.response is response
    assert isinstance(error, PyiCloudFailedLoginException)
    assert "session-identifier" not in str(error)


def test_request_forbidden_without_lock_keeps_body_reason(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """A non-JSON 403 that is not a lock still reports the response body."""
    response = MagicMock()
    response.status_code = AppleAuthError.FORBIDDEN
    response.ok = False
    response.reason = "Forbidden"
    response.headers = {"Content-Type": "text/html"}
    response.json.side_effect = ValueError("not json")
    response.text = "<html>Access denied</html>"
    response.raise_for_status.side_effect = HTTPError(response=response)

    with patch.object(PyiCloudSession, "_load_session_data"):
        pyicloud_session = PyiCloudSession(
            pyicloud_service_working, "", cookie_directory=""
        )

    with (
        patch("requests.Session.request", return_value=response),
        patch.object(pyicloud_session, "_save_session_data"),
        pytest.raises(PyiCloudAPIResponseException) as excinfo,
    ):
        pyicloud_session.request(
            "POST", "https://idmsa.apple.com/appleauth/auth/signin/complete"
        )

    assert str(excinfo.value) == "<html>Access denied</html> (403)"
    assert excinfo.value.response is response


def test_account_locked_bypasses_authentication_fallbacks(
    pyicloud_service: PyiCloudService,
) -> None:
    """An account lock is not retried as an ordinary failed login."""
    error = PyiCloudAccountLockedException("-20209", MagicMock())
    pyicloud_service.data = {"apps": {"find": {"canLaunchWithOneFactor": True}}}

    with patch.object(
        pyicloud_service,
        "_authenticate_with_credentials_service",
        side_effect=error,
    ) as authenticate_with_credentials:
        with pytest.raises(PyiCloudAccountLockedException):
            pyicloud_service._try_service_one_factor_login("find")
        authenticate_with_credentials.assert_called_once_with("find")

    with (
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=error,
        ) as authenticate_with_token,
        patch.object(pyicloud_service, "_srp_authentication") as srp_authentication,
    ):
        with pytest.raises(PyiCloudAccountLockedException):
            pyicloud_service._authenticate()
        authenticate_with_token.assert_called_once_with()
        srp_authentication.assert_not_called()

    pyicloud_service.session.data["session_token"] = "token"
    with patch.object(
        pyicloud_service,
        "_authenticate_with_token",
        side_effect=error,
    ) as authenticate_with_paused_token:
        with pytest.raises(PyiCloudAccountLockedException):
            pyicloud_service._login_with_paused_token()
        authenticate_with_paused_token.assert_called_once_with(require_trust=False)


def test_request_pcs_for_service_icdrs_not_disabled(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service when ICDRS is not disabled.

    (Should early return).
    """
    mock_logger = MagicMock()
    pyicloud_service._session = MagicMock()
    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(
            return_value=MagicMock(
                json=MagicMock(return_value={"isICDRSDisabled": False})
            )
        ),
    )
    pyicloud_service.params = {}
    with patch("pyicloud.base.LOGGER", mock_logger):
        monkeypatch.setattr(pyicloud_service, "_send_pcs_request", MagicMock())
        pyicloud_service._request_pcs_for_service("photos")
        mock_logger.debug.assert_any_call(
            "Skipping PCS request because Apple reports ICDRS is enabled"
        )
        cast(Any, pyicloud_service._send_pcs_request).assert_not_called()


def test_request_pcs_for_service_consent_needed_and_notification_sent(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service when device consent is needed.

    And notification is sent.
    """
    # First call: ICDRS disabled, device not consented
    # Second call: device consented (simulate after waiting)
    consent_states: list[dict[str, bool]] = [
        {"isICDRSDisabled": True, "isDeviceConsentedForPCS": False},
        {"isICDRSDisabled": True, "isDeviceConsentedForPCS": True},
    ]

    monkeypatch.setattr(
        pyicloud_service, "_check_pcs_consent", MagicMock(side_effect=consent_states)
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    pyicloud_service._session.post.return_value.json.side_effect = [
        {"isDeviceConsentNotificationSent": True},
        {"status": "success", "message": "ok"},
    ]
    with patch("time.sleep"):
        pyicloud_service._request_pcs_for_service("photos")
    pyicloud_service._session.post.assert_any_call(
        f"{pyicloud_service._setup_endpoint}/enableDeviceConsentForPCS",
        params=pyicloud_service.params,
    )
    # Should not raise


def test_request_pcs_for_service_consent_needed_and_notification_not_sent(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service when device consent notification.

    Is not sent (should raise).
    """
    monkeypatch.setattr(
        pyicloud_service,
        "_check_pcs_consent",
        MagicMock(
            return_value={"isICDRSDisabled": True, "isDeviceConsentedForPCS": False}
        ),
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    pyicloud_service._session.post.return_value.json.return_value = {
        "isDeviceConsentNotificationSent": False
    }
    with pytest.raises(
        PyiCloudAPIResponseException, match="Unable to request PCS access!"
    ):
        pyicloud_service._request_pcs_for_service("photos")


def test_request_pcs_for_service_pcs_consent_waits(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service waits for PCS consent and then proceeds."""
    # Simulate PCS consent not granted for first 2 tries, then granted
    consent_states: list[dict[str, bool]] = [
        {"isICDRSDisabled": True, "isDeviceConsentedForPCS": False},
        {"isICDRSDisabled": True, "isDeviceConsentedForPCS": False},
        {"isICDRSDisabled": True, "isDeviceConsentedForPCS": True},
    ]
    monkeypatch.setattr(
        pyicloud_service, "_check_pcs_consent", MagicMock(side_effect=consent_states)
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    pyicloud_service._session.post.return_value.json.return_value = {
        "isDeviceConsentNotificationSent": True
    }
    monkeypatch.setattr(
        pyicloud_service,
        "_send_pcs_request",
        MagicMock(return_value={"status": "success", "message": "ok"}),
    )
    with patch("time.sleep"):
        pyicloud_service._request_pcs_for_service("photos")
    assert cast(Any, pyicloud_service._send_pcs_request).called


def test_request_pcs_for_service_success_on_first_attempt(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service grants PCS access on first attempt."""
    monkeypatch.setattr(
        pyicloud_service,
        "_check_pcs_consent",
        MagicMock(
            return_value={"isICDRSDisabled": True, "isDeviceConsentedForPCS": True}
        ),
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    monkeypatch.setattr(
        pyicloud_service,
        "_send_pcs_request",
        MagicMock(return_value={"status": "success", "message": "ok"}),
    )
    pyicloud_service._request_pcs_for_service("photos")
    cast(Any, pyicloud_service._send_pcs_request).assert_called_once_with(
        "photos", derived_from_user_action=True
    )


def test_request_pcs_for_service_retries_on_cookie_messages(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service retries on known cookie messages and succeeds."""
    monkeypatch.setattr(
        pyicloud_service,
        "_check_pcs_consent",
        MagicMock(
            return_value={"isICDRSDisabled": True, "isDeviceConsentedForPCS": True}
        ),
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    responses: list[dict[str, str]] = [
        {"status": "error", "message": "Requested the device to upload cookies."},
        {"status": "error", "message": "Cookies not available yet on server."},
        {"status": "success", "message": "ok"},
    ]
    monkeypatch.setattr(
        pyicloud_service, "_send_pcs_request", MagicMock(side_effect=responses)
    )
    with patch("time.sleep"):
        pyicloud_service._request_pcs_for_service("photos")
    assert cast(Any, pyicloud_service._send_pcs_request).call_count == 3


def test_request_pcs_for_service_raises_on_unknown_message(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service raises on unknown PCS state message."""
    monkeypatch.setattr(
        pyicloud_service,
        "_check_pcs_consent",
        MagicMock(
            return_value={"isICDRSDisabled": True, "isDeviceConsentedForPCS": True}
        ),
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    monkeypatch.setattr(
        pyicloud_service,
        "_send_pcs_request",
        MagicMock(return_value={"status": "error", "message": "Some unknown error"}),
    )
    mock_logger = MagicMock()

    with (
        pytest.raises(
            PyiCloudAPIResponseException, match="Unable to request PCS access!"
        ),
        patch("pyicloud.base.LOGGER", mock_logger),
    ):
        pyicloud_service._request_pcs_for_service("photos")
    mock_logger.error.assert_called()


def test_request_pcs_for_service_raises_when_retries_exhausted(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _request_pcs_for_service raises after PCS retries are exhausted."""
    monkeypatch.setattr(
        pyicloud_service,
        "_check_pcs_consent",
        MagicMock(
            return_value={"isICDRSDisabled": True, "isDeviceConsentedForPCS": True}
        ),
    )
    pyicloud_service._session = MagicMock()
    pyicloud_service.params = {}
    retryable_response: dict[str, str] = {
        "status": "error",
        "message": "Requested the device to upload cookies.",
    }
    monkeypatch.setattr(
        pyicloud_service,
        "_send_pcs_request",
        MagicMock(return_value=retryable_response),
    )
    max_retries: int = pyicloud.base.PCS_MAX_RETRIES
    mock_logger = MagicMock()

    with (
        pytest.raises(
            PyiCloudPCSTimeoutException, match="Unable to request PCS access!"
        ),
        patch("time.sleep"),
        patch("pyicloud.base.LOGGER", mock_logger),
    ):
        pyicloud_service._request_pcs_for_service("photos")
    assert cast(Any, pyicloud_service._send_pcs_request).call_count == max_retries
    mock_logger.error.assert_called()


def test_handle_accept_terms_no_terms_update_needed(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _handle_accept_terms when no terms update is needed (should do nothing)."""
    pyicloud_service.data = {"termsUpdateNeeded": False}
    login_data: dict[str, str] = {"test": "data"}
    # Should not raise or call anything
    pyicloud_service._session = MagicMock()
    pyicloud_service._accept_terms = True
    pyicloud_service._handle_accept_terms(login_data)
    pyicloud_service._session.get.assert_not_called()
    pyicloud_service._session.post.assert_not_called()


def test_handle_accept_terms_terms_update_needed_accept_terms_false(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _handle_accept_terms when terms update is needed and accept_terms is
    False (should raise)."""
    pyicloud_service.data = {"termsUpdateNeeded": True}
    pyicloud_service._accept_terms = False
    login_data: dict[str, str] = {"test": "data"}
    with pytest.raises(
        PyiCloudAcceptTermsException,
        match="You must accept the updated terms of service",
    ):
        pyicloud_service._handle_accept_terms(login_data)


def test_handle_accept_terms_terms_update_needed_accept_terms_true_success(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _handle_accept_terms when terms update is needed and accept_terms is
    True (should accept terms)."""
    pyicloud_service.data = {
        "termsUpdateNeeded": True,
        "dsInfo": {"languageCode": "en_US"},
    }
    pyicloud_service._accept_terms = True
    login_data: dict[str, str] = {"test": "data"}

    # Mock session.get and session.post
    mock_get = MagicMock()
    mock_post = MagicMock()
    monkeypatch.setattr(pyicloud_service.session, "get", mock_get)
    monkeypatch.setattr(pyicloud_service.session, "post", mock_post)

    # Mock getTerms response
    get_terms_response = MagicMock()
    get_terms_response.raise_for_status = MagicMock()
    get_terms_response.json.return_value = {"iCloudTerms": {"version": 42}}
    mock_get.side_effect = [get_terms_response, get_terms_response]

    # Mock accountLogin response
    post_response = MagicMock()
    post_response.raise_for_status = MagicMock()
    post_response.json.return_value = {"new": "data"}
    mock_post.return_value = post_response

    pyicloud_service._handle_accept_terms(login_data)

    # Check calls
    mock_get.assert_any_call(
        f"{pyicloud_service._setup_endpoint}/getTerms",
        params=pyicloud_service.params,
        json={"locale": "en_US"},
    )
    mock_get.assert_any_call(
        f"{pyicloud_service._setup_endpoint}/repairDone",
        params=pyicloud_service.params,
        json={"acceptedICloudTerms": 42},
    )
    mock_post.assert_called_once_with(
        f"{pyicloud_service._setup_endpoint}/accountLogin", json=login_data
    )
    assert pyicloud_service.data == {"new": "data"}


def test_handle_accept_terms_terms_update_needed_accept_terms_true_http_error(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _handle_accept_terms when terms update is needed and accept_terms is
    True but HTTP error occurs."""
    pyicloud_service.data = {
        "termsUpdateNeeded": True,
        "dsInfo": {"languageCode": "en_US"},
    }
    pyicloud_service._accept_terms = True
    login_data: dict[str, str] = {"test": "data"}

    # Mock session.get to raise HTTPError
    mock_get = MagicMock()
    monkeypatch.setattr(pyicloud_service.session, "get", mock_get)
    mock_get.side_effect = HTTPError("HTTP error")

    with pytest.raises(HTTPError):
        pyicloud_service._handle_accept_terms(login_data)


def test_handle_accept_terms_terms_update_needed_accept_terms_true_post_error(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _handle_accept_terms when terms update is needed and accept_terms is
    True but POST raises HTTPError."""
    pyicloud_service.data = {
        "termsUpdateNeeded": True,
        "dsInfo": {"languageCode": "en_US"},
    }
    pyicloud_service._accept_terms = True
    login_data: dict[str, str] = {"test": "data"}

    # Mock session.get for getTerms and repairDone
    mock_get = MagicMock()
    monkeypatch.setattr(pyicloud_service.session, "get", mock_get)
    get_terms_response = MagicMock()
    get_terms_response.raise_for_status = MagicMock()
    get_terms_response.json.return_value = {"iCloudTerms": {"version": 42}}
    mock_get.side_effect = [get_terms_response, get_terms_response]

    # Mock session.post to raise HTTPError
    mock_post = MagicMock()
    monkeypatch.setattr(pyicloud_service.session, "post", mock_post)
    mock_post.side_effect = HTTPError("POST error")

    with pytest.raises(HTTPError):
        pyicloud_service._handle_accept_terms(login_data)


def test_validate_token_success(pyicloud_service: PyiCloudService) -> None:
    """Test _validate_token returns JSON when X-APPLE-WEBAUTH-TOKEN is present and
    request succeeds."""
    with (
        patch.object(pyicloud_service.session.cookies, "get", return_value="token"),
        patch.object(pyicloud_service.session, "post") as mock_post,
    ):
        mock_response = MagicMock()
        mock_response.json.return_value = {"status": "success"}
        mock_post.return_value = mock_response

        result = pyicloud_service._validate_token()
        assert result == {"status": "success"}
        mock_post.assert_called_once_with(
            f"{pyicloud_service._setup_endpoint}/validate", data="null"
        )


def test_validate_token_missing_cookie_raises(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _validate_token raises when X-APPLE-WEBAUTH-TOKEN cookie is missing."""
    with (
        patch.object(pyicloud_service.session.cookies, "get", return_value=None),
        pytest.raises(
            PyiCloudAPIResponseException, match="Missing X-APPLE-WEBAUTH-TOKEN cookie"
        ),
    ):
        pyicloud_service._validate_token()


def test_validate_token_post_raises_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _validate_token raises when session.post raises.

    PyiCloudAPIResponseException.
    """
    with (
        patch.object(pyicloud_service.session.cookies, "get", return_value="token"),
        patch.object(
            pyicloud_service.session,
            "post",
            side_effect=PyiCloudAPIResponseException("Invalid token"),
        ),
        pytest.raises(PyiCloudAPIResponseException, match="Invalid token"),
    ):
        pyicloud_service._validate_token()


def test_validate_token_connection_error_does_not_blame_the_token(
    pyicloud_service: PyiCloudService, caplog: pytest.LogCaptureFixture
) -> None:
    """An outage must not be logged as an invalid token."""
    with (
        caplog.at_level(logging.DEBUG, logger="pyicloud.base"),
        patch.object(pyicloud_service.session.cookies, "get", return_value="token"),
        patch.object(
            pyicloud_service.session,
            "post",
            side_effect=PyiCloudConnectionException("Request failed to iCloud"),
        ),
        pytest.raises(PyiCloudConnectionException),
    ):
        pyicloud_service._validate_token()
    assert "Could not reach iCloud to check the session token" in caplog.text
    assert "Invalid authentication token" not in caplog.text


def test_str_and_repr(pyicloud_service: PyiCloudService) -> None:
    """Test __str__ and __repr__ methods."""
    s = str(pyicloud_service)
    r: str = repr(pyicloud_service)
    assert s.startswith("iCloud API:")
    assert r.startswith("<iCloud API:")


def test_account_name_property(pyicloud_service: PyiCloudService) -> None:
    """Test account_name property returns the correct Apple ID."""
    assert pyicloud_service.account_name == pyicloud_service._apple_id


def test_requires_2sa_true(pyicloud_service: PyiCloudService) -> None:
    """Test requires_2sa returns True when hsaVersion >= 1 and not trusted."""
    pyicloud_service.data = {
        "dsInfo": {"hsaVersion": 1},
        "hsaChallengeRequired": True,
        "hsaTrustedBrowser": False,
    }
    assert pyicloud_service.requires_2sa


def test_requires_2sa_false(pyicloud_service: PyiCloudService) -> None:
    """Test requires_2sa returns False when hsaVersion < 1."""
    pyicloud_service.data = {"dsInfo": {"hsaVersion": 0}}
    assert not pyicloud_service.requires_2sa


def test_requires_2fa_true(pyicloud_service: PyiCloudService) -> None:
    """Test requires_2fa returns True when hsaVersion == 2 and not trusted."""
    pyicloud_service.data = {
        "dsInfo": {"hsaVersion": 2},
        "hsaChallengeRequired": True,
        "hsaTrustedBrowser": False,
    }
    assert pyicloud_service.requires_2fa


def test_requires_2fa_false(pyicloud_service: PyiCloudService) -> None:
    """Test requires_2fa returns False when hsaVersion != 2."""
    pyicloud_service.data = {"dsInfo": {"hsaVersion": 1}}
    assert not pyicloud_service.requires_2fa


def test_is_trusted_session_true(pyicloud_service: PyiCloudService) -> None:
    """Test is_trusted_session returns True when hsaTrustedBrowser is True."""
    pyicloud_service.data = {"hsaTrustedBrowser": True}
    assert pyicloud_service.is_trusted_session


def test_is_trusted_session_false(pyicloud_service: PyiCloudService) -> None:
    """Test is_trusted_session returns False when hsaTrustedBrowser is False."""
    pyicloud_service.data = {"hsaTrustedBrowser": False}
    assert not pyicloud_service.is_trusted_session


def test_get_auth_headers_overrides(pyicloud_service: PyiCloudService) -> None:
    """Test _get_auth_headers applies overrides."""
    pyicloud_service.session.data["scnt"] = "test_scnt"
    pyicloud_service.session.data["session_id"] = "test_session_id"
    headers: dict[str, Any] = pyicloud_service._get_auth_headers({
        "Extra-Header": "Value"
    })
    assert headers["scnt"] == "test_scnt"
    assert headers["X-Apple-ID-Session-Id"] == "test_session_id"
    assert headers["Extra-Header"] == "Value"


def test_trusted_devices_calls_session_get(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test trusted_devices property calls session.get and returns devices."""
    mock_response = MagicMock()
    mock_response.json.return_value = {"devices": [{"id": "device1"}]}
    mock_get = MagicMock(return_value=mock_response)
    monkeypatch.setattr(pyicloud_service.session, "get", mock_get)
    devices: list[dict[str, Any]] = pyicloud_service.trusted_devices
    assert devices == [{"id": "device1"}]
    mock_get.assert_called_once()


def test_send_verification_code_success(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test send_verification_code returns True on success."""
    mock_response = MagicMock()
    mock_response.json.return_value = {"success": True}
    monkeypatch.setattr(
        pyicloud_service.session, "post", MagicMock(return_value=mock_response)
    )
    result = pyicloud_service.send_verification_code({"id": "device1"})
    assert result is True


def test_send_verification_code_failure(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test send_verification_code returns False on failure."""
    mock_response = MagicMock()
    mock_response.json.return_value = {"success": False}
    monkeypatch.setattr(
        pyicloud_service.session, "post", MagicMock(return_value=mock_response)
    )
    result: bool = pyicloud_service.send_verification_code({"id": "device1"})
    assert result is False


def test_validate_verification_code_success(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test validate_verification_code returns True when code is valid."""
    monkeypatch.setattr(pyicloud_service.session, "post", MagicMock())
    monkeypatch.setattr(pyicloud_service, "trust_session", MagicMock(return_value=True))
    result: bool = pyicloud_service.validate_verification_code(
        {"id": "device1"}, "123456"
    )
    assert result is True


def test_validate_verification_code_wrong_code(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test validate_verification_code returns False on wrong code."""
    exc = PyiCloudAPIResponseException("Invalid code")
    exc.code = -21669
    monkeypatch.setattr(pyicloud_service.session, "post", MagicMock(side_effect=exc))
    result: bool = pyicloud_service.validate_verification_code(
        {"id": "device1"}, "000000"
    )
    assert result is False


def test_validate_verification_code_raises_other(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test validate_verification_code raises on unknown error."""
    exc = PyiCloudAPIResponseException("Other error")
    exc.code = 12345
    monkeypatch.setattr(pyicloud_service.session, "post", MagicMock(side_effect=exc))
    with pytest.raises(PyiCloudAPIResponseException):
        pyicloud_service.validate_verification_code({"id": "device1"}, "000000")


def test_security_key_names_returns_key_names(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test security_key_names property returns keyNames from options."""
    pyicloud_service._auth_data = {"keyNames": ["key1", "key2"]}

    assert pyicloud_service.security_key_names == ["key1", "key2"]


def test_fido2_devices_lists_devices(pyicloud_service: PyiCloudService) -> None:
    """Test fido2_devices property lists devices."""
    with patch(
        "pyicloud.base.CtapHidDevice.list_devices", return_value=[MagicMock()]
    ) as mock_list:
        devices: list[CtapHidDevice] = pyicloud_service.fido2_devices
        assert isinstance(devices, list)
        mock_list.assert_called_once()


def test_confirm_security_key_no_devices_raises(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test confirm_security_key raises if no FIDO2 devices found."""
    pyicloud_service._auth_data = {
        "fsaChallenge": {"challenge": "c", "keyHandles": [], "rpId": "rp"}
    }

    with (
        patch("pyicloud.base.CtapHidDevice.list_devices", return_value=[]),
        pytest.raises(PyiCloudSecurityKeyException, match="No FIDO2 devices found"),
    ):
        pyicloud_service.confirm_security_key()


def test_get_webservice_url_raises_if_missing(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test get_webservice_url raises if key missing."""
    pyicloud_service._webservices = None
    with pytest.raises(PyiCloudServiceNotActivatedException):
        pyicloud_service.get_webservice_url("missing_key")


def test_get_webservice_url_returns_url(pyicloud_service: PyiCloudService) -> None:
    """Test get_webservice_url returns correct url."""
    pyicloud_service._webservices = {"foo": {"url": "https://foo.com"}}
    assert pyicloud_service.get_webservice_url("foo") == "https://foo.com"


def test_str_returns_expected_format(pyicloud_service: PyiCloudService) -> None:
    """Test __str__ method."""
    assert str(pyicloud_service).startswith("iCloud API:")


def test_repr_returns_expected_format(pyicloud_service: PyiCloudService) -> None:
    """Test __repr__ method."""
    assert repr(pyicloud_service).startswith("<iCloud API:")


def test_account_name_property_returns_apple_id(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test account_name property returns the correct Apple ID."""
    assert pyicloud_service.account_name == pyicloud_service._apple_id


def test_hidemyemail_returns_service(pyicloud_service: PyiCloudService) -> None:
    """Test hidemyemail property returns HideMyEmailService instance."""
    mock_hme_service = MagicMock()
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://hme.example.com",
        ),
        patch(
            "pyicloud.base.HideMyEmailService", return_value=mock_hme_service
        ) as mock_hme_cls,
    ):
        pyicloud_service._hidemyemail = None
        result: HideMyEmailService = pyicloud_service.hidemyemail
        mock_hme_cls.assert_called_once_with(
            service_root="https://hme.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
        )
        assert result == mock_hme_service


def test_hidemyemail_returns_cached_instance(pyicloud_service: PyiCloudService) -> None:
    """Test hidemyemail property returns cached instance if already set."""
    mock_hme_service = MagicMock()
    pyicloud_service._hidemyemail = mock_hme_service
    result: HideMyEmailService = pyicloud_service.hidemyemail
    assert result == mock_hme_service


def test_hidemyemail_raises_on_api_exception(pyicloud_service: PyiCloudService) -> None:
    """Test hidemyemail property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://hme.example.com",
        ),
        patch(
            "pyicloud.base.HideMyEmailService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
    ):
        pyicloud_service._hidemyemail = None
        with pytest.raises(
            PyiCloudServiceUnavailable, match="Hide My Email service not available"
        ):
            _: HideMyEmailService = pyicloud_service.hidemyemail


def test_files_returns_service(pyicloud_service: PyiCloudService) -> None:
    """Test files property returns UbiquityService instance."""
    mock_files_service = MagicMock()
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://files.example.com",
        ),
        patch(
            "pyicloud.base.UbiquityService", return_value=mock_files_service
        ) as mock_files_cls,
    ):
        pyicloud_service._files = None
        result: UbiquityService = pyicloud_service.files
        mock_files_cls.assert_called_once_with(
            service_root="https://files.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
        )
        assert result == mock_files_service


def test_files_returns_cached_instance(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test files property returns cached instance if already set."""
    mock_files_service = MagicMock()
    pyicloud_service._files = mock_files_service
    result: UbiquityService = pyicloud_service.files
    assert result == mock_files_service


def test_files_raises_on_api_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test files property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://files.example.com",
        ),
        patch(
            "pyicloud.base.UbiquityService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
    ):
        pyicloud_service._files = None
        with pytest.raises(
            PyiCloudServiceUnavailable, match="Files service not available"
        ):
            _: UbiquityService = pyicloud_service.files


def test_files_raises_on_account_migrated(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test files property raises specific message if Account migrated."""
    exc = PyiCloudAPIResponseException("Account migrated")
    exc.reason = "Account migrated"
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://files.example.com",
        ),
        patch(
            "pyicloud.base.UbiquityService",
            side_effect=exc,
        ),
    ):
        pyicloud_service._files = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Files service not available use `api.drive` instead",
        ):
            _: UbiquityService = pyicloud_service.files


def test_photos_returns_service(pyicloud_service: PyiCloudService) -> None:
    """Test photos property returns PhotosService instance."""
    mock_photos_service = MagicMock()
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            # Keyed rather than positional, so the assertion does not depend on
            # the order the property happens to resolve the hosts in.
            side_effect={
                "ckdatabasews": "https://photos.example.com",
                "uploadimagews": "https://upload.example.com",
                "sharedstreams": "https://shared.example.com",
                "photosupload": "https://photosupload.example.com",
            }.__getitem__,
        ),
        patch(
            "pyicloud.base.PhotosService", return_value=mock_photos_service
        ) as mock_photos_cls,
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._photos = None
        pyicloud_service.data = {"dsInfo": {"dsid": "12345"}}
        result: PhotosService = pyicloud_service.photos
        mock_photos_cls.assert_called_once_with(
            service_root="https://photos.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
            upload_url="https://upload.example.com",
            shared_streams_url="https://shared.example.com",
            photos_upload_url="https://photosupload.example.com",
            upload_hydration_timeout=UPLOAD_HYDRATION_TIMEOUT,
            upload_hydration_interval=UPLOAD_HYDRATION_INTERVAL,
        )
        assert pyicloud_service.params["dsid"] == "12345"
        assert result == mock_photos_service


def test_photos_passes_upload_hydration_settings(
    pyicloud_service: PyiCloudService,
) -> None:
    """Upload hydration timings are configurable from PyiCloudService."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            side_effect=lambda key: f"https://{key}.example.com",
        ),
        patch("pyicloud.base.PhotosService") as mock_photos_cls,
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._photos = None
        pyicloud_service._upload_hydration_timeout = 12.5
        pyicloud_service._upload_hydration_interval = 0.5
        pyicloud_service.data = {"dsInfo": {"dsid": "12345"}}
        _ = pyicloud_service.photos

        assert mock_photos_cls.call_args.kwargs["upload_hydration_timeout"] == 12.5
        assert mock_photos_cls.call_args.kwargs["upload_hydration_interval"] == 0.5


@pytest.mark.parametrize(
    "missing", ["uploadimagews", "photosupload", "sharedstreams", "both"]
)
def test_photos_tolerates_missing_optional_webservices(
    pyicloud_service: PyiCloudService,
    missing: str,
) -> None:
    """No single-feature host may take the whole Photos service down.

    Apple withdrew `uploadimagews` and may stop advertising it, not every
    account advertises `photosupload`, and `sharedstreams` powers only the
    legacy shared-stream albums. Losing any of them should disable that feature
    while the rest of the service keeps working.
    """
    mock_photos_service = MagicMock()
    optional = {"uploadimagews", "photosupload", "sharedstreams"}
    absent = optional if missing == "both" else {missing}

    def _webservice_url(key: str) -> str:
        if key in absent:
            raise PyiCloudServiceNotActivatedException(
                f"Webservice not available: {key}"
            )
        return f"https://{key}.example.com"

    with (
        patch.object(
            pyicloud_service, "get_webservice_url", side_effect=_webservice_url
        ),
        patch(
            "pyicloud.base.PhotosService", return_value=mock_photos_service
        ) as mock_photos_cls,
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._photos = None
        pyicloud_service.data = {"dsInfo": {"dsid": "12345"}}
        result: PhotosService = pyicloud_service.photos

        kwargs = mock_photos_cls.call_args.kwargs
        assert kwargs["upload_url"] == (
            None if "uploadimagews" in absent else "https://uploadimagews.example.com"
        )
        assert kwargs["photos_upload_url"] == (
            None if "photosupload" in absent else "https://photosupload.example.com"
        )
        assert kwargs["shared_streams_url"] == (
            None if "sharedstreams" in absent else "https://sharedstreams.example.com"
        )
        assert result == mock_photos_service


def test_photos_tolerates_missing_photosupload_webservice(
    pyicloud_service: PyiCloudService,
) -> None:
    """Accounts without a photosupload host still get a usable Photos service."""
    mock_photos_service = MagicMock()

    def _webservice_url(key: str) -> str:
        if key == "photosupload":
            raise PyiCloudServiceNotActivatedException("Webservice not available")
        return f"https://{key}.example.com"

    with (
        patch.object(
            pyicloud_service, "get_webservice_url", side_effect=_webservice_url
        ),
        patch(
            "pyicloud.base.PhotosService", return_value=mock_photos_service
        ) as mock_photos_cls,
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._photos = None
        pyicloud_service.data = {"dsInfo": {"dsid": "12345"}}
        result: PhotosService = pyicloud_service.photos

        assert mock_photos_cls.call_args.kwargs["photos_upload_url"] is None
        assert result == mock_photos_service


def test_photos_returns_cached_instance(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test photos property returns cached instance if already set."""
    mock_photos_service = MagicMock()
    pyicloud_service._photos = mock_photos_service
    with patch.object(pyicloud_service, "_request_pcs_for_service"):
        result: PhotosService = pyicloud_service.photos
        assert result == mock_photos_service


def test_photos_raises_on_api_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test photos property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            side_effect=[
                "https://photos.example.com",
                "https://upload.example.com",
                "https://shared.example.com",
                "https://photosupload.example.com",
            ],
        ),
        patch(
            "pyicloud.base.PhotosService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._photos = None
        pyicloud_service.data = {"dsInfo": {"dsid": "12345"}}
        with pytest.raises(
            PyiCloudServiceUnavailable, match="Photos service not available"
        ):
            _: PhotosService = pyicloud_service.photos


def test_calendar_returns_service(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test calendar property returns CalendarService instance."""
    mock_calendar_service = MagicMock()
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://calendar.example.com",
        ),
        patch(
            "pyicloud.base.CalendarService",
            return_value=mock_calendar_service,
        ) as mock_calendar_cls,
    ):
        pyicloud_service._calendar = None
        result: CalendarService = pyicloud_service.calendar
        mock_calendar_cls.assert_called_once_with(
            service_root="https://calendar.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
        )
        assert result == mock_calendar_service


def test_calendar_returns_cached_instance(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test calendar property returns cached instance if already set."""
    mock_calendar_service = MagicMock()
    pyicloud_service._calendar = mock_calendar_service
    result: CalendarService = pyicloud_service.calendar
    assert result == mock_calendar_service


def test_calendar_raises_on_api_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test calendar property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://calendar.example.com",
        ),
        patch(
            "pyicloud.base.CalendarService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
    ):
        pyicloud_service._calendar = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Calendar service not available",
        ):
            _: CalendarService = pyicloud_service.calendar


def test_contacts_returns_service(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test contacts property returns ContactsService instance."""
    mock_contacts_service = MagicMock()
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://contacts.example.com",
        ),
        patch(
            "pyicloud.base.ContactsService",
            return_value=mock_contacts_service,
        ) as mock_contacts_cls,
    ):
        pyicloud_service._contacts = None
        result: ContactsService = pyicloud_service.contacts
        mock_contacts_cls.assert_called_once_with(
            service_root="https://contacts.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
        )
        assert result == mock_contacts_service


def test_contacts_returns_cached_instance(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test contacts property returns cached instance if already set."""
    mock_contacts_service = MagicMock()
    pyicloud_service._contacts = mock_contacts_service
    result: ContactsService = pyicloud_service.contacts
    assert result == mock_contacts_service


def test_contacts_raises_on_api_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test contacts property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://contacts.example.com",
        ),
        patch(
            "pyicloud.base.ContactsService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
    ):
        pyicloud_service._contacts = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Contacts service not available",
        ):
            _: ContactsService = pyicloud_service.contacts


def test_reminders_returns_service(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test reminders property returns RemindersService instance."""
    mock_reminders_service = MagicMock()
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://reminders.example.com",
        ),
        patch(
            "pyicloud.base.RemindersService",
            return_value=mock_reminders_service,
        ) as mock_reminders_cls,
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._reminders = None
        result: RemindersService = pyicloud_service.reminders
        mock_reminders_cls.assert_called_once_with(
            service_root="https://reminders.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
            cloudkit_validation_extra=None,
        )
        assert result == mock_reminders_service


def test_reminders_requests_pcs_for_service(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test reminders property requests PCS so encrypted fields are readable.

    Without the PCS service key, CloudKit returns TitleDocument/NotesDocument
    as unreadable bytes and every title decodes to "Error Decoding Title".
    """
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://reminders.example.com",
        ),
        patch("pyicloud.base.RemindersService", return_value=MagicMock()),
        patch.object(
            pyicloud_service,
            "_request_pcs_for_service",
        ) as mock_request_pcs,
    ):
        pyicloud_service._reminders = None
        _: RemindersService = pyicloud_service.reminders
        mock_request_pcs.assert_called_once_with("reminders")


def test_reminders_returns_cached_instance(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test reminders property returns cached instance if already set."""
    mock_reminders_service = MagicMock()
    pyicloud_service._reminders = mock_reminders_service
    with patch.object(pyicloud_service, "_request_pcs_for_service"):
        result: RemindersService = pyicloud_service.reminders
        assert result == mock_reminders_service


def test_reminders_raises_on_api_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test reminders property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://reminders.example.com",
        ),
        patch(
            "pyicloud.base.RemindersService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._reminders = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Reminders service not available",
        ):
            _ = pyicloud_service.reminders


def test_reminders_raises_on_not_activated_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Reminders wraps missing ckdatabasews activation as service unavailable."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            side_effect=PyiCloudServiceNotActivatedException("error"),
        ),
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._reminders = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Reminders service not available",
        ):
            _ = pyicloud_service.reminders


def test_notes_returns_new_notes_service_instance(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test notes property returns a new NotesService instance."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://notes.example.com",
        ),
        patch("pyicloud.base.NotesService") as mock_notes_service,
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        mock_notes_instance = MagicMock(spec=NotesService)
        mock_notes_service.return_value = mock_notes_instance

        result = pyicloud_service.notes

        mock_notes_service.assert_called_once_with(
            service_root="https://notes.example.com",
            session=pyicloud_service.session,
            params=pyicloud_service.params,
            cloudkit_validation_extra=pyicloud_service._cloudkit_validation_extra,
        )
        assert result == mock_notes_instance


def test_notes_requests_pcs_for_service(pyicloud_service: PyiCloudService) -> None:
    """Test notes property requests PCS so encrypted fields decode.

    Without the PCS service key, CloudKit returns note and folder titles as
    still-encrypted bytes. Note the appName is "notes3"; "notes" is rejected
    by the server with "Unknown app requested".
    """
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://notes.example.com",
        ),
        patch("pyicloud.base.NotesService"),
        patch.object(
            pyicloud_service,
            "_request_pcs_for_service",
        ) as mock_request_pcs,
    ):
        pyicloud_service._notes = None
        _: NotesService = pyicloud_service.notes
        mock_request_pcs.assert_called_once_with("notes3")


def test_notes_returns_cached_instance(pyicloud_service: PyiCloudService) -> None:
    """Test notes property returns cached instance if already set."""
    mock_notes_service = MagicMock()
    pyicloud_service._notes = mock_notes_service
    with patch.object(pyicloud_service, "_request_pcs_for_service"):
        result: NotesService = pyicloud_service.notes
        assert result == mock_notes_service


def test_notes_raises_on_api_exception(pyicloud_service: PyiCloudService) -> None:
    """Test notes property raises PyiCloudServiceUnavailable on API exception."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            return_value="https://notes.example.com",
        ),
        patch(
            "pyicloud.base.NotesService",
            side_effect=PyiCloudAPIResponseException("error"),
        ),
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._notes = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Notes service not available",
        ):
            _ = pyicloud_service.notes


def test_notes_raises_on_not_activated_exception(
    pyicloud_service: PyiCloudService,
) -> None:
    """Notes wraps missing ckdatabasews activation as service unavailable."""
    with (
        patch.object(
            pyicloud_service,
            "get_webservice_url",
            side_effect=PyiCloudServiceNotActivatedException("error"),
        ),
        patch.object(pyicloud_service, "_request_pcs_for_service"),
    ):
        pyicloud_service._notes = None
        with pytest.raises(
            PyiCloudServiceUnavailable,
            match="Notes service not available",
        ):
            _ = pyicloud_service.notes


def test_setup_cookie_directory_with_custom_path(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _setup_cookie_directory with a custom cookie directory path."""
    with (
        patch("pyicloud.base.path.expanduser") as mock_expanduser,
        patch("pyicloud.base.path.normpath") as mock_normpath,
        patch("pyicloud.base.makedirs") as mock_makedirs,
    ):
        mock_normpath.return_value = "/normalized/path"
        mock_expanduser.return_value = "/expanded/path"

        result: str = pyicloud_service._setup_cookie_directory("/custom/path")

        mock_expanduser.assert_called_once_with("/custom/path")
        mock_normpath.assert_called_once_with("/expanded/path")
        mock_makedirs.assert_called_once_with("/normalized/path", exist_ok=True)
        assert result == "/normalized/path"


def test_setup_cookie_directory_with_none_creates_default(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _setup_cookie_directory with None creates default directory structure."""
    with (
        patch("pyicloud.base.gettempdir") as mock_gettempdir,
        patch("pyicloud.base.getpass.getuser") as mock_getuser,
        patch("pyicloud.base.path.join") as mock_join,
        patch("pyicloud.base.makedirs") as mock_makedirs,
        patch("pyicloud.base.chmod") as mock_chmod,
    ):
        mock_gettempdir.return_value = "/tmp"
        mock_getuser.return_value = "testuser"
        mock_join.side_effect = ["/tmp/pyicloud", "/tmp/pyicloud/testuser"]

        result: str = pyicloud_service._setup_cookie_directory(None)

        mock_gettempdir.assert_called_once()
        mock_getuser.assert_called_once()
        assert mock_join.call_count == 2
        assert mock_makedirs.call_count == 2
        assert mock_chmod.call_count == 1
        mock_chmod.assert_called_once_with("/tmp/pyicloud", 0o1777)
        assert result == "/tmp/pyicloud/testuser"


def test_setup_cookie_directory_with_empty_string(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _setup_cookie_directory with empty string creates.

    Default directory structure.
    """
    with (
        patch("pyicloud.base.gettempdir") as mock_gettempdir,
        patch("pyicloud.base.getpass.getuser") as mock_getuser,
        patch("pyicloud.base.path.join") as mock_join,
        patch("pyicloud.base.makedirs"),
        patch("pyicloud.base.chmod"),
    ):
        mock_gettempdir.return_value = "/tmp"
        mock_getuser.return_value = "testuser"
        mock_join.side_effect = ["/tmp/pyicloud", "/tmp/pyicloud/testuser"]

        result: str = pyicloud_service._setup_cookie_directory("")

        mock_gettempdir.assert_called_once()
        mock_getuser.assert_called_once()
        assert result == "/tmp/pyicloud/testuser"


def test_setup_cookie_directory_with_tilde_expansion(
    pyicloud_service: PyiCloudService,
) -> None:
    """Test _setup_cookie_directory expands tilde in path."""
    with (
        patch("pyicloud.base.path.expanduser") as mock_expanduser,
        patch("pyicloud.base.path.normpath") as mock_normpath,
        patch("pyicloud.base.makedirs") as mock_makedirs,
        patch("pyicloud.base.umask") as mock_umask,
    ):
        mock_normpath.return_value = "/home/user/.pyicloud"
        mock_expanduser.return_value = "/home/user/.pyicloud"
        mock_umask.return_value = 0o700

        result: str = pyicloud_service._setup_cookie_directory("~/.pyicloud")

        mock_expanduser.assert_called_once_with("~/.pyicloud")
        mock_makedirs.assert_called_once_with("/home/user/.pyicloud", exist_ok=True)
        assert mock_umask.call_count == 2
        mock_umask.assert_called_with(0o700)
        mock_umask.assert_any_call(0o077)
        assert result == "/home/user/.pyicloud"


def test_srp_authentication_routes_2fa_delivery_through_request_2fa_code(
    pyicloud_service: PyiCloudService,
) -> None:
    """SRP marks MFA pending and routes delivery through request_2fa_code."""

    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
        patch.object(pyicloud_service, "_get_mfa_auth_options", return_value={}),
        patch.object(pyicloud_service, "request_2fa_code") as mock_request_push,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [
            init_response,
            PyiCloud2FARequiredException("test@example.com", MagicMock()),
        ]

        pyicloud_service._srp_authentication()

        mock_request_push.assert_called_once()
        assert pyicloud_service._requires_mfa is True


def test_srp_authentication_does_not_blame_credentials_for_an_outage(
    pyicloud_service: PyiCloudService,
) -> None:
    """An unreachable iCloud during SRP init must not become a failed login.

    Rewriting an outage as a rejected password would send the user to
    re-authenticate when only a retry can help.
    """
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        # signin/init is the first POST, so it is where the outage shows up.
        mock_session.post.side_effect = PyiCloudConnectionException(
            "Request failed to iCloud"
        )

        with pytest.raises(PyiCloudConnectionException):
            pyicloud_service._srp_authentication()


def test_srp_completion_does_not_blame_credentials_for_an_outage(
    pyicloud_service: PyiCloudService,
) -> None:
    """An unreachable iCloud during SRP completion must not become a failed login."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        # signin/init succeeds, then the outage hits signin/complete.
        mock_session.post.side_effect = [
            init_response,
            PyiCloudConnectionException("Request failed to iCloud"),
        ]

        with pytest.raises(PyiCloudConnectionException):
            pyicloud_service._srp_authentication()


def _init_response(status: int, body: bytes) -> Response:
    """Build a sign-in response without contacting Apple."""
    response = Response()
    response.status_code = status
    response._content = body
    response.headers["Content-Type"] = "application/json"
    return response


_INIT_REFUSAL = b'{"iteration":0,"serviceErrors":[{"code":"-900007"}]}'


def test_srp_init_retries_with_updated_headers(
    pyicloud_service: PyiCloudService,
) -> None:
    """Keep the original authorization and use the continuation from the refusal."""
    refused = _init_response(400, _INIT_REFUSAL)
    refused.headers["scnt"] = "continuation"
    accepted = _init_response(200, b"{}")
    with (
        patch.object(pyicloud_service.session, "_save_session_data"),
        patch.object(
            requests.Session,
            "request",
            side_effect=[_init_response(200, b""), refused, accepted],
        ) as request,
    ):
        _, _, _, response = pyicloud_service._srp_begin(MagicMock())

    assert response is accepted
    authorize, first, second = request.call_args_list
    assert authorize.kwargs["url"].endswith("/authorize/signin")
    assert first.kwargs["url"].endswith("/signin/init")
    assert second.kwargs["url"] == first.kwargs["url"]
    assert second.kwargs["headers"]["scnt"] == "continuation"
    assert first.kwargs["json"]["a"] != second.kwargs["json"]["a"]


@pytest.mark.parametrize(
    ("status", "body", "headers", "attempts"),
    [
        (400, _INIT_REFUSAL, {}, 2),
        (400, _INIT_REFUSAL, {"Retry-After": "30"}, 1),
        (429, _INIT_REFUSAL, {}, 1),
        (400, b"invalid", {}, 1),
        (400, b"[]", {}, 1),
        (400, b'{"iteration":false,"serviceErrors":[{"code":"-900007"}]}', {}, 1),
        (400, b'{"iteration":0.0,"serviceErrors":[{"code":"-900007"}]}', {}, 1),
        (400, b'{"iteration":0,"serviceErrors":[{"code":"-20101"}]}', {}, 1),
        (400, b'{"iteration":0,"serviceErrors":[{"code":"-900007"},{}]}', {}, 1),
    ],
)
def test_srp_init_stops_on_refusal(
    pyicloud_service: PyiCloudService,
    status: int,
    body: bytes,
    headers: dict[str, str],
    attempts: int,
) -> None:
    """Never retry another refusal or make a third request."""
    response = _init_response(status, body)
    response.headers.update(headers)
    error = PyiCloudAPIResponseException("Refused", status, response)
    with (
        patch.object(pyicloud_service.session, "get") as authorize,
        patch.object(pyicloud_service.session, "post", side_effect=error) as post,
        pytest.raises(PyiCloudFailedLoginException) as exc,
    ):
        pyicloud_service._srp_begin(MagicMock())
    assert exc.value.__cause__ is error
    authorize.assert_called_once()
    assert post.call_count == attempts


@pytest.mark.parametrize("status_code", [500, 502, 503])
@pytest.mark.parametrize("error_type", ["api_response", "http_error"])
def test_srp_init_preserves_server_failures(
    pyicloud_service: PyiCloudService, status_code: int, error_type: str
) -> None:
    """SRP init must propagate an HTTP 5xx outage, not blame credentials."""
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    resp = MagicMock()
    resp.status_code = status_code
    resp.text = f"Server Error {status_code}"

    if error_type == "api_response":
        err: Exception = PyiCloudAPIResponseException(
            "Server error", code=status_code, response=resp
        )
    else:
        err = HTTPError(response=resp)

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = err

        with pytest.raises((PyiCloudAPIResponseException, HTTPError)) as exc_info:
            pyicloud_service._srp_authentication()

        assert not isinstance(exc_info.value, PyiCloudFailedLoginException)
        if isinstance(exc_info.value, PyiCloudAPIResponseException):
            assert exc_info.value.code == status_code
        else:
            assert isinstance(exc_info.value, HTTPError)
            assert exc_info.value.response.status_code == status_code


@pytest.mark.parametrize("status_code", [500, 502, 503])
@pytest.mark.parametrize("error_type", ["api_response", "http_error"])
def test_srp_completion_preserves_server_failures(
    pyicloud_service: PyiCloudService, status_code: int, error_type: str
) -> None:
    """SRP completion must propagate an HTTP 5xx outage, not blame credentials."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    resp = MagicMock()
    resp.status_code = status_code
    resp.text = f"Server Error {status_code}"

    if error_type == "api_response":
        err: Exception = PyiCloudAPIResponseException(
            "Server error", code=status_code, response=resp
        )
    else:
        err = HTTPError(response=resp)

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [init_response, err]

        with pytest.raises((PyiCloudAPIResponseException, HTTPError)) as exc_info:
            pyicloud_service._srp_authentication()

        assert not isinstance(exc_info.value, PyiCloudFailedLoginException)
        if isinstance(exc_info.value, PyiCloudAPIResponseException):
            assert exc_info.value.code == status_code
        else:
            assert isinstance(exc_info.value, HTTPError)
            assert exc_info.value.response.status_code == status_code


def test_authenticate_skips_token_auth_after_srp_2fa_required(
    pyicloud_service: PyiCloudService,
) -> None:
    """_authenticate avoids re-trying token auth once SRP reports MFA pending."""

    def _mark_mfa_required(pause_2fa: bool = False) -> None:
        del pause_2fa
        pyicloud_service._requires_mfa = True
        pyicloud_service._auth_data = {
            "phoneNumberVerification": {
                "trustedPhoneNumber": {
                    "id": 3,
                    "nonFTEU": False,
                    "pushMode": "sms",
                }
            }
        }

    with (
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=PyiCloudFailedLoginException("no session token"),
        ) as mock_authenticate_with_token,
        patch.object(
            pyicloud_service,
            "_srp_authentication",
        ) as mock_srp_authentication,
    ):
        mock_srp_authentication.side_effect = _mark_mfa_required

        pyicloud_service._authenticate()

        mock_authenticate_with_token.assert_called_once()
        mock_srp_authentication.assert_called_once()


def test_requires_2fa_true_when_mfa_pending(
    pyicloud_service: PyiCloudService,
) -> None:
    """requires_2fa is True for in-progress HSA2 before data is set."""

    pyicloud_service.data = {}
    pyicloud_service._requires_mfa = True

    assert pyicloud_service.requires_2fa is True
    assert pyicloud_service.requires_2sa is False


def test_request_2fa_code_is_idempotent_for_srp_auto_request(
    pyicloud_service: PyiCloudService,
) -> None:
    """request_2fa_code does not re-trigger delivery when challenge in flight."""

    pyicloud_service._auth_data = {
        "authInitialRoute": "auth/bridge/step",
        "hasTrustedDevices": True,
        "bridgeInitiateData": {
            "apnsTopic": "com.apple.idmsauthwidget",
            "apnsEnvironment": "prod",
            "webSocketUrl": "websocket.push.apple.com",
        },
    }
    pyicloud_service._two_factor_code_requested = True
    pyicloud_service._trusted_device_bridge = MagicMock()
    mock_session = MagicMock()
    pyicloud_service._session = mock_session
    mock_session.headers = {"User-Agent": "test-agent"}

    assert pyicloud_service.request_2fa_code() is True

    pyicloud_service._trusted_device_bridge.start.assert_not_called()
    mock_session.put.assert_not_called()


def test_constructor_passes_pause_2fa_to_authenticate() -> None:
    """Constructor should forward pause_2fa to the authenticate call."""

    with (
        patch("pyicloud.PyiCloudService.authenticate") as mock_authenticate,
        patch("pyicloud.PyiCloudService._setup_cookie_directory") as mock_setup_dir,
        patch("builtins.open", new_callable=mock_open),
        patch("os.path.exists", return_value=False),
    ):
        mock_setup_dir.return_value = "/tmp/pyicloud/cookies"

        service = PyiCloudService(
            "test@example.com",
            secrets.token_hex(32),
            pause_2fa=True,
        )

        mock_authenticate.assert_called_once_with(pause_2fa=True)
        assert service._pause_2fa is True


def test_authenticate_with_token_require_trust_false_allows_untrusted_session(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """accountLogin should succeed for a paused (untrusted) session."""
    login_payload = dict(LOGIN_WORKING)
    login_payload["hsaTrustedBrowser"] = False

    mock_resp = MagicMock()
    mock_resp.json.return_value = login_payload

    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(return_value=mock_resp),
    )
    pyicloud_service.session._data = {
        "session_token": "paused-token",
        "account_country": "USA",
        "trust_token": "",
    }

    pyicloud_service._authenticate_with_token(require_trust=False)

    assert pyicloud_service.data["hsaTrustedBrowser"] is False
    assert pyicloud_service.requires_2fa is True
    assert pyicloud_service._requires_mfa is False


def test_authenticate_with_token_require_trust_true_raises_for_paused_session(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """accountLogin with require_trust=True should raise for a paused session."""
    login_payload = dict(LOGIN_WORKING)
    login_payload["hsaTrustedBrowser"] = False

    mock_resp = MagicMock()
    mock_resp.json.return_value = login_payload

    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(return_value=mock_resp),
    )
    pyicloud_service.session._data = {
        "session_token": "paused-token",
        "account_country": "USA",
        "trust_token": "",
    }

    with pytest.raises(PyiCloud2FARequiredException):
        pyicloud_service._authenticate_with_token(require_trust=True)


def test_authenticate_with_token_keeps_connection_failure_distinct(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable iCloud must not be reported as a failed login.

    Callers act on the difference: a rejected password is fixed by asking the
    user to log in again, an outage by retrying later.
    """
    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(side_effect=PyiCloudConnectionException("Request failed to iCloud")),
    )
    pyicloud_service.session._data = {
        "session_token": "a-token",
        "account_country": "USA",
        "trust_token": "",
    }

    with pytest.raises(PyiCloudConnectionException):
        pyicloud_service._authenticate_with_token()


def test_credentials_service_login_does_not_blame_password_for_an_outage(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable iCloud during setup login must not become a failed login."""
    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(side_effect=PyiCloudConnectionException("Request failed to iCloud")),
    )

    with pytest.raises(PyiCloudConnectionException):
        pyicloud_service._authenticate_with_credentials_service(None)


def test_authenticate_with_token_still_reports_rejected_token(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer from iCloud rejecting the token is still a failed login."""
    monkeypatch.setattr(
        pyicloud_service.session,
        "post",
        MagicMock(
            side_effect=PyiCloudAPIResponseException("Authentication required", 421)
        ),
    )
    pyicloud_service.session._data = {
        "session_token": "a-token",
        "account_country": "USA",
        "trust_token": "",
    }

    with pytest.raises(PyiCloudFailedLoginException):
        pyicloud_service._authenticate_with_token()


def test_validate_2fa_code_does_not_blame_the_code_for_an_outage(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable iCloud must not come back as a wrong verification code."""
    monkeypatch.setattr(
        pyicloud_service,
        "_validate_trusted_device_code",
        MagicMock(side_effect=PyiCloudConnectionException("Request failed to iCloud")),
    )
    monkeypatch.setattr(
        type(pyicloud_service),
        "two_factor_delivery_method",
        property(lambda _self: "trusted_device"),
    )

    with pytest.raises(PyiCloudConnectionException):
        pyicloud_service.validate_2fa_code("123456")


def test_trust_session_does_not_report_refusal_for_an_outage(
    pyicloud_service: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable iCloud must not come back as a refused session trust."""
    monkeypatch.setattr(
        pyicloud_service.session,
        "get",
        MagicMock(side_effect=PyiCloudConnectionException("Request failed to iCloud")),
    )

    with pytest.raises(PyiCloudConnectionException):
        pyicloud_service.trust_session()


def test_connection_exception_is_still_an_api_response_exception() -> None:
    """Existing handlers must keep catching it."""
    error = PyiCloudConnectionException("Request failed to iCloud")

    assert isinstance(error, PyiCloudAPIResponseException)
    # No response came back, so there is no status to report.
    assert error.code is None


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("connection refused"),
        requests.exceptions.ConnectTimeout("connect timed out"),
        requests.exceptions.ReadTimeout("read timed out"),
    ],
)
def test_unreachable_icloud_raises_connection_exception(
    error: requests.exceptions.RequestException,
) -> None:
    """A refused, unresolvable or unresponsive iCloud is a connection failure."""
    with pytest.raises(PyiCloudConnectionException):
        PyiCloudSession._raise_request_exception(error)


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ChunkedEncodingError("response truncated"),
        requests.exceptions.TooManyRedirects("redirect loop"),
        requests.exceptions.InvalidURL("bad url"),
        requests.exceptions.MissingSchema("no scheme"),
    ],
)
def test_request_faults_are_not_reported_as_connection_failures(
    error: requests.exceptions.RequestException,
) -> None:
    """A malformed request is the caller's fault, not an unreachable iCloud."""
    with pytest.raises(PyiCloudAPIResponseException) as excinfo:
        PyiCloudSession._raise_request_exception(error)

    assert not isinstance(excinfo.value, PyiCloudConnectionException)


def test_srp_authentication_pause_2fa_includes_pause2fa_flag(
    pyicloud_service: PyiCloudService,
) -> None:
    """SRP should send pause2FA=True when pause_2fa is enabled."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()
    complete_response = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [
            init_response,
            complete_response,
        ]

        pyicloud_service._srp_authentication(pause_2fa=True)

        args, kwargs = mock_session.post.call_args
        assert kwargs["json"]["pause2FA"] is True
        assert args[0] == f"{pyicloud_service._auth_endpoint}/signin/complete"


@pytest.mark.parametrize(
    ("error_type", "status_code"),
    [
        ("api_response", 401),
        ("api_response", 429),
        ("http_error", 403),
    ],
)
def test_srp_complete_preserves_apple_error_context(
    pyicloud_service: PyiCloudService, error_type: str, status_code: int
) -> None:
    """A rejected SRP proof keeps Apple's status and response on the exception."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()
    response = MagicMock()
    response.status_code = status_code
    response.text = "rejected"
    error: Exception
    if error_type == "api_response":
        error = PyiCloudAPIResponseException(
            "rejected", code=status_code, response=response
        )
    else:
        error = HTTPError(response=response)

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [init_response, error]

        with pytest.raises(PyiCloudFailedLoginException) as excinfo:
            pyicloud_service._srp_authentication()

    assert excinfo.value.code == status_code
    assert excinfo.value.response is response
    assert excinfo.value.__cause__ is error


def test_srp_authentication_without_pause_2fa_omits_pause2fa_flag(
    pyicloud_service: PyiCloudService,
) -> None:
    """SRP should omit pause2FA when pause_2fa is disabled."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()
    complete_response = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [
            init_response,
            complete_response,
        ]

        pyicloud_service._srp_authentication(pause_2fa=False)

        _, kwargs = mock_session.post.call_args
        assert "pause2FA" not in kwargs["json"]


def test_srp_authentication_pause_2fa_uses_token_when_409_returned(
    pyicloud_service: PyiCloudService,
) -> None:
    """Paused SRP should authenticate via token when Apple returns 2FA."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
        patch.object(pyicloud_service, "_authenticate_with_token") as mock_token_auth,
        patch.object(pyicloud_service, "_get_mfa_auth_options"),
        patch.object(pyicloud_service, "request_2fa_code"),
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {"session_token": "paused-token"}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [
            init_response,
            PyiCloud2FARequiredException("test@example.com", MagicMock()),
        ]

        pyicloud_service._srp_authentication(pause_2fa=True)

        mock_token_auth.assert_called_once_with(require_trust=False)
        assert pyicloud_service._requires_mfa is False
        cast(Any, pyicloud_service.request_2fa_code).assert_not_called()


def test_srp_authentication_pause_2fa_falls_back_when_token_login_fails(
    pyicloud_service: PyiCloudService,
) -> None:
    """Paused SRP should fall back to MFA when the session-token login fails."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=PyiCloudFailedLoginException("expired token"),
        ) as mock_token_auth,
        patch.object(pyicloud_service, "_get_mfa_auth_options", return_value={}),
        patch.object(pyicloud_service, "request_2fa_code"),
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {"session_token": "paused-token"}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [
            init_response,
            PyiCloud2FARequiredException("test@example.com", MagicMock()),
        ]

        pyicloud_service._srp_authentication(pause_2fa=True)

        mock_token_auth.assert_called_once_with(require_trust=False)
        assert pyicloud_service._requires_mfa is True
        cast(Any, pyicloud_service.request_2fa_code).assert_called_once()


def test_srp_authentication_pause_2fa_falls_back_to_mfa_without_token(
    pyicloud_service: PyiCloudService,
) -> None:
    """Paused SRP without a session token should fall back to MFA flow."""
    init_response = MagicMock()
    init_response.raise_for_status = MagicMock()
    init_response.json.return_value = {
        "salt": base64.b64encode(b"\x00" * 32).decode(),
        "b": base64.b64encode(b"\x01" * 256).decode(),
        "c": "session_context",
        "iteration": 1000,
        "protocol": "s2k",
    }
    authorize_response = MagicMock()
    authorize_response.raise_for_status = MagicMock()

    with (
        patch("pyicloud.base.PyiCloudSession") as mock_session,
        patch("pyicloud.base.srp.rfc5054_enable"),
        patch("pyicloud.base.srp.no_username_in_x"),
        patch("pyicloud.base.srp.User") as mock_srp_user_cls,
        patch.object(pyicloud_service, "_get_mfa_auth_options", return_value={}),
        patch.object(pyicloud_service, "request_2fa_code"),
    ):
        mock_usr = MagicMock()
        mock_usr.start_authentication.return_value = ("uname", b"\x02" * 32)
        mock_usr.process_challenge.return_value = b"\x03" * 32
        mock_usr.H_AMK = b"\x04" * 32
        mock_srp_user_cls.return_value = mock_usr

        pyicloud_service._session = mock_session
        mock_session.data = {}
        mock_session.get.return_value = authorize_response
        mock_session.post.side_effect = [
            init_response,
            PyiCloud2FARequiredException("test@example.com", MagicMock()),
        ]

        pyicloud_service._srp_authentication(pause_2fa=True)

        assert pyicloud_service._requires_mfa is True
        cast(Any, pyicloud_service.request_2fa_code).assert_called_once()


def test_authenticate_pause_2fa_skips_second_token_auth_after_paused_login(
    pyicloud_service: PyiCloudService,
) -> None:
    """_authenticate should not re-run trusted token login after a paused login."""

    def _paused_login(pause_2fa: bool) -> bool:
        del pause_2fa
        pyicloud_service.data = {"hsaTrustedBrowser": False, "webservices": {}}
        return True

    with (
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=PyiCloudFailedLoginException("no session token"),
        ) as mock_authenticate_with_token,
        patch.object(
            pyicloud_service,
            "_srp_authentication",
            side_effect=_paused_login,
        ) as mock_srp_authentication,
    ):
        pyicloud_service._authenticate(pause_2fa=True)

        mock_srp_authentication.assert_called_once_with(pause_2fa=True)
        # Only the failed initial trusted login; no second re-login.
        assert mock_authenticate_with_token.call_count == 1
        assert pyicloud_service._requires_mfa is False


def test_authenticate_pause_2fa_success_path_uses_untrusted_token_auth(
    pyicloud_service: PyiCloudService,
) -> None:
    """SRP success with pause_2fa must not re-introduce a 2FA requirement."""
    # Non-empty (stale) data must not cause the follow-up token auth to be
    # skipped; the gate should depend on whether a paused login actually ran.
    pyicloud_service.data = {"hsaTrustedBrowser": False, "webservices": {}}

    calls: list[bool] = []

    def _token_auth(require_trust: bool = True) -> None:
        calls.append(require_trust)
        if len(calls) == 1:
            raise PyiCloudFailedLoginException("no session token")

    with (
        patch.object(
            pyicloud_service,
            "_authenticate_with_token",
            side_effect=_token_auth,
        ) as mock_authenticate_with_token,
        patch.object(
            pyicloud_service,
            "_srp_authentication",
            return_value=False,
        ),
    ):
        pyicloud_service._authenticate(pause_2fa=True)

        # Initial attempt failed; SRP completed; the follow-up token auth must
        # accept the intentionally-untrusted paused session (require_trust=False).
        assert mock_authenticate_with_token.call_count == 2
        assert calls[1] is False


def test_authenticate_rejects_cached_untrusted_session_without_pause_2fa(
    pyicloud_service: PyiCloudService,
) -> None:
    """A cached untrusted (paused) session must not be reused without pause_2fa."""
    pyicloud_service._session = MagicMock()
    pyicloud_service._session.data = {"session_token": "paused-token"}

    with (
        patch.object(
            pyicloud_service,
            "_validate_token",
            return_value={"hsaTrustedBrowser": False},
        ) as mock_validate_token,
        patch.object(
            pyicloud_service,
            "_authenticate",
        ) as mock_authenticate,
    ):
        pyicloud_service.authenticate()

        mock_validate_token.assert_called_once()
        mock_authenticate.assert_called_once_with(pause_2fa=False)


def test_authenticate_reuses_cached_untrusted_session_with_pause_2fa(
    pyicloud_service: PyiCloudService,
) -> None:
    """A cached untrusted (paused) session is reused when pause_2fa is enabled."""
    pyicloud_service._session = MagicMock()
    pyicloud_service._session.data = {"session_token": "paused-token"}

    with (
        patch.object(
            pyicloud_service,
            "_validate_token",
            return_value={"hsaTrustedBrowser": False},
        ) as mock_validate_token,
        patch.object(
            pyicloud_service,
            "_authenticate",
        ) as mock_authenticate,
    ):
        pyicloud_service.authenticate(pause_2fa=True)

        mock_validate_token.assert_called_once()
        mock_authenticate.assert_not_called()


def test_authenticate_reuses_cached_trusted_session_without_pause_2fa(
    pyicloud_service: PyiCloudService,
) -> None:
    """A cached trusted session is still reused with the default flow."""
    pyicloud_service._session = MagicMock()
    pyicloud_service._session.data = {"session_token": "valid-token"}

    with (
        patch.object(
            pyicloud_service,
            "_validate_token",
            return_value={"hsaTrustedBrowser": True},
        ) as mock_validate_token,
        patch.object(
            pyicloud_service,
            "_authenticate",
        ) as mock_authenticate,
    ):
        pyicloud_service.authenticate()

        mock_validate_token.assert_called_once()
        mock_authenticate.assert_not_called()
