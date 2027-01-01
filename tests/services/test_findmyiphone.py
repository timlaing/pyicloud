"""Find My iPhone service tests."""

# pylint: disable=protected-access

from collections.abc import Callable
from datetime import datetime, timedelta
import threading
from typing import Any
from unittest.mock import MagicMock, PropertyMock, call, patch

import pytest

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudFailedLoginException,
    PyiCloudNoDevicesException,
    PyiCloudServiceUnavailable,
)
from pyicloud.services.find_my import AppleDevice, FindMyiPhoneServiceManager
from pyicloud.services.find_my.monitoring import (
    MonitoringThread,
    MonitoringThreadManager,
)
from tests.const.const_findmyiphone import FMI_FAMILY_WORKING


class _RealThread(threading.Thread):
    """A thread that stays real while the session fixture patches threading.Thread."""

    def __init__(self, action: Callable[[], None]) -> None:
        super().__init__(target=action, daemon=True)


class _RealMonitoringThread(MonitoringThread):
    """Use the real thread lifecycle for targeted concurrency regressions."""

    start = threading.Thread.start
    join = threading.Thread.join
    is_alive = threading.Thread.is_alive


def test_devices(pyicloud_service_working: PyiCloudService) -> None:
    """Tests devices."""

    assert pyicloud_service_working.devices

    for device in pyicloud_service_working.devices:
        assert device["canWipeAfterLock"] is not None
        assert device["baUUID"] is not None
        assert device["wipeInProgress"] is not None
        assert device["lostModeEnabled"] is not None
        assert device["activationLocked"] is not None
        assert device["passcodeLength"] is not None
        assert device["deviceStatus"] is not None
        assert device["features"] is not None
        assert device["lowPowerMode"] is not None
        assert device["rawDeviceModel"] is not None
        assert device["id"] is not None
        assert device["isLocating"] is not None
        assert device["modelDisplayName"] is not None
        assert device["lostTimestamp"] is not None
        assert device["batteryLevel"] is not None
        assert device["locationEnabled"] is not None
        assert device["locFoundEnabled"] is not None
        assert device["fmlyShare"] is not None
        assert device["lostModeCapable"] is not None
        assert device["wipedTimestamp"] is None
        assert device["deviceDisplayName"] is not None
        assert device["audioChannels"] is not None
        assert device["locationCapable"] is not None
        assert device["batteryStatus"] is not None
        assert device["trackingInfo"] is None
        assert device["name"] is not None
        assert device["isMac"] is not None
        assert device["thisDevice"] is not None
        assert device["deviceClass"] is not None
        assert device["deviceModel"] is not None
        assert device["maxMsgChar"] is not None
        assert device["darkWake"] is not None
        assert device["remoteWipe"] is None

        assert device.data["canWipeAfterLock"] is not None
        assert device.data["baUUID"] is not None
        assert device.data["wipeInProgress"] is not None
        assert device.data["lostModeEnabled"] is not None
        assert device.data["activationLocked"] is not None
        assert device.data["passcodeLength"] is not None
        assert device.data["deviceStatus"] is not None
        assert device.data["features"] is not None
        assert device.data["lowPowerMode"] is not None
        assert device.data["rawDeviceModel"] is not None
        assert device.data["id"] is not None
        assert device.data["isLocating"] is not None
        assert device.data["modelDisplayName"] is not None
        assert device.data["lostTimestamp"] is not None
        assert device.data["batteryLevel"] is not None
        assert device.data["locationEnabled"] is not None
        assert device.data["locFoundEnabled"] is not None
        assert device.data["fmlyShare"] is not None
        assert device.data["lostModeCapable"] is not None
        assert device.data["wipedTimestamp"] is None
        assert device.data["deviceDisplayName"] is not None
        assert device.data["audioChannels"] is not None
        assert device.data["locationCapable"] is not None
        assert device.data["batteryStatus"] is not None
        assert device.data["trackingInfo"] is None
        assert device.data["name"] is not None
        assert device.data["isMac"] is not None
        assert device.data["thisDevice"] is not None
        assert device.data["deviceClass"] is not None
        assert device.data["deviceModel"] is not None
        assert device.data["maxMsgChar"] is not None
        assert device.data["darkWake"] is not None
        assert device.data["remoteWipe"] is None


def test_apple_device_properties(pyicloud_service_working: PyiCloudService) -> None:
    """Tests AppleDevice properties and methods."""
    device: AppleDevice = pyicloud_service_working.devices[0]

    # Test session property
    assert device.session is not None

    # Test location property
    location = device.location
    assert location is not None
    assert "latitude" in location
    assert "longitude" in location
    with patch(
        "pyicloud.services.find_my.find_my.AppleDevice.location_available",
        new_callable=PropertyMock,
    ) as mock_location_available:
        mock_location_available.return_value = False
        assert device.location is None

    # Test status method
    status = device.status()
    assert "batteryLevel" in status
    assert "deviceDisplayName" in status
    assert "deviceStatus" in status
    assert "name" in status

    # Test status with additional fields
    additional_status = device.status(additional=["isMac", "deviceClass"])
    assert "isMac" in additional_status
    assert "deviceClass" in additional_status

    # Test data property
    assert device.data is not None
    assert "id" in device.data
    with (
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
            "_refresh_client_with_reauth"
        ) as mock_refresh,
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager.is_alive",
            new_callable=PropertyMock,
        ) as mock_is_alive,
    ):
        mock_is_alive.return_value = False
        assert "id" in device.data
        mock_refresh.assert_called_once()

    # Test model property
    assert device.model == device.data["deviceModel"]

    # Test device_type property
    assert device.device_type == device.data["deviceClass"]

    # Test __getitem__ method
    device_id = device.data["id"]
    with (
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
            "_refresh_client_with_reauth"
        ) as mock_refresh,
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager.is_alive",
            new_callable=PropertyMock,
        ) as mock_is_alive,
    ):
        mock_is_alive.side_effect = [True, False]
        assert device["id"] == device_id
        mock_refresh.assert_not_called()

        assert device["id"] == device_id
        assert mock_refresh.call_count == 1

    # Test __getattr__ method
    assert device.deviceDisplayName == device.data["deviceDisplayName"]
    display_name = device.data["deviceDisplayName"]
    with pytest.raises(AttributeError):
        _ = device.non_existent_attribute
    with (
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
            "_refresh_client_with_reauth"
        ) as mock_refresh,
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager.is_alive",
            new_callable=PropertyMock,
        ) as mock_is_alive,
    ):
        mock_is_alive.return_value = False
        assert device.deviceDisplayName == display_name
        mock_refresh.assert_called_once()

    # Test __str__ method
    assert str(device) == f"{device['deviceDisplayName']}: {device['name']}"

    # Test __repr__ method
    assert repr(device) == f"<AppleDevice({device})>"


