"""Drive commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from pyicloud.cli.context import (
    CLIAbort,
    check_download_destination,
    get_state,
    resolve_drive_node,
    service_call,
    write_response_to_path,
)
from pyicloud.cli.normalize import normalize_drive_node
from pyicloud.cli.options import (
    DEFAULT_LOG_LEVEL,
    DEFAULT_OUTPUT_FORMAT,
    HttpProxyOption,
    HttpsProxyOption,
    LogLevelOption,
    NoVerifySslOption,
    OutputFormatOption,
    SessionDirOption,
    UsernameOption,
    store_command_options,
)
from pyicloud.cli.output import console_table
from pyicloud.exceptions import PyiCloudAPIResponseException, is_server_error
from pyicloud.services.drive import DriveNode, DriveService

app = typer.Typer(help="Browse and download iCloud Drive files.")


def _resolve_drive_node_or_abort(
    drive: DriveService, path: str, *, trash: bool = False
) -> DriveNode:
    """Resolve a drive path or raise a user-facing CLI error."""

    try:
        return resolve_drive_node(drive, path, trash=trash)
    except KeyError as err:
        raise CLIAbort(f"Path not found: {path}") from err


def _normalize_drive_nodes(*nodes: Any) -> list[dict[str, Any]]:
    """Normalize Drive nodes, turning invalid metadata into a clean CLI error."""

    try:
        return [normalize_drive_node(node) for node in nodes]
    except PyiCloudAPIResponseException as exc:
        if is_server_error(exc):
            raise
        raise CLIAbort(str(exc)) from exc


@app.command("list")
def drive_list(
    ctx: typer.Context,
    path: str = typer.Argument("/", help="Drive path, for example /Documents."),
    trash: bool = typer.Option(
        False, "--trash", help="Resolve the path from the trash root."
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List a drive folder or inspect a file."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    drive = service_call("Drive", lambda: api.drive, account_name=api.account_name)
    node = _resolve_drive_node_or_abort(drive, path, trash=trash)
    if node.type == "file":
        node_payload = _normalize_drive_nodes(node)[0]
        if state.json_output:
            state.write_json(node_payload)
            return
        state.console.print(
            console_table(
                "Drive Item",
                ["Name", "Type", "Size", "Modified"],
                [
                    (
                        node_payload["name"],
                        node_payload["type"],
                        node_payload["size"],
                        node_payload["modified"],
                    )
                ],
            )
        )
        return

    payload = _normalize_drive_nodes(*node.get_children())
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            f"Drive: {path}",
            ["Name", "Type", "Size", "Modified"],
            [
                (item["name"], item["type"], item["size"], item["modified"])
                for item in payload
            ],
        )
    )


@app.command("download")
def drive_download(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Drive path to the file."),
    output: Path = typer.Option(..., "--output", help="Destination file path."),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Replace an existing regular file on success."
    ),
    trash: bool = typer.Option(
        False, "--trash", help="Resolve the path from the trash root."
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Download a Drive file."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    drive = service_call("Drive", lambda: api.drive, account_name=api.account_name)
    node = _resolve_drive_node_or_abort(drive, path, trash=trash)
    if node.type != "file":
        raise CLIAbort("Only files can be downloaded.")
    check_download_destination(output, overwrite=overwrite)
    is_package = False
    response: Any = None

    def mark_package() -> None:
        nonlocal is_package
        is_package = True

    try:
        response = node.open(
            stream=True,
            headers={"Accept-Encoding": "identity"},
            on_package_download=mark_package,
        )
        # open() can refresh stale zero-byte metadata. Package serialization,
        # unlike ordinary file content, can differ from the logical node size.
        expected_size = None if is_package else node.size
    except PyiCloudAPIResponseException as exc:
        if response is not None:
            response.close()
        if is_server_error(exc):
            raise
        raise CLIAbort(str(exc)) from exc
    except KeyError as exc:
        if response is not None:
            response.close()
        raise CLIAbort(
            "No downloadable representation is available for this Drive file."
        ) from exc
    except BaseException:
        if response is not None:
            response.close()
        raise
    write_response_to_path(
        response, output, expected_size=expected_size, overwrite=overwrite
    )
    if state.json_output:
        state.write_json({"path": str(output), "name": node.name})
        return
    state.console.print(str(output))
