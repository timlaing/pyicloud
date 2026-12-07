"""Find my iPhone service."""

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
import logging
import math
import threading
import time
from types import MappingProxyType
from typing import Any, TypeVar, cast

from requests import Response

from pyicloud.exceptions import (
    PyiCloudAuthRequiredException,
    PyiCloudNoDevicesException,
    PyiCloudServiceUnavailable,
)
from pyicloud.services.base import BaseService
from pyicloud.session import PyiCloudSession

_FMIP_CLIENT_CONTEXT_TIMEZONE: str = "US/Pacific"
_LOGGER: logging.Logger = logging.getLogger(__name__)
_T = TypeVar("_T")
MIN_REFRESH_INTERVAL_SECONDS: float = 1.0
#: Seconds between background Find My refreshes when the caller does not pick
#: one. Passing ``refresh_interval=None`` disables the monitor thread instead.
DEFAULT_REFRESH_INTERVAL: float = 5.0 * 60.0


def _monitor_thread(
    interval: float,
    func: Callable[[bool], None],
    stop_event: threading.Event,
    locate: bool = False,
) -> None:
    """Thread function to monitor the FindMyiPhoneServiceManager."""
    next_event: datetime = datetime.now() + timedelta(seconds=interval)
    while not stop_event.wait(timeout=interval):
        if next_event < datetime.now():
            try:
                func(locate)
            except Exception as exc:
                _LOGGER.debug("FindMyiPhone monitor thread error: %s", exc)
            next_event = datetime.now() + timedelta(seconds=interval)


