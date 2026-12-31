"""Find my iPhone service."""

from collections.abc import Callable, Iterator
import logging
import threading
import time
from types import MappingProxyType
from typing import Any, TypeVar

from requests import Response

from pyicloud.exceptions import (
    PyiCloudAuthRequiredException,
    PyiCloudNoDevicesException,
)
from pyicloud.services.base import BaseService
from pyicloud.services.find_my.apple_device import AppleDevice
from pyicloud.services.find_my.monitoring import (
    DEFAULT_REFRESH_INTERVAL,
    MonitoringThreadManager,
)
from pyicloud.session import PyiCloudSession

_FMIP_CLIENT_CONTEXT_TIMEZONE: str = "US/Pacific"
_LOGGER: logging.Logger = logging.getLogger(__name__)
_T = TypeVar("_T")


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
        self._monitor: MonitoringThreadManager = MonitoringThreadManager(
            interval=refresh_interval,
            callback=self._refresh_client,
            locate=locate,
        )

        self._initialized = False
        # Set when the last refresh raised: monitoring stays active, but reads
        # must not trust the cached devices as live.
        self._refresh_failed = False
        # Serializes refreshes: the locating monitor and explicit refreshes
        # can overlap in flight, and an older response must not overwrite
        # newer server context or device state.
        self._refresh_lock: threading.Lock = threading.Lock()

        try:
            self._refresh_client_with_reauth(locate=locate)
        except BaseException:
            # A failed construction never reaches the caller, so
            # stop_monitoring() cannot stop the monitor the failed refresh
            # resumed. Stop it here so setup retries do not leave threads behind.
            self._monitor.stop()
            raise
        self._initialized = True

    def with_reauth(self, request: Callable[[], _T]) -> _T:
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

    def _refresh_client_with_reauth(self, locate: bool) -> None:
        """
        Refreshes the FindMyiPhoneService endpoint with re-authentication.
        This ensures that the location data is up-to-date.
        """
        # Pause and join any running monitor before refreshing (own devices
        # first). This is not an explicit stop: resume restarts the monitor at
        # the end unless the caller stopped monitoring.
        self._monitor.pause()

        failed = True
        try:
            self.with_reauth(lambda: self._refresh_client(locate=locate))
            # Initialize devices (including family devices if enabled)
            self._initialize_devices(locate=locate)
            failed = False
        finally:
            # A failed refresh must not silently disable monitoring, but it must
            # also not mask the failure from later reads.
            self._refresh_failed = failed
            self._monitor.resume()

    def _refresh_client(self, locate: bool) -> None:
        """
        Refreshes the FindMyiPhoneService endpoint, this ensures that the location data
        is up-to-date.
        """
        with self._refresh_lock:
            restored = self._refresh_client_once(locate=locate)
        # A successful refresh proves the session recovered, whether it ran from
        # the monitor or a data call. An empty response does not restore device
        # state, so it keeps the failure state.
        if restored:
            self._refresh_failed = False

    def _refresh_client_once(self, locate: bool) -> bool:
        """Request one FMIP refresh and apply the response state.

        Returns whether the response carried device content to apply.
        """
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
            return False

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
        return True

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
        (and a locate) each time. With a monitor configured the manager is
        live only while that thread runs, so a stopped or missing monitor
        refreshes on the next read.
        """
        if self._monitor.interval is None:
            return self._initialized
        return self._monitor.is_running() and not self._refresh_failed

    @property
    def devices(self) -> "MappingProxyType[str, AppleDevice]":
        """Returns the devices."""
        return MappingProxyType(self._devices)

    @property
    def user_info(self) -> MappingProxyType[str, Any] | None:
        """Returns the user info."""
        return MappingProxyType(self._user_info) if self._user_info else None

    @property
    def monitor(self) -> MonitoringThreadManager:
        """Returns the monitor thread manager."""
        return self._monitor
