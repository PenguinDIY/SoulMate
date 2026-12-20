"""CLI entry point: ``python -m soulmate``."""

from __future__ import annotations

import argparse
import os
import threading
import time
import urllib.error
import urllib.request
import webbrowser

import uvicorn
from dotenv import load_dotenv

from . import __version__
from .app import create_app
from .config import SettingsStore, avatar_display_url


def _open_avatar_page_when_ready(page_url: str, *, timeout: float = 20.0) -> None:
    """Open the separate Avatar page once its service answers health checks."""

    health_url = page_url.rstrip("/") + "/api/health"
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as response:
                if response.status == 200:
                    break
        except (OSError, urllib.error.URLError):
            pass
        if time.monotonic() >= deadline:
            print(
                f"Avatar page was not opened: {health_url} did not become ready",
                flush=True,
            )
            return
        time.sleep(0.5)
    try:
        opened = webbrowser.open_new_tab(page_url)
    except Exception as exc:  # noqa: BLE001 - opening a browser is best effort
        print(f"Could not open Avatar page {page_url}: {exc}", flush=True)
        return
    if not opened:
        print(f"Could not open Avatar page {page_url} in a browser", flush=True)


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
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the panel and, when enabled, the Avatar page in the browser",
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
            print(f"Avatar display -> {avatar_url}")
            app.state.manager.avatar_display_expected = True
            threading.Thread(
                target=_open_avatar_page_when_ready,
                args=(avatar_url,),
                name="soulmate-avatar-page",
                daemon=True,
            ).start()
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info")
    server = SoulMateServer(config)
    app.state.request_shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