class FindMyiPhoneServiceManager(BaseService):
    """The 'Find my iPhone' iCloud service

    This connects to iCloud and return phone data including the near-realtime
    latitude and longitude.
    """

    def __init__(
        self,
        service_root: str,
        token_endpoint: str,
        session: PyiCloudSession,
        params: dict[str, Any],
        with_family: bool = False,
        refresh_interval: float | None = DEFAULT_REFRESH_INTERVAL,
        family_poll_delay: float = 0.5,
        family_poll_max_retries: int = 5,
        locate: bool = False,
    ) -> None:
        """Initialize the FindMyiPhoneServiceManager.

        ``refresh_interval=None`` disables the background monitor thread; a
        positive value (at least ``MIN_REFRESH_INTERVAL_SECONDS``) refreshes
        every that many seconds. ``locate`` controls whether the automatic
        refreshes (the construction fetch and every monitor refresh) ask the
        devices to report their location. Callers that want a fresh fix on
        demand should leave it off and call ``refresh(locate=True)``.
        """
        super().__init__(service_root, session, params)
        self._with_family: bool = with_family
        self._locate: bool = locate
        self._family_poll_delay = self._validate_poll_delay(family_poll_delay)
        self._family_poll_max_retries = self._validate_poll_retries(
            family_poll_max_retries
        )
        self._refresh_interval = self._validate_refresh_interval(refresh_interval)

        fmip_endpoint: str = f"{service_root}/fmipservice/client/web"
        self._fmip_init_url: str = f"{fmip_endpoint}/initClient"
        self._fmip_refresh_url: str = f"{fmip_endpoint}/refreshClient"
        self._fmip_sound_url: str = f"{fmip_endpoint}/playSound"
        self._fmip_message_url: str = f"{fmip_endpoint}/sendMessage"
        self._fmip_lost_url: str = f"{fmip_endpoint}/lostDevice"
        self._fmip_erase_url: str = f"{fmip_endpoint}/remoteWipeWithUserAuth"
        self._erase_token_url: str = f"{token_endpoint}/fmipWebAuthenticate"

        self._devices: dict[str, AppleDevice] = {}
        self._devices_names: list[str] = []
        self._server_ctx: dict[str, Any] | None = None
        self._user_info: dict[str, Any] | None = None
        self._monitor: threading.Thread | None = None
        self._initialized = False
        self.stop_event: threading.Event = threading.Event()
        # A permanent stop that refreshes must not undo (unlike stop_event,
        # which _refresh_client_with_reauth clears when it restarts the thread).
        self._monitor_stopped: bool = False
        self._monitor_lock: threading.Lock = threading.Lock()
        # Serializes refreshes: the locating monitor and explicit refreshes
        # can overlap in flight, and an older response must not overwrite
        # newer server context or device state.
        self._refresh_lock: threading.Lock = threading.Lock()

        self._refresh_client_with_reauth(locate=locate)
        self._initialized = True

    def _refresh_client_with_reauth(self, locate: bool) -> None:
        """
        Refreshes the FindMyiPhoneService endpoint with re-authentication.
        This ensures that the location data is up-to-date.
        """
        # Refresh the client (own devices first)
        self.stop_event.set()
        self._with_reauth(lambda: self._refresh_client(locate=locate))

        # Initialize devices (including family devices if enabled)
        self._initialize_devices(locate=locate)
        if self._refresh_interval is not None:
            self._start_monitor_thread()

    def _with_reauth(self, request: Callable[[], _T]) -> _T:
        """Run a Find My request with bounded recovery from session rejection.

        On ``PyiCloudAuthRequiredException`` the saved session is reused (or a
        full login made if it is unusable) and the request retried. If Find My
        still rejects it, one forced login is made and the request retried a
        final time; any further rejection, and every other error, propagates.

        Must not be called with ``_refresh_lock`` held: the lock is not
        re-entrant, and the server context is cleared under it.
        """
        try:
            return request()
        except PyiCloudAuthRequiredException:
            _LOGGER.debug("Re-authenticating session")
            with self._refresh_lock:
                self._server_ctx = None
            # Reuse a valid saved session; authenticate falls back to a full
            # login itself when the cached token is missing or invalid.
            self.session.service.authenticate()
        try:
            return request()
        except PyiCloudAuthRequiredException:
            # A token can validate but still be rejected by Find My.
            # Allow one forced login, then propagate any further rejection.
            _LOGGER.debug("Find My rejected session; forcing full login")
            with self._refresh_lock:
                self._server_ctx = None
            self.session.service.authenticate(force_refresh=True)
        return request()

    @staticmethod
    def _validate_poll_delay(delay: float) -> float:
        """Validate family poll delay."""
        if isinstance(delay, bool) or not isinstance(delay, (int, float)):
            raise ValueError("family_poll_delay must be a non-negative number")
        if delay < 0:
            raise ValueError("family_poll_delay must be a non-negative number")
        return float(delay)

    @staticmethod
    def _validate_poll_retries(retries: int) -> int:
        """Validate family poll max retries."""
        if isinstance(retries, bool) or not isinstance(retries, int):
            raise ValueError("family_poll_max_retries must be a non-negative integer")
        if retries < 0:
            raise ValueError("family_poll_max_retries must be a non-negative integer")
        return retries

    @staticmethod
    def _validate_refresh_interval(refresh_interval: float | None) -> float | None:
        """Validate refresh interval; ``None`` disables the monitor thread."""
        if refresh_interval is None:
            return None
        if isinstance(refresh_interval, bool) or not isinstance(
            refresh_interval, (int, float)
        ):
            raise ValueError(
                "refresh_interval must be a positive number, or None to disable "
                "the monitor"
            )
        if not math.isfinite(refresh_interval):
            raise ValueError("refresh_interval must be a finite positive number")
        if refresh_interval < MIN_REFRESH_INTERVAL_SECONDS:
            raise ValueError(
                f"refresh_interval must be at least {MIN_REFRESH_INTERVAL_SECONDS:g}s "
                "or None to disable the monitor"
            )
        try:
            datetime.now() + timedelta(seconds=refresh_interval)
        except OverflowError as exc:
            raise ValueError(
                "refresh_interval is too large for a valid monitor deadline"
            ) from exc
        return float(refresh_interval)

    def _initialize_devices(self, locate: bool) -> None:
        """Initializes the devices for the FindMyiPhoneServiceManager."""

        # If family sharing is enabled, we may need to poll until all devices are ready.
        # This is indicated by the deviceFetchStatus being "LOADING".
        # Some members (e.g. Macs with location sharing disabled) remain permanently
        # LOADING and will never resolve. Track which members are LOADING between
        # retries and stop as soon as there is no progress, rather than always
        # exhausting family_poll_max_retries for stuck members.
        retries: int = 0
        prev_loading_keys: set[str] = set()
        while (
            self._with_family
            and self._user_info
            and self._user_info.get("hasMembers", False)
            and retries < self._family_poll_max_retries
        ):
            loading_keys = {
                k
                for k, v in self._user_info.get("membersInfo", {}).items()
                if v.get("deviceFetchStatus") == "LOADING"
            }
            if not loading_keys:
                break  # all family members ready
            if loading_keys == prev_loading_keys:
                _LOGGER.debug(
                    "No progress on LOADING family members after retry %d, stopping",
                    retries,
                )
                break  # no change since last retry — give up on permanently
                # stuck members
            prev_loading_keys = loading_keys
            time.sleep(self._family_poll_delay)
            self._refresh_client(locate=locate)
            retries += 1

        if not self._devices:
            raise PyiCloudNoDevicesException()

        _LOGGER.info("Number of devices found: %d", len(self._devices))

    def _start_monitor_thread(self) -> None:
        """Starts the monitor thread for the FindMyiPhoneServiceManager."""
        interval = self._refresh_interval
        if interval is None:
            return
        with self._monitor_lock:
            if self._monitor_stopped:
                return
            monitor = self._monitor
        # The caller has already set stop_event; wait for any monitor still
        # finishing an in-flight refresh so the is_alive check below does not
        # skip starting its replacement. Joins happen outside the lock so a
        # callback cannot deadlock when it stops the monitor itself.
        if (
            monitor is not None
            and monitor is not threading.current_thread()
            and monitor.is_alive()
        ):
            monitor.join()
        with self._monitor_lock:
            if self._monitor_stopped:
                return
            if not self.is_alive:
                self._monitor = threading.Thread(
                    target=_monitor_thread,
                    kwargs={
                        "func": self._refresh_client,
                        "interval": interval,
                        "stop_event": self.stop_event,
                        "locate": self._locate,
                    },
                    daemon=True,
                )
                self.stop_event.clear()
                self._monitor.start()

    def stop_monitor(self) -> None:
        """Permanently stop the background monitor.

        Unlike clearing ``stop_event``, a refresh does not bring the thread
        back: it stays stopped until :meth:`start_monitor` is called. Safe to
        call repeatedly and from a thread other than the monitor itself.
        """
        with self._monitor_lock:
            already_stopped = self._monitor_stopped
            self._monitor_stopped = True
            self.stop_event.set()
            monitor = self._monitor
        if (
            not already_stopped
            and monitor is not None
            and monitor is not threading.current_thread()
            and monitor.is_alive()
        ):
            monitor.join()

    def start_monitor(self) -> None:
        """Restart the background monitor stopped by :meth:`stop_monitor`."""
        with self._monitor_lock:
            self._monitor_stopped = False
        self._start_monitor_thread()

    def _refresh_client(self, locate: bool) -> None:
        """
        Refreshes the FindMyiPhoneService endpoint, this ensures that the location data
        is up-to-date.
        """
        with self._refresh_lock:
            self._refresh_client_once(locate=locate)

    def _refresh_client_once(self, locate: bool) -> None:
        """Request one FMIP refresh and apply the response state."""
        req_json: dict[str, Any] = {
            "clientContext": {
                "appName": "iCloud Find (Web)",
                "appVersion": "2.0",
                "apiVersion": "3.0",
                "deviceListVersion": 1,
                "fmly": self._with_family,
                "timezone": _FMIP_CLIENT_CONTEXT_TIMEZONE,
                "inactiveTime": 0,
            },
        }

        if self._server_ctx:
            req_json["serverContext"] = self._server_ctx
            if locate:
                req_json["isUpdatingAllLocations"] = True
                req_json["clientContext"].update({
                    "shouldLocate": True,
                    "selectedDevice": "all",
                })

        req: Response = self.session.post(
            url=self._fmip_refresh_url if self._server_ctx else self._fmip_init_url,
            params=self.params,
            json=req_json,
        )
        resp: dict[str, Any] = req.json()

        self._server_ctx = resp.get("serverContext")
        if self._server_ctx and "theftLoss" in self._server_ctx:
            self._server_ctx["theftLoss"] = None

        self._user_info = resp.get("userInfo")

        if "content" not in resp:
            _LOGGER.debug("FMIP returned 0 devices")
            return

        _LOGGER.debug("FMIP returned %d devices", len(resp["content"]))
        for device_info in resp["content"]:
            device_id: str = device_info["id"]
            if device_id not in self._devices:
                self._devices[device_id] = AppleDevice(
                    device_info,
                    self.params,
                    manager=self,
                    sound_url=self._fmip_sound_url,
                    lost_url=self._fmip_lost_url,
                    message_url=self._fmip_message_url,
                    erase_url=self._fmip_erase_url,
                    erase_token_url=self._erase_token_url,
                )
            else:
                self._devices[device_id].update(device_info)

        self._devices_names = list(self._devices.keys())

    def refresh(self, locate: bool = True) -> None:
        """Public method to refresh the FindMyiPhoneService endpoint."""
        self._refresh_client_with_reauth(locate=locate)

    def __getitem__(self, key: str | int) -> "AppleDevice":
        """Gets a device by name or index."""
        if not self.is_alive:
            self._refresh_client_with_reauth(locate=True)

        if isinstance(key, int):
            key = self._devices_names[key]
        return self._devices[key]

    def __str__(self) -> str:
        """String representation of the devices."""
        return f"{self._devices}"

    def __repr__(self) -> str:
        """Representation of the device."""
        return f"{self}"

    def __iter__(self) -> Iterator["AppleDevice"]:
        """Iterates over the devices."""

        if not self.is_alive:
            self._refresh_client_with_reauth(locate=True)
        return iter(self._devices.values())

    def __len__(self) -> int:
        """Returns the number of devices."""
        if not self.is_alive:
            self._refresh_client_with_reauth(locate=True)
        return len(self._devices)

    @property
    def is_alive(self) -> bool:
        """Whether the manager can answer a read without refreshing.

        A manager built with ``refresh_interval=None`` serves the data from
        its construction refresh, so reads must not trigger a fresh refresh
        (and a locate) each time. A manager with a monitor is live while that
        thread runs, so a stopped monitor still refreshes on the next read.
        """
        if self._monitor is None:
            return self._initialized
        return self._monitor.is_alive()

    @property
    def devices(self) -> "MappingProxyType[str, AppleDevice]":
        """Returns the devices."""
        return MappingProxyType(self._devices)

    @property
    def user_info(self) -> MappingProxyType[str, Any] | None:
        """Returns the user info."""
        return MappingProxyType(self._user_info) if self._user_info else None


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
        self._manager._with_reauth(  # pylint: disable=protected-access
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
