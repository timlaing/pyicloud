"""Shared context and authentication helpers for the Typer CLI."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import logging
import os
from pathlib import Path, PurePosixPath
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import IO, Any, cast

from click import confirm
from requests.exceptions import RequestException
from rich.console import Console
import typer

from pyicloud import PyiCloudService, utils
from pyicloud.base import resolve_cookie_directory
from pyicloud.const import FIND_MY_APP_KEY
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAccountLockedException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudFailedLoginException,
    PyiCloudNoTrustedNumberAvailable,
    PyiCloudServiceUnavailable,
    PyiCloudTrustedDeviceChallengeRequiredException,
    PyiCloudTrustedDevicePromptException,
    PyiCloudTrustedDeviceVerificationException,
    is_server_error,
)
from pyicloud.services.drive import DriveNode, DriveService
from pyicloud.services.find_my import AppleDevice
from pyicloud.ssl_context import configurable_ssl_verification

from .account_index import (
    AccountIndexEntry,
    load_accounts,
    prune_accounts,
    remember_account,
)
from .output import OutputFormat, write_json

COMMAND_OPTIONS_META_KEY = "command_options"

# An outage is not a verdict on anything, so the remedy is to retry rather than
# to re-authenticate. Reused wherever a connection failure can surface.
CONNECTION_FAILURE_MESSAGE = (
    "Could not reach iCloud. Check your network connection and try again."
)


class CLIAbort(RuntimeError):
    """Abort execution with a user-facing message."""


class LogLevel(str, Enum):
    """Supported log levels."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    DEBUG = "debug"

    def logging_level(self) -> int:
        """Return the stdlib logging level."""

        if self is LogLevel.ERROR:
            return logging.ERROR
        if self is LogLevel.INFO:
            return logging.INFO
        if self is LogLevel.DEBUG:
            return logging.DEBUG
        return logging.WARNING


@dataclass(frozen=True)
class CLICommandOptions:
    """Command-local options captured from the leaf command."""

    username: str | None = None
    password: str | None = None
    china_mainland: bool | None = None
    interactive: bool = True
    accept_terms: bool = False
    with_family: bool = False
    refresh_interval: float | None = None
    session_dir: str | None = None
    http_proxy: str | None = None
    https_proxy: str | None = None
    no_verify_ssl: bool = False
    log_level: LogLevel = LogLevel.WARNING
    output_format: OutputFormat = OutputFormat.TEXT


