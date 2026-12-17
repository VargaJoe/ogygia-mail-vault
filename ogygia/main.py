"""
ogygia.main - Entry point for the Ogygia Mail Vault application.

Starts the FastAPI server via uvicorn on localhost:8000.
"""

from __future__ import annotations

import logging
import os
import sys
import webbrowser
from pathlib import Path
from threading import Timer

import uvicorn
from dotenv import load_dotenv

from ogygia import __version__


def main() -> None:
    """Launch the Ogygia Mail Vault server."""
    # dotenv's stack walk expects source files to exist on disk.
    load_dotenv(Path(__file__).resolve().parents[1] / ".env" if __file__.endswith(".pyc") else None)

    log_level_name = os.getenv("OGYGIA_LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)

    # Configure logging
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    host = os.getenv("OGYGIA_HOST", "127.0.0.1")
    port = int(os.getenv("OGYGIA_PORT", "8000"))

    print(
        f"\n"
        f"  ┌──────────────────────────────────────────┐\n"
        f"  │       Ogygia Mail Vault  v{__version__:<15}│\n"
        f"  │  Self-hosted encrypted email client      │\n"
        f"  │                                          │\n"
        f"  │  → http://{host}:{port:<5}                  │\n"
        f"  │  Press Ctrl+C to stop                    │\n"
        f"  └──────────────────────────────────────────┘\n"
    )

    # Auto-open browser after a short delay
    if os.getenv("OGYGIA_NO_BROWSER") != "1":
        Timer(1.5, lambda: webbrowser.open(f"http://{host}:{port}")).start()

    uvicorn.run(
        "ogygia.server:app",
        host=host,
        port=port,
        reload=False,
        log_level=log_level_name.lower(),
    )


if __name__ == "__main__":
    main()
