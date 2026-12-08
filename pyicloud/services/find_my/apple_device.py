"""Apple device representation for Find My iPhone service."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from pyicloud.exceptions import PyiCloudServiceUnavailable
from pyicloud.session import PyiCloudSession

if TYPE_CHECKING:
    from pyicloud.services.find_my import FindMyiPhoneServiceManager


class AppleDevice:
    """Apple device."""

    def __init__(
        self,
        content: dict[str, Any],
        params: dict[str, Any],
        manager: FindMyiPhoneServiceManager,
        sound_url: str,
        lost_url: str,
        erase_url: str,
        erase_token_url: str,
        message_url: str,
    ) -> None:
        """Initialize the Apple device."""
        self._content: dict[str, Any] = content
        self._manager: FindMyiPhoneServiceManager = manager
        self._params: dict[str, Any] = params

        self._sound_url: str = sound_url
        self._lost_url: str = lost_url
        self._erase_url: str = erase_url
        self._erase_token_url: str = erase_token_url
        self._message_url: str = message_url

    @property
    def session(self) -> PyiCloudSession:
        """Gets the session."""
        return self._manager.session

    def _post(self, url: str, data: dict[str, Any]) -> None:
        """Post a device action, re-authenticating if Find My rejects it."""
        self._manager.with_reauth(
            lambda: self.session.post(url, params=self._params, json=data)
        )

    def update(self, data: dict[str, Any]) -> None:
        """Updates the device data."""
        self._content = data

    @property
    def location(self) -> dict[str, Any] | None:
        """Returns the device location from the last FMIP refresh.

        The value comes from the last server response. Automatic refreshes
        (the construction fetch and the background monitor) actively locate
        the device only when the manager was built with ``locate=True``;
        ``refresh(locate=True)`` always requests a fresh fix.
        """
        if self.location_available is False:
            return None
        return cast(dict[str, Any], self._content["location"])

    def status(self, additional: list[str] | None = None) -> dict[str, Any]:
        """Returns status information for device.

        This returns only a subset of possible properties.
        """
        fields: list[str] = [
            "batteryLevel",
            "deviceDisplayName",
            "deviceStatus",
            "name",
        ]
        if additional is not None:
            fields += additional

        properties: dict[str, Any] = {}
        for field in fields:
            properties[field] = self._content.get(field)
        return properties

    def play_sound(self, subject: str = "Find My iPhone Alert") -> None:
        """Send a request to the device to play a sound.

        It's possible to pass a custom message by changing the `subject`.
        """
        if self.sound_available is False:
            raise PyiCloudServiceUnavailable("Sound is not available for this device")
        data: dict[str, Any] = {
            "device": self._content["id"],
            "subject": subject,
            "clientContext": {"fmly": True},
        }

        self._post(self._sound_url, data)

    def display_message(
        self,
        subject: str = "Find My iPhone Alert",
        message: str = "This is a note",
        sounds: bool = False,
        vibrate: bool = False,
        strobe: bool = False,
    ) -> None:
        """Send a request to the device to a display a message.

        It's possible to pass a custom message by changing the `subject`.
        """
        if self.messaging_available is False:
            raise PyiCloudServiceUnavailable(
                "Messaging is not available for this device"
            )

        data: dict[str, Any] = {
            "device": self._content["id"],
            "subject": subject,
            "userText": True,
            "text": message,
            "sound": sounds,
            "vibrate": vibrate,
            "strobe": strobe,
        }

        self._post(self._message_url, data)

    def lost_device(
        self,
        number: str,
        text: str = "This device has been lost. Please call me.",
        newpasscode: str = "",
    ) -> None:
        """Send a request to the device to trigger 'lost mode'.

        The device will show the message in `text`, and if a number has
        been passed, then the person holding the device can call
        the number without entering the passcode.
        """
        if self.lost_mode_available is False:
            raise PyiCloudServiceUnavailable(
                "Lost mode is not available for this device"
            )

        data: dict[str, Any] = {
            "text": text,
            "userText": True,
            "ownerNbr": number,
            "lostModeEnabled": True,
            "trackingEnabled": True,
            "device": self._content["id"],
            "passcode": newpasscode,
        }

        self._post(self._lost_url, data)

    def _get_erase_token(self) -> str:
        """Get the erase token for the Find My iPhone service."""
        data: dict[str, Any] = {
            "dsWebAuthToken": self.session.data.get("session_token"),
        }

        data = self.session.post(url=self._erase_token_url, json=data).json()
        if "tokens" not in data or "mmeFMIPWebEraseDeviceToken" not in data["tokens"]:
            raise PyiCloudServiceUnavailable("Find My iPhone erase token not available")
        return cast(str, data["tokens"]["mmeFMIPWebEraseDeviceToken"])

    def erase_device(
        self,
        text: str = "This device has been lost. Please call me.",
        newpasscode: str = "",
    ) -> None:
        """Send a request to the device to start a remote erase."""
        if self.erase_available is False:
            raise PyiCloudServiceUnavailable("Erase is not available for this device")

        # Not retried after a session rejection: a destructive request must not
        # be resent automatically.
        data: dict[str, Any] = {
            "authToken": self._get_erase_token(),
            "text": text,
            "device": self._content["id"],
            "passcode": newpasscode,
        }

        self.session.post(self._erase_url, params=self._params, json=data)

    @property
    def data(self) -> dict[str, Any]:
        """Gets the device data."""
        if not self._manager.is_alive:
            self._manager.refresh()

        return self._content

    def __getitem__(self, key: str) -> Any:
        """Gets an attribute of the device data."""
        if not self._manager.is_alive:
            self._manager.refresh()

        return self._content[key]

    def __getattr__(self, attr: str) -> Any:
        """Gets an attribute of the device data."""
        if not self._manager.is_alive:
            self._manager.refresh()

        if attr in self._content:
            return self._content[attr]
        raise AttributeError(
            f"'{type(self).__name__}' object has no attribute '{attr}'"
        )

    @property
    def name(self) -> str:
        """Gets the device name."""
        return cast(str, self.data.get("name", ""))

    @property
    def model(self) -> str:
        """Gets the device model."""
        return cast(str, self.data.get("deviceModel", ""))

    @property
    def model_name(self) -> str:
        """Gets the device model name."""
        return cast(str, self.data.get("deviceDisplayName", ""))

    @property
    def device_type(self) -> str:
        """Gets the device type."""
        return cast(str, self.data.get("deviceClass", ""))

    @property
    def lost_mode_available(self) -> bool:
        """Indicates if lost mode is available for the device."""
        return cast(bool, self.data.get("lostModeCapable", False))

    @property
    def messaging_available(self) -> bool:
        """Indicates if messaging is available for the device."""
        return cast(bool, self.data.get("features", {}).get("MSG", False))

    @property
    def sound_available(self) -> bool:
        """Indicates if sound is available for the device."""
        return cast(bool, self.data.get("features", {}).get("SND", False))

    @property
    def erase_available(self) -> bool:
        """Indicates if erase is available for the device."""
        return cast(bool, self.data.get("features", {}).get("WIP", False))

    @property
    def location_available(self) -> bool:
        """Indicates if location is available for the device."""
        return (
            self.data.get("features", {}).get("LOC", False)
            and "location" in self._content
            and self._content["location"] is not None
        )

    def __str__(self) -> str:
        """String representation of the device."""
        return f"{self.model_name}: {self.name}"

    def __repr__(self) -> str:
        """Representation of the device."""
        return f"<AppleDevice({self})>"