class CLIState:
    """Shared CLI state and authenticated API access."""

    def __init__(
        self,
        *,
        username: str | None,
        password: str | None,
        china_mainland: bool | None,
        interactive: bool,
        accept_terms: bool,
        with_family: bool,
        refresh_interval: float | None,
        session_dir: str | None,
        http_proxy: str | None,
        https_proxy: str | None,
        no_verify_ssl: bool,
        log_level: LogLevel,
        output_format: OutputFormat,
    ) -> None:
        """Capture the CLI options and shared runtime state for one invocation."""
        self.username = (username or "").strip()
        self.password = password
        self.china_mainland = china_mainland
        self.interactive = interactive
        self.accept_terms = accept_terms
        self.with_family = with_family
        self.refresh_interval = refresh_interval
        self.session_dir = session_dir
        self.http_proxy = http_proxy
        self.https_proxy = https_proxy
        self.no_verify_ssl = no_verify_ssl
        self.log_level = log_level
        self.output_format = output_format
        self.console = Console()
        self.err_console = Console(stderr=True)
        self._stack = ExitStack()
        self._api: PyiCloudService | None = None
        self._probe_api: PyiCloudService | None = None
        self._readonly_api: PyiCloudService | None = None
        self._resolved_username: str | None = self.username or None
        self.login_password_source: str | None = None
        self._logging_configured = False

    @classmethod
    def from_options(cls, options: CLICommandOptions) -> CLIState:
        """Build CLI state from one leaf command's options."""

        return cls(
            username=options.username,
            password=options.password,
            china_mainland=options.china_mainland,
            interactive=options.interactive,
            accept_terms=options.accept_terms,
            with_family=options.with_family,
            refresh_interval=options.refresh_interval,
            session_dir=options.session_dir,
            http_proxy=options.http_proxy,
            https_proxy=options.https_proxy,
            no_verify_ssl=options.no_verify_ssl,
            log_level=options.log_level,
            output_format=options.output_format,
        )

    @property
    def has_explicit_username(self) -> bool:
        """Return whether the user explicitly passed --username."""

        return bool(self.username)

    @property
    def json_output(self) -> bool:
        """Return whether the current command expects JSON."""

        return self.output_format is OutputFormat.JSON

    def open(self) -> None:
        """Open CLI-scoped resources."""

        self._stack.enter_context(
            configurable_ssl_verification(
                verify_ssl=not self.no_verify_ssl,
                http_proxy=self.http_proxy or "",
                https_proxy=self.https_proxy or "",
            )
        )

    def close(self) -> None:
        """Close CLI-scoped resources."""

        self._stack.close()

    def write_json(self, payload: Any) -> None:
        """Write a JSON payload to stdout."""

        write_json(self.console, payload)

    def delete_keyring_password(self, username: str) -> bool:
        """Delete a stored keyring password for a username."""

        if utils.password_exists_in_keyring(username):
            utils.delete_password_in_keyring(username)
            self.prune_local_accounts()
            return True
        self.prune_local_accounts()
        return False

    def has_keyring_password(self, username: str | None = None) -> bool:
        """Return whether a keyring password exists for a username."""

        candidate = (username or self._resolved_username or self.username).strip()
        if not candidate:
            return False
        return utils.password_exists_in_keyring(candidate)

    @property
    def session_root(self) -> Path:
        """Return the resolved session root for this CLI invocation."""

        return Path(resolve_cookie_directory(self.session_dir))

    def local_accounts(self) -> list[AccountIndexEntry]:
        """Return discoverable local accounts after opportunistic pruning."""

        return prune_accounts(self.session_root, self.has_keyring_password)

    def prune_local_accounts(self) -> list[AccountIndexEntry]:
        """Prune stale indexed accounts and return the discoverable set."""

        return self.local_accounts()

    def account_entry(self, username: str) -> AccountIndexEntry | None:
        """Return the indexed account entry for a username, if present."""

        return load_accounts(self.session_root).get(username)

    def resolved_china_mainland(self, username: str) -> bool | None:
        """Resolve China mainland mode for an account from command or stored state."""

        if self.china_mainland is not None:
            return self.china_mainland
        entry = self.account_entry(username)
        if entry is None:
            return None
        return entry.get("china_mainland")

    def remember_account(
        self,
        api: PyiCloudService,
        *,
        select: bool = True,
        prune: bool = True,
    ) -> None:
        """Persist an account entry for later local discovery.

        ``prune=False`` keeps neighbor pruning disabled for callers that must not
        read the keyring, because pruning cannot confirm keyring-only accounts.
        """

        remember_account(
            self.session_root,
            username=api.account_name,
            session_path=api.session.session_path,
            cookiejar_path=api.session.cookiejar_path,
            china_mainland=api.is_china_mainland,
            keyring_has=self.has_keyring_password,
            prune=prune,
        )
        if select:
            self._resolved_username = api.account_name

    @property
    def skips_keyring_for_login(self) -> bool:
        """Report whether this login must avoid reading the local keyring."""

        return not self.interactive and self.login_password_source == "explicit"

    def _resolve_username(self) -> str:
        """Resolve the Apple ID to use for the current CLI command."""
        if self._resolved_username:
            return self._resolved_username

        accounts = self.local_accounts()
        if not accounts:
            raise CLIAbort(
                "No local accounts were found; pass --username to bootstrap one."
            )
        if len(accounts) > 1:
            options = "\n".join(f"  - {entry['username']}" for entry in accounts)
            raise CLIAbort(
                "Multiple local accounts were found; pass --username to choose one.\n"
                f"{options}"
            )

        self._resolved_username = accounts[0]["username"]
        return self._resolved_username

    def not_logged_in_message(self) -> str:
        """Return the default message for commands that require an active session."""

        return (
            "You are not logged into any iCloud accounts. To log in, run: "
            "icloud auth login --username <apple-id>"
        )

    def not_logged_in_for_account_message(self, username: str) -> str:
        """Return the message for account-targeted commands without an
        active session.
        """

        return (
            f"You are not logged into iCloud for {username}. Run: "
            f"icloud auth login --username {username}"
        )

    @staticmethod
    def multiple_logged_in_accounts_message(usernames: list[str]) -> str:
        """Return the message for ambiguous active-session account selection."""

        options = "\n".join(f"  - {username}" for username in usernames)
        return (
            "Multiple logged-in iCloud accounts were found; pass "
            "--username to choose one.\n"
            f"{options}"
        )

    def _password_for_login(self, username: str) -> tuple[str | None, str | None]:
        """Return the password and its source for an interactive login flow."""
        if self.password:
            return self.password, "explicit"

        keyring_password = utils.get_password_from_keyring(username)
        if keyring_password:
            return keyring_password, "keyring"

        if not self.interactive:
            return None, None

        return utils.get_password(username, interactive=True), "prompt"

    def _configure_logging(self) -> None:
        """Apply the requested log level once for the current CLI process."""
        if self._logging_configured:
            return
        logging.basicConfig(level=self.log_level.logging_level())
        self._logging_configured = True

    def _stored_password_for_session(self, username: str) -> str | None:
        """Return a non-interactive password for service-level reauthentication."""

        if self.password:
            return self.password
        return utils.get_password_from_keyring(username)

    def _prompt_index(self, prompt: str, count: int) -> int:
        """Prompt for a zero-based selection index when multiple choices exist."""
        if count <= 1 or not self.interactive:
            return 0
        raw = typer.prompt(prompt, default="0")
        try:
            idx = int(raw)
        except ValueError as exc:
            raise CLIAbort("Invalid device selection.") from exc
        if idx < 0 or idx >= count:
            raise CLIAbort("Invalid device selection.")
        return idx

    def _announce_2fa_delivery(self, api: PyiCloudService) -> None:
        """Report where the just-requested 2FA code was delivered."""

        notice = getattr(api, "two_factor_delivery_notice", None)
        if notice:
            self.console.print(notice)

        delivery_method = getattr(api, "two_factor_delivery_method", "unknown")
        if delivery_method == "trusted_device":
            self.console.print("Requested a 2FA prompt on your trusted Apple devices.")
        elif delivery_method == "sms":
            self.console.print("Requested a 2FA code by SMS.")

    def _request_replacement_2fa_code(self, api: PyiCloudService) -> None:
        """Request a fresh 2FA code following a spent challenge."""

        try:
            has_code = api.request_2fa_code()
            if not has_code:
                if api.two_factor_delivery_method == "security_key":
                    raise CLIAbort(
                        "This 2FA challenge requires a security key. "
                        "Connect one and retry."
                    )
                raise CLIAbort(
                    "Failed to request a replacement 2FA code; no code is available."
                )
        except PyiCloudAccountLockedException as exc:
            raise CLIAbort(f"{exc}. Unlock it before trying again.") from exc
        except PyiCloudConnectionException as exc:
            raise CLIAbort(
                f"Could not reach iCloud to request a new 2FA code: {exc}. "
                "Check your connection and try again."
            ) from exc
        except PyiCloud2FARequiredException as exc:
            raise CLIAbort(
                f"Two-factor authentication session expired: {exc}. "
                "Run `icloud auth login` again."
            ) from exc
        except PyiCloudTrustedDevicePromptException as exc:
            raise CLIAbort("Failed to request the 2FA trusted-device prompt.") from exc
        except PyiCloudAPIResponseException as exc:
            # API errors can carry an auth response body; expose only the
            # status code and keep the original error for diagnostics.
            detail = f" ({exc.code})" if exc.code else ""
            raise CLIAbort(
                f"Failed to request a replacement 2FA code{detail}."
            ) from exc
        except OSError as exc:
            raise CLIAbort(
                f"Failed to access the session directory ({exc}). "
                "Check permissions and try again."
            ) from exc

        self.console.print(
            "The previous 2FA challenge is no longer valid; "
            "a new code has been requested."
        )
        self._announce_2fa_delivery(api)

    def _handle_2fa(self, api: PyiCloudService) -> None:  # noqa: S3776
        """Complete Apple's HSA2 flow using a security key or code-based challenge."""
        fido2_devices = list(getattr(api, "fido2_devices", []) or [])
        if fido2_devices:
            self.console.print("Security key verification required.")
            for index, _device in enumerate(fido2_devices):
                self.console.print(f"  {index}: Security key {index}")
            selected_index = self._prompt_index(
                "Select security key index", len(fido2_devices)
            )
            self.console.print("Touch the selected security key to continue.")
            try:
                api.confirm_security_key(fido2_devices[selected_index])
            except PyiCloudAccountLockedException:
                raise
            except PyiCloudConnectionException as exc:
                raise CLIAbort(CONNECTION_FAILURE_MESSAGE) from exc
            except Exception as exc:
                raise CLIAbort("Security key verification failed.") from exc
        else:
            if not self.interactive:
                raise CLIAbort(
                    "Two-factor authentication is required, but interactive "
                    "prompts are disabled."
                )
            try:
                if not api.request_2fa_code():
                    raise CLIAbort(
                        "This 2FA challenge requires a security key. Connect "
                        "one and retry."
                    )

                self._announce_2fa_delivery(api)
            except PyiCloudNoTrustedNumberAvailable as exc:
                raise CLIAbort(
                    "Two-factor authentication requires a trusted phone number, "
                    "but none was returned."
                ) from exc
            except PyiCloudTrustedDevicePromptException as exc:
                raise CLIAbort(
                    "Failed to request the 2FA trusted-device prompt."
                ) from exc
            except PyiCloudConnectionException as exc:
                # Reachable before the generic handler below, which would
                # otherwise report an outage as a failed code request.
                raise CLIAbort(CONNECTION_FAILURE_MESSAGE) from exc
            except PyiCloudAPIResponseException:
                self.console.print(
                    "Failed to request the 2FA SMS code. "
                    "If your trusted Apple device already shows a code, enter it below."
                )
                api.use_existing_trusted_device_code()
            max_attempts = 3
            prompt_text = "Enter 2FA code"
            for attempt in range(max_attempts):
                code = typer.prompt(prompt_text)
                try:
                    is_valid = api.validate_2fa_code(code)
                except PyiCloudTrustedDeviceChallengeRequiredException:
                    if attempt == max_attempts - 1:
                        raise CLIAbort("Failed to verify the 2FA code.") from None
                    self._request_replacement_2fa_code(api)
                    prompt_text = "Enter new 2FA code"
                    continue
                except PyiCloudAccountLockedException as exc:
                    raise CLIAbort(f"{exc}. Unlock it before trying again.") from exc
                except PyiCloudConnectionException as exc:
                    # An outage says nothing about whether the code was
                    # accepted, so never replay it against a cleared bridge
                    # challenge or report it as a rejected code.
                    raise CLIAbort(
                        f"Could not reach iCloud to verify the 2FA code: {exc}. "
                        "Check your connection and try again."
                    ) from exc
                except PyiCloudTrustedDeviceVerificationException as exc:
                    raise CLIAbort(
                        "Failed to verify the 2FA trusted-device code."
                    ) from exc
                if is_valid:
                    break
                remaining_attempts = max_attempts - attempt - 1
                if remaining_attempts <= 0:
                    raise CLIAbort("Failed to verify the 2FA code.")
                self.console.print(
                    f"Invalid 2FA code. {remaining_attempts} attempt(s) remaining."
                )
                prompt_text = "Re-enter 2FA code"
        if not api.is_trusted_session:
            api.trust_session()

    def _handle_2sa(self, api: PyiCloudService) -> None:
        """Complete Apple's legacy two-step authentication flow."""
        devices = list(api.trusted_devices or [])
        if not devices:
            raise CLIAbort(
                "Two-step authentication is required but no trusted devices "
                "are available."
            )
        self.console.print("Trusted devices:")
        for index, device in enumerate(devices):
            label = (
                "SMS trusted device" if device.get("phoneNumber") else "Trusted device"
            )
            self.console.print(f"  {index}: {label}")
        selected_index = self._prompt_index("Select trusted device index", len(devices))
        device = devices[selected_index]
        if not self.interactive:
            raise CLIAbort(
                "Two-step authentication is required, but interactive prompts "
                "are disabled."
            )
        if not api.send_verification_code(device):
            raise CLIAbort("Failed to send the 2SA verification code.")
        code = typer.prompt("Enter 2SA verification code")
        if not api.validate_verification_code(device, code):
            raise CLIAbort("Failed to verify the 2SA code.")

    def get_one_factor_api(self) -> PyiCloudService:
        """Return a password-only session that can reach Find My and nothing else.

        Apple issues no ``X-APPLE-WEBAUTH-TOKEN`` for a session that skipped the
        2FA challenge, and answers ``/validate`` on one with a 421, so it cannot
        be written down and picked up by a later command. It lives and dies
        inside this process, which is why this is a per-command option rather
        than a way to log in.

        The cookies go to a throwaway directory for the same reason: persisting
        them where the real session lives would replace a working trusted
        session with one that only Find My accepts.
        """

        if self._api is not None:
            return self._api

        username = self._resolve_username()
        password, _password_source = self._password_for_login(username)
        if not password:
            raise CLIAbort("No password supplied and no stored password was found.")

        self._configure_logging()
        scratch = self._stack.enter_context(
            TemporaryDirectory(prefix="pyicloud-one-factor-")
        )
        try:
            api = PyiCloudService(
                apple_id=username,
                password=password,
                china_mainland=self.resolved_china_mainland(username),
                cookie_directory=scratch,
                accept_terms=self.accept_terms,
                with_family=self.with_family,
                locate=True,
                refresh_interval=self.refresh_interval,
                pause_2fa=True,
            )
        except PyiCloudAccountLockedException as err:
            raise CLIAbort(f"{err}. Unlock it before trying again.") from err
        except PyiCloudConnectionException as err:
            raise CLIAbort(
                f"Could not reach iCloud: {err}. Check your connection and try again."
            ) from err
        except PyiCloudAPIResponseException as err:
            # An Apple 5xx says nothing about the password. Keep the stored
            # keyring entry and give a retry hint instead of blaming credentials.
            if is_server_error(err):
                raise CLIAbort(
                    f"iCloud is unavailable right now: {err}. Try again later."
                ) from err
            raise CLIAbort(f"Could not complete login for {username}: {err}") from err
        except PyiCloudFailedLoginException as err:
            # Deliberately unlike get_login_api: a failed paused login is not
            # proof the stored password is stale, so the keyring is left alone.
            raise CLIAbort(f"Bad username or password for {username}") from err

        if not self._grants_one_factor(api):
            raise CLIAbort(
                f"Apple did not grant {username} password-only access to Find "
                "My. Run `icloud auth login` for a full session instead."
            )

        self._api = api
        return api

    @staticmethod
    def _grants_one_factor(api: PyiCloudService) -> bool:
        """Return whether Apple flagged Find My as reachable without 2FA.

        Checked before the first request so an ineligible account gets a clear
        answer rather than an authentication error from somewhere deeper.
        """

        apps: Any = api.data.get("apps")
        entry: Any = apps.get(FIND_MY_APP_KEY) if isinstance(apps, Mapping) else None
        return bool(isinstance(entry, Mapping) and entry.get("canLaunchWithOneFactor"))

    def get_login_api(self) -> PyiCloudService:
        """Return a PyiCloudService, bootstrapping login if needed."""

        if self._api is not None:
            return self._api
        username = self._resolve_username()

        password, password_source = self._password_for_login(username)
        if not password:
            raise CLIAbort("No password supplied and no stored password was found.")

        self._configure_logging()

        try:
            api = PyiCloudService(
                apple_id=username,
                password=password,
                china_mainland=self.resolved_china_mainland(username),
                cookie_directory=self.session_dir,
                accept_terms=self.accept_terms,
                with_family=self.with_family,
                locate=True,
                refresh_interval=self.refresh_interval,
            )
        except PyiCloudAccountLockedException as err:
            raise CLIAbort(f"{err}. Unlock it before trying again.") from err
        except PyiCloudConnectionException as err:
            raise CLIAbort(
                f"Could not reach iCloud: {err}. Check your connection and try again."
            ) from err
        except PyiCloudAPIResponseException as err:
            # Keep the keyring password: an Apple outage is not a stale secret.
            if is_server_error(err):
                raise CLIAbort(
                    f"iCloud is unavailable right now: {err}. Try again later."
                ) from err
            raise CLIAbort(f"Could not complete login for {username}: {err}") from err
        except PyiCloudFailedLoginException as err:
            if password_source == "keyring" and utils.password_exists_in_keyring(
                username
            ):
                utils.delete_password_in_keyring(username)
                self.prune_local_accounts()
            raise CLIAbort(f"Bad username or password for {username}") from err

        if (
            self.interactive
            and not utils.password_exists_in_keyring(username)
            and confirm("Save password in keyring?")
        ):
            utils.store_password_in_keyring(username, password)

        if api.requires_2fa:
            self._handle_2fa(api)
        elif api.requires_2sa:
            self._handle_2sa(api)

        self.login_password_source = password_source
        self._api = api
        self.remember_account(api, prune=not self.skips_keyring_for_login)
        return api

    def get_api(self) -> PyiCloudService:
        """Return an authenticated PyiCloudService backed by an active session."""

        if self._api is not None:
            return self._api

        if self.has_explicit_username:
            username = self._resolve_username()
            probe_api = self.build_probe_api(username)
            status = probe_api.get_auth_status()
            if not status["authenticated"]:
                raise CLIAbort(self.not_logged_in_for_account_message(username))
            api = self.build_session_api(username)
            if not self._hydrate_api_from_probe(api, probe_api):
                status = api.get_auth_status()
                if not status["authenticated"]:
                    raise CLIAbort(self.not_logged_in_for_account_message(username))
            self._api = api
            self.remember_account(api)
            return api

        active_probes = self.active_session_probes()
        if not active_probes:
            raise CLIAbort(self.not_logged_in_message())
        if len(active_probes) > 1:
            raise CLIAbort(
                self.multiple_logged_in_accounts_message([
                    api.account_name for api, _status in active_probes
                ])
            )

        probe_api, _status = active_probes[0]
        api = self.build_session_api(probe_api.account_name)
        if not self._hydrate_api_from_probe(api, probe_api):
            status = api.get_auth_status()
            if not status["authenticated"]:
                raise CLIAbort(
                    self.not_logged_in_for_account_message(probe_api.account_name)
                )
        self._api = api
        self.remember_account(api)
        return api

    def build_probe_api(self, username: str) -> PyiCloudService:
        """Build a non-authenticating PyiCloudService for session probes."""

        self._configure_logging()
        return PyiCloudService(
            apple_id=username,
            password=self.password,
            china_mainland=self.resolved_china_mainland(username),
            cookie_directory=self.session_dir,
            accept_terms=self.accept_terms,
            with_family=self.with_family,
            locate=True,
            refresh_interval=self.refresh_interval,
            authenticate=False,
        )

    def build_session_api(
        self, username: str, *, probe: bool = False
    ) -> PyiCloudService:
        """Build a session-backed API that can satisfy service reauthentication.

        ``probe=True`` builds a read-only API for diagnostics: its Find My
        manager neither locates the user's devices nor starts a monitor.
        """

        self._configure_logging()
        return PyiCloudService(
            apple_id=username,
            password=self._stored_password_for_session(username),
            china_mainland=self.resolved_china_mainland(username),
            cookie_directory=self.session_dir,
            accept_terms=self.accept_terms,
            with_family=self.with_family,
            locate=not probe,
            refresh_interval=None if probe else self.refresh_interval,
            authenticate=False,
        )

    def get_readonly_api(self) -> PyiCloudService:
        """Return a session-backed API for read-only service probes.

        It shares the authenticated session but is built with ``probe=True``,
        so ``icloud doctor --probe`` can read each service without locating
        the user's devices or leaving a monitor thread behind.
        """

        if self._readonly_api is not None:
            return self._readonly_api
        api = self.get_api()
        readonly_api = self.build_session_api(api.account_name, probe=True)
        self._hydrate_api_from_probe(readonly_api, api)
        if api.webservices:
            readonly_api.webservices = api.webservices
        self._readonly_api = readonly_api
        return readonly_api

    @staticmethod
    def _hydrate_api_from_probe(
        api: PyiCloudService, probe_api: PyiCloudService | None
    ) -> bool:
        """Populate auth-derived state on a session-backed API from a probe."""

        if probe_api is None:
            return False

        probe_data = getattr(probe_api, "data", None)
        if not isinstance(probe_data, dict) or not probe_data:
            return False

        api.data = dict(probe_data)

        params = getattr(api, "params", None)
        ds_info = probe_data.get("dsInfo")
        if isinstance(params, dict) and isinstance(ds_info, dict) and "dsid" in ds_info:
            params.update({"dsid": ds_info["dsid"]})

        if "webservices" in probe_data:
            api.webservices = probe_data["webservices"]

        return True

    def get_probe_api(self) -> PyiCloudService:
        """Return a cached non-authenticating PyiCloudService for session probes."""

        if self._probe_api is not None:
            return self._probe_api
        username = self._resolve_username()
        self._probe_api = self.build_probe_api(username)
        return self._probe_api

    def auth_storage_info(self, api: PyiCloudService | None = None) -> dict[str, Any]:
        """Return session storage paths and presence flags."""

        probe_api = api or self.get_probe_api()
        session_path = Path(probe_api.session.session_path)
        cookiejar_path = Path(probe_api.session.cookiejar_path)
        return {
            "session_path": str(session_path),
            "cookiejar_path": str(cookiejar_path),
            "has_session_file": session_path.exists(),
            "has_cookiejar_file": cookiejar_path.exists(),
        }

    def active_session_probes(self) -> list[tuple[PyiCloudService, dict[str, Any]]]:
        """Return authenticated sessions discoverable from local session files."""

        probes: list[tuple[PyiCloudService, dict[str, Any]]] = []
        for entry in self.local_accounts():
            session_path = Path(entry["session_path"])
            cookiejar_path = Path(entry["cookiejar_path"])
            if not (session_path.exists() or cookiejar_path.exists()):
                continue
            api = self.build_probe_api(entry["username"])
            status = api.get_auth_status()
            if status["authenticated"]:
                self.remember_account(api, select=False)
                probes.append((api, status))
        return probes


