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
from .config import SettingsStore, avatar_display_url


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
    parser.add_argument("--port", type=int, default=int(os.getenv("SOULMATE_PORT", "50050")))
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the panel and, when enabled, the configured Avatar display",
    )
    parser.add_argument("--version", action="version", version=f"SoulMate {__version__}")
    args = parser.parse_args()

    store = SettingsStore()
    app = create_app(store)
    url = f"http://127.0.0.1:{args.port}"
    if args.host not in ("0.0.0.0", "::"):
        url = f"http://{args.host}:{args.port}"
    print(f"SoulMate {__version__} -> {url}")
    avatar_url = avatar_display_url(store.config) if args.open else None
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
        if avatar_url:
            app.state.manager.avatar_display_expected = True
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info")
    server = SoulMateServer(config)
    app.state.request_shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