def test_apple_device_actions(pyicloud_service_working: PyiCloudService) -> None:
    """Tests AppleDevice actions like play_sound, display_message, and lost_device."""
    device: AppleDevice = pyicloud_service_working.devices[0]

    # Mock session.post to avoid actual API calls
    with patch.object(device.session, "post") as mock_post:
        # Test play_sound
        with pytest.raises(PyiCloudServiceUnavailable):
            device.data["features"] = {
                "WIP": False,
                "MSG": False,
                "LOC": False,
                "SND": False,
            }
            device.play_sound(subject="Test Alert")

        device.data["features"] = {"WIP": True, "MSG": True, "LOC": True, "SND": True}

        device.play_sound(subject="Test Alert")
        mock_post.assert_called_with(
            device._sound_url,
            params=device._params,
            json={
                "device": device.data["id"],
                "subject": "Test Alert",
                "clientContext": {"fmly": True},
            },
        )

        # Test display_message
        with pytest.raises(PyiCloudServiceUnavailable):
            device.data["features"] = {
                "WIP": False,
                "MSG": False,
                "LOC": False,
                "SND": False,
            }
            device.display_message(subject="Test Message", message="Hello", sounds=True)

        device.data["features"] = {"WIP": True, "MSG": True, "LOC": True, "SND": True}

        device.display_message(subject="Test Message", message="Hello", sounds=True)
        mock_post.assert_called_with(
            device._message_url,
            params=device._params,
            json={
                "device": device.data["id"],
                "subject": "Test Message",
                "sound": True,
                "vibrate": False,
                "strobe": False,
                "userText": True,
                "text": "Hello",
            },
        )

        # Test lost_device
        with pytest.raises(PyiCloudServiceUnavailable):
            device.data["lostModeCapable"] = False

            device.lost_device(
                number="1234567890", text="Lost device message", newpasscode="1234"
            )

        device.data["features"] = {"WIP": True, "MSG": True, "LOC": True, "SND": True}
        device.data["lostModeCapable"] = True
        device.lost_device(
            number="1234567890", text="Lost device message", newpasscode="1234"
        )
        mock_post.assert_called_with(
            device._lost_url,
            params=device._params,
            json={
                "text": "Lost device message",
                "userText": True,
                "ownerNbr": "1234567890",
                "lostModeEnabled": True,
                "trackingEnabled": True,
                "device": device.data["id"],
                "passcode": "1234",
            },
        )