def get_state(ctx: typer.Context) -> CLIState:
    """Return the resolved CLI state for a leaf command."""

    root_ctx = ctx.find_root()
    state = root_ctx.obj
    if isinstance(state, CLIState):
        return state

    options = CLICommandOptions(**ctx.meta.get(COMMAND_OPTIONS_META_KEY, {}))
    resolved = CLIState.from_options(options)
    resolved.open()
    root_ctx.call_on_close(resolved.close)
    root_ctx.obj = resolved
    ctx.obj = resolved
    return resolved


def service_call(
    label: str, fn: Callable[[], Any], *, account_name: str | None = None
) -> Any:
    """Wrap a service call with user-facing service-unavailable handling."""

    try:
        return fn()
    except PyiCloudAccountLockedException as err:
        raise CLIAbort(f"{err}. Unlock it before trying again.") from err
    except PyiCloudConnectionException as err:
        # Checked before the generic re-authentication hint below: an outage is
        # not a verdict on the session, so telling the user to log in again
        # would be wrong.
        raise CLIAbort(f"{label} could not reach iCloud. {err}") from err
    except PyiCloudServiceUnavailable as err:
        raise CLIAbort(f"{label} service unavailable: {err}") from err
    except (PyiCloudAuthRequiredException, PyiCloudFailedLoginException) as err:
        if account_name:
            raise CLIAbort(
                f"{label} requires re-authentication for {account_name}. "
                f"Run: icloud auth login --username {account_name}"
            ) from err
        raise CLIAbort(
            f"{label} requires re-authentication. Run: icloud auth login."
        ) from err


