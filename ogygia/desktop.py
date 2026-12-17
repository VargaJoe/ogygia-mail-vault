"""Native desktop launcher for the portable Ogygia distribution."""

from __future__ import annotations

import json
import logging
import os
import platform
import socket
import sys
import threading
import time
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import uvicorn
from dotenv import load_dotenv


@dataclass(frozen=True)
class PortablePaths:
    """Writable locations used by the desktop distribution."""

    application_dir: Path
    data_dir: Path
    log_dir: Path


def application_directory() -> Path:
    """Return the folder containing the executable or source checkout."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def requested_vault_path(arguments: Sequence[str] | None = None) -> Path | None:
    """Validate the optional vault path passed by a file association."""
    values = list(sys.argv[1:] if arguments is None else arguments)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError("Pass exactly one .cbox vault file.")

    vault_path = Path(values[0]).expanduser().resolve()
    if vault_path.suffix.lower() != ".cbox":
        raise ValueError("Ogygia can only open .cbox vault files.")
    if not vault_path.is_file():
        raise FileNotFoundError(f"Vault file not found: {vault_path}")
    return vault_path


def configure_portable_environment(
    base_dir: Path | None = None,
    initial_vault: Path | None = None,
) -> PortablePaths:
    """Configure writable paths before importing the FastAPI application."""
    app_dir = (base_dir or application_directory()).resolve()
    load_dotenv(app_dir / ".env", override=False)

    configured_data_dir = os.getenv("OGYGIA_VAULT_DIR")
    if initial_vault is not None:
        data_dir = initial_vault.resolve().parent
        os.environ["OGYGIA_INITIAL_VAULT"] = initial_vault.stem
    else:
        data_dir = (
            Path(configured_data_dir).expanduser()
            if configured_data_dir
            else app_dir / "data"
        ).resolve()
        os.environ.pop("OGYGIA_INITIAL_VAULT", None)
    configured_log_dir = os.getenv("OGYGIA_LOG_DIR")
    log_dir = (
        Path(configured_log_dir).expanduser()
        if configured_log_dir
        else app_dir / "logs"
    ).resolve()

    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    os.environ["OGYGIA_VAULT_DIR"] = str(data_dir)
    os.environ["OGYGIA_HOST"] = "127.0.0.1"
    os.environ["OGYGIA_NO_BROWSER"] = "1"
    os.environ["OGYGIA_DESKTOP_MODE"] = "1"
    return PortablePaths(app_dir, data_dir, log_dir)


def find_available_port(host: str = "127.0.0.1") -> int:
    """Ask the operating system for a free loopback port for the embedded server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _configure_logging(log_dir: Path) -> None:
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_dir / "ogygia.log", encoding="utf-8")
    ]
    if not getattr(sys, "frozen", False):
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=getattr(logging, os.getenv("OGYGIA_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


def _show_startup_error(message: str) -> None:
    """Show startup failures even though the portable EXE has no console."""
    logging.getLogger(__name__).exception(message)
    if sys.platform == "win32" and os.getenv("OGYGIA_DESKTOP_SMOKE_TEST") != "1":
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, "Ogygia Mail Vault", 0x10)


def linux_desktop_renderer() -> str:
    """Use the renderer selected by the native build, with an explicit override."""
    renderer = os.getenv("OGYGIA_DESKTOP_RENDERER") or os.getenv("PYWEBVIEW_GUI")
    if not renderer and getattr(sys, "frozen", False):
        config = Path(sys._MEIPASS) / "desktop-renderer.json"
        renderer = json.loads(config.read_text(encoding="utf-8"))["renderer"]
    if not renderer:
        renderer = "gtk" if platform.machine().lower() in {"aarch64", "arm64"} else "qt"
    if renderer not in {"gtk", "qt"}:
        raise ValueError("The Linux desktop renderer must be gtk or qt.")
    return renderer
def _smoke_hold_seconds() -> int:
    """Allow external packaged HTTP checks only in the opt-in smoke mode."""
    if os.getenv("OGYGIA_DESKTOP_SMOKE_TEST") != "1":
        return 0
    try:
        return max(0, min(120, int(os.getenv("OGYGIA_DESKTOP_SMOKE_HOLD_SECONDS", "0"))))
    except ValueError:
        return 0


def shutdown_embedded_server(server, server_thread) -> None:
    """Let ASGI lifespan close storage/workers before the desktop process exits."""
    server.should_exit = True
    if server_thread.is_alive():
        logging.getLogger(__name__).info("Waiting for the embedded server to shut down cleanly.")
        server_thread.join()


def run_desktop() -> None:
    """Run FastAPI on loopback and display it in the system webview."""
    try:
        initial_vault = requested_vault_path()
        paths = configure_portable_environment(initial_vault=initial_vault)
        _configure_logging(paths.log_dir)
        logger = logging.getLogger(__name__)

        renderer = linux_desktop_renderer() if sys.platform.startswith("linux") else None
        if renderer == "qt":
            os.environ["QT_API"] = "pyside6"
        import webview
        if sys.platform.startswith("linux"):
            from ogygia.desktop_bridge import configure_linux_bridge

            configure_linux_bridge()
        from ogygia.client_settings import (
            ClientProfileStore,
            default_client_profile_path,
        )
        from ogygia.desktop_background import DesktopApplicationApi, DesktopBackground
        from ogygia.server import app

        host = "127.0.0.1"
        port = find_available_port(host)
        os.environ["OGYGIA_PORT"] = str(port)
        client_profile_path = default_client_profile_path()
        background = DesktopBackground(client_profile_path.with_name("desktop-background.json"), renderer)
        desktop_client_api = DesktopApplicationApi(ClientProfileStore(client_profile_path), background)
        logger.info("Desktop client profile path: %s", client_profile_path)

        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=os.getenv("OGYGIA_LOG_LEVEL", "info").lower(),
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        server_errors: list[BaseException] = []

        def serve() -> None:
            try:
                server.run()
            except BaseException as exc:  # propagated to the GUI thread below
                server_errors.append(exc)

        server_thread = threading.Thread(target=serve, name="ogygia-server", daemon=False)
        server_thread.start()

        deadline = time.monotonic() + 15
        while not server.started and server_thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        if server_errors:
            raise RuntimeError("The embedded server failed to start.") from server_errors[0]
        if not server.started:
            raise RuntimeError("The embedded server did not start within 15 seconds.")

        url = f"http://{host}:{port}"
        logger.info("Opening desktop window at %s; vault directory: %s", url, paths.data_dir)
        if os.getenv("OGYGIA_DESKTOP_SMOKE_TEST") == "1":
            with urllib.request.urlopen(url, timeout=5) as response:
                body = response.read()
            if response.status != 200 or b"<html" not in body.lower():
                raise RuntimeError("The packaged frontend smoke test failed.")
            if initial_vault is not None:
                with urllib.request.urlopen(f"{url}/api/vaults", timeout=5) as response:
                    vault_data = json.loads(response.read())
                if vault_data.get("initial_vault") != initial_vault.stem:
                    raise RuntimeError("The command-line vault was not selected.")
            logger.info("Packaged desktop smoke test passed.")
            time.sleep(_smoke_hold_seconds())
            return

        window = webview.create_window(
            f"Ogygia Mail Vault — {initial_vault.stem}" if initial_vault else "Ogygia Mail Vault",
            url + "/?client=desktop",
            js_api=desktop_client_api,
            width=1440,
            height=900,
            min_size=(1024, 700),
        )
        background.attach(window)
        webview.start(
            background.start,
            debug=os.getenv("OGYGIA_DESKTOP_DEBUG") == "1",
            **({"gui": renderer} if renderer else {}),
        )
    except Exception as exc:
        _show_startup_error(f"Ogygia could not start:\n\n{exc}")
        raise
    finally:
        if "background" in locals():
            background.stop()
        if "server" in locals():
            if "server_thread" in locals():
                shutdown_embedded_server(server, server_thread)
            else:
                server.should_exit = True


def main() -> None:
    run_desktop()


if __name__ == "__main__":
    main()