def test_findmyiphone_service_manager(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Tests FindMyiPhoneServiceManager methods."""
    manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices

    # Test refresh_client
    manager._refresh_client_with_reauth(locate=True)
    assert len(manager) > 0

    # Test __getitem__
    with (
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
            "_refresh_client_with_reauth"
        ) as mock_refresh,
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager.is_alive",
            new_callable=PropertyMock,
        ) as mock_is_alive,
    ):
        mock_is_alive.side_effect = [True, False, True, True]
        device: AppleDevice = manager[0]
        assert isinstance(device, AppleDevice)
        mock_refresh.assert_not_called()
        assert mock_is_alive.call_count == 1

        device = manager[0]
        assert isinstance(device, AppleDevice)
        assert mock_refresh.call_count == 1
        assert mock_is_alive.call_count == 2

        device = manager[device.data["id"]]
        assert isinstance(device, AppleDevice)
        assert mock_refresh.call_count == 1
        assert mock_is_alive.call_count == 4

    # Test __str__ and __repr__
    assert str(manager) == repr(manager)

    # Test __iter__
    with (
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
            "_refresh_client_with_reauth"
        ) as mock_refresh,
        patch(
            "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager.is_alive",
            new_callable=PropertyMock,
        ) as mock_is_alive,
    ):
        mock_is_alive.side_effect = [True, True, False, False]

        devices: list[AppleDevice] = list(iter(manager))
        assert len(devices) == len(manager)
        mock_refresh.assert_not_called()
        assert mock_is_alive.call_count == 2

        devices = list(iter(manager))
        assert len(devices) == len(manager)
        assert mock_refresh.call_count == 2
        assert mock_is_alive.call_count == 4

    assert len(manager.devices) == len(devices)
    assert manager.user_info == FMI_FAMILY_WORKING["userInfo"]


def test_refresh_no_content(pyicloud_service_working: PyiCloudService) -> None:
    """Tests refresh_client handles no content response."""
    with patch(
        "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
        "_refresh_client_with_reauth",
        return_value=None,
    ):
        manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices
        manager._with_family = True

        with patch.object(manager.session, "post") as mock_post:
            mock_post.return_value.json.return_value = {}
            manager._refresh_client(locate=True)
            assert mock_post.call_count == 1
            assert len(manager._devices) == 0
            mock_post.assert_called_with(
                url=manager._fmip_init_url,
                params=manager.params,
                json={
                    "clientContext": {
                        "appName": "iCloud Find (Web)",
                        "appVersion": "2.0",
                        "apiVersion": "3.0",
                        "deviceListVersion": 1,
                        "fmly": True,
                        "timezone": "US/Pacific",
                        "inactiveTime": 0,
                    }
                },
            )


def test_refresh_with_server_ctx(pyicloud_service_working: PyiCloudService) -> None:
    """Tests refresh_client handles serverContext in response."""
    with patch(
        "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
        "_refresh_client_with_reauth",
        return_value=None,
    ):
        manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices
        manager._with_family = True

        with patch.object(manager.session, "post") as mock_post:
            mock_post.return_value.json.return_value = {
                "serverContext": {
                    "theftLoss": {
                        "status": "OFF",
                    }
                },
                "content": [],
                "error": None,
            }
            manager._refresh_client(locate=True)
            manager._refresh_client(locate=True)
            assert mock_post.call_count == 2
            assert len(manager._devices) == 0
            mock_post.assert_has_calls(
                any_order=False,
                calls=[
                    call(
                        url=manager._fmip_init_url,
                        params=manager.params,
                        json={
                            "clientContext": {
                                "appName": "iCloud Find (Web)",
                                "appVersion": "2.0",
                                "apiVersion": "3.0",
                                "deviceListVersion": 1,
                                "fmly": True,
                                "timezone": "US/Pacific",
                                "inactiveTime": 0,
                            }
                        },
                    ),
                    call().json(),
                    call(
                        url=manager._fmip_refresh_url,
                        params=manager.params,
                        json={
                            "clientContext": {
                                "appName": "iCloud Find (Web)",
                                "appVersion": "2.0",
                                "apiVersion": "3.0",
                                "deviceListVersion": 1,
                                "fmly": True,
                                "timezone": "US/Pacific",
                                "inactiveTime": 0,
                                "shouldLocate": True,
                                "selectedDevice": "all",
                            },
                            "serverContext": {"theftLoss": None},
                            "isUpdatingAllLocations": True,
                        },
                    ),
                    call().json(),
                ],
            )


def test_get_erase_token_success(pyicloud_service_working: PyiCloudService) -> None:
    """Tests AppleDevice._get_erase_token returns token when available."""
    device: AppleDevice = pyicloud_service_working.devices[0]
    expected_token = "test_erase_token"

    with patch.object(device.session, "post") as mock_post:
        mock_post.return_value.json.return_value = {
            "tokens": {"mmeFMIPWebEraseDeviceToken": expected_token}
        }
        token: str = device._get_erase_token()
        assert token == expected_token
        mock_post.assert_called_with(
            url=device._erase_token_url,
            json={"dsWebAuthToken": device.session.data.get("session_token")},
        )


def test_get_erase_token_missing_tokens(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Tests AppleDevice._get_erase_token raises when tokens missing."""
    device: AppleDevice = pyicloud_service_working.devices[0]

    with patch.object(device.session, "post") as mock_post:
        mock_post.return_value.json.return_value = {}

        with pytest.raises(PyiCloudServiceUnavailable):
            device._get_erase_token()

        mock_post.assert_called_with(
            url=device._erase_token_url,
            json={"dsWebAuthToken": device.session.data.get("session_token")},
        )


def test_get_erase_token_missing_token_key(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Tests AppleDevice._get_erase_token raises when token key missing."""
    device: AppleDevice = pyicloud_service_working.devices[0]

    with (
        patch.object(device.session, "post") as mock_post,
        pytest.raises(PyiCloudServiceUnavailable),
    ):
        mock_post.return_value.json.return_value = {"tokens": {}}
        device._get_erase_token()


def test_erase_device_calls_post_with_correct_data(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Tests AppleDevice.erase_device calls session.post with correct data."""
    device: AppleDevice = pyicloud_service_working.devices[0]
    expected_token = "test_erase_token"

    with (
        patch.object(
            device, "_get_erase_token", return_value=expected_token
        ) as mock_get_token,
        patch.object(device.session, "post") as mock_post,
    ):
        device.erase_device(text="Erase this device", newpasscode="5678")
        mock_get_token.assert_called_once()
        mock_post.assert_called_with(
            device._erase_url,
            params=device._params,
            json={
                "authToken": expected_token,
                "text": "Erase this device",
                "device": device.data["id"],
                "passcode": "5678",
            },
        )


def test_erase_device_default_arguments(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Tests AppleDevice.erase_device with default arguments."""
    device: AppleDevice = pyicloud_service_working.devices[0]
    expected_token = "default_token"

    with (
        patch.object(
            device, "_get_erase_token", return_value=expected_token
        ) as mock_get_token,
        patch.object(device.session, "post") as mock_post,
    ):
        with pytest.raises(PyiCloudServiceUnavailable):
            device.data["features"] = {
                "WIP": False,
            }
            device.erase_device()

        device.data["features"] = {
            "WIP": True,
        }
        device.erase_device()
        mock_get_token.assert_called_once()
        mock_post.assert_called_with(
            device._erase_url,
            params=device._params,
            json={
                "authToken": expected_token,
                "text": "This device has been lost. Please call me.",
                "device": device.data["id"],
                "passcode": "",
            },
        )


_ACTIONS: list[tuple[str, str, dict[str, Any]]] = [
    ("play_sound", "_sound_url", {"subject": "Test Alert"}),
    ("display_message", "_message_url", {"message": "Hello"}),
    ("lost_device", "_lost_url", {"number": "1234567890"}),
]


def _action_device(service: PyiCloudService) -> AppleDevice:
    """Return a device on which every action is available."""
    device: AppleDevice = service.devices[0]
    device.data["features"] = {"WIP": True, "MSG": True, "LOC": True, "SND": True}
    device.data["lostModeCapable"] = True
    return device


@pytest.mark.parametrize(("action", "url_attr", "kwargs"), _ACTIONS)
def test_device_action_reauthenticates_after_rejection(
    pyicloud_service_working: PyiCloudService,
    action: str,
    url_attr: str,
    kwargs: dict[str, Any],
) -> None:
    """A rejected action re-authenticates and is sent again once."""
    device = _action_device(pyicloud_service_working)
    manager = pyicloud_service_working.devices
    manager._server_ctx = {"stale": True}

    with (
        patch.object(
            device.session,
            "post",
            side_effect=[PyiCloudAuthRequiredException("", MagicMock()), MagicMock()],
        ) as mock_post,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
    ):
        getattr(device, action)(**kwargs)

    mock_authenticate.assert_called_once_with()
    assert mock_post.call_count == 2
    first, second = mock_post.call_args_list
    assert first == second
    assert first.args == (getattr(device, url_attr),)
    assert manager._server_ctx is None


@pytest.mark.parametrize(("action", "url_attr", "kwargs"), _ACTIONS)
def test_device_action_forces_login_when_saved_session_rejected(
    pyicloud_service_working: PyiCloudService,
    action: str,
    url_attr: str,
    kwargs: dict[str, Any],
) -> None:
    """A second rejection forces one full login before the final attempt."""
    device = _action_device(pyicloud_service_working)
    manager = pyicloud_service_working.devices

    with (
        patch.object(
            device.session,
            "post",
            side_effect=[
                PyiCloudAuthRequiredException("", MagicMock()),
                PyiCloudAuthRequiredException("", MagicMock()),
                MagicMock(),
            ],
        ) as mock_post,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
    ):
        getattr(device, action)(**kwargs)

    assert mock_authenticate.call_args_list == [call(), call(force_refresh=True)]
    assert mock_post.call_count == 3
    assert {c.args for c in mock_post.call_args_list} == {(getattr(device, url_attr),)}


@pytest.mark.parametrize(("action", "url_attr", "kwargs"), _ACTIONS)
def test_device_action_repeated_rejection_propagates(
    pyicloud_service_working: PyiCloudService,
    action: str,
    url_attr: str,
    kwargs: dict[str, Any],
) -> None:
    """Rejection after the forced login propagates without further attempts."""
    device = _action_device(pyicloud_service_working)
    manager = pyicloud_service_working.devices
    final_error = PyiCloudAuthRequiredException("", MagicMock())

    with (
        patch.object(
            device.session,
            "post",
            side_effect=[
                PyiCloudAuthRequiredException("", MagicMock()),
                PyiCloudAuthRequiredException("", MagicMock()),
                final_error,
                MagicMock(),
            ],
        ) as mock_post,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
        pytest.raises(PyiCloudAuthRequiredException) as exc_info,
    ):
        getattr(device, action)(**kwargs)

    assert exc_info.value is final_error
    assert mock_authenticate.call_args_list == [call(), call(force_refresh=True)]
    assert mock_post.call_args_list[0].args == (getattr(device, url_attr),)
    assert mock_post.call_count == 3


@pytest.mark.parametrize("action", [a[0] for a in _ACTIONS])
@pytest.mark.parametrize(
    "error",
    [
        PyiCloudConnectionException("Unavailable"),
        PyiCloudAPIResponseException("Server error", 500),
    ],
)
def test_device_action_does_not_retry_other_failures(
    pyicloud_service_working: PyiCloudService, action: str, error: Exception
) -> None:
    """Only an authentication rejection triggers re-authentication."""
    device = _action_device(pyicloud_service_working)
    manager = pyicloud_service_working.devices
    kwargs = next(a[2] for a in _ACTIONS if a[0] == action)

    with (
        patch.object(
            device.session, "post", side_effect=[error, MagicMock()]
        ) as mock_post,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
        pytest.raises(type(error)) as exc_info,
    ):
        getattr(device, action)(**kwargs)

    assert exc_info.value is error
    mock_authenticate.assert_not_called()
    mock_post.assert_called_once()


def test_erase_device_is_not_retried_after_rejection(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """A rejected erase propagates without re-authentication or a resend."""
    device: AppleDevice = pyicloud_service_working.devices[0]
    device.data["features"] = {"WIP": True}
    manager = pyicloud_service_working.devices
    error = PyiCloudAuthRequiredException("", MagicMock())

    with (
        patch.object(
            device, "_get_erase_token", side_effect=["token", "token"]
        ) as mock_get_token,
        patch.object(
            device.session, "post", side_effect=[error, MagicMock()]
        ) as mock_post,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
        pytest.raises(PyiCloudAuthRequiredException) as exc_info,
    ):
        device.erase_device()

    assert exc_info.value is error
    mock_authenticate.assert_not_called()
    mock_get_token.assert_called_once()
    mock_post.assert_called_once()


class _SpyLock:
    """Non-reentrant lock that records the server context at each release."""

    def __init__(
        self, manager: FindMyiPhoneServiceManager, events: list[tuple[str, Any]]
    ) -> None:
        self._lock = threading.Lock()
        self._manager = manager
        self._events = events

    def __enter__(self) -> None:
        # Fail fast instead of hanging if the lock is taken while held.
        assert self._lock.acquire(timeout=1), "refresh lock acquired while held"

    def __exit__(self, *args: object) -> None:
        self._events.append(("release", self._manager._server_ctx))
        self._lock.release()


def test_reauth_clears_server_context_under_refresh_lock(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Both recovery stages clear the server context under the refresh lock."""
    manager = pyicloud_service_working.devices
    manager._server_ctx = {"stale": True}
    events: list[tuple[str, Any]] = []
    response = MagicMock()
    response.json.return_value = {"serverContext": {"fresh": True}}

    def authenticate(**kwargs: Any) -> None:
        events.append(("authenticate", kwargs))
        manager._server_ctx = {"repopulated": True}

    with (
        patch.object(manager, "_refresh_lock", _SpyLock(manager, events)),
        patch.object(
            manager.session,
            "post",
            side_effect=[
                PyiCloudAuthRequiredException("", MagicMock()),
                PyiCloudAuthRequiredException("", MagicMock()),
                response,
            ],
        ),
        patch.object(manager.session.service, "authenticate", side_effect=authenticate),
        patch.object(manager, "_initialize_devices"),
        patch.object(manager.monitor, "start"),
    ):
        manager._refresh_client_with_reauth(locate=False)

    assert events == [
        ("release", {"stale": True}),
        ("release", None),
        ("authenticate", {}),
        ("release", {"repopulated": True}),
        ("release", None),
        ("authenticate", {"force_refresh": True}),
        ("release", {"fresh": True}),
    ]


def test_refresh_client_with_reauth_auth_required(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Test refresh_client_with_reauth handles PyiCloudAuthRequiredException and
    reauthenticates.
    """
    manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices

    # Patch _refresh_client to raise PyiCloudAuthRequiredException first, then succeed
    with (
        patch.object(
            manager,
            "_refresh_client",
            side_effect=[PyiCloudAuthRequiredException("", MagicMock()), None],
        ) as mock_refresh,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
        patch.object(manager, "_with_family", False),
    ):
        manager._refresh_client_with_reauth(locate=True)
        mock_authenticate.assert_called_once_with()
        assert mock_refresh.call_count == 2
        mock_refresh.assert_has_calls([call(locate=True), call(locate=True)])


def test_refresh_client_with_reauth_failed(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Repeated rejection stops after session reuse and one forced login."""
    manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices

    with (
        patch.object(
            manager,
            "_refresh_client",
            side_effect=[
                PyiCloudAuthRequiredException("", MagicMock()),
                PyiCloudAuthRequiredException("", MagicMock()),
                PyiCloudAuthRequiredException("", MagicMock()),
            ],
        ) as mock_refresh,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
        patch.object(manager, "_with_family", False),
    ):
        with pytest.raises(PyiCloudAuthRequiredException):
            manager._refresh_client_with_reauth(locate=True)
        assert mock_authenticate.call_args_list == [call(), call(force_refresh=True)]
        assert mock_refresh.call_args_list == [call(locate=True)] * 3


@pytest.mark.parametrize("locate", [False, True])
def test_refresh_client_with_reauth_find_my_rejects_valid_token(
    pyicloud_service_working: PyiCloudService, locate: bool
) -> None:
    """A token accepted by validation but rejected by Find My forces one login."""
    service = pyicloud_service_working
    manager = service.devices
    manager._server_ctx = {"stale": True}
    events = MagicMock()
    with (
        patch.object(
            manager,
            "_refresh_client",
            side_effect=[
                PyiCloudAuthRequiredException("", MagicMock()),
                PyiCloudAuthRequiredException("", MagicMock()),
                None,
            ],
        ) as mock_refresh,
        patch.object(
            service,
            "_validate_token",
            return_value={**service.data, "hsaTrustedBrowser": True},
        ) as mock_validate,
        patch.object(service, "_authenticate") as mock_login,
        patch.object(service, "_update_state"),
        patch.object(manager, "_initialize_devices") as mock_initialize,
        patch.object(manager.monitor, "resume") as mock_resume,
    ):
        events.attach_mock(mock_refresh, "refresh")
        events.attach_mock(mock_validate, "validate")
        events.attach_mock(mock_login, "login")
        manager._refresh_client_with_reauth(locate=locate)

    assert events.mock_calls == [
        call.refresh(locate=locate),
        call.validate(),
        call.refresh(locate=locate),
        call.login(pause_2fa=False),
        call.refresh(locate=locate),
    ]
    assert manager._server_ctx is None
    mock_initialize.assert_called_once_with(locate=locate)
    mock_resume.assert_called_once_with()


@pytest.mark.parametrize("token_state", ["valid", "rejected", "missing"])
def test_refresh_client_with_reauth_saved_session(
    pyicloud_service_working: PyiCloudService, token_state: str
) -> None:
    """Recovery validates saved tokens before falling back to a full login."""
    service = pyicloud_service_working
    manager = service.devices
    manager._server_ctx = {"stale": True}
    if token_state == "missing":
        service.session.data.pop("session_token")

    with (
        patch.object(
            manager,
            "_refresh_client",
            side_effect=[PyiCloudAuthRequiredException("", MagicMock()), None],
        ) as mock_refresh,
        patch.object(
            service,
            "_validate_token",
            return_value={**service.data, "hsaTrustedBrowser": True},
            side_effect=(
                PyiCloudAPIResponseException("Invalid token", 401)
                if token_state == "rejected"
                else None
            ),
        ) as mock_validate,
        patch.object(service, "_authenticate") as mock_login,
        patch.object(service, "_update_state"),
        patch.object(manager, "_initialize_devices") as mock_initialize,
        patch.object(manager.monitor, "resume") as mock_resume,
    ):
        manager._refresh_client_with_reauth(locate=True)

    assert manager._server_ctx is None
    assert mock_validate.call_count == (token_state != "missing")
    if token_state == "valid":
        mock_login.assert_not_called()
    else:
        mock_login.assert_called_once_with(pause_2fa=False)
    assert mock_refresh.call_args_list == [call(locate=True), call(locate=True)]
    mock_initialize.assert_called_once_with(locate=True)
    mock_resume.assert_called_once_with()


@pytest.mark.parametrize(
    "error",
    [
        PyiCloudAuthRequiredException("", MagicMock()),
        PyiCloudFailedLoginException("Login rejected"),
        PyiCloudConnectionException("Unavailable"),
    ],
)
@pytest.mark.parametrize("forced_login", [False, True])
def test_refresh_client_with_reauth_authentication_failed(
    pyicloud_service_working: PyiCloudService, error: Exception, forced_login: bool
) -> None:
    """Failed recovery propagates without another login or refresh attempt."""
    manager = pyicloud_service_working.devices
    with (
        patch.object(
            manager,
            "_refresh_client",
            side_effect=PyiCloudAuthRequiredException("", MagicMock()),
        ) as mock_refresh,
        patch.object(
            manager.session.service,
            "authenticate",
            side_effect=[None, error] if forced_login else error,
        ) as mock_authenticate,
        patch.object(manager, "_initialize_devices") as mock_initialize,
        patch.object(manager.monitor, "resume") as mock_resume,
        pytest.raises(type(error)) as exc_info,
    ):
        manager._refresh_client_with_reauth(locate=False)

    assert exc_info.value is error
    assert mock_authenticate.call_args_list == (
        [call(), call(force_refresh=True)] if forced_login else [call()]
    )
    assert mock_refresh.call_args_list == [call(locate=False)] * (
        2 if forced_login else 1
    )
    mock_initialize.assert_not_called()
    # Monitoring resumes even when the refresh fails.
    mock_resume.assert_called_once_with()


@pytest.mark.parametrize(
    ("failed_step", "error"),
    [
        ("refresh", PyiCloudConnectionException("Unavailable")),
        ("refresh", PyiCloudAPIResponseException("Server error", 500)),
        ("initialize", PyiCloudAuthRequiredException("", MagicMock())),
    ],
)
def test_refresh_client_with_reauth_does_not_force_login_for_other_failures(
    pyicloud_service_working: PyiCloudService, failed_step: str, error: Exception
) -> None:
    """Only an authentication rejection from the refresh triggers forced login."""
    manager = pyicloud_service_working.devices
    with (
        patch.object(
            manager,
            "_refresh_client",
            side_effect=[
                PyiCloudAuthRequiredException("", MagicMock()),
                error if failed_step == "refresh" else None,
            ],
        ) as mock_refresh,
        patch.object(manager.session.service, "authenticate") as mock_authenticate,
        patch.object(
            manager,
            "_initialize_devices",
            side_effect=error if failed_step == "initialize" else None,
        ) as mock_initialize,
        patch.object(manager.monitor, "resume") as mock_resume,
        pytest.raises(type(error)) as exc_info,
    ):
        manager._refresh_client_with_reauth(locate=False)

    assert exc_info.value is error
    mock_authenticate.assert_called_once_with()
    assert mock_refresh.call_args_list == [call(locate=False)] * 2
    assert mock_initialize.call_count == (failed_step == "initialize")
    # Monitoring resumes even when the refresh fails.
    mock_resume.assert_called_once_with()


def test_refresh_client_with_reauth_with_locate(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Test refresh_client_with_reauth calls _refresh_client with locate=True."""
    manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices
    manager._with_family = True

    with (
        patch.object(manager, "_refresh_client") as mock_refresh,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
    ):
        manager._refresh_client_with_reauth(locate=True)
        # Should call _refresh_client once: with locate=True
        assert mock_refresh.call_count == 1
        mock_refresh.assert_any_call(locate=True)


def test_refresh_client_with_reauth_with_loading_to_done(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Test refresh_client_with_reauth calls _refresh_client if the members are
    loading.
    """
    with patch(
        "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
        "_refresh_client_with_reauth",
        return_value=None,
    ):
        manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices
    manager._with_family = True

    with (
        patch("time.sleep", return_value=None),
        patch.object(manager, "_refresh_client") as mock_refresh,
        patch.object(manager, "_user_info") as mock_user_info,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
    ):
        mock_user_info.__getitem__.return_value = True

        mock_user_info.get.side_effect = [
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "LOADING",
                },
                "member2": {
                    "firstName": "Member2",
                    "lastName": "Two",
                    "appleId": "member2@example.com",
                    "deviceFetchStatus": "LOADING",
                },
            },
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "LOADING",
                },
                "member2": {
                    "firstName": "Member2",
                    "lastName": "Two",
                    "appleId": "member2@example.com",
                    "deviceFetchStatus": "DONE",
                },
            },
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "DONE",
                },
                "member2": {
                    "firstName": "Member2",
                    "lastName": "Two",
                    "appleId": "member2@example.com",
                    "deviceFetchStatus": "DONE",
                },
            },
        ]
        manager._refresh_client_with_reauth(locate=True)
        assert mock_refresh.call_count == 3
        mock_refresh.assert_any_call(locate=True)


