"""CLI entry point: ``python -m soulmate``."""

from __future__ import annotations

import argparse
import os
import threading
import webbrowser

import uvicorn
from dotenv import load_dotenv

from . import __version__
from .app import create_app


class SoulMateServer(uvicorn.Server):
    """Emit the stop announcement before Uvicorn closes client connections."""

    async def shutdown(self, sockets=None) -> None:  # type: ignore[override]
        manager = getattr(getattr(self.config.app, "state", None), "manager", None)
        if manager is not None:
            try:
                await manager.announce_service_stop()
            except Exception:  # noqa: BLE001 - shutdown must still proceed
                pass
        await super().shutdown(sockets)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(
        prog="soulmate", description="SoulMate modular soulmate"
    )
    parser.add_argument("--host", default=os.getenv("SOULMATE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("SOULMATE_PORT", "8787")))
    parser.add_argument("--open", action="store_true", help="Open the panel in the browser")
    parser.add_argument("--version", action="version", version=f"SoulMate {__version__}")
    args = parser.parse_args()

    app = create_app()
    url = f"http://127.0.0.1:{args.port}"
    if args.host not in ("0.0.0.0", "::"):
        url = f"http://{args.host}:{args.port}"
    print(f"SoulMate {__version__} -> {url}")
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info")
    server = SoulMateServer(config)
    app.state.request_shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