def parse_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 datetime string."""

    if value is None:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise typer.BadParameter("Expected an ISO-8601 datetime value.") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def resolve_device(
    api: PyiCloudService, query: str, *, require_unique: bool = False
) -> AppleDevice:
    """Return a device matched by id or common display names."""

    lowered = query.strip().lower()
    devices = list(
        service_call("Find My", lambda: api.devices, account_name=api.account_name)
    )
    for device in devices:
        identifier = str(getattr(device, "id", "")).strip().lower()
        if identifier and identifier == lowered:
            return cast(AppleDevice, device)

    matches = []
    seen_ids: set[str] = set()
    for device in devices:
        identifier = str(getattr(device, "id", "")).strip()
        candidates = [
            getattr(device, "name", ""),
            getattr(device, "deviceDisplayName", ""),
        ]
        if not any(
            str(candidate).strip().lower() == lowered for candidate in candidates
        ):
            continue
        dedupe_key = identifier or str(id(device))
        if dedupe_key in seen_ids:
            continue
        seen_ids.add(dedupe_key)
        matches.append(device)

    if not matches:
        raise CLIAbort(f"No device matched '{query}'.")
    if require_unique and len(matches) > 1:
        options = "\n".join(
            "  - "
            f"{getattr(device, 'id', '')} "
            f"({getattr(device, 'name', '')} / "
            f"{getattr(device, 'deviceDisplayName', '')})"
            for device in matches
        )
        raise CLIAbort(
            f"Multiple devices matched '{query}'. Use a device id instead.\n{options}"
        )
    return cast(AppleDevice, matches[0])


def resolve_drive_node(
    drive: DriveService, path: str, *, trash: bool = False
) -> DriveNode:
    """Resolve an iCloud Drive node."""

    node = drive.trash if trash else drive.root
    normalized = PurePosixPath(path or "/")
    if str(normalized) in {".", "/"}:
        return node
    for part in normalized.parts:
        if part in {"", "/"}:
            continue
        node = node[part]
    return node


def _response_chunks(response: Any) -> Iterator[bytes]:
    """Iterate response bytes without loading the complete body."""
    if hasattr(response, "iter_content"):
        yield from response.iter_content(chunk_size=8192)
    elif hasattr(response, "raw") and hasattr(response.raw, "read"):
        while chunk := response.raw.read(8192):
            yield chunk
    else:
        raise CLIAbort("The download response could not be streamed.")


def _write_to_file(
    response: Any, file_out: IO[bytes], *, expected_size: int | None = None
) -> int:
    """Stream and count bytes, rejecting overruns and incomplete writes."""
    written = 0
    for chunk in _response_chunks(response):
        if not chunk:
            continue
        if expected_size is not None and written + len(chunk) > expected_size:
            raise CLIAbort("Drive download exceeded its expected size.")
        if file_out.write(chunk) != len(chunk):
            raise CLIAbort("Incomplete write to the Drive download staging file.")
        written += len(chunk)
    return written


def _validate_download_framing(response: Any) -> str | None:
    """Reject partial, encoded, or conflicting HTTP framing; return Content-Length."""
    if response.status_code != 200 or "Content-Range" in response.headers:
        raise CLIAbort("Drive download did not return a complete HTTP 200 response.")
    encoding = response.headers.get("Content-Encoding", "identity")
    if encoding.lower().strip() != "identity":
        raise CLIAbort("Drive download returned an unsupported content encoding.")
    length: str | None = response.headers.get("Content-Length")
    transfer_encoding = response.headers.get("Transfer-Encoding")
    if transfer_encoding is not None:
        if length is not None:
            raise CLIAbort("Drive download returned conflicting HTTP framing.")
        if transfer_encoding.lower().strip() != "chunked":
            raise CLIAbort("Drive download returned an unsupported transfer encoding.")
    return length


def _parse_content_length(length: str) -> int:
    """Parse an ASCII decimal Content-Length without accepting overflow."""
    if not length.isascii() or not length.isdecimal():
        raise CLIAbort("Drive download returned an invalid Content-Length.")
    try:
        return int(length)
    except ValueError as exc:
        raise CLIAbort("Drive download returned an invalid Content-Length.") from exc


def _download_size(response: Any, expected_size: int | None) -> int:
    """Validate whole-file response framing and reconcile available byte counts."""
    length = _validate_download_framing(response)
    if length is not None:
        content_size = _parse_content_length(length)
        if expected_size is not None and expected_size != content_size:
            raise CLIAbort("Drive download size disagrees with its metadata.")
        return content_size
    if expected_size is None:
        raise CLIAbort("Drive download has no verifiable byte count.")
    return expected_size


def check_download_destination(
    output: Path, *, overwrite: bool, service: str = "Drive"
) -> None:
    """Reject existing destinations unless they are regular files and opted in."""
    try:
        mode = output.lstat().st_mode
    except FileNotFoundError:
        return
    except OSError as exc:
        raise CLIAbort(
            f"Unable to inspect the {service} download destination."
        ) from exc
    if not stat.S_ISREG(mode):
        raise CLIAbort(f"{service} download destination is not a regular file.")
    if not overwrite:
        raise CLIAbort(
            f"{service} download destination already exists. Use --overwrite."
        )


def _fsync_directory(directory: Path, service: str) -> None:
    """Best-effort flush of the directory entry after publication."""
    logger = logging.getLogger(__name__)
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        logger.warning(
            "Could not open %s download directory for sync: %s (%s)",
            service,
            directory,
            exc,
        )
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.warning(
            "Could not sync %s download directory: %s (%s)", service, directory, exc
        )
    finally:
        os.close(fd)


def _publish_download(
    temporary: Path, output: Path, *, overwrite: bool, service: str
) -> None:
    """Publish the closed staging file, refusing to clobber by default."""
    if overwrite:
        check_download_destination(output, overwrite=True, service=service)
        os.replace(temporary, output)
    else:
        # Linking publishes the complete file without a check-then-clobber race.
        try:
            os.link(temporary, output)
        except FileExistsError as exc:
            raise CLIAbort(
                f"{service} download destination already exists. Use --overwrite."
            ) from exc
        except OSError as exc:
            raise CLIAbort(
                f"Unable to publish the {service} download without overwriting: "
                f"{exc}. The destination filesystem may not "
                "support hard links; pass --overwrite to use atomic rename."
            ) from exc
    _fsync_directory(output.parent, service)


@contextmanager
def _atomic_download_file(
    output: Path, *, overwrite: bool, service: str
) -> Generator[IO[bytes], None, None]:
    """Stage local bytes and publish only after successful writing and closing."""
    temporary: Path | None = None
    try:
        check_download_destination(output, overwrite=overwrite, service=service)
        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="wb",
            prefix=f".pyicloud-{service.lower()}-",
            dir=output.parent,
            delete=False,
        ) as file_out:
            temporary = Path(file_out.name)
            yield file_out
            file_out.flush()
            os.fsync(file_out.fileno())
        _publish_download(temporary, output, overwrite=overwrite, service=service)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning(
                    "Could not remove %s download staging file: %s", service, temporary
                )


@contextmanager
def _download_errors(service: str) -> Generator[None, None, None]:
    """Normalize transfer and filesystem errors into service-specific CLI errors."""
    try:
        yield
    except RequestException as exc:
        raise CLIAbort(f"{service} download was interrupted.") from exc
    except OSError as exc:
        raise CLIAbort(f"Unable to save the {service} download: {exc}") from exc


def write_response_to_path(
    response: Any,
    output: Path,
    *,
    expected_size: int | None = None,
    overwrite: bool = False,
) -> None:
    """Close and verify the download before atomically publishing a local file."""
    with _download_errors("Drive"), ExitStack() as staging, closing(response):
        size = _download_size(response, expected_size)
        file_out = staging.enter_context(
            _atomic_download_file(output, overwrite=overwrite, service="Drive")
        )
        written = _write_to_file(response, file_out, expected_size=size)
        if written != size:
            raise CLIAbort(
                f"Incomplete Drive download: expected {size} bytes, got {written}."
            )
        # The response closes before the staging context publishes the file.


def write_photo_to_path(data: bytes, output: Path, *, overwrite: bool = False) -> None:
    """Publish downloaded Photos bytes atomically, detecting incomplete writes."""
    with (
        _download_errors("Photos"),
        _atomic_download_file(
            output, overwrite=overwrite, service="Photos"
        ) as file_out,
    ):
        written = file_out.write(data)
        if written != len(data):
            raise CLIAbort(
                f"Incomplete write to the Photos download staging file: "
                f"expected {len(data)} bytes, got {written}."
            )