def test_refresh_client_with_reauth_with_loading_no_complete(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Test that the retry loop stops as soon as no LOADING members make progress.

    member2 resolves after the first retry (progress made → continue).
    member1 remains LOADING after the second retry (no change → stop early).
    Total refresh calls: 1 initial + 2 loop iterations = 3.
    """
    with patch(
        "pyicloud.services.find_my.find_my.FindMyiPhoneServiceManager."
        "_refresh_client_with_reauth",
        return_value=None,
    ):
        manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices
    manager._with_family = True

    with (
        patch("time.sleep", return_value=None),
        patch.object(manager, "_refresh_client") as mock_refresh,
        patch.object(manager, "_user_info") as mock_user_info,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
    ):
        mock_user_info.__getitem__.return_value = True

        mock_user_info.get.side_effect = [
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "LOADING",
                },
                "member2": {
                    "firstName": "Member2",
                    "lastName": "Two",
                    "appleId": "member2@example.com",
                    "deviceFetchStatus": "LOADING",
                },
            },
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "LOADING",
                },
                "member2": {
                    "firstName": "Member2",
                    "lastName": "Two",
                    "appleId": "member2@example.com",
                    "deviceFetchStatus": "DONE",
                },
            },
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "LOADING",
                },
                "member2": {
                    "firstName": "Member2",
                    "lastName": "Two",
                    "appleId": "member2@example.com",
                    "deviceFetchStatus": "DONE",
                },
            },
        ]
        manager._refresh_client_with_reauth(locate=True)
        assert mock_refresh.call_count == 3
        mock_refresh.assert_called_with(locate=True)


def test_refresh_client_with_reauth_no_devices_raises(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Test refresh_client_with_reauth raises PyiCloudNoDevicesException when no
    devices.
    """
    manager: FindMyiPhoneServiceManager = pyicloud_service_working.devices

    with (
        patch.object(manager, "_refresh_client"),
        patch.object(manager, "_devices", {}),
        pytest.raises(PyiCloudNoDevicesException),
    ):
        manager._refresh_client_with_reauth(locate=True)


def test_family_poll_delay_is_used() -> None:
    """Test _initialize_devices sleeps using the configured family_poll_delay."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager: FindMyiPhoneServiceManager = _make_manager(family_poll_delay=1.5)
    manager._with_family = True

    with (
        patch("time.sleep", return_value=None) as mock_sleep,
        patch.object(manager, "_refresh_client"),
        patch.object(manager, "_user_info") as mock_user_info,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
    ):
        mock_user_info.__getitem__.return_value = True
        mock_user_info.get.side_effect = [
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "LOADING",
                },
            },
            True,
            {
                "member1": {
                    "firstName": "Member1",
                    "lastName": "One",
                    "appleId": "member1@example.com",
                    "deviceFetchStatus": "DONE",
                },
            },
        ]
        manager._refresh_client_with_reauth(locate=True)
        assert mock_sleep.call_args_list == [call(1.5)]


def test_family_poll_max_retries_is_respected() -> None:
    """Test _initialize_devices stops after the configured family_poll_max_retries."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager: FindMyiPhoneServiceManager = _make_manager(family_poll_max_retries=2)
    manager._with_family = True

    def member_info(loading: tuple[str, ...]) -> dict[str, object]:
        """Build a membersInfo payload with the given members still LOADING."""
        return {
            member: {
                "firstName": member,
                "lastName": "X",
                "appleId": f"{member}@e.com",
                "deviceFetchStatus": "LOADING" if member in loading else "DONE",
            }
            for member in ("m1", "m2", "m3")
        }

    # Each poll makes progress (one more member resolves), so the loop runs
    # until family_poll_max_retries is reached rather than breaking on no-progress.
    mock_user_info_get: list[object] = [
        True,
        member_info(("m1", "m2", "m3")),  # iteration 0
        True,
        member_info(("m2", "m3")),  # iteration 1
        True,  # iteration 2: hasMembers True, but retries == max -> exit
    ]

    with (
        patch("time.sleep", return_value=None),
        patch.object(manager, "_refresh_client") as mock_refresh,
        patch.object(manager, "_user_info") as mock_user_info,
        patch.object(manager, "_devices", {"dummy_id": "dummy_device"}),
    ):
        mock_user_info.__getitem__.return_value = True
        mock_user_info.get.side_effect = mock_user_info_get
        manager._refresh_client_with_reauth(locate=True)
        # 1 initial + _family_poll_max_retries loop iterations
        assert mock_refresh.call_count == 1 + 2


def _make_manager(
    service_root: str = "root",
    token_endpoint: str = "token",
    session: MagicMock | None = None,
    params: dict[str, Any] | None = None,
    **kwargs: Any,
) -> FindMyiPhoneServiceManager:
    """Construct a FindMyiPhoneServiceManager without network calls."""
    return FindMyiPhoneServiceManager(
        service_root=service_root,
        token_endpoint=token_endpoint,
        session=session or MagicMock(),
        params=params or {},
        **kwargs,
    )


def test_an_ordinary_manager_refreshes_on_construction() -> None:
    """The ordinary manager fetches devices as soon as it is built.

    Automatic refreshes are passive by default (``locate=False``), so the
    construction fetch does not ask the devices to report a location.
    """
    with patch.object(
        FindMyiPhoneServiceManager, "_refresh_client_with_reauth"
    ) as refresh:
        _make_manager()
    refresh.assert_called_once_with(locate=False)


def test_a_manager_can_refresh_on_construction_with_locate() -> None:
    """locate=True on construction asks devices for a fresh fix."""
    with patch.object(
        FindMyiPhoneServiceManager, "_refresh_client_with_reauth"
    ) as refresh:
        _make_manager(locate=True)
    refresh.assert_called_once_with(locate=True)


def test_a_probe_manager_refreshes_without_locating_or_monitoring() -> None:
    """A diagnostics manager makes one passive request and leaves no thread.

    This is the shape the read-only probe api uses: ``locate=False`` keeps the
    devices from reporting their location and ``refresh_interval=None`` means
    no background monitor is started.
    """
    with patch.object(
        FindMyiPhoneServiceManager, "_refresh_client_with_reauth"
    ) as refresh:
        manager = _make_manager(locate=False, refresh_interval=None)
    refresh.assert_called_once_with(locate=False)
    assert manager.monitor.interval is None
    assert manager.monitor.stopped()


def test_a_monitor_less_manager_still_serves_its_construction_data() -> None:
    """Without a monitor, reads must not trigger a fresh (locating) refresh."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(locate=False, refresh_interval=None)
    manager._initialized = True
    device = MagicMock()
    manager._devices = {"device-1": device}

    with patch.object(
        FindMyiPhoneServiceManager, "_refresh_client_with_reauth"
    ) as refresh:
        assert list(iter(manager)) == [device]
        assert len(manager) == 1

    refresh.assert_not_called()


def test_a_positive_refresh_interval_starts_the_monitor_thread() -> None:
    """A positive frequency is what schedules background refreshes."""
    with (
        patch.object(FindMyiPhoneServiceManager, "_refresh_client"),
        patch.object(FindMyiPhoneServiceManager, "_initialize_devices"),
        patch.object(MonitoringThread, "start") as start,
    ):
        manager = _make_manager(refresh_interval=30)
    start.assert_called_once_with()
    assert isinstance(manager.monitor._thread, MonitoringThread)
    manager.monitor.stop()


def test_none_refresh_interval_disables_the_monitor_thread() -> None:
    """None means no monitor rather than refreshing as fast as possible."""
    with (
        patch.object(FindMyiPhoneServiceManager, "_refresh_client"),
        patch.object(FindMyiPhoneServiceManager, "_initialize_devices"),
    ):
        manager = _make_manager(refresh_interval=None)
    assert manager.monitor.interval is None
    assert manager.monitor._thread is None


def test_a_service_without_a_monitor_builds_a_passive_manager(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """A service built for probing must not locate nor leave a monitor behind."""
    pyicloud_service_working._locate = False
    pyicloud_service_working._refresh_interval = None
    manager = pyicloud_service_working.devices

    assert manager._locate is False
    assert manager.monitor.interval is None
    assert manager.monitor.stopped()


def test_locate_defaults_to_passive_automatic_refreshes() -> None:
    """The library's automatic refreshes stay passive unless opted in."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager()
    assert manager._locate is False


def test_locate_true_builds_locating_automatic_refreshes() -> None:
    """locate=True makes the construction fetch and monitor locate devices."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(locate=True)
    assert manager._locate is True


def test_start_monitor_wires_locate_kwarg() -> None:
    """The monitor thread forwards locate to the callback."""
    for locate in (True, False):
        with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
            manager = _make_manager(locate=locate)

        with patch.object(MonitoringThread, "start") as mock_start:
            manager.monitor.start()

        mock_start.assert_called_once_with()
        monitor = manager.monitor._thread
        assert isinstance(monitor, MonitoringThread)
        assert monitor._locate is locate
        # The monitor refreshes through the lock-protected entry point.
        # pylint: disable=comparison-with-callable
        assert monitor._callback == manager._refresh_client
        # pylint: enable=comparison-with-callable


def test_start_monitor_does_not_replace_a_running_monitor() -> None:
    """A second start is a no-op while the monitor is running."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager()

    with patch("pyicloud.services.find_my.monitoring.MonitoringThread") as mock_thread:
        mock_thread.return_value.stopped.return_value = False
        manager.monitor.start()
        manager.monitor.start()

    assert mock_thread.call_count == 1
    mock_thread.return_value.start.assert_called_once_with()


def test_family_poll_parameters_reject_invalid_values() -> None:
    """Test family_poll parameters reject negative, non-numeric, and bool values."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        with pytest.raises(ValueError):
            _make_manager(family_poll_delay=-1)
        with pytest.raises(ValueError):
            _make_manager(family_poll_delay=True)
        with pytest.raises(ValueError):
            _make_manager(family_poll_delay="0.5")
        with pytest.raises(ValueError):
            _make_manager(family_poll_max_retries=-1)
        with pytest.raises(ValueError):
            _make_manager(family_poll_max_retries=True)
        with pytest.raises(ValueError):
            _make_manager(family_poll_max_retries=2.5)


def test_refresh_interval_rejects_invalid_values() -> None:
    """Test refresh_interval rejects zero, negative, bool, and non-finite values."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        with pytest.raises(ValueError):
            _make_manager(refresh_interval=0)
        with pytest.raises(ValueError):
            _make_manager(refresh_interval=-60)
        with pytest.raises(ValueError):
            _make_manager(refresh_interval=True)
        with pytest.raises(ValueError):
            _make_manager(refresh_interval="60")
        with pytest.raises(ValueError):
            _make_manager(refresh_interval=float("nan"))
        with pytest.raises(ValueError):
            _make_manager(refresh_interval=float("inf"))
        # Finite but so large the monitor deadline computation would overflow.
        with pytest.raises(ValueError):
            _make_manager(refresh_interval=1.0e13)
        # None disables the monitor instead of meaning "use the default".
        manager = _make_manager(refresh_interval=None)
        assert manager.monitor.interval is None
        manager = _make_manager()
        assert manager.monitor.interval == 5.0 * 60.0
        manager = _make_manager(refresh_interval=30)
        assert manager.monitor.interval == 30.0


def test_refresh_interval_rejects_sub_second_positive_values() -> None:
    """Test refresh_interval rejects positive values below the 1s minimum."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        with pytest.raises(ValueError, match="at least 1s"):
            _make_manager(refresh_interval=0.5)
        manager = _make_manager(refresh_interval=1.0)
        assert manager.monitor.interval == 1.0


def test_refresh_client_serializes_refreshes_with_lock() -> None:
    """Test _refresh_client holds the refresh lock around its state updates."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager()

    locked_during_refresh: list[bool] = []

    def record_lock_state(locate: bool) -> None:
        locked_during_refresh.append(manager._refresh_lock.locked())
        assert locate is False

    with patch.object(manager, "_refresh_client_once", side_effect=record_lock_state):
        manager._refresh_client(False)

    # The request-and-update cycle runs under the lock, then releases it.
    assert locked_during_refresh == [True]
    assert manager._refresh_lock.locked() is False


def _monitoring_thread(
    interval: float, callback: MagicMock, waits: list[bool], locate: bool = False
) -> MonitoringThread:
    """Build a monitor whose stop event yields ``waits`` without real waiting."""
    monitor = MonitoringThread(interval=interval, callback=callback, locate=locate)
    stop_event = MagicMock()
    stop_event.wait.side_effect = waits
    monitor._stop_event = stop_event
    return monitor


def test_monitor_thread_calls_func_at_interval() -> None:
    """MonitoringThread calls the callback once the interval has passed."""

    mock_func = MagicMock()
    monitor = _monitoring_thread(0.2, mock_func, [False, False, True], locate=True)

    with patch("pyicloud.services.find_my.monitoring.datetime") as mock_datetime:
        base_time = datetime(2023, 1, 1, 12, 0, 0)
        mock_datetime.now.side_effect = [
            base_time,  # Initial next_event calculation
            base_time + timedelta(seconds=0.1),  # First loop check (not ready)
            base_time + timedelta(seconds=0.3),  # Second loop check (ready)
            base_time + timedelta(seconds=0.3),  # New next_event calculation
        ]
        mock_datetime.side_effect = datetime

        monitor.run()

    mock_func.assert_called_once_with(True)


def test_monitor_thread_passes_locate_parameter() -> None:
    """MonitoringThread passes its locate setting to the callback."""

    mock_func = MagicMock()
    monitor = _monitoring_thread(0.5, mock_func, [False, True], locate=False)

    with patch("pyicloud.services.find_my.monitoring.datetime") as mock_datetime:
        base_time = datetime(2023, 1, 1, 12, 0, 0)
        mock_datetime.now.side_effect = [
            base_time,  # Initial next_event
            base_time + timedelta(seconds=1.0),  # Loop check (ready)
            base_time + timedelta(seconds=1.0),  # New next_event
        ]
        mock_datetime.side_effect = datetime

        monitor.run()

    mock_func.assert_called_once_with(False)


def test_monitor_thread_handles_exception() -> None:
    """MonitoringThread keeps running when the callback raises."""

    mock_func = MagicMock()
    mock_func.side_effect = Exception("Test Exception")
    monitor = _monitoring_thread(0.5, mock_func, [False, True], locate=False)

    with patch("pyicloud.services.find_my.monitoring.datetime") as mock_datetime:
        base_time = datetime(2023, 1, 1, 12, 0, 0)
        mock_datetime.now.side_effect = [
            base_time,  # Initial next_event
            base_time + timedelta(seconds=1.0),  # Loop check (ready)
            base_time + timedelta(seconds=1.0),  # New next_event
        ]
        mock_datetime.side_effect = datetime

        monitor.run()

    mock_func.assert_called_once_with(False)


def test_monitor_thread_multiple_intervals() -> None:
    """MonitoringThread calls the callback once per elapsed interval."""

    mock_func = MagicMock()
    monitor = _monitoring_thread(
        0.1, mock_func, [False, False, False, True], locate=True
    )

    with patch("pyicloud.services.find_my.monitoring.datetime") as mock_datetime:
        base_time = datetime(2023, 1, 1, 12, 0, 0)
        mock_datetime.now.side_effect = [
            base_time,  # Initial next_event
            base_time + timedelta(seconds=0.15),  # First ready
            base_time + timedelta(seconds=0.15),  # New next_event after first call
            base_time + timedelta(seconds=0.25),  # Next not ready (before interval)
            base_time + timedelta(seconds=0.26),  # Second ready
            base_time + timedelta(seconds=0.30),  # New next_event after second call
        ]
        mock_datetime.side_effect = datetime

        monitor.run()

    assert mock_func.call_count == 2
    mock_func.assert_has_calls([call(True), call(True)])


def test_stop_monitoring_without_manager_does_not_build_one(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """Cleanup must not build the manager, or make requests, just to stop it."""
    service = pyicloud_service_working
    assert service._devices is None

    with patch("pyicloud.base.FindMyiPhoneServiceManager") as manager_cls:
        service.stop_monitoring()

    manager_cls.assert_not_called()
    assert service._devices is None


def test_stop_monitoring_stops_an_existing_manager(
    pyicloud_service_working: PyiCloudService,
) -> None:
    """The service stops the monitor the manager already holds."""
    service = pyicloud_service_working
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = service.devices
    thread = MagicMock()
    manager.monitor._thread = thread

    service.stop_monitoring()

    thread.stop.assert_called_once_with()
    assert manager.monitor._thread is None


def test_stop_monitor_is_idempotent_and_a_refresh_keeps_it_stopped() -> None:
    """Repeated stops are harmless; data calls cannot revive an explicit stop."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    old_monitor = MagicMock()
    manager.monitor._thread = old_monitor

    manager.monitor.stop()
    manager.monitor.stop()

    old_monitor.stop.assert_called_once_with()
    assert manager.monitor._thread is None
    with (
        patch.object(manager, "_refresh_client"),
        patch.object(manager, "_initialize_devices"),
        patch.object(MonitoringThread, "start") as mock_start,
    ):
        manager.refresh()

    mock_start.assert_not_called()
    assert manager.monitor._thread is None


def test_a_failed_refresh_keeps_reads_retrying() -> None:
    """A failed refresh resumes monitoring but leaves reads retrying."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    manager.monitor.start()
    assert manager.is_alive

    with (
        patch.object(manager, "_refresh_client", side_effect=RuntimeError("boom")),
        patch.object(manager, "_initialize_devices"),
        pytest.raises(RuntimeError),
    ):
        manager.refresh()

    assert manager.monitor.is_running()
    assert not manager.is_alive

    # An empty monitor response does not restore device state.
    with patch.object(manager, "_refresh_client_once", return_value=False):
        manager._refresh_client(locate=False)
    assert not manager.is_alive

    # The monitor's own successful refresh clears the failure state.
    with patch.object(manager, "_refresh_client_once", return_value=True):
        manager._refresh_client(locate=False)

    assert manager.is_alive
    manager.monitor.stop()


def test_explicit_start_clears_a_stop() -> None:
    """Starting the monitor after a stop restarts it."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    manager.monitor.stop()

    with patch.object(MonitoringThread, "start") as mock_start:
        manager.monitor.start()

    mock_start.assert_called_once_with()
    assert manager.monitor._thread is not None
    manager.monitor.stop()


def test_refresh_pause_and_resume_restart_the_monitor() -> None:
    """An internal pause/resume cycle restarts the monitor it paused."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)

    with patch.object(MonitoringThread, "start") as mock_start:
        manager.monitor.pause()
        manager.monitor.resume()

    mock_start.assert_called_once_with()
    manager.monitor.stop()


def test_stop_during_a_refresh_pause_is_preserved() -> None:
    """A caller stop between pause and resume is not undone by the resume."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    manager.monitor.pause()
    manager.monitor.stop()

    with patch.object(MonitoringThread, "start") as mock_start:
        manager.monitor.resume()

    mock_start.assert_not_called()
    assert manager.monitor._thread is None


def test_stop_from_the_stopping_thread_returns_without_joining() -> None:
    """The thread already being joined cannot join itself."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    stopping = {threading.current_thread()}
    manager.monitor._stopping = stopping  # type: ignore[assignment]

    manager.monitor.stop()

    assert manager.monitor._stopping == stopping


def test_stop_joins_every_stopping_thread() -> None:
    """A stop joins all threads already being stopped, not just the newest."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    first, second = MagicMock(), MagicMock()
    manager.monitor._stopping = {first, second}

    manager.monitor.stop()

    first.stop.assert_called_once_with()
    second.stop.assert_called_once_with()
    assert not manager.monitor._stopping


def test_monitor_callback_requests_stop_without_joining() -> None:
    """A callback stop asks other monitors to finish instead of joining them."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    callback_thread = MonitoringThread(interval=30, callback=lambda locate: None)
    other = MagicMock(spec=MonitoringThread)
    manager.monitor._stopping = {other, callback_thread}

    with patch.object(threading, "current_thread", return_value=callback_thread):
        manager.monitor.stop()

    other.request_stop.assert_called_once_with()
    other.stop.assert_not_called()
    assert callback_thread._stop_event.is_set()


def test_external_stop_joins_monitors_detached_during_the_join() -> None:
    """A monitor detached while joining is joined before stop returns."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    first, second = MagicMock(), MagicMock()
    manager.monitor._stopping = {first}

    def detach_second() -> None:
        manager.monitor._stopping.add(second)

    first.stop.side_effect = detach_second

    manager.monitor.stop()

    first.stop.assert_called_once_with()
    second.stop.assert_called_once_with()
    assert not manager.monitor._stopping


def test_external_stop_waits_for_a_pending_join() -> None:
    """A second external stop does not return while the first join is pending."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    joining = threading.Event()
    release = threading.Event()
    second_returned = threading.Event()
    slow = MagicMock()

    def blocking_stop() -> None:
        joining.set()
        release.wait(1)

    slow.stop.side_effect = blocking_stop
    manager.monitor._thread = slow

    first = _RealThread(manager.monitor.stop)
    first.start()
    try:
        assert joining.wait(0.5)

        def second_stop() -> None:
            manager.monitor.stop()
            second_returned.set()

        second = _RealThread(second_stop)
        second.start()
        assert not second_returned.wait(0.2)
        release.set()
        first.join(1)
        second.join(1)
        assert second_returned.is_set()
    finally:
        release.set()


def test_stop_callers_join_the_same_thread() -> None:
    """A second stop joins the thread the first stop already detached."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    old_monitor = MagicMock()
    joins: list[int] = []

    def reenter() -> None:
        joins.append(len(joins))
        if len(joins) == 1:
            # A concurrent caller must find and join the same thread.
            manager.monitor.stop()

    old_monitor.stop.side_effect = reenter
    manager.monitor._thread = old_monitor

    manager.monitor.stop()

    assert joins == [0, 1]
    assert not manager.monitor._stopping


def test_stop_joins_a_live_monitor_and_clears_its_liveness() -> None:
    """Stop joins the shared modelled monitor; a second stop has nothing to join."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)
    manager.monitor.start()
    monitor = manager.monitor._thread
    assert monitor is not None
    assert monitor.is_alive()

    manager.monitor.stop()

    assert not monitor.is_alive()
    assert not manager.monitor.is_running()
    with patch.object(monitor, "join") as join:
        manager.monitor.stop()
    join.assert_not_called()


def test_stop_monitor_without_a_thread_then_start_restarts() -> None:
    """Stopping a monitor that never started is a no-op."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=30)

    manager.monitor.stop()

    assert manager.monitor._thread is None
    with patch.object(MonitoringThread, "start") as mock_start:
        manager.monitor.start()
    mock_start.assert_called_once_with()


def test_monitor_callback_stops_its_own_thread() -> None:
    """An explicit stop from the callback ends the actual monitoring loop."""
    callback_returned = threading.Event()
    calls: list[bool] = []

    def callback(locate: bool) -> None:
        calls.append(locate)
        manager.stop()
        callback_returned.set()

    manager = MonitoringThreadManager(interval=30, callback=callback)
    monitor = _RealMonitoringThread(interval=0.01, callback=callback)
    manager._thread = monitor
    monitor.start()
    try:
        assert callback_returned.wait(0.5)
        monitor.join(0.5)
        assert not monitor.is_alive()
        assert calls == [False]
        assert monitor in manager._stopping
        assert manager.stopped()
        assert monitor not in manager._stopping
        manager.resume()
        assert manager._thread is None
        manager.start()
        assert manager.is_running()
        assert manager._thread is not monitor
        assert monitor not in manager._stopping
    finally:
        monitor.request_stop()
        monitor.join(0.5)
        manager.stop()


def test_monitor_callback_pause_and_resume_preserve_its_thread() -> None:
    """Internal refresh from a running callback is not an explicit stop."""
    manager = MonitoringThreadManager(interval=30, callback=lambda locate: None)
    manager.start()
    monitor = manager._thread
    assert monitor is not None
    try:
        with patch.object(threading, "current_thread", return_value=monitor):
            manager.pause()
            manager.resume()
        assert manager._thread is monitor
        assert not monitor._stop_event.is_set()
        assert manager.is_running()
    finally:
        manager.stop()


def test_restart_tracks_a_self_stopping_monitor_until_it_exits() -> None:
    """An explicit start may replace a stopping thread without losing its join."""
    manager = MonitoringThreadManager(interval=30, callback=lambda locate: None)
    manager.start()
    monitor = manager._thread
    assert monitor is not None
    try:
        with patch.object(threading, "current_thread", return_value=monitor):
            manager.stop()
        assert monitor._stop_event.is_set()
        assert monitor.is_alive()
        assert manager._thread is None
        assert monitor in manager._stopping
        manager.start()
        assert manager._thread is not monitor
        assert monitor in manager._stopping
        manager.stop()
        assert not monitor.is_alive()
        assert not manager._stopping
    finally:
        manager.stop()


def test_external_stop_joins_a_self_stopping_callback() -> None:
    """An external stop must wait while a self-stopping callback still runs."""
    callback_stopped = threading.Event()
    release = threading.Event()
    joining = threading.Event()
    returned = threading.Event()

    def callback(_locate: bool) -> None:
        manager.stop()
        callback_stopped.set()
        release.wait(1)

    def external_stop() -> None:
        manager.stop()
        returned.set()

    manager = MonitoringThreadManager(interval=30, callback=callback)
    monitor = _RealMonitoringThread(interval=0.01, callback=callback)
    manager._thread = monitor
    join = monitor.join

    def observe_join(timeout: float | None = None) -> None:
        joining.set()
        join(timeout)

    stopper = _RealThread(external_stop)
    monitor.start()
    try:
        assert callback_stopped.wait(0.5)
        with patch.object(monitor, "join", side_effect=observe_join):
            stopper.start()
            assert joining.wait(0.5)
            assert not returned.is_set()
            release.set()
            stopper.join(0.5)
        assert returned.is_set()
        assert not monitor.is_alive()
        assert not manager._stopping
    finally:
        release.set()
        monitor.request_stop()
        monitor.join(0.5)
        if stopper.ident is not None:
            stopper.join(0.5)
        manager.stop()


def test_refresh_without_interval_does_not_create_a_thread() -> None:
    """A manager configured without a monitor cannot be restarted into one."""
    with patch.object(FindMyiPhoneServiceManager, "_refresh_client_with_reauth"):
        manager = _make_manager(refresh_interval=None)

    manager.monitor.stop()
    with (
        patch.object(manager, "_refresh_client"),
        patch.object(manager, "_initialize_devices"),
    ):
        manager.refresh()

    assert manager.monitor._thread is None


@pytest.mark.parametrize("operation", ["stop", "stopped", "is_running"])
def test_prune_detached_monitors_preserves_active_callbacks(operation: str) -> None:
    """Prune finished monitors while retaining any callbacks still executing."""
    manager = MonitoringThreadManager(interval=30, callback=lambda locate: None)
    finished = MonitoringThread(interval=30, callback=lambda locate: None)
    active = MagicMock(spec=MonitoringThread)
    active.is_alive.return_value = True
    caller = MonitoringThread(interval=30, callback=lambda locate: None)
    manager._stopping = {finished, active, caller}
    # A synthetic callback must be considered alive until it returns.
    with (
        patch.object(caller, "is_alive", return_value=True),
        patch.object(threading, "current_thread", return_value=caller),
    ):
        getattr(manager, operation)()
        assert manager._stopping == {active, caller}
    active.stop.assert_not_called()
    if operation == "stop":
        active.request_stop.assert_called_once_with()
        assert caller._stop_event.is_set()
